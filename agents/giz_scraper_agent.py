"""GIZ procurement — the GIZ "Vergabemarktplatz" (ausschreibungen.giz.de).

GIZ (Deutsche Gesellschaft für Internationale Zusammenarbeit) publishes its
international tenders on a cosinex/DTVP e-procurement portal. Verified
2026-11-30, everything needed is public and plain server-rendered HTML, so
this agent uses `requests` (no Playwright):

  listing     /Satellite/company/welcome.do — newest notices first, 20 per
              page (`?method=showTable&fromSearch=1&selectedTablePagePROJECT_RESULT=N`).
              Row: published (abbr title "29.11.2026 um 17:36 Uhr", German
              time), deadline, "<ref>-<title>", procedure type, authority, and
              a link projectForwarding.do?pid=<pid> to the tender's project room.
  project     projectForwarding.do?pid=… redirects to
              /Satellite/public/company/project/<ID>/de/overview
  documents   …/project/<ID>/en/documents — files grouped by section; each
              link is ./documents/<section>/<name>. Sections: address (cover
              letter), serviceDescription (specifications — the ToR lives
              here), filledByCompany (forms), contractCondition, misc. Every
              file downloads anonymously; "Join now" (participate) needs a
              GIZ portal login and is only for e-mail updates and bidding, so
              it is never used here.
  details     /Satellite/public/<ID>/en/processdata — time limits, contracting
              authority, CPV codes, short description of the assignment.

Why the listing and not the search box: the listing is sorted newest first,
so one or two pages hold everything published inside the run's window. That
is read once per run and every keyword is matched against it — the same
result as typing each keyword into the search box, with 1–2 requests instead
of one per keyword. Titles that miss a keyword still get the AI relevance
gate (relevance_gate.py), which reads the scope, not just the title.

Level 1: build_combined_text() puts the Terms of Reference first, then the
notice details, then the other specification documents — fill-in forms and
spreadsheets are downloaded but not sent to Level 1.
"""

import html as html_mod
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
from paths import DOWNLOADS_DIR
from date_utils import get_max_age_hours, is_within_cutoff_ist, is_deadline_active
from keyword_utils import keyword_matches, find_negative_keyword
import relevance_gate
import deadline_gate

SITE = "giz"
BASE_URL  = "https://ausschreibungen.giz.de"
LIST_URL  = f"{BASE_URL}/Satellite/company/welcome.do"
PAGE_URL  = LIST_URL + "?method=showTable&fromSearch=1&selectedTablePagePROJECT_RESULT={n}"
PROJECT_URL = f"{BASE_URL}/Satellite/public/company/projectForwarding.do?pid={{pid}}"

# Safety stop for the listing walk; a 24 h window normally needs 1–2 pages.
MAX_LIST_PAGES = 15

# Level 1 input budget (same order of size as the other document-heavy agents)
MAX_COMBINED_CHARS = 120_000
MAX_TOR_CHARS      = 70_000
MAX_DOC_CHARS      = 15_000

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# Document sections in the order Level 1 should read them; forms to fill in
# are downloaded for the team but carry nothing Level 1 extracts.
_SECTION_ORDER = ["serviceDescription", "address", "misc", "contractCondition"]
_SKIP_FOR_LEVEL1 = {"filledByCompany"}
_SECTION_LABELS = {
    "address":            "Cover letter",
    "serviceDescription": "Specifications",
    "filledByCompany":    "Forms to fill in",
    "contractCondition":  "Contract terms",
    "misc":               "Miscellaneous",
}
_TOR_RE = re.compile(
    r"terms\s+of\s+reference|\btor\b|leistungsbeschreibung|scope\s+of\s+work|\bsow\b",
    re.IGNORECASE,
)

_ROW_RE   = re.compile(r"<tr\b.*?</tr>", re.S | re.I)
_ABBR_RE  = re.compile(r"<abbr\s+title=['\"]([^'\"]+)['\"]", re.I)
_PID_RE   = re.compile(r"projectForwarding\.do\?pid=(\d+)")

# Listing "Typ" values that are not open calls for tenders: an award notice
# ("Vergebener Auftrag" — contract already awarded) and a prior-information
# notice ("Vorinformation" — announced, not yet tendered).
_NOT_OPEN_RE = re.compile(r"vergebener\s+auftrag|vorinformation|award", re.I)
# Inside one document-table row: the file name (span title) and its link
_DOC_NAME_RE = re.compile(r"<span[^>]*\btitle=['\"]([^'\"]+)['\"]", re.I)
_DOC_HREF_RE = re.compile(r"href=['\"](\./documents/([A-Za-z]+)/[^'\";]+)", re.I)


# ── small helpers ──────────────────────────────────────────────────────────

def _text(fragment: str) -> str:
    """HTML fragment → single-spaced plain text."""
    fragment = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", fragment)
    fragment = re.sub(r"(?i)<br\s*/?>", " ", fragment)
    return re.sub(r"\s+", " ", html_mod.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _berlin_offset(dt: datetime) -> int:
    """UTC offset in hours for German local time (CET +1 / CEST +2).

    Computed instead of using zoneinfo, so it works on servers without the
    tz database. Summer time: last Sunday of March 02:00 → last Sunday of
    October 03:00.
    """
    def last_sunday(year, month):
        d = datetime(year, month + 1, 1) - timedelta(days=1) if month < 12 else datetime(year, 12, 31)
        return d - timedelta(days=(d.weekday() + 1) % 7)
    start = last_sunday(dt.year, 3).replace(hour=2)
    end   = last_sunday(dt.year, 10).replace(hour=3)
    return 2 if start <= dt < end else 1


def _german_to_iso(stamp: str) -> str:
    """'29.11.2026 um 17:36 Uhr' (German time) → ISO with offset, or the date."""
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})(?:\D+(\d{1,2}):(\d{2}))?", stamp or "")
    if not m:
        return ""
    d, mo, y, hh, mm = m.groups()
    if hh is None:
        return f"{y}-{mo}-{d}"
    local = datetime(int(y), int(mo), int(d), int(hh), int(mm))
    tz = timezone(timedelta(hours=_berlin_offset(local)))
    return local.replace(tzinfo=tz).isoformat()


def _display(stamp: str) -> str:
    """'29.11.2026 um 17:36 Uhr' → '29.11.2026 17:36 (German time)'."""
    m = re.search(r"(\d{2}\.\d{2}\.\d{4})(?:\D+(\d{1,2}:\d{2}))?", stamp or "")
    if not m:
        return stamp or ""
    return f"{m.group(1)} {m.group(2)} (German time)" if m.group(2) else m.group(1)


def _split_title(raw: str) -> tuple:
    """'10034893-Development of …' → ('10034893', 'Development of …')."""
    m = re.match(r"\s*(\d{6,})\s*-\s*(.+)", raw or "")
    return (m.group(1), m.group(2).strip()) if m else ("", (raw or "").strip())


def _is_tor(name: str) -> bool:
    return bool(_TOR_RE.search(Path(name).stem.replace("_", " ")))


def build_combined_text(res: dict, read_file, log) -> str:
    """Level 1 input for one GIZ tender: ToR first, then details, then documents.

    Shared by the manual (api.py) and TAiQ (cron_runner.py) callbacks so the two
    paths can't drift apart (SCRAPING_CONSTRAINTS section 8).
    """
    parts, used = [], 0

    def add(label: str, text: str, cap: int):
        nonlocal used
        text = (text or "").strip()
        if not text or used >= MAX_COMBINED_CHARS:
            return
        text = text[: min(cap, MAX_COMBINED_CHARS - used)]
        parts.append(f"=== {label} ===\n{text}")
        used += len(text)

    def read(path: str) -> str:
        try:
            return read_file(path) or ""
        except Exception as err:
            log(f"⚠️ read_file error: {err}")
            return ""

    docs = res.get("documents") or []
    tor  = [d for d in docs if d.get("is_tor")]
    for d in tor:
        add(f"TERMS OF REFERENCE: {Path(d['path']).name}", read(d["path"]), MAX_TOR_CHARS)
    add("NOTICE DETAILS (GIZ procurement portal)", res.get("page_text", ""), 30_000)
    for d in docs:
        if d.get("is_tor") or d.get("section") in _SKIP_FOR_LEVEL1:
            continue
        if Path(d["path"]).suffix.lower() in (".xls", ".xlsx", ".xlsm", ".zip"):
            continue
        add(f"DOCUMENT ({_SECTION_LABELS.get(d['section'], d['section'])}): "
            f"{Path(d['path']).name}", read(d["path"]), MAX_DOC_CHARS)
    if not tor:
        log("   ℹ️ No Terms of Reference file recognised — Level 1 reads the notice "
            "details and specification documents instead")
    return "\n\n".join(parts)


# ── agent ──────────────────────────────────────────────────────────────────

class GIZScraperAgent:
    BASE_URL = BASE_URL
    LIST_URL = LIST_URL

    def __init__(self):
        # One instance is reused for every keyword of a run: the listing is
        # read once. A failed read is remembered too, so 80+ keywords don't
        # each wait out the same timeout.
        self._session = None
        self._cached_rows = None
        self._listing_failed = False

    # ── HTTP ─────────────────────────────────────────────────────────────
    def _http(self) -> requests.Session:
        if self._session is None:
            s = requests.Session()
            s.headers.update({"User-Agent": _UA, "Accept-Language": "en,de;q=0.8"})
            self._session = s
        return self._session

    def _get(self, url: str, **kw) -> requests.Response:
        resp = self._http().get(url, timeout=kw.pop("timeout", 45), **kw)
        resp.raise_for_status()
        return resp

    # ── listing ──────────────────────────────────────────────────────────
    def _parse_listing(self, page_html: str) -> list:
        """Rows of the notices table.

        The markup leaves some <td> unclosed (e.g. the deadline cell "nv" when
        a notice has no deadline) and the type cell can hold its own <abbr>,
        so cells are split on their opening tags and read by position.
        """
        rows = []
        for tr in _ROW_RE.findall(page_html):
            pid = _PID_RE.search(tr)
            if not pid:
                continue
            cells = re.split(r"(?i)<td\b[^>]*>", tr)[1:]
            if len(cells) < 5:
                continue
            pub_stamp = (_ABBR_RE.findall(cells[0]) or [""])[0]
            dl_stamp  = (_ABBR_RE.findall(cells[1]) or [""])[0]
            if not re.search(r"\d{2}\.\d{2}\.\d{4}", dl_stamp):
                dl_stamp = ""              # "nv" — this notice has no deadline
            listing_title = _text(cells[2])
            ref_no, title = _split_title(listing_title)
            rows.append({
                "pid":            pid.group(1),
                "url":            PROJECT_URL.format(pid=pid.group(1)),
                "ref_no":         ref_no,
                "title":          title,
                "listing_title":  listing_title,
                "published":      _german_to_iso(pub_stamp),
                "published_disp": _display(pub_stamp) or _text(cells[0]),
                "deadline":       _german_to_iso(dl_stamp),
                "deadline_disp":  _display(dl_stamp) if dl_stamp else "not stated",
                "type":           _text(cells[3]),
                "authority":      _text(cells[4]),
            })
        return rows

    def _fetch_listing(self, max_age_hours: int, log) -> list:
        """Newest notices, page by page, until a page reaches past the window."""
        rows, seen = [], set()
        for n in range(1, MAX_LIST_PAGES + 1):
            url = LIST_URL if n == 1 else PAGE_URL.format(n=n)
            page_rows = self._parse_listing(self._get(url).text)
            fresh = [r for r in page_rows if r["pid"] not in seen]
            if not fresh:
                break
            for r in fresh:
                seen.add(r["pid"])
            rows.extend(fresh)
            # Sorted newest first: once the oldest row on this page is outside
            # the window, later pages hold nothing new.
            oldest = fresh[-1]["published"]
            if oldest and not is_within_cutoff_ist(oldest, max_age_hours):
                break
            time.sleep(0.5)
        return rows

    # ── tender detail ────────────────────────────────────────────────────
    def _open_project(self, row: dict, log) -> tuple:
        """Return (project_base_url, details_text, [(name, section, href)])."""
        resp = self._get(row["url"])
        overview_url = resp.url
        m = re.search(r"(.*/project/[^/]+)/[a-z]{2}/", overview_url)
        if not m:
            raise RuntimeError(f"unexpected project page address {overview_url[:90]}")
        project_base = m.group(1)

        details = ""
        pd = re.search(r"href=['\"]([^'\"]*processdata[^'\"]*)['\"]", resp.text)
        if pd:
            pd_url = urllib.parse.urljoin(overview_url, pd.group(1).split(";")[0])
            pd_url = re.sub(r"/de/processdata", "/en/processdata", pd_url)
            try:
                pd_html = self._get(pd_url).text
                body = _text(pd_html)
                # Skip the page's menu and header — start at the first real field
                i = body.find("Time limit for")
                if i < 0:
                    i = body.find("Time limits")
                details = body[i:] if i >= 0 else body
                details = re.sub(r"\s*Please wait\.\.\.", "", details)
                details = re.sub(r"DTVP \d[\d.]* \|.*$", "", details).strip()
            except Exception as e:
                log(f"      ⚠️ Could not read the procedure details: {e}")

        docs_resp = self._get(f"{project_base}/en/documents")
        docs, seen = [], set()
        for tr in _ROW_RE.findall(docs_resp.text):
            link = _DOC_HREF_RE.search(tr)
            if not link or link.group(2) == "archive":    # skip the "all as zip" link
                continue
            href, section = link.group(1).split(";")[0], link.group(2)
            if href in seen:
                continue
            seen.add(href)
            nm = _DOC_NAME_RE.search(tr)
            name = html_mod.unescape(nm.group(1)).strip() if nm else \
                urllib.parse.unquote(urllib.parse.unquote(href.rsplit("/", 1)[-1])).replace("+", " ")
            docs.append((name, section, urllib.parse.urljoin(docs_resp.url, href)))
        return project_base, details, docs

    def _download(self, url: str, name: str, tender_dir: Path, log) -> "str | None":
        try:
            resp = self._get(url, stream=True, timeout=90)
            if "text/html" in resp.headers.get("content-type", "").lower():
                log(f"      ⚠️ Server returned a web page instead of '{name[:50]}' — skipped")
                return None
            stem = re.sub(r'[\\/*?:"<>|]', "_", Path(name).stem)
            stem = re.sub(r"\s+", " ", stem).strip(" ._")[:80] or "document"
            ext  = Path(name).suffix[:10] or ".pdf"
            out  = tender_dir / f"{stem}{ext}"
            k = 1
            while out.exists():
                out = tender_dir / f"{stem}_{k}{ext}"
                k += 1
            with open(out, "wb") as f:
                for chunk in resp.iter_content(65536):
                    f.write(chunk)
            log(f"      💾 {out.name}")
            return str(out)
        except Exception as e:
            log(f"      ⚠️ Download failed for '{name[:50]}': {e}")
            return None

    def _extract_detail(self, row: dict, keyword: str, base: Path, log,
                        db=None, team_id: str = "cnk") -> "dict | None":
        _, details, doc_links = self._open_project(row, log)

        safe_kw    = re.sub(r'[\\/*?:"<>|\s]', "_", keyword)[:20]
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", row["title"])[:35].strip("_. ")
        tender_dir = base / safe_kw / safe_title
        tender_dir.mkdir(parents=True, exist_ok=True)

        # Negative keywords, stage 2: the assignment description
        neg = find_negative_keyword(row["title"], details, team_id=team_id)
        if neg:
            log(f"   🚫 Rejected '{row['title'][:55]}' — negative keyword '{neg}' in description")
            if db:
                db.mark_downloaded(row["title"], row["url"], SITE, keyword,
                                   row["published"], team_id=team_id)
            return None

        log(f"      📎 {len(doc_links)} tender document(s) listed")
        documents = []
        for name, section, url in doc_links:
            path = self._download(url, name, tender_dir, log)
            if path:
                documents.append({"path": path, "section": section,
                                  "is_tor": section == "serviceDescription" and _is_tor(name)})
        # No file named like a ToR: the first specification document is it.
        if documents and not any(d["is_tor"] for d in documents):
            spec = [d for d in documents if d["section"] == "serviceDescription"
                    and Path(d["path"]).suffix.lower() in (".pdf", ".doc", ".docx")]
            if spec:
                spec[0]["is_tor"] = True
        tor = [Path(d["path"]).name for d in documents if d["is_tor"]]
        if tor:
            log(f"      📘 Terms of Reference for Level 1: {', '.join(tor)}")

        header = "\n".join(p for p in [
            f"Bid Title: {row['title']}",
            f"Reference No: {row['ref_no']}" if row["ref_no"] else "",
            f"Inviting Authority: {row['authority'] or 'Deutsche Gesellschaft für Internationale Zusammenarbeit (GIZ) GmbH'}",
            "Funding Agency: GIZ (German development cooperation)",
            f"Procedure: {row['type']}" if row["type"] else "",
            f"Published On: {row['published_disp']}",
            f"Submission Deadline: {row['deadline_disp']}",
            f"Notice: {row['url']}",
        ] if p)
        page_text = f"{header}\n\n{details}".strip()

        txt_path = tender_dir / "page_content.txt"
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(f"Source: {row['url']}\n\n{page_text}")

        if db:
            db.mark_downloaded(row["title"], row["url"], SITE, keyword,
                               row["published"], team_id=team_id)

        # ToR first, so anything that reads `files` in order sees it first too
        documents.sort(key=lambda d: (not d["is_tor"],
                                      _SECTION_ORDER.index(d["section"])
                                      if d["section"] in _SECTION_ORDER else 99))
        return {
            "keyword":        keyword,
            "title":          row["title"],
            "url":            row["url"],
            "page_text":      page_text,
            "documents":      documents,
            "files":          [d["path"] for d in documents] or [str(txt_path)],
            "tender_dir":     str(tender_dir),
            "site":           SITE,
            "published_date": row["published"],
            "deadline":       row["deadline"],
        }

    # ── search ───────────────────────────────────────────────────────────
    def search(self, keyword, output_dir=None, log_callback=None, on_result_ready=None,
               db=None, team_id="cnk", max_age_hours=None):
        if max_age_hours is None:
            max_age_hours = get_max_age_hours(team_id)

        def log(msg):
            if log_callback:
                log_callback(msg)
            else:
                print(msg)

        results = []
        log(f"🔍 [GIZ] Checking newest GIZ tenders for '{keyword}'...")
        n_err = 0

        if self._cached_rows is None and not self._listing_failed:
            try:
                self._cached_rows = self._fetch_listing(max_age_hours, log)
                fresh = sum(1 for r in self._cached_rows
                            if r["published"] and is_within_cutoff_ist(r["published"], max_age_hours))
                log(f"   ↳ {len(self._cached_rows)} notice(s) read from the GIZ portal, "
                    f"{fresh} published in the last {max_age_hours}h")
            except Exception as e:
                self._listing_failed = True
                self._cached_rows = []
                n_err = 1
                log(f"❌ [GIZ] Listing fetch error: {e}")
        elif self._listing_failed:
            log("   ↳ GIZ listing could not be read earlier in this run — skipped")
        else:
            log(f"   ↳ Using cached listing ({len(self._cached_rows)} notice(s))")

        rows = self._cached_rows or []
        base = Path(output_dir) if output_dir else DOWNLOADS_DIR / SITE

        # AI gate: screen fresh titles that miss this keyword (cached, CNK only)
        relevance_gate.prescreen(self, SITE, keyword, [
            (r["title"], r["url"], "") for r in rows
            if not keyword_matches(keyword, r["title"])
            and r["published"] and is_within_cutoff_ist(r["published"], max_age_hours)
            and not _NOT_OPEN_RE.search(r["type"])
        ], team_id, log)

        n_miss = n_neg = n_stale = n_closed = n_dup = n_opened = 0
        for row in rows:
            title = row["title"]
            try:
                # 1. Keyword in the title (whole word) — or an AI pick
                ai = None
                if not keyword_matches(keyword, title):
                    ai = relevance_gate.rescue(self, SITE, keyword, title, row["url"], team_id, log)
                    if not ai:
                        n_miss += 1
                        continue

                # 2. Negative keywords on the title
                neg = find_negative_keyword(title, team_id=team_id)
                if neg:
                    n_neg += 1
                    log(f"   🚫 Skipping '{title[:60]}' — negative keyword '{neg}' in title")
                    continue

                # 3. Publication window (exact time, German → IST)
                if not (row["published"] and is_within_cutoff_ist(row["published"], max_age_hours)):
                    n_stale += 1
                    log(f"   📅 Skipping '{title[:60]}' — published {row['published_disp']}, "
                        f"outside the last {max_age_hours}h")
                    continue

                # 4. Not an open call (award / prior information) or deadline passed
                if _NOT_OPEN_RE.search(row["type"]):
                    n_closed += 1
                    log(f"   ⏭ Skipping '{title[:60]}' — not an open tender "
                        f"({row['type']})")
                    continue
                if row["deadline"] and not is_deadline_active(row["deadline"][:10]):
                    n_closed += 1
                    log(f"   ⏭ Skipping '{title[:60]}' — submission closed {row['deadline_disp']}")
                    continue

                # 5. Dedup
                if db and db.is_duplicate(title, row["url"], team_id=team_id):
                    n_dup += 1
                    log(f"   ⏩ Duplicate: '{title[:60]}' — already collected in an earlier run")
                    continue

                n_opened += 1
                log(f"   📄 Opening: {row['ref_no']} {title[:70]}".replace("  ", " "))
                rec = self._extract_detail(row, keyword, base, log, db=db, team_id=team_id)
                if rec and not deadline_gate.still_open(rec, log, team_id):
                    rec = None
                if rec and ai and not relevance_gate.confirm(rec, ai, log):
                    rec = None
                if rec:
                    results.append(rec)
                    if on_result_ready:
                        on_result_ready(rec)
                time.sleep(0.5)   # politeness between tenders

            except Exception as row_err:
                n_err += 1
                log(f"   ⚠️ Row error on '{title[:50]}': {row_err}")
                continue

        # Wording follows the report-card contract (SCRAPING_CONSTRAINTS §12)
        log(
            f"   📊 '{keyword}' summary on GIZ: {len(rows)} notice(s) listed → "
            f"{n_miss} without the keyword in the title, "
            f"{n_neg} blocked by negative keywords, "
            f"{n_stale} older than {max_age_hours}h, "
            f"{n_closed} archived/expired, "
            f"{n_dup} already collected, "
            f"{n_opened} opened for full check, {n_err} errored, {len(results)} saved"
        )
        return results
