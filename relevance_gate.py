"""AI relevance gate — finds in-scope tenders whose title lacks the keyword.

Every agent keeps a listing row only when the searched keyword is literally in
its title, so "Content and Learning Management System" is dropped for the
keyword "e-learning" although it is exactly CNK's kind of work. This gate gives
those title misses a second look:

  Stage 1  title screen   Gemini Flash-Lite judges the missed titles in
                          batches against the team's company profile
                          (relevant / maybe / no). Verdicts are cached, so a
                          listing item is judged once — not every day.
  Stage 2  scope check    a rescued tender's detail page is opened by the
                          agent as usual; before it is handed over for Level 1
                          the gate reads the start of its text and confirms
                          the scope of work is really ours.

Only then does the tender reach Level 1 (the normal summarizer model) and get
saved, tagged as an "AI match" with the model's reason.

Agent wiring (three calls, see any agent for the pattern):
    relevance_gate.prescreen(self, SITE, keyword, misses, team_id, log)
    ai = relevance_gate.rescue(self, SITE, keyword, title, url, team_id, log)
    if ai and not relevance_gate.confirm(rec, ai, log): rec = None

Switched on per team by configs/teams/<team>/relevance_gate.json
("enabled": true) — only CNK has one. The gate uses its OWN key
(GEMINI_FLASH_API_KEY, a free-tier key) and is built for the free tier:
calls are spaced out, a daily call budget is enforced, and a rate-limit
answer pauses the gate instead of retrying. Every failure means "no rescue":
the gate can never cost a tender the keyword match would have found.

Log lines use 🧠 (not a run_stats rejection marker). A Stage 2 rejection is
logged with 🚫 so the report card counts it as "keyword not in title".
"""

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from paths import APP_DIR, DATA_DIR
from date_utils import now_ist_naive

_DEFAULTS = {
    "enabled": False,
    # gemini-2.5-flash-lite is closed to new API keys (2026-11-30) — Google
    # retires Lite models regularly, so a retired model falls through to the
    # next one in fallback_models instead of switching the gate off.
    "model": "gemini-3.5-flash-lite",
    "fallback_models": ["gemini-3.1-flash-lite", "gemini-flash-lite-latest"],
    "api_key_env": "GEMINI_FLASH_API_KEY",
    # Stage 1 verdicts that go on to the Stage 2 scope check
    "accept": ["relevant", "maybe"],
    # Detail pages opened for AI picks, per site per run (protects run time)
    "max_rescues_per_site": 10,
    "batch_size": 40,
    # Free tier: keep under the requests-per-minute and per-day limits
    "min_seconds_between_calls": 5,
    "max_calls_per_day": 900,
    "pause_after_rate_limit_s": 600,
    "detail_chars": 6000,
    # deadline_gate.py — step 1 of Level 1 (off unless the team switches it on)
    "deadline_check": False,
    "max_age_without_deadline_days": 180,
}

# Bump when a prompt changes meaningfully — cached verdicts are then redone.
_PROMPT_VERSION = "1"

_CACHE_PATH = DATA_DIR / "relevance_cache.sqlite3"
_AUTO_PROFILE_DIR = DATA_DIR

_lock        = threading.RLock()   # config/profile/cache bookkeeping
_call_lock   = threading.Lock()    # one Gemini call at a time, spaced out
_last_call   = 0.0
_paused_until = 0.0
_clients: dict = {}
_dead_models: set = set()          # models Google refused as retired/unknown
_cfg_cache: dict = {}              # team -> (mtime, cfg)
_profile_cache: dict = {}          # team -> (stamp, profile dict)
_saved_notes: dict = {}            # url/title -> note, consumed by db.py


# ── Config ─────────────────────────────────────────────────────────────────

def _team_dir(team_id: str) -> Path:
    return APP_DIR / "configs" / "teams" / (team_id or "cnk").lower()


def _config(team_id: str) -> dict:
    path = _team_dir(team_id) / "relevance_gate.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return dict(_DEFAULTS)
    with _lock:
        hit = _cfg_cache.get(team_id)
        if hit and hit[0] == mtime:
            return hit[1]
        cfg = dict(_DEFAULTS)
        try:
            user = json.loads(path.read_text(encoding="utf-8"))
            cfg.update({k: v for k, v in user.items() if not k.startswith("_")})
        except Exception:
            cfg["enabled"] = False
        _cfg_cache[team_id] = (mtime, cfg)
        return cfg


_keyless_warned_day = ""


def enabled(team_id: str, log=None) -> bool:
    """True when the team has the gate on AND its API key is set.

    Switched on in relevance_gate.json but no key in this server's
    environment is a setup mistake, not "AI said no" — so when `log` is
    given it says so, once per IST day (one line per daily run), instead of
    staying silent.
    """
    global _keyless_warned_day
    cfg = _config(team_id)
    if not cfg.get("enabled"):
        return False
    if os.getenv(cfg["api_key_env"], "").strip():
        if log is not None:
            today = now_ist_naive().date().isoformat()
            with _lock:
                first = _keyless_warned_day != "on:" + today
                _keyless_warned_day = "on:" + today
            if first:
                log(f"🧠 AI gate active for {team_id.upper()} — titles without the keyword "
                    f"are checked by {_live_model(cfg) or cfg['model']} (key found)")
        return True
    if log is not None:
        today = now_ist_naive().date().isoformat()
        with _lock:
            first = _keyless_warned_day != today
            _keyless_warned_day = today
        if first:
            log(f"⚠️ [AI gate] Switched on for {team_id.upper()} in relevance_gate.json, "
                f"but {cfg['api_key_env']} is not set on this server — titles without "
                f"the keyword are NOT being checked by AI this run. Add the key to the "
                f"server's .env / Docker environment and restart the container.")
    return False


# ── Company profile ────────────────────────────────────────────────────────

def _keyword_groups(team_id: str) -> dict:
    try:
        data = json.loads((_team_dir(team_id) / "Keywords.json").read_text(encoding="utf-8"))
        return {str(k): [str(x) for x in v] for k, v in data.items() if isinstance(v, list)}
    except Exception:
        return {}


def _negative_keywords(team_id: str) -> list:
    try:
        data = json.loads((_team_dir(team_id) / "negative_keywords.json").read_text(encoding="utf-8"))
        return [str(x) for key in ("title_only", "anywhere") for x in data.get(key, [])]
    except Exception:
        return []


def _flat_keywords(groups: dict) -> list:
    """(group, keyword) pairs, de-duplicated case-insensitively, in file order."""
    seen, out = set(), []
    for group, kws in groups.items():
        for kw in kws:
            if kw.lower() not in seen:
                seen.add(kw.lower())
                out.append((group, kw))
    return out


def _fallback_profile(groups: dict) -> str:
    lines = ["We sell the services named by these keyword groups:"]
    for group, kws in groups.items():
        lines.append(f"- {group}: {', '.join(kws)}")
    return "\n".join(lines)


def _profile_path(team_id: str) -> Path:
    """Where the profile is read from and auto-written to.

    A company_profile.json committed in configs/teams/<team>/ wins (that is
    how a hand-edited profile ships). Otherwise the generated one lives in
    the data folder, which survives Docker rebuilds — regenerating it on
    every deploy would invalidate every cached verdict.
    """
    repo = _team_dir(team_id) / "company_profile.json"
    return repo if repo.exists() else _AUTO_PROFILE_DIR / f"company_profile_{team_id}.json"


def _profile(team_id: str, cfg: dict, log) -> "dict | None":
    """The team's profile: text, numbered keywords, and a hash for the cache.

    Written once by Flash-Lite from the keyword lists (see _profile_path) and
    rewritten only when the keywords change. Set "edited_by_hand": true in
    the file to keep your own wording even when keywords change.
    """
    tdir  = _team_dir(team_id)
    files = [tdir / "Keywords.json", tdir / "negative_keywords.json",
             _profile_path(team_id)]
    stamp = tuple(f.stat().st_mtime if f.exists() else 0 for f in files)
    with _lock:
        hit = _profile_cache.get(team_id)
        if hit and hit[0] == stamp:
            return hit[1]

        groups = _keyword_groups(team_id)
        if not groups:
            return None
        negs    = _negative_keywords(team_id)
        kw_hash = hashlib.sha1(json.dumps([groups, negs], sort_keys=True)
                               .encode("utf-8")).hexdigest()[:16]
        path    = _profile_path(team_id)
        stored  = {}
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass

        text = ""
        if stored.get("profile") and (stored.get("edited_by_hand")
                                      or stored.get("keywords_hash") == kw_hash):
            text = stored["profile"]
        else:
            text = _generate_profile(groups, negs, cfg, log) or ""
            if text:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps({
                        "_readme": (
                            "Written by relevance_gate.py from Keywords.json and "
                            "negative_keywords.json; the AI gate judges tenders "
                            "against this text. It is rewritten when the keywords "
                            "change — set edited_by_hand to true to keep your own "
                            "wording, or copy this file to configs/teams/<team>/ "
                            "to ship a hand-edited profile with the code."
                        ),
                        "edited_by_hand": False,
                        "keywords_hash":  kw_hash,
                        "generated_at":   now_ist_naive().isoformat(timespec="seconds"),
                        "model":          cfg["model"],
                        "profile":        text,
                    }, indent=2, ensure_ascii=False), encoding="utf-8")
                    stamp = tuple(f.stat().st_mtime if f.exists() else 0 for f in files)
                    log(f"   🧠 Company profile written to {path.name} "
                        f"from the keyword lists")
                except Exception as e:
                    log(f"   ⚠️ [AI gate] Could not save company_profile.json: {e}")
        if not text:
            text = _fallback_profile(groups)

        keywords = _flat_keywords(groups)
        phash = hashlib.sha1("|".join(
            [text, json.dumps(keywords), cfg["model"], _PROMPT_VERSION]
        ).encode("utf-8")).hexdigest()[:16]
        prof = {"text": text, "keywords": keywords, "hash": phash}
        _profile_cache[team_id] = (stamp, prof)
        return prof


def _generate_profile(groups: dict, negs: list, cfg: dict, log) -> "str | None":
    group_lines = "\n".join(f"[{g}] " + "; ".join(kws) for g, kws in groups.items())
    prompt = f"""Below are the search keywords a company uses to find public tenders
(RFPs, EOIs, bids) it can win, grouped by service line, and the negative
keywords it uses to throw tenders away.

KEYWORDS
{group_lines}

NEGATIVE KEYWORDS (out of scope)
{"; ".join(negs) if negs else "(none)"}

Write the company's scope profile that a tender screener will use. Plain text,
at most 200 words, in four short parts:
1. What we deliver (one line per service line, in plain words).
2. Typical tender wording that is IN scope even without our exact keywords
   (synonyms, product names, typical deliverables).
3. Typical buyers.
4. Clearly OUT of scope (goods, works, unrelated services, individual job
   vacancies, anything the negative keywords point at).
Do not invent services the keywords do not imply."""
    raw = _call(cfg, "You write concise, factual business scope profiles.",
                prompt, log, json_mode=False)
    return raw.strip() if raw else None


# ── Gemini calls (free tier friendly) ──────────────────────────────────────

def _client(api_key: str):
    if api_key not in _clients:
        from google import genai
        from google.genai import types as genai_types
        _clients[api_key] = genai.Client(
            api_key=api_key,
            http_options=genai_types.HttpOptions(timeout=60_000),
        )
    return _clients[api_key]


_MODEL_GONE_RE = re.compile(
    r"no longer available|not found|NOT_FOUND|is not supported|deprecated|404",
    re.IGNORECASE,
)


def _live_model(cfg: dict) -> "str | None":
    for m in [cfg["model"], *cfg.get("fallback_models", [])]:
        if m and m not in _dead_models:
            return m
    return None


def _call(cfg: dict, system: str, prompt: str, log, json_mode: bool = True) -> "str | None":
    """One Gemini call, or None. Never raises, never waits out a rate limit.

    A model Google reports as retired/unknown is dropped for the rest of the
    process and the call moves straight on to the next fallback model.
    """
    global _last_call, _paused_until
    key = os.getenv(cfg["api_key_env"], "").strip()
    if not key or time.time() < _paused_until:
        return None
    model = _live_model(cfg)
    if not model:
        return None
    if not _take_budget(cfg, log):
        return None
    retry_model = False
    with _call_lock:
        wait = _last_call + float(cfg["min_seconds_between_calls"]) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            from google.genai import types as genai_types
            conf = genai_types.GenerateContentConfig(
                system_instruction=system,
                temperature=0,
                response_mime_type="application/json" if json_mode else "text/plain",
            )
            resp = _client(key).models.generate_content(
                model=model, contents=prompt, config=conf)
            return (resp.text or "").strip() or None
        except Exception as e:
            err = str(e)
            if "429" in err or "RESOURCE_EXHAUSTED" in err or "quota" in err.lower():
                _paused_until = time.time() + float(cfg["pause_after_rate_limit_s"])
                log(f"   ⚠️ [AI gate] Flash-Lite rate limit reached — AI checks paused "
                    f"for {int(cfg['pause_after_rate_limit_s']) // 60} min; keyword "
                    f"matching carries on as normal")
            elif _MODEL_GONE_RE.search(err):
                _dead_models.add(model)
                nxt = _live_model(cfg)
                log(f"   ⚠️ [AI gate] Google no longer serves '{model}' to this key — "
                    + (f"switching to '{nxt}'. Update \"model\" in relevance_gate.json."
                       if nxt else "no fallback model left; AI checks are off. "
                                   "Update \"model\" in relevance_gate.json."))
                retry_model = bool(nxt)
            else:
                log(f"   ⚠️ [AI gate] Flash-Lite call failed ({type(e).__name__}): {err[:160]}")
            if not retry_model:
                return None
        finally:
            _last_call = time.monotonic()
    # Outside the lock: same request on the next model (budget is re-checked)
    return _call(cfg, system, prompt, log, json_mode)


def _parse_json(raw: "str | None"):
    if not raw:
        return None
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    try:
        return json.loads(raw)
    except Exception:
        m = re.search(r"(\[.*\]|\{.*\})", raw, re.S)
        if m:
            try:
                return json.loads(m.group(1))
            except Exception:
                return None
    return None


# ── Verdict cache + daily budget (local SQLite in the data folder) ─────────

@contextmanager
def _db():
    """Short-lived connection: commits on success, always closes."""
    _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_CACHE_PATH), timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        _ensure_schema(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _ensure_schema(conn: sqlite3.Connection):
    conn.execute("""CREATE TABLE IF NOT EXISTS verdicts (
        team TEXT NOT NULL, item TEXT NOT NULL, profile TEXT NOT NULL,
        title TEXT, url TEXT, site TEXT,
        verdict TEXT, kw TEXT, why TEXT,
        detail TEXT, detail_why TEXT,
        updated TEXT,
        PRIMARY KEY (team, item))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS usage (
        day TEXT PRIMARY KEY, calls INTEGER NOT NULL DEFAULT 0)""")


def _take_budget(cfg: dict, log) -> bool:
    day = now_ist_naive().date().isoformat()
    try:
        with _lock, _db() as conn:
            row = conn.execute("SELECT calls FROM usage WHERE day = ?", (day,)).fetchone()
            used = row["calls"] if row else 0
            if used >= int(cfg["max_calls_per_day"]):
                if used == int(cfg["max_calls_per_day"]):
                    log(f"   ⚠️ [AI gate] Daily Flash-Lite budget of {used} calls used up — "
                        f"AI checks resume tomorrow")
                    conn.execute("UPDATE usage SET calls = calls + 1 WHERE day = ?", (day,))
                return False
            conn.execute("INSERT INTO usage (day, calls) VALUES (?, 1) "
                         "ON CONFLICT(day) DO UPDATE SET calls = calls + 1", (day,))
        return True
    except Exception:
        return False


def _norm_title(title: str) -> str:
    return re.sub(r"\s+", " ", title or "").strip().lower()


def _item_key(url: str, title: str) -> str:
    return hashlib.sha1(f"{(url or '').strip().lower()}|{_norm_title(title)}"
                        .encode("utf-8")).hexdigest()[:24]


def _cache_get(team_id: str, item: str, phash: str) -> "dict | None":
    try:
        with _lock, _db() as conn:
            row = conn.execute("SELECT * FROM verdicts WHERE team = ? AND item = ?",
                               (team_id, item)).fetchone()
        return dict(row) if row and row["profile"] == phash else None
    except Exception:
        return None


def _cache_put(team_id: str, item: str, phash: str, **vals):
    now = now_ist_naive().isoformat(timespec="seconds")
    try:
        with _lock, _db() as conn:
            row = conn.execute("SELECT profile FROM verdicts WHERE team = ? AND item = ?",
                               (team_id, item)).fetchone()
            if not row or row["profile"] != phash:
                conn.execute("INSERT OR REPLACE INTO verdicts (team, item, profile, updated) "
                             "VALUES (?, ?, ?, ?)", (team_id, item, phash, now))
            sets = ", ".join(f"{k} = ?" for k in vals)
            conn.execute(f"UPDATE verdicts SET {sets}, updated = ? WHERE team = ? AND item = ?",
                         (*vals.values(), now, team_id, item))
    except Exception:
        pass


# ── Prompt pieces ──────────────────────────────────────────────────────────

_SYSTEM = ("You screen public procurement notices for one company. You judge "
           "only against the company profile given. Answer only in the JSON "
           "format asked for.")


def _profile_block(prof: dict) -> str:
    by_group: dict = {}
    for n, (group, kw) in enumerate(prof["keywords"], 1):
        by_group.setdefault(group, []).append(f"{n}. {kw}")
    kw_lines = "\n".join(f"[{g}] " + " | ".join(items) for g, items in by_group.items())
    return f"COMPANY PROFILE\n{prof['text']}\n\nOUR SEARCH KEYWORDS (numbered)\n{kw_lines}"


def _kw_name(prof: dict, n) -> str:
    try:
        n = int(n)
        return prof["keywords"][n - 1][1] if 1 <= n <= len(prof["keywords"]) else ""
    except Exception:
        return ""


# ── Stage 1: batched title screen ──────────────────────────────────────────

def prescreen(agent, site: str, keyword: str, items, team_id: str, log) -> None:
    """Judge the titles that missed `keyword` (cached ones are skipped).

    `items` is an iterable of (title, url, snippet) for the rows whose title
    did not match. Safe to call with anything — returns quietly when the gate
    is off for this team.
    """
    if not enabled(team_id, log):
        return
    cfg  = _config(team_id)
    prof = _profile(team_id, cfg, log)
    if not prof:
        return

    todo, seen = [], set()
    for title, url, snippet in items:
        title = (title or "").strip()
        if not title:
            continue
        key = _item_key(url, title)
        if key in seen:
            continue
        seen.add(key)
        if _cache_get(team_id, key, prof["hash"]) is None:
            todo.append((key, title, url or "", (snippet or "").strip()))
    if not todo:
        return

    size    = max(1, int(cfg["batch_size"]))
    batches = [todo[i:i + size] for i in range(0, len(todo), size)]
    log(f"   🧠 AI screen: {len(todo)} new title(s) without '{keyword}' — "
        f"checking them against the company profile ({len(batches)} call(s))")

    whole_listing = _is_whole_listing(site)
    context = ("These are all the open notices on this site; their titles do not "
               "contain any keyword we searched with."
               if whole_listing else
               f"The site's own search returned these for '{keyword}', so the "
               f"term may appear inside the notice, but not in the title.")
    tally = {"relevant": 0, "maybe": 0, "no": 0}
    for batch in batches:
        lines = []
        for n, (_k, title, _u, snip) in enumerate(batch, 1):
            extra = f" — {snip[:280]}" if snip and snip.lower() != title.lower() else ""
            lines.append(f"{n}. {title[:220]}{extra}")
        prompt = f"""{_profile_block(prof)}

TASK
Notices from {site.upper()}. {context}
For each notice decide whether it is a tender / RFP / EOI for work this company
would bid on.
- "relevant": clearly asks for services in our profile, even in other words
  (e.g. "LMS rollout" or "online course production" for e-learning).
- "maybe": could well include our services, but the title is too vague to be sure.
- "no": goods, works, construction, unrelated services, a vacancy for one
  person, or not a procurement notice at all.
Be strict: sharing one generic word with a keyword ("content", "remote",
"platform", "learning", "simulation") is NOT enough on its own.

NOTICES
{chr(10).join(lines)}

Reply with a JSON array, one object per notice, in the same order:
[{{"n": 1, "verdict": "relevant" | "maybe" | "no", "kw": <number of the closest keyword, 0 if none>, "why": "<at most 15 words>"}}]"""
        data = _parse_json(_call(cfg, _SYSTEM, prompt, log))
        if isinstance(data, dict):
            data = next((v for v in data.values() if isinstance(v, list)), None)
        if not isinstance(data, list):
            continue          # left unscreened — tried again on a later keyword/run
        for obj in data:
            try:
                n = int(obj.get("n"))
                verdict = str(obj.get("verdict", "")).strip().lower()
            except Exception:
                continue
            if not (1 <= n <= len(batch)) or verdict not in tally:
                continue
            key, title, url, _s = batch[n - 1]
            tally[verdict] += 1
            _cache_put(team_id, key, prof["hash"], title=title[:300], url=url[:500],
                       site=site, verdict=verdict, kw=_kw_name(prof, obj.get("kw")),
                       why=str(obj.get("why", ""))[:200])
    log(f"   🧠 AI screen result: {tally['relevant']} in scope, {tally['maybe']} possible, "
        f"{tally['no']} not ours")


def _is_whole_listing(site: str) -> bool:
    try:
        from run_stats import WHOLE_LISTING_SITES
        return (site or "").lower() in WHOLE_LISTING_SITES
    except Exception:
        return False


def _state(agent, site: str) -> dict:
    """Per-run bookkeeping. Agents are created per run, so it lives on them."""
    allst = agent.__dict__.setdefault("_ai_gate_state", {})
    return allst.setdefault((site or "").lower(),
                            {"seen": set(), "rescued": 0, "cap_logged": False})


def _take_slot(agent, site: str, key: str, cfg: dict, log) -> bool:
    st = _state(agent, site)
    if key in st["seen"]:
        return False
    if st["rescued"] >= int(cfg["max_rescues_per_site"]):
        if not st["cap_logged"]:
            st["cap_logged"] = True
            log(f"   🧠 AI pick limit ({cfg['max_rescues_per_site']}) reached on "
                f"{site.upper()} this run — further AI picks are skipped")
        return False
    st["seen"].add(key)
    st["rescued"] += 1
    return True


# ── Rescue decision (called at the agent's title-miss branch) ──────────────

def rescue(agent, site: str, keyword: str, title: str, url: str,
           team_id: str, log) -> "dict | None":
    """A note dict when this title miss should be opened anyway, else None."""
    if not title or not enabled(team_id):
        return None
    cfg  = _config(team_id)
    prof = _profile(team_id, cfg, log)
    if not prof:
        return None
    key = _item_key(url, title)
    row = _cache_get(team_id, key, prof["hash"])
    if not row or row.get("verdict") not in cfg["accept"] or row.get("detail") == "no":
        return None
    if not _take_slot(agent, site, key, cfg, log):
        return None
    log(f"   🧠 AI pick: '{title[:60]}' has no '{keyword}' in the title but looks "
        f"in scope ({row['verdict']}) — {row.get('why') or 'no reason given'}")
    return {"team": team_id, "key": key, "site": site, "title": title, "url": url,
            "keyword": keyword, "kw": row.get("kw") or "", "why": row.get("why") or "",
            "confirmed": row.get("detail") == "relevant",
            "detail_why": row.get("detail_why") or ""}


def check_detail(agent, site: str, keyword: str, title: str, url: str, text: str,
                 team_id: str, log) -> "dict | None":
    """Stage 2 directly — for agents that only learn the title on the detail page.

    Returns a confirmed note (no second check needed) or None.
    """
    if not title or not enabled(team_id, log):
        return None
    cfg  = _config(team_id)
    prof = _profile(team_id, cfg, log)
    if not prof:
        return None
    key = _item_key(url, title)
    row = _cache_get(team_id, key, prof["hash"]) or {}
    if row.get("detail") == "no":
        return None
    st = _state(agent, site)
    if key in st["seen"] or st["rescued"] >= int(cfg["max_rescues_per_site"]):
        return None           # no call spent once the per-site limit is reached
    if row.get("detail") != "relevant":
        verdict = _judge_detail(prof, cfg, site, title, text, log)
        if not verdict:
            return None
        _cache_put(team_id, key, prof["hash"], title=title[:300], url=(url or "")[:500],
                   site=site, detail=verdict["verdict"], kw=verdict["kw"],
                   why=verdict["why"], detail_why=verdict["why"])
        if verdict["verdict"] != "relevant":
            return None
        row = {"kw": verdict["kw"], "why": verdict["why"], "detail_why": verdict["why"]}
    if not _take_slot(agent, site, key, cfg, log):
        return None
    log(f"   🧠 AI pick: '{title[:60]}' has no '{keyword}' in the title but its "
        f"description is in scope — {row.get('detail_why') or row.get('why')}")
    return {"team": team_id, "key": key, "site": site, "title": title, "url": url,
            "keyword": keyword, "kw": row.get("kw") or "", "why": row.get("why") or "",
            "confirmed": True, "detail_why": row.get("detail_why") or ""}


# ── Stage 2: scope check on the detail text ────────────────────────────────

def _rec_text(rec: dict, limit: int) -> str:
    parts = []
    for k in ("page_text", "content", "description"):
        v = rec.get(k)
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())
    text = "\n\n".join(parts)
    if len(text) < 400:
        for fpath in (rec.get("files") or [])[:2]:
            try:
                from agents.file_reader import read_file
                ft = read_file(fpath)
                if ft and ft.strip():
                    text += "\n\n" + ft.strip()
            except Exception:
                pass
            if len(text) >= limit:
                break
    return text[:limit]


def _judge_detail(prof: dict, cfg: dict, site: str, title: str, text: str, log) -> "dict | None":
    text = (text or "").strip()[: int(cfg["detail_chars"])]
    if len(text) < 80:
        text = "(no notice text could be read — judge from the title only, and be strict)"
    prompt = f"""{_profile_block(prof)}

TASK
A notice from {site.upper()} titled "{title[:250]}" does not contain any of our
keywords in its title. Below is the start of its text. Decide whether its
scope of work is something this company would bid on.
- "relevant": the scope clearly includes services from our profile.
- "no": anything else — including when our services are only a small side
  mention, goods/works, or a vacancy for one person.

NOTICE TEXT
<<<
{text}
>>>

Reply with JSON: {{"verdict": "relevant" | "no", "kw": <number of the closest keyword, 0 if none>, "why": "<at most 20 words>"}}"""
    data = _parse_json(_call(cfg, _SYSTEM, prompt, log))
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return None
    verdict = str(data.get("verdict", "")).strip().lower()
    if verdict not in ("relevant", "no"):
        return None
    return {"verdict": verdict, "kw": _kw_name(prof, data.get("kw")),
            "why": str(data.get("why", ""))[:200]}


def confirm(rec: dict, note: dict, log) -> bool:
    """Final say before an AI pick is handed over for Level 1 and saved."""
    if not rec or not note:
        return bool(rec)
    team_id = note["team"]
    cfg  = _config(team_id)
    prof = _profile(team_id, cfg, log)
    if not note.get("confirmed"):
        if not prof:
            return False
        verdict = _judge_detail(prof, cfg, note["site"], note["title"],
                                _rec_text(rec, int(cfg["detail_chars"])), log)
        if not verdict:
            log(f"   🧠 AI scope check unavailable — '{note['title'][:60]}' not saved this run")
            return False
        _cache_put(team_id, note["key"], prof["hash"],
                   detail=verdict["verdict"], detail_why=verdict["why"])
        if verdict["verdict"] != "relevant":
            # 🚫 → counted as "keyword not in title" on the report card
            log(f"   🚫 AI scope check: '{note['title'][:60]}' — keyword not in title "
                f"and the description is outside our scope ({verdict['why']})")
            return False
        note["detail_why"] = verdict["why"]
        note["kw"] = verdict["kw"] or note.get("kw", "")
    reason = note.get("detail_why") or note.get("why") or ""
    if note.get("kw"):
        reason = f"{reason} (closest keyword: {note['kw']})".strip()
    # Keyed by title (rec's and the listing's, in case the detail page
    # refined it) — never by URL: some sites (IDI) give every tender the
    # same page URL, which would tag the wrong tender.
    with _lock:
        for t in {rec.get("title") or "", note.get("title") or ""}:
            if t.strip():
                _saved_notes[_norm_title(t)] = reason or "AI match"
    log(f"   🧠 AI match confirmed: '{note['title'][:60]}' — {reason}")
    return True


def pop_saved_note(url: str = "", title: str = "") -> str:
    """Reason text for a tender the gate rescued, consumed by db.py on save.

    `url` is accepted for call-site symmetry but not used — see confirm().
    """
    if not title:
        return ""
    with _lock:
        return _saved_notes.pop(_norm_title(title), "")
