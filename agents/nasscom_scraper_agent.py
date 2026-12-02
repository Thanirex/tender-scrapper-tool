import re
import os
import sys
import requests
from pathlib import Path
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).parent.parent))
from paths import DOWNLOADS_DIR
from keyword_utils import keyword_matches, find_negative_keyword
import relevance_gate
import deadline_gate


class NasscomScraperAgent:
    PAGE_URL = "https://www.nasscomfoundation.org/requestproposal"

    def search(self, keyword, output_dir=None, log_callback=None, on_result_ready=None, db=None, team_id="cnk"):
        def log(msg):
            if log_callback:
                log_callback(msg)
            else:
                print(msg)

        results = []
        log(f"🔍 [Nasscom] Scanning for '{keyword}'...")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.goto(self.PAGE_URL, wait_until="domcontentloaded", timeout=40000)
                page.wait_for_timeout(3000)

                items = page.locator("#PressReleases li").all()
                log(f"   ↳ {len(items)} RFP entries on page.")

                # Full text of each <li>, with the "Click here" link text
                # stripped, is the title — read once so the AI gate can
                # screen the titles that miss this keyword before the loop.
                titles = []
                for item in items:
                    try:
                        raw = item.text_content().strip()
                        t = re.sub(r'\s*\|\s*click\s+here', '', raw, flags=re.IGNORECASE)
                        t = re.sub(r'\s*click\s+here', '', t, flags=re.IGNORECASE)
                        titles.append(t.rstrip(' -|').strip())
                    except Exception:
                        titles.append("")
                relevance_gate.prescreen(self, "nasscom", keyword, [
                    (t, "", "") for t in titles if t and not keyword_matches(keyword, t)
                ], team_id, log)

                n_title_miss = n_neg = n_no_pdf = n_dup = n_err = 0
                for item, title in zip(items, titles):
                    try:
                        if not title:
                            continue

                        ai = None
                        if not keyword_matches(keyword, title):
                            ai = relevance_gate.rescue(self, "nasscom", keyword, title, "", team_id, log)
                            if not ai:
                                n_title_miss += 1
                                continue

                        neg = find_negative_keyword(title, team_id=team_id)
                        if neg:
                            n_neg += 1
                            log(f"   🚫 Skipping '{title[:60]}' — negative keyword '{neg}' in title")
                            continue

                        # All PDF links in this <li> — take the last one (main doc, not cover letter)
                        pdf_els   = item.locator('a[href*=".pdf"]').all()
                        pdf_links = [el.evaluate('e => e.href') for el in pdf_els]
                        pdf_links = [u for u in pdf_links if u]
                        if not pdf_links:
                            n_no_pdf += 1
                            log(f"   ⚠️ No PDF found for: {title[:55]}")
                            continue

                        pdf_url = pdf_links[-1]

                        # Dedup by PDF URL — title alone could collide across keywords
                        if db and db.is_duplicate(title, pdf_url, team_id=team_id):
                            n_dup += 1
                            log(f"   ⏩ Duplicate: '{title[:60]}' — already collected in an earlier run")
                            continue

                        safe_kw    = re.sub(r'[\\/*?:"<>|\s]', "_", keyword)[:20]
                        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:35].strip("_. ")
                        base       = Path(output_dir) if output_dir else DOWNLOADS_DIR / "nasscom"
                        tender_dir = base / safe_kw / safe_title
                        tender_dir.mkdir(parents=True, exist_ok=True)

                        pdf_filename = os.path.basename(pdf_url.split("?")[0]) or "document.pdf"
                        pdf_path     = tender_dir / pdf_filename

                        log(f"   ⬇️ Downloading: {pdf_filename}")
                        try:
                            resp = requests.get(pdf_url, timeout=30)
                            resp.raise_for_status()
                            with open(pdf_path, "wb") as f:
                                f.write(resp.content)
                        except Exception as dl_err:
                            log(f"   ❌ Download failed: {dl_err}")
                            continue

                        if db:
                            db.mark_downloaded(title, pdf_url, "nasscom", keyword, "", team_id=team_id)

                        rec = {
                            "keyword":    keyword,
                            "title":      title,
                            "url":        pdf_url,
                            "files":      [str(pdf_path)],
                            "tender_dir": str(tender_dir),
                            "site":       "nasscom",
                        }
                        if not deadline_gate.still_open(rec, log, team_id):
                            continue
                        if ai and not relevance_gate.confirm(rec, ai, log):
                            continue
                        results.append(rec)

                        if on_result_ready:
                            on_result_ready(rec)

                    except Exception as row_err:
                        n_err += 1
                        log(f"   ⚠️ Row error: {row_err}")
                        continue

                log(
                    f"   📊 '{keyword}' summary on Nasscom: {len(items)} RFP(s) listed → "
                    f"{n_title_miss} without the keyword in the title, "
                    f"{n_neg} blocked by negative keywords, {n_no_pdf} without a PDF, "
                    f"{n_dup} already collected, {n_err} errored, {len(results)} saved"
                )

            except Exception as e:
                log(f"❌ Nasscom scrape error: {e}")
            finally:
                browser.close()

        return results
