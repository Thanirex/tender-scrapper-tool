# Scraping Constraints & Rules

This file documents every constraint that applies to ALL sites (existing and future).
Read this before adding a new scraping target.

---

## 1. Date Filter — Last 24 Hours IST

**Rule:** A tender is downloaded only if its publication date falls within the last 24 hours from the time of the run, measured in IST (UTC +5:30).

**Rationale:** Covers tenders posted near midnight without missing anything published the previous evening on a late-running job. Deduplication handles repeat downloads across runs.

**Exception — `skip_date_filter`:** Sites that display only a *deadline* (not a publish date) set `"skip_date_filter": true` in `sites_config.json`. For these sites the date check is skipped entirely; deduplication alone prevents re-downloading tenders from previous runs. Currently applies to: **devnet**.

### How it works

| Layer                       | Where date comes from                                                                                  | Behaviour if not found                        |
| --------------------------- | ------------------------------------------------------------------------------------------------------ | --------------------------------------------- |
| UNGM                        | `verified["Published on"]` field scraped from `span.label` elements; falls back to body text regex | Tender is**skipped** with a warning log |
| Standard sites (ngobox, …) | Optional`date_selector` CSS in `sites_config.json`; falls back to body text regex                  | Tender is**skipped** with a warning log |
| devnet                      | `skip_date_filter: true` — date check bypassed                                                      | N/A — dedup handles repeats                  |

### Date formats supported (auto-detected, no config needed)

```
07 May 2026        (DD Mon YYYY)
07-May-2026        (DD-Mon-YYYY)
2026-05-07         (ISO 8601)
07/05/2026         (DD/MM/YYYY)
07-05-2026         (DD-MM-YYYY)
07.05.2026         (DD.MM.YYYY)
May 07, 2026       (Month DD, YYYY)
2026-05-07T18:30:00+00:00  (ISO datetime with offset — converted to IST)
```

Dates in other timezones (UTC, EST, etc.) that include a time component are
**converted to IST** before the date comparison. Date-only strings are compared
as-is (no timezone shift applied — the day shown on the site is treated as the
publication day).

### Adding date support for a new site

Option A — CSS selector (preferred, most reliable):

```json
"my_site": {
  "date_selector": "span.posted-date"
}
```

Option B — Do nothing. The regex scanner will search the full page body text
for common date patterns near keywords like "published", "posted", "date posted".

---

## 2. Deduplication — No Repeat Downloads

**Rule:** A tender that has already been downloaded in any previous run is skipped,
even if it appears in results for a different keyword.

**Rationale:** Keywords like "e-learning", "elearning", and "e learning and capacity
building" can surface the same tender. Without deduplication the file would be
downloaded and summarised multiple times, wasting LLM quota and disk space.

### Storage

- **Database:** SQLite at `~/Documents/Tender Scrapping Documents/tender_tracker.db`
- **Table:** `downloaded_tenders`
- **Persists across runs** — restarting the app does NOT clear the dedup history.

### Deduplication logic (in order)

1. **URL match (primary):** Exact string equality. Catches the same tender found
   via multiple keywords — the most common case.
2. **Normalised title match (secondary):** Title is lowercased, punctuation
   stripped, whitespace collapsed. Catches tenders where the URL has query-string
   variants or redirects but the title is identical.

### When dedup fires

Both checks happen **before** the tender folder is created and **before** any
documents are downloaded. No disk writes occur for duplicates.

---

## 3. Standard Site Config (`sites_config.json`)

Every standard site must have these keys:

```json
"site_key": {
  "url":                      "https://example.com/search",
  "search_input_selector":    "input#search",
  "search_button_selector":   "button#submit",
  "results_link_selector":    "a.result-title",
  "tender_title_selector":    "h1.tender-title",
  "tender_description_selector": "div.description"
}
```

Optional keys:

| Key                       | Type       | Purpose                                                                                                                                                                                                                               |
| ------------------------- | ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `date_selector`         | CSS string | Pinpoints the publication date element — more reliable than regex                                                                                                                                                                    |
| `requires_auth`         | bool       | Set`true` if the site needs login; implement a dedicated agent class                                                                                                                                                                |
| `display_name`          | string     | Human-readable name shown in the UI                                                                                                                                                                                                   |
| `search_url_template`   | URL string | Search by URL (`{keyword}` is URL-encoded in) instead of filling the form. Preferred whenever the site's form is a plain GET: one page load per keyword, and each result is opened directly by href. The form keys are then ignored |
| `listing_date_selector` | CSS string | URL-template sites only: the date element inside each search-result row. Results whose listed date fails the date filter are skipped (📅) without opening the detail page                                                             |
| `requires_stealth`      | bool       | Launch Chromium with automation flags hidden and a desktop user agent. If a detail page still shows a Cloudflare challenge, it is fetched over plain HTTP and loaded into the tab instead                                             |
| `skip_date_filter`      | bool       | Site only exposes a deadline, not a publish date — skip the date check and rely on dedup                                                                                                                                             |
| `enabled`               | bool       | `false` switches the site off without removing it: the scheduled run skips it and the manual scraper doesn't offer it, while its code, stored tenders and `display_name` stay. Omitted = on. See `site_status.py`                |

**Postback sites (no `search_url_template`, e.g. DevNet):** the first line of each result link's text must be the posting's title. The keyword and negative-keyword checks run on it from the results page, and only rows that pass are opened. Opening a row means re-running the search and clicking it, which costs about 15 s.

---

## 4. UNGM-Specific Rules

> **Switched off since 2026-11-30** (`"enabled": false` in every team's sites_config.json). Every search returned HTTP 403 and the listing page no longer loaded for the scraper. The agent and all UNGM wiring are kept for a future alternative route. To restore it, delete the `enabled` line.

- **Anti-forgery token (required):** `/Public/Notice/Search` rejects every POST
  with a bare `400 Bad Request` unless the request carries a
  `RequestVerificationToken` header. The value comes from the **first**
  `input[name="__RequestVerificationToken"]` on the listing page — note the
  header name has *no* leading underscores while the input's does. The agent
  reads it after its one visit to `/Public/Notice` and, on any 400, reloads
  that page and retries once (the token is tied to a cookie that can rotate
  mid-run). **Symptom if this breaks again:** every keyword skipped with
  `❌ Search returned HTTP 400`, no other explanation.
- **Results cap:** `RESULTS_CAP = 10` tenders per keyword (set at top of `ungm_scraper_agent.py`).
- **Active-only filter:** Enabled automatically before each keyword search.
- **Date field used:** `Published on` from verified UNGM fields (ground truth).
- **Timezone:** UNGM dates are date-only (no time), so they are compared directly
  against today's IST date without timezone conversion.
- **Documents:** Quantum flow (SharePoint/Oracle) + direct `DownloadDocument` links.
  All ZIPs are recursively extracted.

---

## 5. Keyword Relevance Filter — Title Must Contain the Keyword

**Rule:** After the tender title is extracted, the search keyword must appear in that
title (case-insensitive substring match). If it does not, the tender is skipped
immediately — no content fetch, no date check, no dedup write, no LLM call.

**Rationale:** Search engines on tender sites often match against the description,
attachments, or metadata, not just the title. A keyword like `"training"` can surface
tenders that mention training in a footnote but are entirely unrelated to TMI's domain.
Pre-filtering by title prevents wasted Gemini quota and noisy Level 1 reports.

**Where the check lives:**

| Agent                               | File                             | Position in flow                                                          |
| ----------------------------------- | -------------------------------- | ------------------------------------------------------------------------- |
| Standard sites (devnet, ngobox, …) | `agents/scraper_agent.py`      | After title extraction, before content fetch and date filter              |
| UNGM                                | `agents/ungm_scraper_agent.py` | After title extraction and error-page check, before Quantum/download flow |

**Log message when skipped:**

```
🚫 Skipping '<title>' — keyword '<keyword>' not in title
```

**When adding a new site:**
No extra config needed. The check is built into `ScraperAgent.search()` for standard
sites. For a new auth-required site with its own agent, add the same guard immediately
after title extraction.

---

## 6. URL Stability — AJAX / Postback Sites

**Rule:** The URL stored for a tender must be a stable, shareable permalink that opens
the correct page in a cold browser session (no session state, no ViewState).

**Rationale:** ASP.NET WebForms sites (e.g. devnet) use postback navigation — after
clicking a result, `page.url` does not change. Storing `page.url` directly yields a
link to the search-results page, which is useless outside the live session.

**Multi-strategy extraction (in order, first hit wins):**

1. `page.url` already contains `job_id=` or equivalent — use it directly.
2. Scan the detail page for any `<a href="...">` whose href contains the identifier
   query param (e.g. `job_id=`).
3. Read the `<form action="...">` attribute — some postback pages set the job_id
   there after navigation.
4. Read the `<meta property="og:url">` tag.
5. If all strategies fail, log a warning and fall back to `page.url`; the link may
   not work but the tender content is still saved.

**When adding a new site:**

- Test whether `page.url` changes after clicking a result. If it does, no extra work.
- If the site uses AJAX/postback (URL stays the same), identify which query param
  uniquely identifies the tender (e.g. `job_id=`, `notice_id=`, `ref=`) and add it
  to the Strategy 2 selector in `scraper_agent.py`, or document it in a new agent.
- Record the stable URL pattern in the site's `sites_config.json` comment or here.

**DevNet URL pattern:** `https://devnetjobsindia.org/rfp_jobdetail.aspx?job_id=XXXXX`

---

## 7. Summarization Input Limits (Gemini)

**Rule:** Before sending content to the LLM, apply these caps:

| Cap             | Value         | Why                                                                 |
| --------------- | ------------- | ------------------------------------------------------------------- |
| Per-file text   | 25,000 chars  | One large PDF can consume the entire combined budget                |
| Combined prompt | 120,000 chars | Keeps token count within Gemini's safe TPM window during batch runs |

**Rationale:** A single UNGM tender can download 8+ PDFs totalling several MB of text.
Without per-file caps the combined prompt can exceed 500 K chars, reliably triggering
`RESOURCE_EXHAUSTED` (HTTP 429) on every request in a cron batch. After 3 retries the
summarizer returns `{}` and `write_level1_report` produces an empty template.

**Where the caps are applied:**

- Manual path: `api.py` `on_tender_ready()` — `_MAX_CHARS_PER_FILE = 25_000`,
  `max_chars=120_000` passed to `summarizer.summarize_level1()`.
- TAiQ Auto path: `cron_runner.py` `on_ungm_tender_ready()` — same constants, same
  call signature. **Both paths must stay in sync.**

**When adding a new site:**
Apply the same caps in any `on_result_ready` / `on_tender_ready` callback you write.
Never pass raw file text to the summarizer without truncating first.

---

## 7a. Job-Posting Gate — No Level 1 for Individual Vacancies

**Rule:** `summarize_level1()` triages every record before extracting anything.
It sends the first 6,000 chars to Gemini and asks one question: individual job
advert, or procurement notice? A job advert returns immediately with

```
{"IS_JOB_TENDER": "Yes", "BID_TITLE": ..., "INVITING_AUTHORITY": ...,
 "DEADLINE": ..., "JOB_ROLE_SUMMARY": ...}
```

and the full extraction never runs. **Roughly 1.2 K tokens instead of up to
125 K** for a document the team rejects by hand today.

**The flag travels inside `fields`.** Nothing else in the pipeline needed
changing: every caller already passes that dict to `write_level1_report()` and
to `record_cron_tender()` / `record_found_tender()`. Two places read it:

- `agents/excel_writer.py` — `_is_job_posting()` skips the record, so a job
  posting gets **no Level 1 xlsx at all**. Downloaded documents are untouched;
  the agent saves them before the summarizer ever runs.
- `db.py` — `_tender_type_of()` writes the `tender_type` column
  (`'tender' | 'job'`) on both tender tables.

**Fail OPEN.** Any API error, empty reply, or verdict that is not exactly `JOB`
falls through to the normal Level 1 path. A missed job advert costs tokens; a
real tender wrongly gated loses its Level 1 silently, which is far worse. The
prompt itself is told to answer `TENDER` when genuinely ambiguous.

**Display bucket, not a review status.** `review_status` stays `'pending'` — an
undecided job posting simply *displays* as a blue "Job Tender" pill instead of
"Pending", and is excluded from pending counts, approval rate, and the
oldest-pending-age metric. `TenderDB._BUCKET_SQL` is the single expression that
resolves this; every count, trend, and filter must use it or the Status tiles
stop adding up. A job posting can still be approved or rejected, and a decision
once made always wins the pill.

**When adding a new site:** nothing to do. The gate lives inside the summarizer,
so any agent that calls `summarize_level1()` inherits it.

---

## 8. Two Execution Paths — Manual vs TAiQ Auto

The system has two code paths that reach the same scraping agents. Constraints and
bugs in one path often do **not** automatically apply to the other.

| Aspect          | Manual (WebSocket)                                                 | TAiQ Auto (Cron)                                 |
| --------------- | ------------------------------------------------------------------ | ------------------------------------------------ |
| Entry point     | `api.py` `/ws/scrape`                                          | `cron_runner.py` `run_daily_job()`           |
| Credentials     | User-provided in session                                           | `UNGM_EMAIL` / `UNGM_PASSWORD` env vars      |
| Keywords        | User selection                                                     | All keywords from`Keywords.json`               |
| Dedup table     | `downloaded_tenders` (global)                                    | `cron_dedup` (global, persists across runs)    |
| Log output      | Live WebSocket stream → browser                                   | `_write_log()` buffer → TAiQ dashboard + disk |
| Summarizer call | `summarize_level1(text, log_callback=log_cb, max_chars=120_000)` | Same — must stay in sync                        |

**Critical rule:** Any logic change to how tenders are filtered, summarized, or saved
in one path must be mirrored in the other. The two `on_tender_ready` callbacks
(`api.py` and `cron_runner.py`) are the most common place for divergence.

---

## 9. Adding a New Site (Checklist)

1. **Add entry to `sites_config.json`** with the required + any optional keys.
2. **Test CSS selectors** in browser DevTools before committing.
3. **Add `date_selector`** if the publication date has a reliable CSS selector;
   otherwise the regex fallback applies.
4. **Date available?** If the site only shows a deadline (no publish date), set
   `"skip_date_filter": true` — dedup will prevent re-processing.
5. **Auth required?** → Implement a new agent class in `agents/` modelled on
   `ungm_scraper_agent.py`, wire it into `api.py` like `_run_ungm_scrape()`,
   and pass `db=_db` into the agent's entry point.
6. **No auth?** → `ScraperAgent` handles it automatically; keyword filter, date
   filter, and dedup are already wired in.
7. **Check URL stability** (see § 6). Open the site, click a result, and check if
   the browser URL changes. If not, identify the job/notice ID query param and
   add it to the URL extraction logic.
8. **Keyword filter is automatic** for standard sites. For a custom agent, add a
   `keyword.lower() not in title.lower()` guard immediately after title extraction.
9. **Summarization caps**: if writing a custom `on_tender_ready`, apply the 25 K
   per-file and 120 K combined char caps before calling `summarize_level1()`.
10. **Mirror changes in both paths**: any new filtering logic must be in both the
    manual (`api.py`) callback and the TAiQ Auto (`cron_runner.py`) callback.
11. **Verify keyword filter works** — a keyword search for "training" should not
    return tenders whose titles are entirely unrelated.
12. **Verify dedup works** by running the scraper twice — second run should log
    `⏩ Duplicate skipped` for every tender from the first run.
13. **Verify date filter works** by checking that only today's tenders appear in
    the output folder.

---

## 10. File Layout

```
~/Documents/Tender Scrapping Documents/
  tender_tracker.db                          ← dedup database (persists forever)
  downloads/
    ungm/{YYYYMMDD_HHMMSS}/{keyword}/{title}/
    devnet/{keyword}/{title}/
    ngobox/{keyword}/{title}/
    {new_site}/{keyword}/{title}/
  outputs/
    {site}_{timestamp}.zip
    Level1_{title}.xlsx
```

---

## 11. Log Messages Reference

| Message                                                                 | Meaning                                                           |
| ----------------------------------------------------------------------- | ----------------------------------------------------------------- |
| `📅 Skipping '...' — published X (>24h ago)`                         | Date filter rejected the tender                                   |
| `⚠️ No publication date found for '...' — skipping`                | Date could not be extracted; tender skipped                       |
| `⏩ Duplicate skipped: ...`                                           | Dedup check rejected the tender (seen in a previous run)          |
| `🚫 Skipping '...' — keyword '...' not in title`                     | Keyword relevance filter rejected the tender                      |
| `⚠️ Could not find a stable job URL for '...' — link may not work` | AJAX/postback site; no job_id found via any URL strategy          |
| `📂 Reading N file(s) for summarization...`                           | Attachment text extraction starting                               |
| `⚠️ Empty/unreadable: filename`                                     | `read_file()` returned no text for this attachment              |
| `⚠️ read_file error on filename: ...`                               | Exception during file text extraction                             |
| `📝 Combined content: X chars across Y section(s)`                    | Total input size being sent to Gemini                             |
| `❌ Nothing to summarize — page text empty and no readable files`    | Summarizer received empty input; Level 1 will be a blank template |
| `⚠️ Summarizer returned no fields for: ...`                         | Gemini returned`{}` — likely rate-limited or safety-filtered   |
| `✅ Logged in.`                                                       | UNGM session established                                          |
| `⚠️ Session expired — redirected to login. Skipping.`              | UNGM session dropped mid-run                                      |

---

## 12. Log Markers Are a CONTRACT — Report Cards Parse Them

`run_stats.py` (`RunStatsCollector`) builds the report cards shown on the
dashboard, the TAiQ page, and the manual scraper page by **parsing the log
stream**. The markers below are therefore a contract: changing their wording or
emoji silently breaks the rejection counts on every report card.

| Marker (must appear in the line)                         | Counted as                                                                                                                                                                                                                |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `🚫` + `not in title`                                | keyword not in title                                                                                                                                                                                                      |
| `🚫` + `negative keyword`                            | blocked by negative keyword                                                                                                                                                                                               |
| `📅`                                                   | published more than 24 h ago                                                                                                                                                                                              |
| `⚠️` + `No publication date` or `No date in URL` | no publish date found                                                                                                                                                                                                     |
| `⏭`                                                   | archived / expired / closed                                                                                                                                                                                               |
| `⏩`                                                   | duplicate (already collected)                                                                                                                                                                                             |
| `⚠️` + `Error on row` or `Row error`             | row-level scrape error                                                                                                                                                                                                    |
| `📊 '<kw>' summary on <SITE>: N …`                    | per-keyword rollup — counts in prose (`N without the keyword`, `N blocked by negative keywords`, `N older than <H>h` (any hour count), `N missing a publish date`, `N archived/expired`, `N already collected`, `N errored`). The literal `summary on <SITE>:` is required — a line without it is ignored entirely |
| `cached listing` (any case)                            | marks the site as **whole-listing** (see below)                                                                                                                                                                          |
| `🧠 AI match confirmed`                                | one AI-gate rescue that is going on to be saved (`ai_matched`, not a rejection) — every other `🧠` line is ignored                                                                                                      |
| `🌐 Phase X / Y — SITE` (cron only)                   | switches the site all following lines are attributed to                                                                                                                                                                   |
| `✅ Saved tender #N` (cron only)                       | one saved tender                                                                                                                                                                                                          |
| `N tenders processed for '<kw>'` (UNGM)                | one keyword finished                                                                                                                                                                                                      |
| `💼 [Summarizer] Job posting detected …`              | nothing — deliberately unparsed (see below)                                                                                                                                                                              |

**When adding a new agent:**

1. Emit the same per-line markers for every skip/reject (copy an existing agent).
2. Emit the `📊 '<keyword>' summary on <SITE>: …` line at the end of each keyword
   using the exact phrases above — this is what backfills skips that were not
   logged per-line.
3. Never re-use these emoji (`🚫 📅 ⏭ ⏩ 📊`) for log lines that are not
   rejections/rollups, or the counters will over-count.
4. `saved` is **not** parsed from agent logs — the runner counts it exactly when
   a tender is written to the DB (`record_saved()` in `api.py` result_cb /
   `✅ Saved tender #` in `cron_runner.py`).
5. The job gate (§7a) uses `💼` precisely because it collides with none of the
   markers above — a job posting is still **saved**, so counting it as a
   rejection would make `listed` stop reconciling. Job counts come from the
   `tender_type` column, never from the log stream.
6. **Whole-listing agents.** If the agent reads the site's entire listing and
   filters it locally for each keyword (no server-side search), its summary
   repeats the same N items for every keyword. Summing those inflated the
   report (DRC once showed 40,662 "looked at" = 502 rows × 81 keywords). Such
   sites are counted once: `listed` = the largest per-keyword listing, and
   "keyword not in title" = listing items that no keyword matched. Either log
   `(using cached listing)` from the 2nd keyword on (auto-detected) or add the
   site key to `WHOLE_LISTING_SITES` in `run_stats.py`.
7. A search that fails must still end with the `📊 … summary on <SITE>:` line
   (with `N errored`), so the keyword is counted and the card shows the error
   rather than "No results" (see `reliefweb_scraper_agent.py`).
8. Wire the AI relevance gate (§13) into the agent's title-miss branch.

---

## 13. AI Relevance Gate — Title Misses Get a Second Look (CNK only)

`relevance_gate.py`, added 2026-11-30. A tender whose title lacks the searched
keyword is no longer always dropped: Gemini Flash-Lite judges it against
the team's company profile, and in-scope ones are saved as an **AI match**.
Model: `gemini-3.5-flash-lite` (`gemini-2.5-flash-lite` was closed to new keys
on 2026-11-30). If Google retires the configured model, the gate logs it once
and moves to the next entry in `fallback_models`.

| Stage | What runs | Cost control |
| ----- | --------- | ------------ |
| 1. Title screen | `prescreen()` before the row loop: the titles that missed, 40 per call | verdicts cached per item in `<DATA_DIR>/relevance_cache.sqlite3` — an item is judged once, ever (until the profile changes) |
| Pick | `rescue()` at the title-miss branch: "relevant"/"maybe" → open it | at most `max_rescues_per_site` (10) per site per run; never the same item twice in a run |
| 2. Scope check | `confirm(rec, ai, log)` just before `on_result_ready`: first ~6k chars of the notice | "no" is cached, so a rejected item is never reopened |
| Level 1 | unchanged (main summarizer model) | — |

Sites whose title is only known on the detail page (AfDB, Job-in-*) use
`check_detail()` — Stage 2 directly on the description.

- **On/off:** `configs/teams/<team>/relevance_gate.json` (`"enabled": true`) —
  only CNK has one. Needs `GEMINI_FLASH_API_KEY` (a free-tier key; separate from
  `GEMINI_API_KEY` on purpose). No key → the gate is silently off.
- **Free tier:** calls ≥ 5 s apart, `max_calls_per_day` budget (900), and a
  429 pauses the gate 10 min instead of retrying. Every failure means "no
  rescue" — the gate never blocks or loses a keyword-matched tender.
- **Company profile:** written once by Flash-Lite from `Keywords.json` +
  `negative_keywords.json` into `<DATA_DIR>/company_profile_<team>.json`;
  rewritten when keywords change. A `company_profile.json` committed in
  `configs/teams/<team>/` takes precedence (`"edited_by_hand": true` keeps it).
  Changing the profile re-screens every cached item once.
- **Tagging:** `confirm()` leaves a note keyed by **title** (never URL — IDI
  gives every tender the same URL); `db.record_*_tender()` stores it in the
  new `ai_match` column. UI: "AI match" pill (Status page, TAiQ cards) and
  `ai_matched` on the run report.
- **Wiring pattern** (copy from `drc_scraper_agent.py`):
  ```python
  relevance_gate.prescreen(self, SITE, keyword, [(title, url, snippet) for misses], team_id, log)
  ai = None
  if not keyword_matches(keyword, title):
      ai = relevance_gate.rescue(self, SITE, keyword, title, url, team_id, log)
      if not ai:
          n_title_miss += 1
          continue
  ...
  if rec and ai and not relevance_gate.confirm(rec, ai, log):
      rec = None
  ```
  The `(title, url)` passed to `prescreen` and `rescue` must be identical — it
  is the cache key. Not wired: UNGM (off), LIC (TMI only), Gatsby Africa (keeps
  only keyword-matched links, nothing to screen).
  The deadline check (§15) goes directly **before** the `confirm()` line.

---

## 14. GIZ Procurement (`giz`, added 2026-11-30, CNK)

`agents/giz_scraper_agent.py` — GIZ's international tender portal
(ausschreibungen.giz.de, a cosinex/DTVP "Vergabemarktplatz"). Plain
`requests`, no Playwright; everything used is public.

- **Listing, not the search box.** The home page lists notices newest first,
  20 per page; the agent reads pages until it passes the publication window
  (normally 1 page), once per run, and matches every keyword against those
  titles. Same result as searching each keyword, with 1–2 requests instead of
  81. Whole-listing site (`WHOLE_LISTING_SITES`).
- **Dates:** "Published" carries an exact German-time stamp
  ("29.11.2026 um 17:36 Uhr"); it is converted to ISO with the CET/CEST offset
  computed in code (no tz database needed) and checked to the minute.
- **Not open:** listing type "Vergebener Auftrag" (contract awarded) and
  "Vorinformation" (prior information, deadline "nv") are skipped as ⏭.
- **Documents:** project room `…/project/<ID>/en/documents`; every file
  downloads anonymously (the "Download all as zip" link is skipped — the files
  are fetched one by one). "Join now" needs a GIZ login and is never used.
- **Level 1 = ToR first.** `build_combined_text()` sends the Terms of Reference
  (a `serviceDescription` file named ToR / Terms of Reference /
  Leistungsbeschreibung / Scope of Work, else the first specification PDF/DOCX)
  first, then the notice details (`/en/processdata`), then the other
  specification, cover-letter, misc and contract documents. Fill-in forms and
  spreadsheets are downloaded but not sent to Level 1.
- The portal is GIZ-wide (all countries), not India-only.

---

## 15. Deadline Check — Step 1 of Level 1 (CNK, added 2026-12-02)

`deadline_gate.py`. Several sites show no deadline on their listing (ACBF's is
always empty, Nasscom's lives only in the PDF), so expired tenders — especially
AI-matched ones from the whole listing — reached the full Level 1 read. Now,
after the documents are downloaded and **before** Level 1:

1. Listing deadline (`rec["deadline"]`) already passed → reject.
2. Flash-Lite reads the opening of the notice + up to 4 documents, plus every
   line mentioning a deadline / closing / submission / publication date, and
   returns the submission deadline and published date (latest deadline if an
   extension is shown; null rather than a guess).
3. Document deadline passed → reject, **unless** the listing shows a later,
   still-open deadline (site-side extension wins).
4. No deadline anywhere and published more than
   `max_age_without_deadline_days` (180) ago → reject.
5. Otherwise → Level 1. "Rolling basis" / no date → Level 1.

Rejections log `⏭ … not sent to Level 1` (report card: archived or expired);
a pass logs `🗓️ Deadline check: open until …`. Verdicts are cached per tender
in the AI gate's SQLite cache, so a tender is checked once. Uses the AI gate's
free-tier key, throttle and daily budget. **Fails open**: no key, rate limit
or an unreadable answer → Level 1 as before.

Switch: `"deadline_check": true` in `configs/teams/cnk/relevance_gate.json`
(needs `"enabled": true` there too). Wiring, before the AI `confirm()`:
```python
if rec and not deadline_gate.still_open(rec, log, team_id):
    rec = None
```
Verified 2026-12-02 with the real key: Nasscom 12 of 13 opened RFPs and ACBF
5 of 9 stopped as expired; every survivor genuinely open (Jan 2027 / rolling).
