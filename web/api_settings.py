"""
API Settings Routes for Clip Farm Studio
Handles hardware profiler stats, config loading/saving, and 2-profile switching
between India Gaming and Global Clips.
"""

import sys
import asyncio
import subprocess
from typing import Optional
from pathlib import Path
import threading
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, UploadFile, File, Form

BASE_DIR = Path(__file__).resolve().parent.parent
_ig_login_lock = threading.Lock()

from web.state import ConfigUpdateRequest, ProfileSwitchRequest, ProfileUpdateRequest
from core.config_manager import load_studio_config, save_studio_config
from core.hardware import get_hardware_profile, probe_hardware
from core.scheduler import recalculate_schedule_state
from core.ig_native_scheduler import (
    open_ig_login_session,
    open_meta_login_session,
    is_session_configured,
    is_ig_session_authenticated,
    is_running_on_interactive_desktop,
    get_ig_activity_stats,
    check_graph_api_valid,
    get_session_dir,
    cleanup_stale_session_locks
)
from core.ig_publisher import get_graph_token_diagnostics

router = APIRouter()


@router.get("/api/hardware")
def get_hardware_endpoint():
    """Retrieve auto-detected hardware profile, GPU, VRAM, and active encoders."""
    return get_hardware_profile()


@router.get("/api/config")
def get_config_endpoint():
    """Retrieve persisted studio settings from config.json."""
    return load_studio_config()


@router.post("/api/config")
def update_config_endpoint(req: ConfigUpdateRequest):
    """Update and persist studio settings to config.json."""
    updates = {k: v for k, v in req.dict().items() if v is not None}
    return save_studio_config(updates)


@router.post("/api/profile/switch")
def api_switch_profile(req: ProfileSwitchRequest):
    """
    Switch active account profile ('india_gaming' | 'global_general').
    Syncs mode, language, schedule preset, and invalidates hw profile.
    """
    cfg = load_studio_config()
    target_prof = req.profile.strip().lower()
    profiles = cfg.get("profiles", {})
    if target_prof not in profiles:
        raise HTTPException(status_code=400, detail=f"Profile '{target_prof}' not found.")

    save_studio_config({"active_profile": target_prof})

    try:
        recalculate_schedule_state(profile=target_prof)
    except Exception:
        pass

    try:
        new_hw = probe_hardware()
    except Exception:
        new_hw = {}

    refreshed_cfg = load_studio_config()
    return {
        "success": True,
        "active_profile": target_prof,
        "profile_data": refreshed_cfg.get("profiles", {}).get(target_prof, {}),
        "config": refreshed_cfg,
        "hw_profile": new_hw
    }


@router.post("/api/profile/update")
def api_update_profile(req: ProfileUpdateRequest):
    """
    Update active profile settings (watermark_handle, default_hashtags, etc.).
    """
    cfg = load_studio_config()
    target_prof = (req.profile or cfg.get("active_profile") or "india_gaming").strip().lower()
    profiles = cfg.get("profiles", {})
    if target_prof not in profiles:
        raise HTTPException(status_code=400, detail=f"Profile '{target_prof}' not found.")

    p = profiles[target_prof]
    if req.watermark_handle is not None:
        raw_h = req.watermark_handle.strip()
        if raw_h and not raw_h.startswith("@"):
            raw_h = f"@{raw_h}"
        p["watermark_handle"] = raw_h
    if req.burn_handle is not None:
        p["burn_handle"] = bool(req.burn_handle)
        cfg["burn_handle"] = bool(req.burn_handle)
    if req.default_hashtags is not None:
        tags = []
        for raw_tag in req.default_hashtags:
            for item in raw_tag.replace(",", " ").split():
                item = item.strip()
                if item:
                    tags.append(item if item.startswith("#") else f"#{item}")
        p["default_hashtags"] = tags
    if req.default_mode is not None:
        p["default_mode"] = req.default_mode
    if req.language_mode is not None:
        p["language_mode"] = req.language_mode
    if req.schedule_preset is not None:
        p["schedule_preset"] = req.schedule_preset
    if req.pacing is not None:
        p["pacing"] = req.pacing

    # Instagram settings
    if "instagram" not in p or not isinstance(p["instagram"], dict):
        p["instagram"] = {
            "enabled": False,
            "ig_user_id": "",
            "access_token": "",
            "auto_schedule_on_render": False
        }
    if req.instagram is not None and isinstance(req.instagram, dict):
        p["instagram"].update(req.instagram)
    if req.ig_user_id is not None:
        p["instagram"]["ig_user_id"] = str(req.ig_user_id).strip()
    if req.ig_access_token is not None:
        p["instagram"]["access_token"] = str(req.ig_access_token).strip()
    if req.ig_enabled is not None:
        p["instagram"]["enabled"] = bool(req.ig_enabled)
    if req.ig_auto_schedule is not None:
        p["instagram"]["auto_schedule_on_render"] = bool(req.ig_auto_schedule)

    if "youtube" not in p or not isinstance(p["youtube"], dict):
        p["youtube"] = {"enabled": False, "privacy_status": "public", "auto_publish": False, "connected": False}
    if req.youtube is not None and isinstance(req.youtube, dict):
        p["youtube"].update(req.youtube)

    profiles[target_prof] = p
    save_studio_config({
        "profiles": profiles,
        "burn_handle": cfg.get("burn_handle", True)
    })
    refreshed_cfg = load_studio_config()
    return {
        "success": True,
        "profile": target_prof,
        "profile_data": refreshed_cfg.get("profiles", {}).get(target_prof, {}),
        "config": refreshed_cfg
    }


class IgBrowserLoginRequest(BaseModel):
    profile: Optional[str] = None


@router.get("/api/profile/ig-browser-status")
def api_get_ig_browser_status(profile: Optional[str] = None):
    """Check if Instagram persistent browser session AND Graph API credentials are valid."""
    cfg = load_studio_config()
    target_prof = (profile or cfg.get("active_profile") or "india_gaming").strip().lower()
    playwright_auth = is_ig_session_authenticated(target_prof)
    graph_diag = get_graph_token_diagnostics(target_prof)
    activity_stats = get_ig_activity_stats(target_prof)
    return {
        "success": True,
        "profile": target_prof,
        "connected": playwright_auth,
        "playwright_authenticated": playwright_auth,
        "graph_authenticated": bool(graph_diag.get("valid", False)),
        "graph_diagnostics": graph_diag,
        "activity_stats": activity_stats,
        "session_dir": str(get_session_dir(target_prof).resolve())
    }


@router.post("/api/profile/ig-browser-login")
def api_start_ig_browser_login(req: Optional[IgBrowserLoginRequest] = None):
    """Launch visible Chrome/Chromium window to instagram.com/accounts/login for one-time login."""
    cfg = load_studio_config()
    target_prof = (req.profile if req and req.profile else cfg.get("active_profile") or "global_general").strip().lower()

    interactive, desk_name = is_running_on_interactive_desktop()
    if not interactive:
        return {
            "success": False,
            "detail": (
                f"Dashboard server is running inside an isolated background desktop ('{desk_name}'), "
                "so browser windows cannot appear on your screen. Please double-click login_instagram.bat "
                "directly in your ClipFarm folder (or restart the dashboard using start_farm.bat)."
            ),
            "desktop": desk_name,
            "profile": target_prof,
            "bat_path": "login_instagram.bat",
            "connected": is_ig_session_authenticated(target_prof)
        }

    with _ig_login_lock:
        s_dir = get_session_dir(target_prof)
        cleanup_stale_session_locks(s_dir)
        t = threading.Thread(target=open_ig_login_session, args=(target_prof,), daemon=True)
        t.start()

    return {
        "success": True,
        "message": f"Opening Instagram login window for '{target_prof}'. Complete login in the opened Chrome window and close it when done.",
        "opened_url": "https://www.instagram.com/accounts/login/",
        "profile": target_prof,
        "bat_path": "login_instagram.bat",
        "connected": is_ig_session_authenticated(target_prof)
    }


class IgBrowserStatusRequest(BaseModel):
    profile: Optional[str] = None
    connected: bool = True


@router.post("/api/profile/ig-browser-status")
def api_set_ig_browser_status(req: IgBrowserStatusRequest):
    """Set or toggle Meta Business Suite browser connected status."""
    cfg = load_studio_config()
    target_prof = (req.profile or cfg.get("active_profile") or "india_gaming").strip().lower()
    profiles = cfg.get("profiles", {})
    if target_prof not in profiles:
        profiles[target_prof] = {}
    if "instagram" not in profiles[target_prof] or not isinstance(profiles[target_prof]["instagram"], dict):
        profiles[target_prof]["instagram"] = {}
    profiles[target_prof]["instagram"]["browser_connected"] = bool(req.connected)
    save_studio_config(cfg)
    return {
        "success": True,
        "profile": target_prof,
        "connected": bool(req.connected)
    }


@router.get("/api/youtube/status")
def api_get_youtube_status(profile: Optional[str] = None):
    """Get YouTube OAuth client_secrets & channel authentication status."""
    from core.yt_publisher import get_youtube_status
    return {"success": True, **get_youtube_status(profile)}


@router.post("/api/youtube/secrets")
async def api_upload_youtube_secrets(
    file: UploadFile = File(...),
    profile: Optional[str] = Form(None),
):
    """Upload Google Cloud Desktop OAuth client_secrets.json for YouTube Shorts."""
    from core.yt_publisher import save_yt_client_secrets_json, get_youtube_status
    try:
        raw = await file.read()
        target_p = save_yt_client_secrets_json(raw, profile_key=profile)
        return {"success": True, "path": str(target_p), **get_youtube_status(profile)}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/youtube/auth")
async def api_start_youtube_oauth(req: Optional[IgBrowserLoginRequest] = None):
    """Start local Desktop OAuth2 consent flow to connect YouTube channel."""
    from core.yt_publisher import authenticate_youtube_oauth
    cfg = load_studio_config()
    target_prof = (req.profile if req and req.profile else cfg.get("active_profile") or "global_general").strip().lower()
    try:
        status = await asyncio.to_thread(authenticate_youtube_oauth, target_prof, 180)
        return {"success": True, **status}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/assets/status")
def api_assets_status():
    """Inventory retention assets across music/, gaming_audio/, gameplay_bg/, broll/, and sfx/."""
    from core.trending_audio import list_all_audio_assets
    return {"success": True, **list_all_audio_assets()}


@router.post("/api/assets/upload")
async def api_upload_asset_file(
    category: str = Form(...),
    file: UploadFile = File(...),
):
    """Upload a background music, gaming audio, gameplay loop, broll, or sfx file directly from Studio UI."""
    cat_map = {
        "music": BASE_DIR / "assets" / "music",
        "gaming_audio": BASE_DIR / "assets" / "gaming_audio",
        "gameplay_bg": BASE_DIR / "gameplay_bg",
        "broll": BASE_DIR / "assets" / "broll",
        "sfx": BASE_DIR / "assets" / "sfx",
    }
    dest_dir = cat_map.get(category.strip().lower())
    if not dest_dir:
        raise HTTPException(status_code=400, detail=f"Invalid asset category '{category}'.")
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(file.filename or "asset.bin").name
    if not safe_name or safe_name.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid filename.")
    dest_path = dest_dir / safe_name
    content = await file.read()
    dest_path.write_bytes(content)

    from core.trending_audio import list_all_audio_assets
    return {"success": True, "filename": safe_name, "category": category, **list_all_audio_assets()}


@router.post("/api/storage/clean-caches")
def api_clean_browser_caches():
    """Reclaim heavy Chromium cache & ML packs from work/ig_session_* without removing login cookies."""
    from core.storage import clean_browser_caches
    return {"success": True, **clean_browser_caches()}

