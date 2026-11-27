"""
ClipFarm Studio Dashboard
Modular FastAPI Server mounting web/ routers and serving web/templates/index.html.
"""

import os
import sys
import time
import asyncio
import webbrowser
from pathlib import Path
from contextlib import asynccontextmanager

# Silence Windows asyncio proactor pipe reset error [WinError 10054]
if sys.platform == "win32":
    try:
        import asyncio.proactor_events
        _orig_call_connection_lost = asyncio.proactor_events._ProactorBasePipeTransport._call_connection_lost

        def _patched_call_connection_lost(self, exc):
            try:
                _orig_call_connection_lost(self, exc)
            except (ConnectionResetError, OSError):
                pass

        asyncio.proactor_events._ProactorBasePipeTransport._call_connection_lost = _patched_call_connection_lost
    except Exception:
        pass

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
import uvicorn

from web.state import OUTPUT_DIR, ingest_manager
from web.api_ingest import router as ingest_router
from web.api_batches import router as batches_router
from web.api_settings import router as settings_router
from web.api_reposts import router as reposts_router
from core.config_manager import load_studio_config, save_studio_config
from core.hardware import get_hardware_profile
from core.ig_publisher import run_ig_scheduler_loop

# Backward-compatibility aliases
load_config = load_studio_config
save_config = save_studio_config

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "web" / "templates"
INDEX_HTML = TEMPLATES_DIR / "index.html"


async def _run_maintenance_loop():
    """Optional background maintenance: watchlist auto-polling & auto-pruning of aged posted batches."""
    last_watchlist_ts = 0.0
    last_prune_ts = 0.0
    while True:
        try:
            cfg = load_studio_config()
            now = time.time()
            poll_hours = max(1, int(cfg.get("watchlist_poll_hours", 6) or 6))
            if cfg.get("auto_poll_watchlist") and (now - last_watchlist_ts) >= poll_hours * 3600:
                last_watchlist_ts = now
                from core.watch_channels import check_channels_for_suggestions
                print("[MAINT] Running scheduled watchlist suggestion check...", flush=True)
                await asyncio.to_thread(check_channels_for_suggestions)

            prune_days = int(cfg.get("auto_prune_posted_days", 0) or 0)
            if prune_days > 0 and (now - last_prune_ts) >= 86400:
                last_prune_ts = now
                from core.storage import prune_posted_batches
                res = await asyncio.to_thread(prune_posted_batches, prune_days)
                if res.get("deleted_batches"):
                    print(f"[MAINT] Auto-pruned {len(res['deleted_batches'])} old posted batch(es): freed {res['formatted_freed']}", flush=True)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[MAINT] Maintenance loop warning: {e}", flush=True)
        await asyncio.sleep(300)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle manager for ClipFarm Creator Studio."""
    scheduler_task = asyncio.create_task(run_ig_scheduler_loop(interval_sec=30))
    maint_task = asyncio.create_task(_run_maintenance_loop())
    try:
        yield
    finally:
        for t in (scheduler_task, maint_task):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass


app = FastAPI(title="ClipFarm Creator Studio", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=str(OUTPUT_DIR)), name="media")

REPOST_STAGING_DIR = BASE_DIR / "work" / "repost_staging"
REPOST_STAGING_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/staging_media", StaticFiles(directory=str(REPOST_STAGING_DIR)), name="staging_media")

app.include_router(ingest_router)
app.include_router(batches_router)
app.include_router(settings_router)
app.include_router(reposts_router)


@app.get("/", response_class=HTMLResponse)
def index_page():
    """Serve Creator Studio single-page application."""
    if INDEX_HTML.exists():
        return HTMLResponse(content=INDEX_HTML.read_text(encoding="utf-8"))
    return HTMLResponse(content="<h1>ClipFarm Studio UI template not found</h1>", status_code=500)


def main():
    port = 8000
    host = "127.0.0.1"
    url = f"http://{host}:{port}"
    print(f"\n========================================================")
    print(f"[*] CLIPFARM CREATOR STUDIO DASHBOARD")
    print(f"[*] Starting local web server at: {url}")
    try:
        hw = get_hardware_profile()
        print(f"[*] Hardware Profile: {hw.get('badge_text', 'Auto')} ({hw.get('whisper_model')} / {hw.get('encoder')})")
    except Exception:
        print(f"[*] GPU Acceleration: NVIDIA GTX 1650 (h264_nvenc)")
    print(f"========================================================\n")

    def open_browser():
        import urllib.request
        check_url = f"http://{host}:{port}/api/config"
        # Wait until server is fully initialized, listening, and responding with 200 OK
        for _ in range(60):
            try:
                req = urllib.request.Request(check_url, headers={"User-Agent": "ClipFarm-HealthCheck"})
                with urllib.request.urlopen(req, timeout=1.0) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.5)

        try:
            webbrowser.open(url)
        except Exception:
            pass

    import threading
    threading.Thread(target=open_browser, daemon=True).start()

    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
