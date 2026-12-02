"""Deadline gate — step 1 of Level 1: is this tender still open?

Level 1 used to read every document of a tender in full, even one whose
submission deadline passed months ago. Sites like Nasscom and ACBF show no
deadline on their listing at all (it lives only inside the PDF / ToR), so the
date filters in the agents could not catch them — and AI-matched tenders made
it worse, since they come from the whole listing, old notices included.

So before Level 1 the agent asks one cheap question about the tender it has
just downloaded:

  1. Listing deadline (when the site shows one) already passed → reject.
  2. Gemini Flash-Lite reads the start of the notice and documents, plus every
     line that mentions a deadline / closing / submission date, and returns
     the submission deadline and the publication date.
  3. Document deadline passed → reject — unless the listing shows a later,
     still-open deadline (an extension or corrigendum wins).
     No deadline anywhere but published more than
     `max_age_without_deadline_days` ago → reject as stale.
  4. Otherwise → Level 1 as usual.

A rejected tender never reaches Level 1, so its documents are not read in
full and nothing is saved. Rejections log ⏭ (report card: "archived or
expired"). Any failure — no key, rate limit, unreadable answer — lets the
tender through to Level 1, exactly as before this gate existed.

Uses the AI gate's free-tier key, throttle, daily budget and cache
(relevance_gate.py); switched on by "deadline_check": true in the team's
relevance_gate.json (CNK only).

Agent wiring — just before the AI scope check, i.e. before on_result_ready:
    if rec and not deadline_gate.still_open(rec, log, team_id):
        rec = None
"""

import re
from datetime import datetime, date, timedelta
from pathlib import Path

import relevance_gate as rg
from date_utils import now_ist_naive, _DATE_FORMATS

# How much text the model sees: the opening of the notice and of each
# document (cover pages carry the dates) plus every deadline-looking line.
_HEAD_CHARS      = 4_000
_DOC_HEAD_CHARS  = 3_000
_MAX_DOCS        = 4
_LINE_CHARS      = 4_000
_DEADLINE_LINE_RE = re.compile(
    r"[^\n]{0,160}(?:deadline|closing date|close date|closes on|due date|submission|"
    r"submit(?:ted)?\s+(?:by|no later|before)|no later than|last date|"
    r"date of (?:issue|publication)|published on|issue date|"
    r"abgabefrist|angebotsfrist|date limite|fecha l[ií]mite)[^\n]{0,200}",
    re.IGNORECASE,
)


# ── date parsing ───────────────────────────────────────────────────────────

def _parse_date(value) -> "date | None":
    """Best-effort date from a listing value ('2026-12-29T12:00:00+01:00',
    '29.12.2026', '15 March 2026', 'Deadline: 07 Aug. 2026', …)."""
    if not value:
        return None
    s = str(value).strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    s = re.sub(r"^(?:deadline|closing date|due date|post deadline)[:\s]*", "", s, flags=re.I)
    s = re.sub(r"\.(?=\s)", "", s).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})", s)
    if m:
        for fmt in ("%d %b %Y", "%d %B %Y"):
            try:
                return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", fmt).date()
            except ValueError:
                continue
    return None


# ── text the model reads ───────────────────────────────────────────────────

def _evidence_text(rec: dict) -> str:
    parts = []
    head = "\n".join(
        v.strip() for k in ("page_text", "content", "description")
        if isinstance(v := rec.get(k), str) and v.strip()
    )
    full = head
    if head:
        parts.append(f"=== NOTICE PAGE ===\n{head[:_HEAD_CHARS]}")
    files = [f for f in (rec.get("files") or [])
             if Path(f).name != "page_content.txt"
             and Path(f).suffix.lower() in (".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt")]
    try:
        from agents.file_reader import read_file
    except Exception:
        read_file = None
    for fpath in files[:_MAX_DOCS]:
        if read_file is None:
            break
        try:
            text = (read_file(fpath) or "").strip()
        except Exception:
            continue
        if text:
            parts.append(f"=== DOCUMENT: {Path(fpath).name} (opening) ===\n{text[:_DOC_HEAD_CHARS]}")
            full += "\n" + text
    lines, seen, size = [], set(), 0
    for m in _DEADLINE_LINE_RE.finditer(full):
        line = re.sub(r"\s+", " ", m.group(0)).strip()
        if line.lower() in seen:
            continue
        seen.add(line.lower())
        lines.append(f"- {line}")
        size += len(line)
        if size > _LINE_CHARS:
            break
    if lines:
        parts.append("=== EVERY LINE THAT MENTIONS A DATE OF THIS KIND ===\n" + "\n".join(lines))
    return "\n\n".join(parts)


# ── cache (same SQLite file as the AI gate) ────────────────────────────────

def _cache_get(team_id: str, key: str) -> "dict | None":
    try:
        with rg._lock, rg._db() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS deadlines (
                team TEXT NOT NULL, item TEXT NOT NULL,
                deadline TEXT, published TEXT, evidence TEXT, checked TEXT,
                PRIMARY KEY (team, item))""")
            row = conn.execute("SELECT * FROM deadlines WHERE team = ? AND item = ?",
                               (team_id, key)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def _cache_put(team_id: str, key: str, deadline: str, published: str, evidence: str):
    try:
        with rg._lock, rg._db() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS deadlines (
                team TEXT NOT NULL, item TEXT NOT NULL,
                deadline TEXT, published TEXT, evidence TEXT, checked TEXT,
                PRIMARY KEY (team, item))""")
            conn.execute("INSERT OR REPLACE INTO deadlines VALUES (?, ?, ?, ?, ?, ?)",
                         (team_id, key, deadline or "", published or "", evidence[:300],
                          now_ist_naive().isoformat(timespec="seconds")))
    except Exception:
        pass


# ── the check ──────────────────────────────────────────────────────────────

def _ask_model(cfg: dict, rec: dict, log) -> "dict | None":
    text = _evidence_text(rec)
    if len(text) < 40:
        return None
    today = now_ist_naive().date().isoformat()
    prompt = f"""Below is the text of one public procurement notice (tender / RFP / EOI)
titled "{(rec.get('title') or '')[:200]}". Today is {today}.

Find:
1. "deadline": the date by which bids / proposals / expressions of interest
   must be SUBMITTED (closing date). Not the deadline for clarification
   questions, not a contract start or end date, not an event date. If the text
   shows an extension or corrigendum, give the latest submission deadline.
2. "published": the date the notice was issued / published.

Give dates as YYYY-MM-DD. Use null when the text does not state the date
(do not guess; do not use a date without a year).

{text}

Reply with JSON: {{"deadline": "YYYY-MM-DD" | null, "published": "YYYY-MM-DD" | null, "evidence": "<the words the deadline came from, max 20 words>"}}"""
    data = rg._parse_json(rg._call(
        cfg, "You extract dates from procurement notices precisely. "
             "Answer only in the JSON format asked for.", prompt, log))
    if isinstance(data, list) and data:
        data = data[0]
    return data if isinstance(data, dict) else None


def still_open(rec: dict, log, team_id: str = "cnk") -> bool:
    """False when the tender's submission deadline has passed (or it is long
    stale with no deadline) — the caller then drops it before Level 1."""
    if not rec:
        return False
    cfg = rg._config(team_id)
    if not cfg.get("enabled") or not cfg.get("deadline_check", False):
        return True

    title   = (rec.get("title") or "")[:60]
    today   = now_ist_naive().date()
    listing = _parse_date(rec.get("deadline"))

    # 1. The site itself says it is closed
    if listing and listing < today:
        log(f"   ⏭ Skipping '{title}' — deadline {listing.isoformat()} has passed "
            f"(checked before Level 1)")
        return False

    key = rg._item_key(rec.get("url") or "", rec.get("title") or "")
    row = _cache_get(team_id, key)
    if row is None:
        if not rg.enabled(team_id):
            return True                       # no key: behave as before
        data = _ask_model(cfg, rec, log)
        if data is None:
            log(f"   🗓️ Deadline check unavailable for '{title}' — going to Level 1 as usual")
            return True
        dl  = _parse_date(data.get("deadline"))
        pub = _parse_date(data.get("published"))
        row = {"deadline": dl.isoformat() if dl else "",
               "published": pub.isoformat() if pub else "",
               "evidence": str(data.get("evidence") or "")}
        _cache_put(team_id, key, row["deadline"], row["published"], row["evidence"])

    doc_dl  = _parse_date(row.get("deadline"))
    doc_pub = _parse_date(row.get("published"))
    evidence = (row.get("evidence") or "").strip()

    # 2. Documents give a passed deadline — unless the listing shows a later,
    #    still-open one (an extension published on the site).
    if doc_dl and doc_dl < today and not (listing and listing >= today):
        log(f"   ⏭ Skipping '{title}' — the documents give the submission deadline as "
            f"{doc_dl.isoformat()}, already passed; not sent to Level 1"
            + (f" (\"{evidence[:80]}\")" if evidence else ""))
        return False

    # 3. No deadline anywhere, and published long ago
    max_days = int(cfg.get("max_age_without_deadline_days", 0) or 0)
    if not doc_dl and not listing and doc_pub and max_days \
            and doc_pub < today - timedelta(days=max_days):
        log(f"   ⏭ Skipping '{title}' — no deadline stated and published "
            f"{doc_pub.isoformat()}, over {max_days} days ago; not sent to Level 1")
        return False

    open_until = listing if (listing and (not doc_dl or listing >= doc_dl)) else doc_dl
    if open_until:
        log(f"   🗓️ Deadline check: open until {open_until.isoformat()} — going to Level 1")
    else:
        log(f"   🗓️ Deadline check: no deadline stated"
            + (f" (published {doc_pub.isoformat()})" if doc_pub else "")
            + " — going to Level 1")
    return True
