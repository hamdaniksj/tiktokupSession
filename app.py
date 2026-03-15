"""
TikTok Video Uploader - FastAPI Backend v2
==========================================
Fitur baru:
  - Auto-extract sessionid dari Chrome browser (browser_cookie3)
  - Endpoint GET /api/session/refresh — perbarui sessionid otomatis dari Chrome
  - Custom Playwright uploader (headless, handle iframe, caption, privacy, post)
  - Support: DRAFT mode & PUBLIC mode
  - 3 metode upload: Official API, tiktok-uploader, Custom Playwright

Referensi:
  - https://developers.tiktok.com/doc/content-posting-api-get-started
  - https://github.com/wkaisertexas/tiktok-uploader
"""

import os, uuid, logging, asyncio, re, concurrent.futures, time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Literal

import aiofiles
import httpx
from dotenv import load_dotenv, set_key
from fastapi import FastAPI, File, Form, UploadFile, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

load_dotenv()

# ─── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO")),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("logs/app.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("tiktok-uploader")

# ─── Config ───────────────────────────────────────────────────────────────────
UPLOAD_DIR   = Path(os.getenv("UPLOAD_DIR", "uploads"))
COOKIE_DIR   = Path("cookies")
ENV_FILE     = Path(".env")
UPLOAD_DIR.mkdir(exist_ok=True)
COOKIE_DIR.mkdir(exist_ok=True)
MAX_FILE_BYTES = int(os.getenv("MAX_FILE_SIZE_MB", 500)) * 1024 * 1024

TIKTOK_ACCESS_TOKEN = os.getenv("TIKTOK_ACCESS_TOKEN", "")
TIKTOK_SESSION_ID   = os.getenv("TIKTOK_SESSION_ID", "")

# ─── In-memory job store ──────────────────────────────────────────────────────
jobs: dict[str, dict] = {}

# ─── FastAPI ──────────────────────────────────────────────────────────────────
app = FastAPI(
    title="TikTok Video Uploader API",
    version="2.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.mount("/static", StaticFiles(directory="static"), name="static")


# ═══════════════════════════════════════════════════════════════════════════════
# SCHEMAS
# ═══════════════════════════════════════════════════════════════════════════════

class UploadResult(BaseModel):
    job_id: str
    status: str
    method: str
    message: str
    data: Optional[dict] = None

class JobStatus(BaseModel):
    job_id: str
    status: Literal["pending", "processing", "success", "failed"]
    method: str
    message: str
    created_at: str
    finished_at: Optional[str] = None
    tiktok_post_id: Optional[str] = None
    tiktok_username: Optional[str] = None
    error: Optional[str] = None


# ═══════════════════════════════════════════════════════════════════════════════
# HELPER — Session & Cookies
# ═══════════════════════════════════════════════════════════════════════════════

def get_chrome_cookies() -> list[dict]:
    """Ambil semua cookies TikTok dari Chrome."""
    try:
        import browser_cookie3
        raw = list(browser_cookie3.chrome(domain_name='.tiktok.com'))
        return [{"name": c.name, "value": c.value, "domain": ".tiktok.com",
                 "path": c.path or "/", "secure": bool(c.secure), "httpOnly": True}
                for c in raw]
    except Exception as e:
        logger.warning(f"Gagal baca Chrome cookies: {e}")
        return []

def get_sessionid_from_chrome() -> str:
    """Ambil sessionid dari Chrome."""
    try:
        import browser_cookie3
        raw = list(browser_cookie3.chrome(domain_name='.tiktok.com'))
        return next((c.value for c in raw if c.name == "sessionid"), "")
    except Exception as e:
        logger.warning(f"Gagal baca sessionid Chrome: {e}")
        return ""

def save_sessionid_to_env(sessionid: str):
    """Simpan sessionid ke .env dan update variabel runtime."""
    global TIKTOK_SESSION_ID
    TIKTOK_SESSION_ID = sessionid
    try:
        content = ENV_FILE.read_text()
        content = re.sub(r'TIKTOK_SESSION_ID=.*', f'TIKTOK_SESSION_ID={sessionid}', content)
        ENV_FILE.write_text(content)
        logger.info(f"sessionid disimpan ke .env: {sessionid[:16]}...")
    except Exception as e:
        logger.error(f"Gagal simpan .env: {e}")

def export_cookies_file() -> Path:
    """Export cookies Chrome ke format Netscape untuk tiktok-uploader."""
    cookie_path = COOKIE_DIR / "tiktok_cookies.txt"
    try:
        import browser_cookie3, time as t
        raw = list(browser_cookie3.chrome(domain_name='.tiktok.com'))
        with open(cookie_path, "w") as f:
            f.write("# Netscape HTTP Cookie File\n")
            for c in raw:
                secure  = "TRUE" if c.secure else "FALSE"
                expires = int(c.expires) if c.expires else int(t.time()) + 86400 * 30
                f.write(f".tiktok.com\tTRUE\t{c.path or '/'}\t{secure}\t{expires}\t{c.name}\t{c.value}\n")
        logger.info(f"Cookie file: {len(raw)} cookies → {cookie_path}")
    except Exception as e:
        logger.error(f"Gagal export cookies: {e}")
    return cookie_path

def make_cookies_from_sessionid(sessionid: str) -> Path:
    """Buat minimal cookies.txt dari sessionid saja."""
    import time as t
    cookie_path = COOKIE_DIR / f"session_{sessionid[:8]}.txt"
    exp = int(t.time()) + 86400 * 180
    with open(cookie_path, "w") as f:
        f.write("# Netscape HTTP Cookie File\n")
        for name in ("sessionid", "sessionid_ss", "sid_tt"):
            f.write(f".tiktok.com\tTRUE\t/\tTRUE\t{exp}\t{name}\t{sessionid}\n")
    return cookie_path


# ═══════════════════════════════════════════════════════════════════════════════
# HELPER — Jobs
# ═══════════════════════════════════════════════════════════════════════════════

async def save_upload(file: UploadFile) -> Path:
    ext  = Path(file.filename).suffix or ".mp4"
    dest = UPLOAD_DIR / f"{uuid.uuid4().hex}{ext}"
    async with aiofiles.open(dest, "wb") as f:
        while chunk := await file.read(1024 * 1024):
            await f.write(chunk)
    return dest

def cleanup(path: Path):
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass

def make_job(method: str) -> str:
    jid = uuid.uuid4().hex
    jobs[jid] = {
        "job_id": jid, "status": "pending", "method": method,
        "message": "Job diantri", "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None, "tiktok_post_id": None, "tiktok_username": None, "error": None,
    }
    return jid

def finish_job(jid: str, success: bool, message: str,
               post_id: str = None, username: str = None, error: str = None):
    j = jobs.get(jid, {})
    j["status"] = "success" if success else "failed"
    j["message"] = message
    j["finished_at"] = datetime.now(timezone.utc).isoformat()
    j["tiktok_post_id"] = post_id
    j["tiktok_username"] = username
    j["error"] = error
    jobs[jid] = j
    level = logging.INFO if success else logging.ERROR
    logger.log(level, "[%s] %s → %s", jid[:8], j["method"], j["status"])


# ═══════════════════════════════════════════════════════════════════════════════
# UPLOADER — Custom Playwright (Paling Andal)
# ═══════════════════════════════════════════════════════════════════════════════

def _custom_playwright_upload(jid: str, video_path: Path, title: str,
                               privacy: str, cookies: list[dict]):
    """
    Upload langsung via Playwright ke TikTok Studio.
    privacy: 'SELF_ONLY' (draft/private) | 'PUBLIC_TO_EVERYONE'
    """
    from playwright.sync_api import sync_playwright

    jobs[jid]["status"] = "processing"
    jobs[jid]["message"] = "Membuka TikTok Studio..."
    username = None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-web-security",
                    "--allow-running-insecure-content",
                ]
            )
            ctx = browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                viewport={"width": 1280, "height": 900},
                locale="en-US",
                timezone_id="Asia/Jakarta",
            )
            # Inject stealth JS
            ctx.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', { get: () => false });
                Object.defineProperty(navigator, 'plugins', { get: () => [1,2,3,4,5] });
                Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
                window.chrome = { runtime: {} };
            """)
            ctx.add_cookies(cookies)
            page = ctx.new_page()

            # ── Ambil username dari home ────────────────────────────────────
            try:
                page.goto("https://www.tiktok.com", wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(2000)
                links = page.query_selector_all('a[href*="/@"]')
                for lnk in links:
                    href = lnk.get_attribute("href") or ""
                    if "/@" in href:
                        cand = href.split("/@")[-1].split("?")[0]
                        if cand and len(cand) > 1:
                            username = cand
                            break
            except Exception:
                pass

            jobs[jid]["message"] = f"Login OK (@{username}). Membuka upload studio..."
            jobs[jid]["tiktok_username"] = username

            # ── Buka creator#/upload (redirect ke tiktokstudio) ─────────────
            # Navigasi via creator#/upload agar halaman load penuh + file input muncul
            page.goto("https://www.tiktok.com/creator#/upload", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(5000)
            logger.info(f"[{jid[:8]}] Upload page URL: {page.url}")

            # ── Cari file input ─────────────────────────────────────────────
            jobs[jid]["message"] = "Mencari input file upload..."
            file_input = None
            creator_frame = None

            # Coba di halaman utama — gunakan state='attached' karena input hidden
            try:
                file_input = page.wait_for_selector("input[type='file']", state="attached", timeout=12000)
                creator_frame = None
                logger.info(f"[{jid[:8]}] File input ditemukan (attached) di halaman utama")
            except Exception:
                pass

            # Fallback: scan semua frames
            if not file_input:
                for frame in page.frames:
                    try:
                        fi = frame.query_selector("input[type='file']")
                        if fi:
                            file_input = fi
                            creator_frame = frame
                            logger.info(f"[{jid[:8]}] File input di frame: {frame.url[:60]}")
                            break
                    except Exception:
                        pass

            if not file_input:
                try:
                    page.screenshot(path=f"logs/fail_{jid[:8]}.png")
                except Exception:
                    pass
                frames_info = [f.url[:60] for f in page.frames]
                raise Exception(f"Input file tidak ditemukan. Frames: {frames_info}")

            # ── Helper: hapus overlay joyride ───────────────────────────────
            def remove_overlays():
                try:
                    page.evaluate("""
                        ['#react-joyride-portal','[data-test-id="overlay"]',
                         '.react-joyride__overlay','[class*="joyride"]'].forEach(sel => {
                            document.querySelectorAll(sel).forEach(el => el.remove());
                        });
                        document.querySelectorAll('[style*="z-index: 10000"],[style*="z-index:10000"]')
                            .forEach(el => el.style.pointerEvents = 'none');
                    """)
                except Exception:
                    pass

            # ── Set file ────────────────────────────────────────────────────
            jobs[jid]["message"] = "Mengupload file video..."
            file_input.set_input_files(str(video_path))
            page.wait_for_timeout(15000)  # Tunggu video diproses TikTok

            # ── Hapus overlay, dismiss popup Got it ─────────────────────────
            remove_overlays()
            try:
                page.evaluate("""
                    document.querySelectorAll('button').forEach(btn => {
                        if(['Got it','OK','Close','×'].includes(btn.textContent.trim())) btn.click();
                    });
                """)
                page.wait_for_timeout(800)
                remove_overlays()
            except Exception:
                pass

            # ── Isi caption via JS ───────────────────────────────────────────
            jobs[jid]["message"] = "Mengisi caption..."
            try:
                page.evaluate(f"""
                    const cap = document.querySelector("div[contenteditable='true']");
                    if (cap) {{
                        cap.focus();
                        // Clear
                        document.execCommand('selectAll', false, null);
                        document.execCommand('delete', false, null);
                        // Type
                        document.execCommand('insertText', false, {repr(title)});
                        cap.dispatchEvent(new Event('input', {{bubbles: true}}));
                    }}
                """)
                logger.info(f"[{jid[:8]}] Caption diset via JS")
            except Exception as e:
                logger.warning(f"[{jid[:8]}] Caption gagal: {e}")

            page.wait_for_timeout(1000)

            # ── Set Privacy (Who can watch) ──────────────────────────────────
            jobs[jid]["message"] = f"Set privacy: {privacy}..."
            if privacy == "SELF_ONLY":
                try:
                    # Klik dropdown "Who can watch"
                    page.evaluate("""
                        const triggers = document.querySelectorAll('[class*="Select__trigger"]');
                        triggers.forEach(t => {
                            if(t.textContent.includes('Everyone') || t.textContent.includes('Friends')
                               || t.textContent.includes('Only me')) {
                                t.click();
                            }
                        });
                    """)
                    page.wait_for_timeout(800)
                    page.evaluate("""
                        document.querySelectorAll('[class*="Select__option"]').forEach(opt => {
                            if(opt.textContent.trim() === 'Only me') opt.click();
                        });
                    """)
                    page.wait_for_timeout(500)
                    logger.info(f"[{jid[:8]}] Privacy diset ke Only me")
                except Exception as e:
                    logger.warning(f"[{jid[:8]}] Privacy gagal: {e}")

            page.wait_for_timeout(800)
            remove_overlays()

            # ── Klik Post via JS ─────────────────────────────────────────────
            jobs[jid]["message"] = "Klik tombol Post..."
            posted = page.evaluate("""
                let found = false;
                document.querySelectorAll('button').forEach(btn => {
                    if(btn.textContent.trim() === 'Post' && !found) {
                        btn.click();
                        found = true;
                    }
                });
                found;
            """)
            if not posted:
                # Fallback ke tombol Upload
                posted = page.evaluate("""
                    let found = false;
                    document.querySelectorAll('button').forEach(btn => {
                        const t = btn.textContent.trim();
                        if(['Upload','Publish','Submit'].includes(t) && !found) {
                            btn.click();
                            found = true;
                        }
                    });
                    found;
                """)
            if not posted:
                raise Exception("Tombol Post tidak ditemukan")

            page.wait_for_timeout(6000)
            jobs[jid]["message"] = "Video berhasil diposting!"

            # Screenshot konfirmasi
            try:
                page.screenshot(path=f"logs/upload_{jid[:8]}.png", timeout=10000)
            except Exception:
                pass

            browser.close()

        finish_job(jid, True,
                   f"✅ Upload BERHASIL ke @{username} | Privacy: {privacy}",
                   username=username)
        cleanup(video_path)

    except Exception as exc:
        finish_job(jid, False, f"Upload gagal: {exc}", error=str(exc), username=username)
        cleanup(video_path)


# ═══════════════════════════════════════════════════════════════════════════════
# UPLOADER — tiktok-uploader library (fallback)
# ═══════════════════════════════════════════════════════════════════════════════

def _library_upload(jid: str, video_path: Path, title: str, cookie_path: Path):
    jobs[jid]["status"] = "processing"
    jobs[jid]["message"] = "Upload via tiktok-uploader library..."
    try:
        from tiktok_uploader.upload import upload_video
        upload_video(
            filename=str(video_path),
            description=title,
            cookies=str(cookie_path),
            headless=True,
            browser="chrome",
        )
        finish_job(jid, True, "✅ Upload berhasil via library")
        cleanup(video_path)
    except Exception as exc:
        finish_job(jid, False, f"Library upload gagal: {exc}", error=str(exc))
        cleanup(video_path)


# ═══════════════════════════════════════════════════════════════════════════════
# UPLOADER — Official API v2
# ═══════════════════════════════════════════════════════════════════════════════

TIKTOK_API_BASE = "https://open.tiktokapis.com/v2"
CHUNK_SIZE = 10 * 1024 * 1024

async def _official_api_upload(jid, video_path, title, privacy, access_token, post_mode):
    jobs[jid]["status"] = "processing"
    jobs[jid]["message"] = "Init upload via Official API..."
    file_size = video_path.stat().st_size
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json; charset=UTF-8"}
    init_url = (f"{TIKTOK_API_BASE}/post/publish/video/init/" if post_mode == "direct"
                else f"{TIKTOK_API_BASE}/post/publish/inbox/video/init/")
    init_payload = {
        "post_info": {"title": title[:2200], "privacy_level": privacy,
                      "disable_duet": False, "disable_comment": False, "disable_stitch": False},
        "source_info": {"source": "FILE_UPLOAD", "video_size": file_size,
                        "chunk_size": CHUNK_SIZE,
                        "total_chunk_count": max(1, (file_size + CHUNK_SIZE - 1) // CHUNK_SIZE)},
    }
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(init_url, json=init_payload, headers=headers)
    if resp.status_code != 200:
        finish_job(jid, False, f"Init gagal: {resp.text}", error=resp.text)
        return
    data = resp.json().get("data", {})
    publish_id = data.get("publish_id", "")
    upload_url = data.get("upload_url", "")
    if not publish_id or not upload_url:
        finish_job(jid, False, "publish_id/upload_url kosong", error=str(data))
        return
    async with httpx.AsyncClient(timeout=300) as client:
        async with aiofiles.open(video_path, "rb") as f:
            offset = 0
            while True:
                chunk = await f.read(CHUNK_SIZE)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                put_resp = await client.put(upload_url, content=chunk, headers={
                    "Content-Range": f"bytes {offset}-{end}/{file_size}",
                    "Content-Length": str(len(chunk)), "Content-Type": "video/mp4"})
                if put_resp.status_code not in (200, 206):
                    finish_job(jid, False, f"Chunk gagal: {put_resp.text}", error=put_resp.text)
                    return
                offset += len(chunk)
    for _ in range(20):
        await asyncio.sleep(5)
        async with httpx.AsyncClient(timeout=30) as client:
            sr = await client.post(f"{TIKTOK_API_BASE}/post/publish/status/fetch/",
                                   json={"publish_id": publish_id}, headers=headers)
        sd = sr.json().get("data", {})
        pstatus = sd.get("status", "")
        jobs[jid]["message"] = f"Status: {pstatus}"
        if pstatus == "PUBLISH_COMPLETE":
            finish_job(jid, True, "✅ Posted via Official API!", post_id=publish_id)
            cleanup(video_path)
            return
        if pstatus in ("FAILED", "PUBLISH_FAILED"):
            finish_job(jid, False, f"Publish gagal: {sd.get('fail_reason')}", error=str(sd))
            cleanup(video_path)
            return
    finish_job(jid, False, "Timeout status publish", error="timeout")
    cleanup(video_path)


# ═══════════════════════════════════════════════════════════════════════════════
# ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    html = Path("static/index.html")
    return HTMLResponse(html.read_text(encoding="utf-8") if html.exists() else
                        "<h1>TikTok Uploader</h1><a href='/docs'>API Docs</a>")

@app.get("/health")
async def health():
    sid = get_sessionid_from_chrome()
    return {"status": "ok", "jobs_total": len(jobs),
            "sessionid_from_chrome": sid[:16] + "..." if sid else "not found"}

# ── Session Management ─────────────────────────────────────────────────────────

@app.post("/api/session/refresh", tags=["Session"])
async def refresh_session():
    """Auto-ambil sessionid terbaru dari Chrome dan update .env."""
    sid = get_sessionid_from_chrome()
    if not sid:
        raise HTTPException(400, "Tidak bisa baca cookies Chrome. Pastikan Chrome sudah dibuka dan login ke TikTok.")
    save_sessionid_to_env(sid)
    cookie_path = export_cookies_file()
    return {
        "status": "ok",
        "sessionid": sid[:16] + "...",
        "full_sessionid": sid,
        "cookie_file": str(cookie_path),
        "message": "sessionid berhasil diperbarui dari Chrome"
    }

@app.get("/api/session/info", tags=["Session"])
async def session_info():
    """Info session & cookies aktif."""
    sid_chrome = get_sessionid_from_chrome()
    sid_env    = TIKTOK_SESSION_ID
    cookies    = get_chrome_cookies()
    return {
        "sessionid_env":    sid_env[:16] + "..." if sid_env else "",
        "sessionid_chrome": sid_chrome[:16] + "..." if sid_chrome else "",
        "match":            sid_env == sid_chrome,
        "chrome_cookies_count": len(cookies),
        "cookie_file_exists": (COOKIE_DIR / "tiktok_cookies.txt").exists(),
    }

# ── Upload — Method 1: Custom Playwright ──────────────────────────────────────

@app.post("/api/upload/playwright", response_model=UploadResult, tags=["Upload"])
async def upload_playwright(
    background_tasks: BackgroundTasks,
    video: UploadFile     = File(...),
    title: str            = Form(...),
    sessionid: str        = Form("", description="sessionid TikTok (kosong = ambil dari Chrome otomatis)"),
    privacy: str          = Form("SELF_ONLY", description="PUBLIC_TO_EVERYONE | SELF_ONLY"),
):
    """
    **Method 1 — Custom Playwright Upload** (Paling andal)

    - Auto-ambil cookies dari Chrome jika sessionid kosong
    - Support privacy: PUBLIC (langsung tayang) atau SELF_ONLY (draft/private)
    - Handle iframe, caption, post button otomatis
    """
    # Auto-refresh cookies dari Chrome
    cookies = get_chrome_cookies()
    if not cookies:
        sid = sessionid.strip() or TIKTOK_SESSION_ID
        if not sid:
            raise HTTPException(400, "sessionid diperlukan atau pastikan Chrome sudah login TikTok")
        cookies = [{"name": "sessionid", "value": sid, "domain": ".tiktok.com", "path": "/",
                    "secure": True, "httpOnly": True},
                   {"name": "sessionid_ss", "value": sid, "domain": ".tiktok.com", "path": "/",
                    "secure": True, "httpOnly": True}]
    # Jika sessionid diisi manual, inject sebagai override
    if sessionid.strip():
        for c in cookies:
            if c["name"] in ("sessionid", "sessionid_ss", "sid_tt"):
                c["value"] = sessionid.strip()

    video_path = await save_upload(video)
    jid = make_job("custom_playwright")

    loop = asyncio.get_event_loop()
    background_tasks.add_task(
        lambda: loop.run_in_executor(
            None,
            _custom_playwright_upload,
            jid, video_path, title, privacy, cookies
        )
    )
    return UploadResult(job_id=jid, status="pending", method="custom_playwright",
                        message="Job dijadwalkan. Pantau: GET /api/jobs/{job_id}")

# ── Upload — Method 2: tiktok-uploader library ────────────────────────────────

@app.post("/api/upload/library", response_model=UploadResult, tags=["Upload"])
async def upload_library(
    background_tasks: BackgroundTasks,
    video: UploadFile = File(...),
    title: str        = Form(...),
    sessionid: str    = Form("", description="sessionid (kosong = ambil Chrome otomatis)"),
):
    """
    **Method 2 — tiktok-uploader library**

    Menggunakan library github.com/wkaisertexas/tiktok-uploader
    """
    sid = sessionid.strip() or get_sessionid_from_chrome() or TIKTOK_SESSION_ID
    if not sid:
        raise HTTPException(400, "sessionid diperlukan")

    # Export cookie file
    cookie_path = export_cookies_file()
    if not (COOKIE_DIR / "tiktok_cookies.txt").exists() or not get_chrome_cookies():
        cookie_path = make_cookies_from_sessionid(sid)

    video_path = await save_upload(video)
    jid = make_job("tiktok_uploader_library")
    background_tasks.add_task(_library_upload, jid, video_path, title, cookie_path)
    return UploadResult(job_id=jid, status="pending", method="tiktok_uploader_library",
                        message="Job dijadwalkan. Pantau: GET /api/jobs/{job_id}")

# ── Upload — Method 3: Official API ───────────────────────────────────────────

@app.post("/api/upload/official", response_model=UploadResult, tags=["Upload"])
async def upload_official(
    background_tasks: BackgroundTasks,
    video: UploadFile = File(...),
    title: str        = Form(...),
    privacy: str      = Form("SELF_ONLY"),
    post_mode: str    = Form("direct"),
    access_token: str = Form(""),
):
    """**Method 3 — Official TikTok Content Posting API v2**"""
    token = access_token.strip() or TIKTOK_ACCESS_TOKEN
    if not token:
        raise HTTPException(400, "access_token diperlukan")
    video_path = await save_upload(video)
    jid = make_job("official_api")
    background_tasks.add_task(_official_api_upload, jid, video_path, title, privacy, token, post_mode)
    return UploadResult(job_id=jid, status="pending", method="official_api",
                        message="Job dijadwalkan. Pantau: GET /api/jobs/{job_id}")

# ── Jobs ──────────────────────────────────────────────────────────────────────

@app.get("/api/jobs/{job_id}", response_model=JobStatus, tags=["Jobs"])
async def get_job(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, f"Job '{job_id}' tidak ditemukan")
    return JobStatus(**job)

@app.get("/api/jobs", tags=["Jobs"])
async def list_jobs(limit: int = 20):
    sorted_jobs = sorted(jobs.values(), key=lambda j: j["created_at"], reverse=True)
    return {"total": len(jobs), "jobs": sorted_jobs[:limit]}

@app.delete("/api/jobs/{job_id}", tags=["Jobs"])
async def delete_job(job_id: str):
    if job_id not in jobs:
        raise HTTPException(404, "Job tidak ditemukan")
    del jobs[job_id]
    return {"message": f"Job {job_id} dihapus"}

# ── Info ──────────────────────────────────────────────────────────────────────

@app.get("/api/info", tags=["Info"])
async def info():
    sid = get_sessionid_from_chrome()
    return {
        "app": "TikTok Video Uploader API", "version": "2.0.0",
        "session": {
            "sessionid_active": sid[:20] + "..." if sid else "tidak ditemukan",
            "configured": bool(sid),
        },
        "methods": {
            "1_playwright": {"endpoint": "POST /api/upload/playwright",
                             "description": "Custom Playwright — paling andal, support public/draft"},
            "2_library":    {"endpoint": "POST /api/upload/library",
                             "description": "tiktok-uploader library"},
            "3_official":   {"endpoint": "POST /api/upload/official",
                             "description": "Official TikTok Content Posting API v2"},
        },
        "session_endpoints": {
            "refresh": "POST /api/session/refresh — auto-ambil sessionid dari Chrome",
            "info":    "GET /api/session/info",
        },
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host=os.getenv("APP_HOST", "0.0.0.0"),
                port=int(os.getenv("APP_PORT", 8000)), reload=True)
