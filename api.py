import os
import re
import json
import time
import asyncio
import platform
import uuid
import zipfile
from pathlib import Path
from datetime import datetime
from typing import Optional

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, WebSocket, WebSocketDisconnect, Query, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from dotenv import load_dotenv

from agents.scraper_agent import ScraperAgent
from agents.summarizer_agent import SummarizerAgent
from paths import APP_DIR, OUTPUTS_DIR, DOWNLOADS_DIR, DB_PATH, init as _init_paths
from db import TenderDB
from auth import decode_token, get_current_user, hash_password
from date_utils import now_ist_naive
from run_stats import RunStatsCollector

load_dotenv(APP_DIR / ".env")

_init_paths()
_db = TenderDB(DB_PATH)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    import cron_runner
    cron_runner.init_scheduler(_db)
    yield
    cron_runner.shutdown_scheduler()


app = FastAPI(lifespan=_lifespan)
app.state.db = _db

# ── Routers ────────────────────────────────────────────────────────────────
from routers.auth_router import router as auth_router
from routers.admin_router import router as admin_router
from routers.dashboard_router import router as dashboard_router
from routers.superadmin_router import router as superadmin_router
from routers.taiq_router import router as taiq_router
from routers.review_router import router as review_router

app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(dashboard_router)
app.include_router(superadmin_router)
app.include_router(taiq_router)
app.include_router(review_router)

# ── Seed superadmin on first startup ──────────────────────────────────────

def _seed_superadmin():
    cnk_pass  = os.getenv("SUPERADMIN_CNK_PASSWORD", os.getenv("SUPERADMIN_PASSWORD", "Cnkonline@2026"))
    tmi_pass  = os.getenv("SUPERADMIN_TMI_PASSWORD", "Tmionline@2026")
    cnk_hash  = hash_password(cnk_pass)
    tmi_hash  = hash_password(tmi_pass)

    # Seed or update CNK Super Admin ('superadmin' and 'superadmin_cnk')
    for u_name, u_email in [("superadmin_cnk", "admin@cnk.local"), ("superadmin", "admin@yourorg.com")]:
        existing = _db.get_user_by_username(u_name)
        if not existing:
            _db.create_user(u_name, u_email, cnk_hash, "superadmin", team_id="cnk", team_name="CNK")
            print(f"[TAiQ] Seeded '{u_name}'")
        else:
            with _db._connect() as conn:
                conn.execute(
                    "UPDATE users SET password_hash=?, team_id='cnk', team_name='CNK' WHERE username=?",
                    (cnk_hash, u_name)
                )

    # Seed or update TMI Super Admin ('superadmin_tmi')
    existing_tmi = _db.get_user_by_username("superadmin_tmi")
    if not existing_tmi:
        _db.create_user("superadmin_tmi", "admin@tmi.local", tmi_hash, "superadmin", team_id="tmi", team_name="TMI")
        print(f"[TAiQ] Seeded 'superadmin_tmi'")
    else:
        with _db._connect() as conn:
            conn.execute(
                "UPDATE users SET password_hash=?, team_id='tmi', team_name='TMI' WHERE username='superadmin_tmi'",
                (tmi_hash,)
            )

_seed_superadmin()

# ── Static / page routes ──────────────────────────────────────────────────

app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
app.mount("/assets", StaticFiles(directory=str(APP_DIR / "Assets")), name="assets")


@app.get("/")
async def read_index():
    return FileResponse(str(APP_DIR / "static" / "index.html"))


@app.get("/login")
async def read_login():
    return FileResponse(str(APP_DIR / "static" / "login.html"))


@app.get("/dashboard")
async def read_dashboard():
    return FileResponse(str(APP_DIR / "static" / "dashboard.html"))


@app.get("/users")
async def read_users():
    return FileResponse(str(APP_DIR / "static" / "users.html"))


@app.get("/audit")
async def read_audit():
    return FileResponse(str(APP_DIR / "static" / "audit.html"))


@app.get("/taiq-work")
async def read_taiq():
    return FileResponse(str(APP_DIR / "static" / "taiq.html"))


@app.get("/status")
async def read_status():
    return FileResponse(str(APP_DIR / "static" / "status.html"))


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/config")
async def get_config(request: Request, team_id: Optional[str] = Query(default=None)):
    if not team_id:
        auth_header = request.headers.get("authorization")
        if auth_header and auth_header.startswith("Bearer "):
            try:
                user = decode_token(auth_header.split(" ")[1])
                team_id = user.get("team_id", "cnk")
            except Exception:
                team_id = "cnk"
        else:
            team_id = "cnk"

    team_id = (team_id or "cnk").lower().strip()
    cfg_dir = APP_DIR / "configs" / "teams" / team_id
    sites_file = cfg_dir / "sites_config.json" if (cfg_dir / "sites_config.json").exists() else APP_DIR / "sites_config.json"
    kw_file = cfg_dir / "Keywords.json" if (cfg_dir / "Keywords.json").exists() else APP_DIR / "Keywords.json"

    try:
        with open(sites_file, "r") as f:
            sites = json.load(f)
    except Exception:
        sites = {}
    try:
        with open(kw_file, "r") as f:
            keywords = json.load(f)
    except Exception:
        keywords = {}
    # Switched-off sites ("enabled": false) are not offered — see site_status.py.
    from site_status import enabled_sites
    return {"sites": list(enabled_sites(sites).keys()), "keywords": keywords}


def _log_download(payload: dict, action: str, name: str):
    """Record who downloaded what for the audit log. Never blocks the download."""
    try:
        _db.log_activity(int(payload.get("sub", 0)), payload.get("username", "?"),
                         action, details={"name": name})
    except Exception:
        pass


@app.get("/download")
async def download_file(name: str, token: Optional[str] = Query(default=None)):
    if not token:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    try:
        payload = decode_token(token)
    except Exception:
        return JSONResponse({"error": "Invalid token"}, status_code=401)

    file_path = (OUTPUTS_DIR / name).resolve()
    if not file_path.is_relative_to(OUTPUTS_DIR.resolve()):
        return JSONResponse({"error": "Invalid path"}, status_code=400)
    if not file_path.exists() or not file_path.is_file():
        return JSONResponse({"error": "File not found"}, status_code=404)
    ext = file_path.suffix.lower()
    mime_map = {
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".zip":  "application/zip",
    }
    _log_download(payload, "download_report", name)
    return FileResponse(
        str(file_path),
        media_type=mime_map.get(ext, "application/octet-stream"),
        filename=name,
    )


@app.get("/tender/files")
async def list_tender_files(
    dir: str,
    token: Optional[str] = Query(default=None),
):
    if not token:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    try:
        decode_token(token)
    except Exception:
        return JSONResponse({"error": "Invalid token"}, status_code=401)

    tender_dir = (DOWNLOADS_DIR / dir).resolve()
    if not tender_dir.is_relative_to(DOWNLOADS_DIR.resolve()):
        return JSONResponse({"error": "Invalid path"}, status_code=400)
    if not tender_dir.exists() or not tender_dir.is_dir():
        return JSONResponse({"error": "Folder not found"}, status_code=404)

    files = []
    for fpath in sorted(tender_dir.rglob("*")):
        if fpath.is_file() and fpath.name != "page_content.txt":
            rel = str(fpath.relative_to(DOWNLOADS_DIR)).replace("\\", "/")
            files.append({"name": fpath.name, "path": rel})
    return files


@app.get("/download/file")
async def download_single_file(
    path: str,
    token: Optional[str] = Query(default=None),
):
    if not token:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    try:
        payload = decode_token(token)
    except Exception:
        return JSONResponse({"error": "Invalid token"}, status_code=401)

    file_path = (DOWNLOADS_DIR / path).resolve()
    if not file_path.is_relative_to(DOWNLOADS_DIR.resolve()):
        return JSONResponse({"error": "Invalid path"}, status_code=400)
    if not file_path.exists() or not file_path.is_file():
        return JSONResponse({"error": "File not found"}, status_code=404)

    ext = file_path.suffix.lower()
    mime_map = {
        ".pdf":  "application/pdf",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".doc":  "application/msword",
        ".zip":  "application/zip",
        ".txt":  "text/plain",
    }
    _log_download(payload, "download_file", file_path.name)
    return FileResponse(
        str(file_path),
        media_type=mime_map.get(ext, "application/octet-stream"),
        filename=file_path.name,
    )


@app.get("/download/tender")
async def download_tender_folder(
    path: str,
    token: Optional[str] = Query(default=None),
):
    if not token:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    try:
        payload = decode_token(token)
    except Exception:
        return JSONResponse({"error": "Invalid token"}, status_code=401)

    tender_dir = (DOWNLOADS_DIR / path).resolve()
    if not tender_dir.is_relative_to(DOWNLOADS_DIR.resolve()):
        return JSONResponse({"error": "Invalid path"}, status_code=400)
    if not tender_dir.exists() or not tender_dir.is_dir():
        return JSONResponse({"error": "Folder not found"}, status_code=404)

    safe_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', tender_dir.name)[:50]
    zip_name  = f"tender_{safe_name}.zip"
    # One file per request: the work below now runs in a thread, so two
    # people downloading the same tender would otherwise write one file at once.
    zip_path  = OUTPUTS_DIR / f"tender_{safe_name}_{uuid.uuid4().hex[:8]}.zip"

    def _build_zip():
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for fpath in tender_dir.rglob("*"):
                if fpath.is_file():
                    zf.write(fpath, fpath.relative_to(tender_dir))

    # Compressing a folder of PDFs takes seconds. Done inline it froze the
    # event loop, and with it every open /ws/scrape socket: no log lines, no
    # pings, and no replies to uvicorn's own keepalive ping, which closes the
    # socket after 20s without one. A user downloading files could end
    # someone else's manual run.
    await asyncio.to_thread(_build_zip)

    _log_download(payload, "download_tender_zip", tender_dir.name)
    return FileResponse(str(zip_path), media_type="application/zip", filename=zip_name,
                        background=BackgroundTask(zip_path.unlink, missing_ok=True))


# ── Zip helper ─────────────────────────────────────────────────────────────

def _make_run_zip(dirs: list[Path], base: Path, zip_stem: str) -> Path:
    zip_path = OUTPUTS_DIR / f"{zip_stem}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for src in dirs:
            if not src.is_dir():
                continue
            for fpath in src.rglob("*"):
                if fpath.is_file():
                    zf.write(fpath, fpath.relative_to(base))
    return zip_path


# ── Per-tender result logging ──────────────────────────────────────────────

def _log_level1_saved(log_cb, excel_path: str, fields: dict):
    """Report what actually landed on disk for one tender.

    A job posting gets no Level 1 workbook (see the job gate in
    agents/summarizer_agent.py), so claiming "Saved: Level1_….xlsx" for one
    would contradict the line the summarizer just printed. Its documents are
    still downloaded and kept.
    """
    if str((fields or {}).get("IS_JOB_TENDER", "")).strip().lower() == "yes":
        log_cb(f"💼 Job posting — documents kept, no Level 1 written: "
               f"{os.path.basename(os.path.dirname(excel_path))}")
    else:
        log_cb(f"✅ Saved: {excel_path}")


# ── Standard scraper (ngobox / devnet) ────────────────────────────────────

def _run_standard_scrape(site_key: str, keywords: list, log_cb,
                         result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.excel_writer import write_level1_report
    cfg_dir = APP_DIR / "configs" / "teams" / team_id
    cfg_file = cfg_dir / "sites_config.json" if (cfg_dir / "sites_config.json").exists() else APP_DIR / "sites_config.json"
    agent = ScraperAgent(str(cfg_file))
    summarizer = SummarizerAgent()

    tender_dirs: list[Path] = []
    log_cb("🚀 Starting Agentic Scraper...")

    def make_callback(kw):
        def on_result_ready(res):
            title = res.get("title", "Unknown")
            log_cb(f"📊 Summarizing: {title[:55]}...")
            fields = summarizer.summarize_level1(res.get("content", ""), log_callback=log_cb)
            record = {
                "keyword": kw,
                "title": title,
                "url": res.get("url", ""),
                "site": site_key,
                "fields": fields,
                "files": [],
                "tender_dir": res.get("tender_dir", ""),
            }
            tender_dir = Path(res["tender_dir"])
            safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
            excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")
            write_level1_report([record], excel_path)
            tender_dirs.append(tender_dir)
            if result_cb:
                result_cb(record)
            _log_level1_saved(log_cb, excel_path, fields)
        return on_result_ready

    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(site_key, kw, log_callback=log_cb,
                     on_result_ready=make_callback(kw), db=_db,
                     team_id=team_id)

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── Nasscom scraper (PDF-download, no search box, dedup-only) ─────────────

def _run_nasscom_scrape(site_key: str, keywords: list, log_cb,
                        result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.nasscom_scraper_agent import NasscomScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = NasscomScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting Nasscom Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "outside the 24-hour window, already collected in an earlier run, "
               "or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── TradeMark Africa scraper (WP REST API + PDF download) ─────────────────

def _run_trademarkafrica_scrape(site_key: str, keywords: list, log_cb,
                                result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.trademark_africa_scraper_agent import TradeMarkAfricaScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = TradeMarkAfricaScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting TradeMark Africa Procurement Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "outside the 24-hour window, already collected in an earlier run, "
               "or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── World Bank Group Procurement scraper ──────────────────────────────────

def _run_worldbank_scrape(site_key: str, keywords: list, log_cb,
                          result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.worldbank_scraper_agent import WorldBankScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = WorldBankScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting World Bank Group Procurement Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "outside the 24-hour window, already collected in an earlier run, "
               "or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── FHI 360 scraper (single listing page, HR-delimited blocks) ─────────────

def _run_fhi360_scrape(site_key: str, keywords: list, log_cb,
                       result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.fhi360_scraper_agent import FHI360ScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = FHI360ScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting FHI 360 Solicitations Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "outside the 24-hour window, already collected in an earlier run, "
               "or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── Gatsby Africa scraper (search + detail page + PDF download) ────────────

def _run_gatsbyafrica_scrape(site_key: str, keywords: list, log_cb,
                              result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.gatsby_africa_scraper_agent import GatsbyAfricaScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = GatsbyAfricaScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting Gatsby Africa Tenders Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "outside the 24-hour window, already collected in an earlier run, "
               "or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── JSI scraper (listing → detail → RFP download via solicitations CDN) ───

def _run_jsi_scrape(site_key: str, keywords: list, log_cb,
                    result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.jsi_scraper_agent import JSIScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = JSIScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting JSI Solicitations Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "outside the 24-hour window, already collected in an earlier run, "
               "or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── CHAI scraper (RFP listing, 24h filter, wp-content doc download) ───────

def _run_chai_scrape(site_key: str, keywords: list, log_cb,
                     result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.chai_scraper_agent import CHAIScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report
    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    agent      = CHAIScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting Clinton Health Access Initiative (CHAI) Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── DRC scraper (table listing, active + 24h filter, detail page docs) ────

def _run_drc_scrape(site_key: str, keywords: list, log_cb,
                    result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.drc_scraper_agent import DRCScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report
    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    agent      = DRCScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting DRC Tenders Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── AFROSAI-E scraper (listing page, direct PDF download) ─────────────────

def _run_afrosai_scrape(site_key: str, keywords: list, log_cb,
                         result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.afrosai_scraper_agent import AfrosaiScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report
    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    agent      = AfrosaiScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting AFROSAI-E Tenders Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── IDI Tenders scraper (listing page, direct PDF download) ───────────────

def _run_idi_scrape(site_key: str, keywords: list, log_cb,
                    result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.idi_scraper_agent import IDIScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report
    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    agent      = IDIScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting IDI Tenders Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
        )

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── LIC Tenders scraper (table listing + detail pages) ───────────────────

def _run_lic_scrape(site_key: str, keywords: list, log_cb,
                    result_cb=None, team_id: str = "tmi") -> list[Path] | None:
    from agents.lic_scraper_agent import LICScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report
    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    agent      = LICScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting LIC Tenders Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── ISA (International Solar Alliance) procurement scraper ───────────────

def _run_isa_scrape(site_key: str, keywords: list, log_cb,
                    result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.isa_scraper_agent import ISAScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = ISAScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting ISA Procurement Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "closed for bids, already collected in an earlier run, "
               "or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── Mercy Corps tenders scraper ──────────────────────────────────────────

def _run_mercycorps_scrape(site_key: str, keywords: list, log_cb,
                           result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.mercycorps_scraper_agent import MercyCorpsScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = MercyCorpsScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting Mercy Corps Tenders Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "closed for bids, already collected in an earlier run, "
               "or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── Green Climate Fund procurement scraper ───────────────────────────────

def _run_gcf_scrape(site_key: str, keywords: list, log_cb,
                    result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.gcf_scraper_agent import (
        GreenClimateFundScraperAgent, build_combined_text, MAX_COMBINED_CHARS,
    )
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = GreenClimateFundScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting Green Climate Fund Procurement Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        combined = build_combined_text(res, read_file, log_cb)
        fields   = summarizer.summarize_level1(
            combined, log_callback=log_cb, max_chars=MAX_COMBINED_CHARS
        )

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "closed for bids, already collected in an earlier run, "
               "or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── GIZ procurement scraper (Vergabemarktplatz) ──────────────────────────

def _run_giz_scrape(site_key: str, keywords: list, log_cb,
                    result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.giz_scraper_agent import (
        GIZScraperAgent, build_combined_text, MAX_COMBINED_CHARS,
    )
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    agent      = GIZScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting GIZ Procurement Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        # Terms of Reference first — see giz_scraper_agent.build_combined_text
        combined = build_combined_text(res, read_file, log_cb)
        fields   = summarizer.summarize_level1(
            combined, log_callback=log_cb, max_chars=MAX_COMBINED_CHARS
        )

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb("ℹ️ Run finished — nothing new to save. Everything listed was either "
               "published outside the time window, not an open tender, already "
               "collected in an earlier run, or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── ACBF scraper (list-based, page-content-only) ──────────────────────────

def _run_acbf_scrape(site_key: str, keywords: list, log_cb,
                     result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.acbf_scraper_agent import ACBFScraperAgent
    from agents.excel_writer import write_level1_report
    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    agent      = ACBFScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting ACBF Procurement Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        page_text = res.get("page_text", "").strip()
        combined  = f"=== PAGE CONTENT ===\n{page_text}" if page_text else ""
        fields    = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── ReliefWeb Jobs scraper (search + pagination, page-content Level 1) ─────

def _run_reliefweb_scrape(site_key: str, keywords: list, log_cb,
                          result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.reliefweb_scraper_agent import ReliefWebScraperAgent
    from agents.excel_writer import write_level1_report
    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    agent      = ReliefWebScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting ReliefWeb Jobs Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        page_text = res.get("page_text", "").strip()
        combined  = f"=== PAGE CONTENT ===\n{page_text}" if page_text else ""
        fields    = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── NGOBOX scraper (search + detail page + document download) ──────────────

def _run_ngobox_scrape(site_key: str, keywords: list, log_cb,
                       result_cb=None, team_id: str = "tmi") -> list[Path] | None:
    from agents.ngobox_scraper_agent import NGOBOXScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report
    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    agent      = NGOBOXScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting NGOBOX RFPs & EOIs Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        _MAX_CHARS = 25_000
        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:_MAX_CHARS].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),  # NGOBOX detail page link preserved!
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── African Union scraper (list-based, direct doc download) ───────────────

def _run_au_scrape(site_key: str, keywords: list, log_cb,
                   result_cb=None, team_id: str = "cnk") -> list[Path] | None:
    from agents.au_scraper_agent import AUScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report
    from date_utils import get_max_age_hours
    max_age_hours = get_max_age_hours(team_id)

    agent      = AUScraperAgent()
    summarizer = SummarizerAgent()
    timestamp  = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir    = DOWNLOADS_DIR / site_key / timestamp
    tender_dirs: list[Path] = []

    log_cb("🚀 Starting African Union Bids Scraper...")

    def on_result_ready(res):
        title = res.get("title", "Unknown")
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        page_text  = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== PAGE CONTENT ===\n{page_text}")

        for fpath in res.get("files", []):
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    text_parts.append(
                        f"=== DOCUMENT: {fname} ===\n{file_text[:25_000].strip()}"
                    )
            except Exception as fe:
                log_cb(f"⚠️ read_file error: {fe}")

        combined = "\n\n".join(text_parts)
        fields   = summarizer.summarize_level1(combined, log_callback=log_cb)

        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")

        record = {
            "keyword":    res.get("keyword", ""),
            "title":      title,
            "url":        res.get("url", ""),
            "site":       site_key,
            "fields":     fields,
            "files":      res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        write_level1_report([record], excel_path)
        tender_dirs.append(tender_dir)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    for kw in keywords:
        log_cb(f"▶️ Processing keyword: {kw}")
        agent.search(
            kw,
            output_dir=str(run_dir),
            log_callback=log_cb,
            on_result_ready=on_result_ready,
            db=_db,
            team_id=team_id,
        )

    if not tender_dirs:
        log_cb(f"ℹ️ Run finished — nothing new to save. Everything listed was either "
               f"outside the {max_age_hours}-hour window, already collected in an earlier run, "
               f"or didn't match your keywords.")
        return None

    log_cb(f"✅ Done. {len(tender_dirs)} tender(s) saved.")
    return tender_dirs


# ── UNGM scraper ───────────────────────────────────────────────────────────

def _run_ungm_scrape(keywords: list, credentials: dict, log_cb,
                     result_cb=None, team_id: str = "cnk") -> Path | None:
    from agents.ungm_scraper_agent import UNGMScraperAgent
    from agents.file_reader import read_file
    from agents.excel_writer import write_level1_report

    # UNGM's public notices need no account, so `credentials` now only carries
    # the browser-visibility preference.
    show_browser = credentials.get("show_browser", False)

    if show_browser and platform.system() == "Linux" and not os.getenv("DISPLAY"):
        show_browser = False
        log_cb("ℹ️ No display server — running headless.")

    timestamp = now_ist_naive().strftime("%Y%m%d_%H%M%S")
    run_dir = DOWNLOADS_DIR / "ungm" / timestamp
    summarizer = SummarizerAgent()
    excel_paths = []

    def on_tender_ready(res):
        title = res["title"]
        log_cb(f"📊 Summarizing: {title[:55]}...")

        text_parts = []
        verified = res.get("verified", {})
        if verified:
            lines = ["=== VERIFIED FIELDS ==="]
            for k, v in verified.items():
                lines.append(f"{k}: {v}")
            text_parts.append("\n".join(lines))
        page_text = res.get("page_text", "").strip()
        if page_text:
            text_parts.append(f"=== UNGM NOTICE PAGE TEXT ===\n{page_text}")
        else:
            log_cb(f"⚠️ No page text scraped for: {title[:55]}")
        # Cap each file to avoid blowing Gemini's tokens-per-minute quota.
        # UNGM can download 8+ large PDFs; without a per-file cap the combined
        # prompt can exceed 100K+ tokens and trigger RESOURCE_EXHAUSTED on every retry.
        _MAX_CHARS_PER_FILE = 25_000
        _MAX_COMBINED_CHARS = 120_000

        files_list = res.get("files", [])
        log_cb(f"   📂 Reading {len(files_list)} file(s) for summarization...")
        for fpath in files_list:
            try:
                file_text = read_file(fpath)
                if file_text and file_text.strip():
                    fname = os.path.basename(fpath)
                    truncated = file_text[:_MAX_CHARS_PER_FILE]
                    text_parts.append(f"=== ATTACHED DOCUMENT: {fname} ===\n{truncated.strip()}")
                else:
                    log_cb(f"   ⚠️ Empty/unreadable: {os.path.basename(fpath)}")
            except Exception as fe:
                log_cb(f"   ⚠️ read_file error on {os.path.basename(fpath)}: {fe}")

        combined = "\n\n".join(text_parts)
        log_cb(f"   📝 Combined content: {len(combined):,} chars across {len(text_parts)} section(s)")
        if not combined.strip():
            log_cb(f"❌ Nothing to summarize — page text empty and no readable files. verified={bool(verified)}")
        fields = summarizer.summarize_level1(combined, log_callback=log_cb,
                                             max_chars=_MAX_COMBINED_CHARS)
        if not fields:
            log_cb(f"⚠️ Summarizer returned no fields for: {title[:55]}")

        record = {
            "keyword": res["keyword"],
            "title": title,
            "url": res["url"],
            "site": "ungm",
            "fields": fields,
            "files": res.get("files", []),
            "tender_dir": res.get("tender_dir", ""),
        }
        tender_dir = Path(res.get("tender_dir", str(run_dir)))
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", title)[:40].strip("_. ")
        excel_path = str(tender_dir / f"Level1_{safe_title}.xlsx")
        write_level1_report([record], excel_path)
        excel_paths.append(excel_path)
        if result_cb:
            result_cb(record)
        _log_level1_saved(log_cb, excel_path, fields)

    log_cb("🚀 Starting UNGM Agentic Scraper...")
    if show_browser:
        log_cb("👁️ Live browser mode enabled.")

    agent = UNGMScraperAgent()
    agent.scrape(keywords, str(run_dir),
                 headless=not show_browser, log_callback=log_cb,
                 on_tender_ready=on_tender_ready, db=_db, team_id=team_id)

    if not excel_paths:
        log_cb("⚠️ No tenders found.")
        return None

    log_cb(f"✅ Done. {len(excel_paths)} Level 1 Excel(s) saved in: {run_dir}")
    return run_dir


# ── WebSocket scrape endpoint ──────────────────────────────────────────────

def _ws_safe(obj):
    """Copy of a payload with every string made UTF-8 encodable.

    Scraped text can carry lone surrogates — half an emoji, cut by a page's own
    JavaScript or by a PDF extractor. json.dumps accepts them, but the ASGI
    server's UTF-8 encode raises, and that one message used to end the whole
    stream.
    """
    if isinstance(obj, str):
        return obj.encode("utf-8", "replace").decode("utf-8")
    if isinstance(obj, dict):
        return {_ws_safe(k): _ws_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_ws_safe(v) for v in obj]
    return obj


# ── Manual runs outlive their socket ───────────────────────────────────────
# A manual run executes in its own thread and saves each tender as it goes, so
# it finishes on the server even when the browser's socket is cut (a proxy
# timing out, a laptop sleeping, a network change). The page used to report
# that as "connection lost, please try again" and the finished run was
# abandoned. It now asks /scrape/session/<id> and picks the run back up.
#
# session_id -> {"stats": RunStatsCollector, "total_keywords": int, "alive": bool}
# "alive" is cleared by the run's own thread as its very last act, so it is
# the one reliable signal that this process is still working on the session.
_manual_runs: dict = {}
_MANUAL_RUNS_KEPT = 50


def _register_manual_run(session_id: int, stats, total_keywords: int) -> dict:
    run = {"stats": stats, "total_keywords": total_keywords, "alive": True}
    _manual_runs[session_id] = run
    # Finished runs are kept briefly so a late poll still gets its summary.
    for sid in [s for s, r in _manual_runs.items() if not r["alive"]]:
        if len(_manual_runs) <= _MANUAL_RUNS_KEPT:
            break
        _manual_runs.pop(sid, None)
    return run


@app.get("/scrape/session/{session_id}")
def scrape_session_status(session_id: int, user: dict = Depends(get_current_user)):
    """Where a manual run stands — used by the page after its socket drops."""
    sess = _db.get_session(session_id)
    if not sess:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    is_owner   = str(sess["user_id"]) == str(user.get("sub"))
    team_admin = (user.get("role") in ("admin", "superadmin")
                  and (sess.get("team_id") or "cnk") == user.get("team_id", "cnk"))
    if not (is_owner or team_admin):
        return JSONResponse({"error": "Not your session"}, status_code=403)

    run    = _manual_runs.get(session_id)
    alive  = bool(run and run["alive"])
    status = sess["status"]
    interrupted = False
    if alive:
        # The thread marks the session complete a moment before it records the
        # ZIP name. Until the thread is truly done the run is still "running",
        # or a poll landing in that gap would finish without its download.
        status = "running"
    elif status == "running":
        # The database says running but no thread here owns it: the server
        # process restarted mid-run. Nothing will ever finish this session.
        interrupted = True
        status = "failed"
        _db.update_session_status(session_id, "failed")

    tenders = []
    for r in _db.get_session_tenders(session_id):
        try:
            fields = json.loads(r.get("summary_json") or "{}")
        except Exception:
            fields = {}
        tenders.append({
            "keyword":    r.get("keyword") or "",
            "title":      r.get("title") or "Unknown",
            "url":        r.get("url") or "",
            "site":       r.get("site") or "",
            "fields":     {k: str(v) for k, v in fields.items()},
            "tender_dir": r.get("tender_dir") or "",
        })

    progress = summary = None
    if run:
        progress = run["stats"].snapshot()
        progress["total_keywords"] = run["total_keywords"]
        summary = run["stats"].to_dict()

    return {
        "status":      status,            # running | complete | failed
        "interrupted": interrupted,
        "zip":         sess.get("zip_filename") or None,
        "tenders":     tenders,
        "progress":    progress,
        "summary":     summary,
    }


@app.websocket("/ws/scrape")
async def websocket_endpoint(
    websocket: WebSocket,
    token: Optional[str] = Query(default=None),
):
    await websocket.accept()

    # Authenticate
    try:
        user = decode_token(token) if token else None
        if not user:
            await websocket.send_json({"type": "error", "message": "Not authenticated"})
            await websocket.close()
            return
        user_id  = int(user["sub"])
        username = user.get("username", "")
        team_id  = user.get("team_id", "cnk")
    except Exception:
        await websocket.send_json({"type": "error", "message": "Invalid token"})
        await websocket.close()
        return

    # Known to the handler's own except-blocks, so a failure during setup can
    # be told apart from one after the run's thread has taken over.
    session_id  = None
    run_started = False

    try:
        data        = await websocket.receive_json()
        site_key    = data.get("site")
        keywords    = data.get("keywords", [])
        credentials = data.get("credentials", {})
        loop        = asyncio.get_running_loop()

        # The dropdown no longer lists switched-off sites, but a stale page
        # could still ask for one — refuse it before a session is created.
        try:
            from site_status import is_site_enabled
            _cfg_dir = APP_DIR / "configs" / "teams" / (team_id or "cnk").lower().strip()
            _cfg_file = (_cfg_dir / "sites_config.json" if (_cfg_dir / "sites_config.json").exists()
                         else APP_DIR / "sites_config.json")
            with open(_cfg_file) as _f:
                _site_entry = json.load(_f).get(site_key)
        except Exception:
            _site_entry = None
        if _site_entry is not None and not is_site_enabled(_site_entry):
            await websocket.send_json({
                "type": "error",
                "message": f"{str(site_key).upper()} is switched off for now and can't be scraped.",
            })
            await websocket.close()
            return

        # ── Outbound channel ───────────────────────────────────────────────
        # Every message this run produces goes through one queue written by a
        # single task. Previously each log line scheduled its own send_json via
        # run_coroutine_threadsafe while the keepalive awaited its own send, so
        # two coroutines could be inside the socket's send at the same time —
        # which the ASGI websocket does not support. Locally the sends complete
        # before they can overlap; on a server, with more latency and a busier
        # loop, they collide and the connection drops mid-run.
        #
        # It also makes the final summary/complete messages awaitable, so they
        # are flushed before the handler returns and closes the socket.
        out_q: asyncio.Queue = asyncio.Queue(maxsize=10_000)
        _dropped = {"n": 0}

        def _emit(payload):
            """Queue a message for delivery. Safe to call from any thread."""
            try:
                loop.call_soon_threadsafe(_enqueue, payload)
            except RuntimeError:
                pass          # loop already closed — client is gone

        def _enqueue(payload):
            try:
                out_q.put_nowait(payload)
            except asyncio.QueueFull:
                # Never grow without bound: a runaway log flood must not take
                # the container down. Report the gap once the backlog clears.
                _dropped["n"] += 1

        async def _send(payload):
            """Send one message. A message that cannot be encoded is cleaned
            and resent rather than allowed to fail the stream — before this,
            one bad character in a scraped title stopped every later message,
            "complete" included, and the browser reported a lost connection."""
            try:
                await websocket.send_json(payload)
            except (TypeError, ValueError) as e:    # UnicodeError is a ValueError
                print(f"WS: re-sending a {payload.get('type')!r} message after "
                      f"{type(e).__name__}: {e}")
                await websocket.send_json(_ws_safe(payload))

        async def _sender():
            while True:
                payload = await out_q.get()
                try:
                    if payload is None:            # flush sentinel
                        return
                    try:
                        await _send(payload)
                    except (TypeError, ValueError) as e:
                        # Even the cleaned copy failed: drop this one message,
                        # never the stream.
                        print(f"WS: dropped a {payload.get('type')!r} message "
                              f"({type(e).__name__}: {e})")
                        continue
                    if _dropped["n"] and out_q.empty():
                        n, _dropped["n"] = _dropped["n"], 0
                        await websocket.send_json({
                            "type": "log",
                            "message": f"⚠️ {n} log line(s) dropped — output outran the connection.",
                        })
                except Exception as e:
                    # The socket itself is gone. Say so: this used to stop
                    # silently, leaving no trace on the server of why a run
                    # "lost its connection".
                    print(f"WS: sender stopped, socket closed "
                          f"({type(e).__name__}: {e})")
                    return
                finally:
                    out_q.task_done()

        # Live report card for this run — fed by the same log stream the
        # user sees, plus exact saved counts from result_cb below.
        stats          = RunStatsCollector(site=site_key)
        _last_progress = {"t": 0.0}

        def _send_progress(force: bool = False):
            now = time.monotonic()
            if not force and now - _last_progress["t"] < 2.0:
                return
            _last_progress["t"] = now
            snap = stats.snapshot()
            snap["total_keywords"] = len(keywords)
            _emit({"type": "progress", "data": snap})

        def log_cb(msg):
            stats.feed(msg)
            _emit({"type": "log", "message": msg})
            _send_progress()

        # Create session and track tenders per keyword
        session_id     = _db.create_session(user_id, site_key, team_id=team_id)
        keyword_counts: dict[str, int] = {}
        # Told to the page first thing: it is what lets the page find this
        # run again if the socket is cut.
        _emit({"type": "session", "id": session_id})

        def result_cb(record):
            stats.record_saved()
            _send_progress(force=True)
            kw = record.get("keyword", "")
            keyword_counts[kw] = keyword_counts.get(kw, 0) + 1

            # Compute a safe relative path so the client can request a per-tender download.
            # Forward slashes only — works on both Windows and Linux path resolution.
            tender_dir_rel = ""
            tender_dir_abs = record.get("tender_dir", "")
            if tender_dir_abs:
                try:
                    tender_dir_rel = str(
                        Path(tender_dir_abs).relative_to(DOWNLOADS_DIR)
                    ).replace("\\", "/")
                except ValueError:
                    tender_dir_rel = ""

            _db.record_found_tender(
                session_id, kw,
                record.get("title", "Unknown"),
                record.get("url", ""),
                record.get("site", site_key),
                summary=record.get("fields"),
                tender_dir=tender_dir_rel,
                team_id=team_id,
            )
            _db.upsert_session_keyword(session_id, kw, keyword_counts[kw])

            payload = {
                "keyword":    kw,
                "title":      record.get("title", "Unknown"),
                "url":        record.get("url", ""),
                "site":       record.get("site", ""),
                "fields":     {k: str(v) for k, v in (record.get("fields") or {}).items()},
                "tender_dir": tender_dir_rel,
            }
            _emit({"type": "result", "data": payload})

        def run_scrape():
            zip_path = None
            try:
                ts = now_ist_naive().strftime("%Y%m%d_%H%M%S")

                # Determine scraper type from team config
                try:
                    cfg_dir = APP_DIR / "configs" / "teams" / team_id
                    sites_cfg_file = cfg_dir / "sites_config.json" if (cfg_dir / "sites_config.json").exists() else APP_DIR / "sites_config.json"
                    with open(sites_cfg_file) as _f:
                        _sites_cfg = json.load(_f)
                    _scraper_type = _sites_cfg.get(site_key, {}).get("scraper_type", "standard")
                except Exception:
                    _scraper_type = "standard"

                if site_key == "ungm":
                    result = _run_ungm_scrape(keywords, credentials, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        zip_path = _make_run_zip([result], result, f"UNGM_{ts}")
                elif _scraper_type == "nasscom":
                    result = _run_nasscom_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "au":
                    result = _run_au_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "acbf":
                    result = _run_acbf_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "trademarkafrica":
                    result = _run_trademarkafrica_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "worldbank":
                    result = _run_worldbank_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "fhi360":
                    result = _run_fhi360_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "gatsbyafrica":
                    result = _run_gatsbyafrica_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "afrosai":
                    result = _run_afrosai_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "jsi":
                    result = _run_jsi_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "drc":
                    result = _run_drc_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "chai":
                    result = _run_chai_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "reliefweb":
                    result = _run_reliefweb_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "ngobox":
                    result = _run_ngobox_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "idi":
                    result = _run_idi_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "lic":
                    result = _run_lic_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "isa":
                    result = _run_isa_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "mercycorps":
                    result = _run_mercycorps_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "gcf":
                    result = _run_gcf_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                elif _scraper_type == "giz":
                    result = _run_giz_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")
                else:
                    result = _run_standard_scrape(site_key, keywords, log_cb, result_cb, team_id=team_id)
                    if result:
                        log_cb("📦 Packaging all results into ZIP...")
                        base = DOWNLOADS_DIR / site_key
                        zip_path = _make_run_zip(result, base, f"{site_key}_{ts}")

                _db.update_session_status(session_id, "complete")

                # Final report card — sent before "complete" so the client
                # renders the summary the moment the run ends.
                _emit({"type": "summary", "data": stats.to_dict()})

                if result and zip_path and zip_path.exists():
                    _db.update_session_zip(session_id, zip_path.name)
                    _emit({"type": "complete", "zip": zip_path.name})
                elif result:
                    _emit({"type": "error",
                           "message": "ZIP creation failed unexpectedly."})
                else:
                    _emit({"type": "complete", "zip": None})

            except Exception as e:
                _db.update_session_status(session_id, "failed")
                import traceback
                err_repr = f"{type(e).__name__}: {e!r}"
                log_cb(f"❌ Fatal: {err_repr}")
                for line in traceback.format_exc().strip().splitlines():
                    if line.strip():
                        log_cb(f"   {line}")
                # Partial report card — show what was covered before the crash
                _emit({"type": "summary", "data": stats.to_dict()})
                _emit({"type": "error", "message": err_repr})
            finally:
                # Last act of the run's own thread — after the session status
                # and the ZIP name are both stored.
                run_info["alive"] = False

        _db.log_activity(user_id, username, "scrape_start",
                         details={"site": site_key, "keywords": keywords})

        async def _keepalive():
            # Slow sites (e.g. AfDB re-navigates the results list for every
            # row) can go 30-60s without emitting anything. Idle proxies and
            # tunnels then drop the socket, which the browser reports as
            # "Connection closed unexpectedly". Ping every 20s to keep it open.
            # The ping goes through the same queue as everything else so it can
            # never overlap a log or result write.
            try:
                while True:
                    await asyncio.sleep(20)
                    _emit({"type": "ping"})
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        sender_task    = asyncio.create_task(_sender())
        keepalive_task = asyncio.create_task(_keepalive())
        # Registered at the last moment before the thread starts, and with no
        # await since create_session: a status poll cannot run in between, and
        # a failure before this line leaves no entry claiming a live run.
        run_info = _register_manual_run(session_id, stats, len(keywords))
        run_started = True
        try:
            await asyncio.to_thread(run_scrape)
        finally:
            keepalive_task.cancel()
            # Flush whatever is still queued — the run's own "summary" and
            # "complete" are in there. Returning without draining closed the
            # socket first, and the client, still showing "Running", reported
            # "The connection to the server was lost before the run finished."
            _emit(None)
            try:
                await asyncio.wait_for(sender_task, timeout=60)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                sender_task.cancel()

    except WebSocketDisconnect:
        print("Client disconnected")
    except Exception as e:
        import traceback
        print(f"WS Error: {type(e).__name__}: {e}")
        traceback.print_exc()
        if not run_started:
            # Setup failed, so no thread will ever finish this session or tell
            # the page anything. Returning here used to close the socket with
            # no word: the page reported a lost connection, the session stayed
            # "running" forever, and the real error sat only in the server log.
            if session_id is not None:
                try:
                    _db.update_session_status(session_id, "failed")
                except Exception:
                    pass
            try:
                await websocket.send_json(_ws_safe({
                    "type": "error",
                    "message": f"The run could not start ({type(e).__name__}: {e})",
                }))
            except Exception:
                pass                    # socket already gone
