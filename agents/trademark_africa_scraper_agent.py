import re
import sys
import html as html_mod
import requests
from pathlib import Path
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).parent.parent))
from paths import DOWNLOADS_DIR
from keyword_utils import keyword_matches, find_negative_keyword
import relevance_gate
import deadline_gate


class TradeMarkAfricaScraperAgent:
    LISTING_URL = "https://trademarkafrica.com/procurement/"
    USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

    def __init__(self):
        self._cached_posts = None

    def search(self, keyword, output_dir=None, log_callback=None, on_result_ready=None, db=None, team_id="cnk"):
        def log(msg):
            if log_callback:
                log_callback(msg)
            else:
                print(msg)

        results = []
        log(f"🔍 [TradeMark Africa] Scanning for '{keyword}'...")

        try:
            # The listing is keyword-independent — keywords are matched against
            # it below — so it is fetched once and reused for every keyword.
            if self._cached_posts is not None:
                posts = self._cached_posts
                log(f"   ↳ {len(posts)} tender(s) (using cached listing)")
            else:
                posts = self._fetch_posts(log)
                self._cached_posts = posts
                log(f"   ↳ {len(posts)} tender(s) on the procurement page")

            # AI gate: screen the titles that miss this keyword (cached, CNK only)
            listed = [(html_mod.unescape(p_.get("title", {}).get("rendered", "")).strip(),
                       p_.get("link", "")) for p_ in posts]
            relevance_gate.prescreen(self, "trademarkafrica", keyword, [
                (t, u, "") for t, u in listed
                if t and u and not keyword_matches(keyword, t)
            ], team_id, log)

            n_title_miss = n_neg = n_dup = n_opened = 0
            for post in posts:
                title = html_mod.unescape(post.get("title", {}).get("rendered", "")).strip()
                url   = post.get("link", "")

                if not title or not url:
                    continue

                ai = None
                if not keyword_matches(keyword, title):
                    ai = relevance_gate.rescue(self, "trademarkafrica", keyword, title, url, team_id, log)
                    if not ai:
                        n_title_miss += 1
                        continue

                neg = find_negative_keyword(title, team_id=team_id)
                if neg:
                    n_neg += 1
                    log(f"   🚫 Skipping '{title[:60]}' — negative keyword '{neg}' in title")
                    continue

                if db and db.is_duplicate(title, url, team_id=team_id):
                    n_dup += 1
                    log(f"   ⏩ Duplicate: '{title[:60]}' — already collected in an earlier run")
                    continue

                n_opened += 1
                log(f"   📄 Opening: {title[:70]}")
                base = Path(output_dir) if output_dir else DOWNLOADS_DIR / "trademarkafrica"
                rec  = self._process_post(post, keyword, base, log, db, team_id=team_id)
                if rec and not deadline_gate.still_open(rec, log, team_id):
                    rec = None
                if rec and ai and not relevance_gate.confirm(rec, ai, log):
                    rec = None
                if rec:
                    results.append(rec)
                    if on_result_ready:
                        on_result_ready(rec)

            log(
                f"   📊 '{keyword}' summary on TradeMark Africa: {len(posts)} tender(s) listed → "
                f"{n_title_miss} without the keyword in the title, "
                f"{n_neg} blocked by negative keywords, {n_dup} already collected, "
                f"{n_opened} processed, {len(results)} saved"
            )

        except Exception as e:
            log(f"❌ TradeMark Africa scrape error: {e}")

        return results

    def _fetch_posts(self, log) -> list:
        """Scrape the procurement page for its full tender list.

        The WP REST route this used to call (/wp/v2/procurement) now answers
        404 — TradeMark rebuilt the page in Elementor and the `procurement`
        post type is no longer registered at all, which is why every run
        reported zero posts. The tenders are rendered into the page as an
        Elementor post grid whose entries carry ordinary detail-page URLs.

        Returns dicts shaped like WP REST posts so _process_post is unchanged.
        """
        listings: list = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(user_agent=self.USER_AGENT)
                try:
                    page.goto(self.LISTING_URL, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(6000)
                    listings = page.eval_on_selector_all(
                        ".uc_post_title a[href]",
                        """els => {
                            const seen = new Set();
                            const out = [];
                            els.forEach(a => {
                                const href = a.href;
                                const title = (a.textContent || '').trim();
                                if (!href || !title || seen.has(href)) return;
                                seen.add(href);
                                out.push({ title, url: href });
                            });
                            return out;
                        }"""
                    )
                finally:
                    browser.close()
        except Exception as e:
            log(f"   ⚠️ Could not load the procurement listing: {e}")
            return []

        if not listings:
            return []

        # Pull each detail page so document links and body text are available
        # to _process_post exactly as the REST payload used to provide them.
        posts: list = []
        for item in listings:
            html = ""
            try:
                r = requests.get(item["url"], timeout=45,
                                 headers={"User-Agent": self.USER_AGENT})
                r.raise_for_status()
                html = r.text
            except Exception as e:
                log(f"   ⚠️ Could not open '{item['title'][:50]}': {e}")
            posts.append({
                "title":   {"rendered": item["title"]},
                "link":    item["url"],
                "content": {"rendered": html},
                "excerpt": {"rendered": ""},
            })
        return posts

    def _process_post(self, post: dict, keyword: str, base_dir: Path, log, db=None, team_id: str = "cnk") -> dict | None:
        title   = html_mod.unescape(post.get("title",   {}).get("rendered", "")).strip()
        url     = post.get("link", "")
        content = post.get("content", {}).get("rendered", "")
        excerpt = post.get("excerpt", {}).get("rendered", "")

        # Strip HTML tags → plain text
        body_text = re.sub(r"<[^>]+>", " ", content)
        body_text = html_mod.unescape(body_text)
        body_text = re.sub(r"\s+", " ", body_text).strip()

        # Extract deadline from excerpt
        deadline = ""
        exc_text = re.sub(r"<[^>]+>", " ", excerpt)
        m = re.search(r"deadline[:\s]+([^\n<]{5,80})", exc_text, re.IGNORECASE)
        if m:
            deadline = m.group(1).strip().rstrip(".")

        neg = find_negative_keyword(title, body_text, team_id=team_id)
        if neg:
            log(f"      🚫 Rejected '{title[:60]}' — negative keyword '{neg}' in post content")
            if db:
                db.mark_downloaded(title, url, "trademarkafrica", keyword, deadline, team_id=team_id)
            return None

        # Extract all document URLs from raw HTML (PDF, DOCX, DOC, XLSX)
        doc_urls = list(dict.fromkeys(re.findall(
            r'https://(?:www\.)?trademarkafrica\.com/wp-content/uploads/[^\s"\'<>]+'
            r'\.(?:pdf|docx?|xlsx?)',
            content, re.IGNORECASE,
        )))

        log(f"      📎 {len(doc_urls)} document(s) found")

        safe_kw    = re.sub(r'[\\/*?:"<>|\s]', "_", keyword)[:20]
        safe_title = re.sub(r'[\\/*?:"<>|]',   "_", title)[:35].strip("_. ")
        tender_dir = base_dir / safe_kw / safe_title
        tender_dir.mkdir(parents=True, exist_ok=True)

        downloaded = []
        for doc_url in doc_urls:
            try:
                fname     = doc_url.rstrip("/").split("/")[-1].split("?")[0]
                safe_stem = re.sub(r'[\\/*?:"<>|]', "_", Path(fname).stem)[:55]
                safe_ext  = Path(fname).suffix[:10]
                out_path  = tender_dir / (safe_stem + safe_ext)

                r = requests.get(doc_url, timeout=60, stream=True)
                r.raise_for_status()
                with open(out_path, "wb") as f:
                    for chunk in r.iter_content(8192):
                        f.write(chunk)
                downloaded.append(str(out_path))
                log(f"      💾 {safe_stem + safe_ext}")
            except Exception as dl_err:
                log(f"      ⚠️ Download failed ({doc_url}): {dl_err}")

        # Save full page content as text
        full_text = f"Title: {title}\nDeadline: {deadline}\nURL: {url}\n\n{body_text}"
        txt_path  = tender_dir / "page_content.txt"
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(full_text)
        if not downloaded:
            downloaded.append(str(txt_path))
            log(f"      📝 No documents — saved page text")
        else:
            log(f"      📝 Page text saved alongside {len(downloaded)} document(s)")

        if db:
            db.mark_downloaded(title, url, "trademarkafrica", keyword, deadline, team_id=team_id)

        return {
            "keyword":    keyword,
            "title":      title,
            "url":        url,
            "page_text":  full_text,
            "files":      downloaded,
            "tender_dir": str(tender_dir),
            "deadline":   deadline,
            "site":       "trademarkafrica",
        }
