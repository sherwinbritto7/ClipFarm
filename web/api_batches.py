"""
API Batches and Clips Routes for Clip Farm Studio
Handles batch listing, clip status toggling, IST schedule recalculation,
single-clip re-rendering, cover thumbnail export, file clipboard copying, and safe batch deletion.
"""

import os
import sys
import re
import json
import time
import subprocess
import asyncio
import threading
from pathlib import Path
from typing import Optional, Dict, Any

from fastapi import APIRouter, HTTPException, File, UploadFile, Form
from fastapi.responses import FileResponse
from pydantic import BaseModel

from web.state import (
    OUTPUT_DIR,
    WORK_DIR,
    get_source_storage_info,
    delete_source_storage,
    get_batch_data,
    set_schedule_progress,
    get_schedule_progress,
    PostStatusRequest,
    AutoPublishRequest,
    RecalculateScheduleRequest,
    UpdateClipScheduleRequest,
    CreditUpdateRequest,
    ReRenderRequest,
    ingest_manager
)
from core.scheduler import (
    calculate_schedule_slots,
    format_schedule_display,
    generate_post_ready_sheet,
    recalculate_schedule_state
)
from core.storage import delete_batch, delete_all_posted_batches
from core.config_manager import load_studio_config, save_studio_config
from core.captions import snap_clip_boundaries, build_ass_subtitles
from core.smart_crop import render_smart_vertical_crop, export_peak_expression_cover
from core.ig_publisher import (
    save_custom_thumbnail,
    publish_reel_to_instagram,
    parse_scheduled_datetime,
    sync_scheduled_posts_state
)
from core.ig_native_scheduler import (
    schedule_reel_on_instagram,
    reschedule_reel_on_instagram,
    delete_scheduled_reel_on_instagram,
    delete_published_reel_on_instagram,
    delete_reel_from_instagram,
    is_session_configured,
    is_playwright_authenticated,
    check_graph_api_valid,
    SCREENSHOT_PATH
)

router = APIRouter()


class ClipSchedulePayload(BaseModel):
    batch: str
    clip_id: str
    scheduled_ist: Optional[str] = None
    caption: Optional[str] = None


class ClipUnschedulePayload(BaseModel):
    batch: str
    clip_id: str


class ClipPublishNowPayload(BaseModel):
    batch: str
    clip_id: str
    caption: Optional[str] = None


def find_clip_file_in_batch(batch_dir: Path, clip_id_or_slug: str) -> Optional[Path]:
    """Finds clip MP4 file in batch matching id, slug, or filename."""
    ident = str(clip_id_or_slug).strip().lower()
    for f in batch_dir.glob("*.mp4"):
        if f.name.lower() == ident:
            return f
        if f.stem.lower() == ident:
            return f
        parts = f.stem.lower().split("_", 1)
        if parts[0] == ident:
            return f
        if len(parts) > 1 and parts[1] == ident:
            return f
        if ident in f.stem.lower():
            return f
    return None


@router.get("/api/storage/sources")
def get_storage_sources():
    """Get size and list of raw source files in work/ and input/."""
    return get_source_storage_info()


@router.delete("/api/storage/sources")
def delete_storage_sources(include_input: bool = False):
    """Safely delete raw source video files to reclaim disk space."""
    res = delete_source_storage(include_input=include_input)
    if res["freed_bytes"] > 0:
        ingest_manager._log(f"[CLEAN] Freed {res['formatted_freed']} of source video storage.")
    return res


@router.get("/api/batches")
def list_batches(profile: Optional[str] = None):
    """List all timestamped output batch directories sorted newest-first, optionally filtered by profile."""
    try:
        sync_scheduled_posts_state()
    except Exception as se:
        print(f"[BATCHES] Sync scheduled state note: {se}", flush=True)

    if not OUTPUT_DIR.exists():
        return {"batches": []}
    batch_dirs = [d for d in OUTPUT_DIR.iterdir() if d.is_dir() and (d.name.startswith("run_") or d.name.startswith("live_"))]
    batch_dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)

    batches = []
    for d in batch_dirs:
        b_data = get_batch_data(d.name)
        if b_data and b_data["clips_count"] > 0:
            if not profile or profile.lower() == "all" or b_data.get("profile") == profile:
                batches.append(b_data)

    return {"batches": batches}


@router.post("/api/batches/{batch}/open-folder")
def open_batch_folder(batch: str):
    """Open batch directory in Windows Explorer."""
    batch_dir = OUTPUT_DIR / batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail="Batch folder not found")
    try:
        subprocess.Popen(["explorer.exe", str(batch_dir.resolve())])
        return {"success": True, "message": f"Opened {batch} in Windows Explorer"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/batches/{batch}/credit")
def update_batch_credit_endpoint(batch: str, req: CreditUpdateRequest):
    """
    Update creator credit handle/name for a batch.
    Persists to status.json, updates POST_READY.md captions, and returns updated batch data.
    """
    batch_dir = OUTPUT_DIR / batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail="Batch folder not found")

    status_file = batch_dir / "status.json"
    status_data = {}
    if status_file.exists():
        try:
            with open(status_file, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            pass

    cur_credit = status_data.get("_credit", {})
    raw_handle = (req.handle or "").strip()
    if raw_handle and not raw_handle.startswith("@"):
        raw_handle = f"@{raw_handle}"

    name = req.name if req.name is not None else cur_credit.get("name", "")
    if not name and raw_handle:
        name = raw_handle.lstrip("@")

    updated_credit = {
        "name": name,
        "handle": raw_handle,
        "source_title": cur_credit.get("source_title", ""),
        "source_url": cur_credit.get("source_url", "")
    }
    status_data["_credit"] = updated_credit

    try:
        with open(status_file, "w", encoding="utf-8") as sf:
            json.dump(status_data, sf, indent=2)
    except Exception as e:
        print(f"[!] Warning saving {status_file}: {e}")

    b_data = get_batch_data(batch)
    if b_data and b_data.get("clips"):
        try:
            exp_clips = []
            for c in b_data["clips"]:
                exp_clips.append({
                    "filename": c["filename"],
                    "slug": c["slug"],
                    "virality_score": c["virality_score"],
                    "duration": c["duration"],
                    "yt_title": c["yt_title"],
                    "caption_title": c.get("reels_caption") or c["slug"],
                    "pinned_comment": c.get("pinned_comment", ""),
                    "schedule_display": c.get("schedule_display", ""),
                    "scheduled_at": c.get("scheduled_at", "")
                })
            generate_post_ready_sheet(exp_clips, batch_dir, pacing="2/day", credit=updated_credit)
        except Exception as e:
            print(f"[!] Warning updating POST_READY.md: {e}", flush=True)

    return get_batch_data(batch)


@router.post("/api/clips/{batch}/{clip_slug}/mark-posted")
def mark_posted_status(batch: str, clip_slug: str, req: PostStatusRequest):
    """Toggle or set posted status for a clip in status.json."""
    batch_dir = OUTPUT_DIR / batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail="Batch folder not found")

    target_file = None
    for f in batch_dir.glob("*.mp4"):
        if clip_slug in f.stem:
            target_file = f
            break
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip matching '{clip_slug}' not found")

    status_path = batch_dir / "status.json"
    status_data = {}
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            pass

    curr = status_data.get(target_file.name, {}).get("posted", False)
    new_posted = req.posted if req.posted is not None else (not curr)

    if target_file.name not in status_data:
        status_data[target_file.name] = {}
    status_data[target_file.name]["posted"] = new_posted
    status_data[target_file.name]["posted_at"] = time.strftime("%Y-%m-%d %H:%M:%S") if new_posted else None

    with open(status_path, "w", encoding="utf-8") as sf:
        json.dump(status_data, sf, indent=2)

    return {"success": True, "filename": target_file.name, "posted": new_posted}


@router.post("/api/clips/{batch}/{clip_slug}/auto-publish")
def toggle_auto_publish(batch: str, clip_slug: str, req: Optional[AutoPublishRequest] = None):
    """Toggle or set auto_publish flag for an unposted clip in status.json."""
    batch_dir = OUTPUT_DIR / batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail="Batch folder not found")

    target_file = None
    for f in batch_dir.glob("*.mp4"):
        if clip_slug in f.stem:
            target_file = f
            break
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip matching '{clip_slug}' not found")

    status_path = batch_dir / "status.json"
    status_data = {}
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            pass

    curr = status_data.get(target_file.name, {}).get("auto_publish", False)
    new_auto = req.auto_publish if req and req.auto_publish is not None else (not curr)

    if target_file.name not in status_data:
        status_data[target_file.name] = {}
    status_data[target_file.name]["auto_publish"] = new_auto

    with open(status_path, "w", encoding="utf-8") as sf:
        json.dump(status_data, sf, indent=2)

    return {"success": True, "filename": target_file.name, "auto_publish": new_auto}


@router.post("/api/clips/thumbnail")
async def api_upload_clip_thumbnail(
    batch: str = Form(...),
    clip_id: str = Form(...),
    file: UploadFile = File(...)
):
    """
    Accepts multipart/form-data (batch, clip_id, file) and center-crops/resizes
    to 1080x1920 to replace output/<batch>/<clip_id>_cover.jpg.
    """
    batch_dir = OUTPUT_DIR / batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Batch {batch} not found")

    target_file = find_clip_file_in_batch(batch_dir, clip_id)
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip '{clip_id}' not found in batch {batch}")

    dest_cover = batch_dir / f"{target_file.stem}_cover.jpg"
    try:
        content = await file.read()
        if not content:
            raise ValueError("Uploaded file is empty")
        save_custom_thumbnail(content, dest_cover)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to process custom thumbnail: {e}")

    # Persist in status.json
    status_path = batch_dir / "status.json"
    status_data = {}
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            pass

    if target_file.name not in status_data:
        status_data[target_file.name] = {}
    status_data[target_file.name]["cover_path"] = str(dest_cover.resolve())
    status_data[target_file.name]["cover_url"] = f"/media/{batch}/{dest_cover.name}"

    with open(status_path, "w", encoding="utf-8") as sf:
        json.dump(status_data, sf, indent=2)

    return {
        "success": True,
        "batch": batch,
        "clip_id": clip_id,
        "filename": target_file.name,
        "cover_url": f"/media/{batch}/{dest_cover.name}?t={int(time.time())}"
    }


@router.post("/api/clips/schedule")
def api_schedule_clip(req: ClipSchedulePayload):
    """
    Sets scheduled_ist and auto_publish: true for a clip in output/<batch>/status.json.
    """
    batch_dir = OUTPUT_DIR / req.batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Batch {req.batch} not found")

    target_file = find_clip_file_in_batch(batch_dir, req.clip_id)
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip '{req.clip_id}' not found in batch {req.batch}")

    status_path = batch_dir / "status.json"
    status_data = {}
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            pass

    if target_file.name not in status_data:
        status_data[target_file.name] = {}

    clip_status = status_data[target_file.name]

    from datetime import datetime, timezone, timedelta
    IST = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(IST)

    ist_input = (req.scheduled_ist or "").strip()
    parsed_dt = None
    if ist_input:
        parsed_dt = parse_scheduled_datetime(None, ist_input)
    if not parsed_dt:
        parsed_dt = parse_scheduled_datetime(clip_status.get("scheduled_at"), clip_status.get("scheduled_ist") or clip_status.get("schedule_display"))
    if not parsed_dt:
        parsed_dt = now_ist + timedelta(hours=2)

    batch_profile = status_data.get("_profile") or status_data.get("profile") or load_studio_config().get("active_profile") or "india_gaming"
    has_graph = check_graph_api_valid(batch_profile)
    has_browser = is_playwright_authenticated(batch_profile)

    if not has_graph and not has_browser:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Instagram publishing is not configured for profile '{batch_profile}'. "
                "Enter a valid Meta Graph API User ID + Access Token in Settings (Recommended), "
                "or optionally connect Instagram Login (instagram.com)."
            )
        )

    use_graph_queue = bool(has_graph)
    min_lead_min = 2 if use_graph_queue else 25
    if parsed_dt < now_ist + timedelta(minutes=min_lead_min):
        earliest_str = (now_ist + timedelta(minutes=min_lead_min)).strftime("%I:%M %p")
        req_note = "Graph API scheduling" if use_graph_queue else "Instagram web scheduling"
        raise HTTPException(
            status_code=400,
            detail=f"Scheduled time must be at least {min_lead_min} minutes in the future ({req_note}). Current time is {now_ist.strftime('%I:%M %p')} IST; earliest allowed slot is {earliest_str} IST."
        )
    if parsed_dt > now_ist + timedelta(days=75):
        raise HTTPException(
            status_code=400,
            detail="Scheduled time cannot be more than 75 days in the future."
        )

    scheduled_iso = parsed_dt.isoformat()
    scheduled_display = format_schedule_display(parsed_dt)
    scheduled_ist_str = parsed_dt.strftime("%Y-%m-%d %H:%M")

    clip_status["scheduled_ist"] = scheduled_ist_str
    clip_status["scheduled_at"] = scheduled_iso
    clip_status["schedule_display"] = scheduled_display
    clip_status["auto_publish"] = True
    clip_status["ig_native_scheduled"] = False
    clip_status["schedule_error"] = None
    if req.caption and req.caption.strip():
        clip_status["reels_caption"] = req.caption.strip()

    with open(status_path, "w", encoding="utf-8") as sf:
        json.dump(status_data, sf, indent=2)

    from web.state import parse_post_ready_md
    post_ready = parse_post_ready_md(batch_dir / "POST_READY.md")
    pr_entry = post_ready.get(target_file.name, {})
    caption = (req.caption.strip() if req.caption and req.caption.strip() else None) or clip_status.get("reels_caption") or pr_entry.get("reels_caption") or f"{target_file.stem} #shorts #reels"

    item_key1 = f"{req.batch}_{req.clip_id}"
    item_key2 = f"{req.batch}_{target_file.stem}"

    # Graph API Auto-Publisher Queue (preferred: no browser automation needed)
    if use_graph_queue:
        msg_ok = f"Queued for Meta Graph API Auto-Publisher ({scheduled_ist_str} IST)"
        set_schedule_progress(key=item_key1, step=msg_ok, status="success", action="schedule", extra={"scheduled_ist": scheduled_ist_str, "filename": target_file.name, "mode": "graph_api"})
        if item_key2 != item_key1:
            set_schedule_progress(key=item_key2, step=msg_ok, status="success", action="schedule", extra={"scheduled_ist": scheduled_ist_str, "filename": target_file.name, "mode": "graph_api"})
        return {
            "success": True,
            "status": "scheduled",
            "mode": "graph_api",
            "batch": req.batch,
            "clip_id": req.clip_id,
            "filename": target_file.name,
            "scheduled_ist": scheduled_ist_str,
            "schedule_display": scheduled_display,
            "auto_publish": True,
            "ig_native_scheduled": False,
            "caption": caption
        }

    cover_file = batch_dir / f"{target_file.stem}_cover.jpg"
    cover_path = cover_file if cover_file.exists() else None

    set_schedule_progress(
        key=item_key1,
        step="Initializing Instagram scheduler...",
        status="running",
        action="schedule",
        extra={"scheduled_ist": scheduled_ist_str, "filename": target_file.name}
    )
    if item_key2 != item_key1:
        set_schedule_progress(
            key=item_key2,
            step="Initializing Instagram scheduler...",
            status="running",
            action="schedule",
            extra={"scheduled_ist": scheduled_ist_str, "filename": target_file.name}
        )

    was_already_scheduled = bool(clip_status.get("ig_native_scheduled"))
    old_scheduled_ist = clip_status.get("scheduled_ist")

    # Run Playwright in background worker
    def _bg_native():
        def _prog_update(msg: str):
            set_schedule_progress(
                key=item_key1,
                step=msg,
                status="running",
                action="schedule",
                extra={"scheduled_ist": scheduled_ist_str, "filename": target_file.name}
            )
            if item_key2 != item_key1:
                set_schedule_progress(
                    key=item_key2,
                    step=msg,
                    status="running",
                    action="schedule",
                    extra={"scheduled_ist": scheduled_ist_str, "filename": target_file.name}
                )

        try:
            if was_already_scheduled:
                _prog_update("Updating schedule on Instagram servers...")
                try:
                    reschedule_reel_on_instagram(
                        profile_key=batch_profile,
                        scheduled_ist=scheduled_ist_str,
                        old_scheduled_ist=old_scheduled_ist,
                        caption_snippet=caption,
                        progress_callback=_prog_update
                    )
                except Exception as re_err:
                    if "not found" in str(re_err).lower():
                        _prog_update("Reel not found on Instagram, scheduling fresh upload...")
                        schedule_reel_on_instagram(
                            mp4_path=target_file,
                            cover_path=cover_path,
                            caption=caption,
                            scheduled_ist=scheduled_ist_str,
                            profile_key=batch_profile,
                            publish_now=False,
                            progress_callback=_prog_update
                        )
                    else:
                        raise re_err
            else:
                schedule_reel_on_instagram(
                    mp4_path=target_file,
                    cover_path=cover_path,
                    caption=caption,
                    scheduled_ist=scheduled_ist_str,
                    profile_key=batch_profile,
                    publish_now=False,
                    progress_callback=_prog_update
                )
            if status_path.exists():
                with open(status_path, "r", encoding="utf-8") as sf:
                    sd = json.load(sf)
                if target_file.name in sd:
                    sd[target_file.name]["ig_native_scheduled"] = True
                    sd[target_file.name]["scheduled_ist"] = scheduled_ist_str
                    sd[target_file.name]["scheduled_at"] = scheduled_iso
                    sd[target_file.name]["schedule_display"] = scheduled_display
                    sd[target_file.name]["auto_publish"] = False
                    sd[target_file.name]["schedule_error"] = None
                with open(status_path, "w", encoding="utf-8") as sf:
                    json.dump(sd, sf, indent=2)

            set_schedule_progress(
                key=item_key1,
                step=f"Confirmed on Instagram Servers ({scheduled_ist_str} IST)",
                status="success",
                action="schedule",
                extra={"scheduled_ist": scheduled_ist_str, "filename": target_file.name}
            )
            if item_key2 != item_key1:
                set_schedule_progress(
                    key=item_key2,
                    step=f"Confirmed on Instagram Servers ({scheduled_ist_str} IST)",
                    status="success",
                    action="schedule",
                    extra={"scheduled_ist": scheduled_ist_str, "filename": target_file.name}
                )
        except Exception as e:
            err_msg = str(e)
            print(f"[!] Instagram native scheduler background error: {err_msg}", flush=True)
            if status_path.exists():
                try:
                    with open(status_path, "r", encoding="utf-8") as sf:
                        sd = json.load(sf)
                    if target_file.name in sd:
                        sd[target_file.name]["ig_native_scheduled"] = False
                        sd[target_file.name]["auto_publish"] = False
                        sd[target_file.name]["schedule_error"] = f"{err_msg} (Inspect work/last_ig_schedule.png)"
                    with open(status_path, "w", encoding="utf-8") as sf:
                        json.dump(sd, sf, indent=2)
                except Exception:
                    pass

            set_schedule_progress(
                key=item_key1,
                step=f"Failed: {err_msg}",
                status="error",
                action="schedule",
                error=err_msg
            )
            if item_key2 != item_key1:
                set_schedule_progress(
                    key=item_key2,
                    step=f"Failed: {err_msg}",
                    status="error",
                    action="schedule",
                    error=err_msg
                )

    threading.Thread(target=_bg_native, daemon=True).start()

    return {
        "success": True,
        "status": "scheduled",
        "batch": req.batch,
        "clip_id": req.clip_id,
        "filename": target_file.name,
        "scheduled_ist": scheduled_ist_str,
        "schedule_display": scheduled_display,
        "auto_publish": True,
        "ig_native_scheduled": clip_status.get("ig_native_scheduled", False),
        "caption": caption
    }


@router.post("/api/clips/unschedule")
def api_unschedule_clip(req: ClipUnschedulePayload):
    """Sets auto_publish: false for a clip and deletes scheduled Reel from Instagram server."""
    batch_dir = OUTPUT_DIR / req.batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Batch {req.batch} not found")

    target_file = find_clip_file_in_batch(batch_dir, req.clip_id)
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip '{req.clip_id}' not found in batch {req.batch}")

    status_path = batch_dir / "status.json"
    status_data = {}
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            pass

    clip_info = status_data.get(target_file.name, {})
    was_ig_scheduled = bool(clip_info.get("ig_native_scheduled"))
    batch_profile = clip_info.get("profile") or "global_general"
    old_scheduled_ist = clip_info.get("scheduled_ist")
    caption = clip_info.get("caption_title") or clip_info.get("title", "")
    item_key1 = f"{req.batch}_{req.clip_id}"
    item_key2 = f"{req.batch}_{target_file.stem}"

    if target_file.name in status_data:
        status_data[target_file.name]["auto_publish"] = False
        status_data[target_file.name]["ig_native_scheduled"] = False
        status_data[target_file.name]["schedule_error"] = None
        with open(status_path, "w", encoding="utf-8") as sf:
            json.dump(status_data, sf, indent=2)

    bg_deleting = bool(was_ig_scheduled and is_playwright_authenticated(batch_profile))
    if bg_deleting:
        def _prog_del(msg: str):
            set_schedule_progress(key=item_key1, step=msg, status="running", action="delete")
            if item_key2 != item_key1:
                set_schedule_progress(key=item_key2, step=msg, status="running", action="delete")

        _prog_del("Cancelling schedule: removing Reel from Instagram servers...")

        def _bg_clip_delete():
            try:
                res = delete_scheduled_reel_on_instagram(
                    profile_key=batch_profile,
                    scheduled_ist=old_scheduled_ist,
                    caption_snippet=caption,
                    progress_callback=_prog_del
                )
                succ_msg = "Confirmed: Reel deleted from Instagram server." if res.get("deleted") else "Cancelled locally (no scheduled content found on Instagram)."
                set_schedule_progress(key=item_key1, step=succ_msg, status="success", action="delete")
                if item_key2 != item_key1:
                    set_schedule_progress(key=item_key2, step=succ_msg, status="success", action="delete")
            except Exception as e:
                set_schedule_progress(key=item_key1, step=f"Server deletion note: {e}", status="error", action="delete", error=str(e))
                if item_key2 != item_key1:
                    set_schedule_progress(key=item_key2, step=f"Server deletion note: {e}", status="error", action="delete", error=str(e))

        threading.Thread(target=_bg_clip_delete, daemon=True).start()
    else:
        set_schedule_progress(key=item_key1, step="Scheduled auto-post cancelled.", status="idle", action="delete")
        if item_key2 != item_key1:
            set_schedule_progress(key=item_key2, step="Scheduled auto-post cancelled.", status="idle", action="delete")

    return {
        "success": True,
        "status": "unscheduled",
        "bg_deleting": bg_deleting,
        "batch": req.batch,
        "clip_id": req.clip_id,
        "filename": target_file.name,
        "auto_publish": False,
        "ig_native_scheduled": False
    }


@router.post("/api/clips/delete-instagram")
def api_delete_clip_from_instagram(req: ClipUnschedulePayload):
    """
    Deletes the Reel directly from Instagram servers/account:
    - If already published (posted=True): deletes published Reel from user's Instagram profile (or via Graph API).
    - If scheduled (ig_native_scheduled=True): deletes scheduled Reel from Instagram's scheduled content calendar.
    """
    batch_dir = OUTPUT_DIR / req.batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Batch {req.batch} not found")

    target_file = find_clip_file_in_batch(batch_dir, req.clip_id)
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip '{req.clip_id}' not found in batch {req.batch}")

    status_path = batch_dir / "status.json"
    status_data = {}
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            pass

    clip_info = status_data.get(target_file.name, {})
    is_posted = bool(clip_info.get("posted"))
    batch_profile = clip_info.get("profile") or status_data.get("_profile") or "global_general"
    item_key1 = f"{req.batch}_{req.clip_id}"
    item_key2 = f"{req.batch}_{target_file.stem}"

    action_label = "published Reel" if is_posted else "scheduled Reel"
    def _prog_del(msg: str, status="running"):
        set_schedule_progress(key=item_key1, step=msg, status=status, action="delete")
        if item_key2 != item_key1:
            set_schedule_progress(key=item_key2, step=msg, status=status, action="delete")

    _prog_del(f"Deleting {action_label} from Instagram...")

    def _bg_clip_delete():
        try:
            res = delete_reel_from_instagram(
                profile_key=batch_profile,
                item_meta=clip_info,
                is_posted=is_posted,
                progress_callback=_prog_del
            )
            # Update status.json
            fresh_status = {}
            if status_path.exists():
                try:
                    with open(status_path, "r", encoding="utf-8") as sf:
                        fresh_status = json.load(sf)
                except Exception:
                    pass
            if target_file.name in fresh_status:
                if is_posted:
                    fresh_status[target_file.name]["posted"] = False
                    fresh_status[target_file.name]["deleted_from_ig_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    fresh_status[target_file.name]["ig_media_id"] = None
                else:
                    fresh_status[target_file.name]["ig_native_scheduled"] = False
                    fresh_status[target_file.name]["auto_publish"] = False
                    fresh_status[target_file.name]["deleted_from_ig_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                fresh_status[target_file.name]["schedule_error"] = None
                with open(status_path, "w", encoding="utf-8") as sf:
                    json.dump(fresh_status, sf, indent=2)

            del_msg = f"Confirmed: Reel deleted from Instagram ({'Profile' if is_posted else 'Scheduled content'})."
            _prog_del(del_msg, status="success")
        except Exception as e:
            err_msg = str(e)
            print(f"[!] Error deleting clip from Instagram: {err_msg}", flush=True)
            set_schedule_progress(key=item_key1, step=f"Failed to delete: {err_msg}", status="error", action="delete", error=err_msg)
            if item_key2 != item_key1:
                set_schedule_progress(key=item_key2, step=f"Failed to delete: {err_msg}", status="error", action="delete", error=err_msg)

    threading.Thread(target=_bg_clip_delete, daemon=True).start()

    return {
        "success": True,
        "message": f"Initiated deletion of {action_label} from Instagram",
        "batch": req.batch,
        "clip_id": req.clip_id
    }


@router.post("/api/clips/publish-now")
async def api_publish_clip_now(req: ClipPublishNowPayload):
    """Immediately runs publish_reel_to_instagram() and marks the clip posted in status.json."""
    batch_dir = OUTPUT_DIR / req.batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Batch {req.batch} not found")

    target_file = find_clip_file_in_batch(batch_dir, req.clip_id)
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip '{req.clip_id}' not found in batch {req.batch}")

    status_file = batch_dir / "status.json"
    status_data = {}
    if status_file.exists():
        try:
            with open(status_file, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            pass

    from web.state import parse_post_ready_md
    post_ready = parse_post_ready_md(batch_dir / "POST_READY.md")
    pr_entry = post_ready.get(target_file.name, {})
    if req.caption and req.caption.strip():
        status_data.setdefault(target_file.name, {})["reels_caption"] = req.caption.strip()
        with open(status_file, "w", encoding="utf-8") as sf:
            json.dump(status_data, sf, indent=2)
    caption = (req.caption.strip() if req.caption and req.caption.strip() else None) or status_data.get(target_file.name, {}).get("reels_caption") or pr_entry.get("reels_caption") or f"{target_file.stem} #shorts #reels"

    cover_file = batch_dir / f"{target_file.stem}_cover.jpg"
    cover_path = cover_file if cover_file.exists() else None

    batch_profile = status_data.get("_profile") or status_data.get("profile") or load_studio_config().get("active_profile") or "india_gaming"

    item_key1 = f"{req.batch}_{req.clip_id}"
    item_key2 = f"{req.batch}_{target_file.stem}"

    set_schedule_progress(
        key=item_key1,
        step="Initiating Instagram publishing...",
        status="running",
        action="publish"
    )
    if item_key2 != item_key1:
        set_schedule_progress(
            key=item_key2,
            step="Initiating Instagram publishing...",
            status="running",
            action="publish"
        )

    try:
        res = await asyncio.to_thread(
            publish_reel_to_instagram,
            clip_path=target_file,
            caption=caption,
            cover_path=cover_path,
            profile_name=batch_profile
        )
        set_schedule_progress(
            key=item_key1,
            step="Confirmed: Reel published live to Instagram feed!",
            status="success",
            action="publish"
        )
        if item_key2 != item_key1:
            set_schedule_progress(
                key=item_key2,
                step="Confirmed: Reel published live to Instagram feed!",
                status="success",
                action="publish"
            )
        return res
    except Exception as e:
        if is_playwright_authenticated(batch_profile):
            try:
                def _pub_prog(msg: str):
                    set_schedule_progress(key=item_key1, step=msg, status="running", action="publish")
                    if item_key2 != item_key1:
                        set_schedule_progress(key=item_key2, step=msg, status="running", action="publish")

                res_native = await asyncio.to_thread(
                    schedule_reel_on_instagram,
                    mp4_path=target_file,
                    cover_path=cover_path,
                    caption=caption,
                    scheduled_ist=time.strftime("%Y-%m-%d %H:%M"),
                    profile_key=batch_profile,
                    publish_now=True,
                    progress_callback=_pub_prog
                )
                clip_status = status_data.get(target_file.name, {})
                clip_status["posted"] = True
                clip_status["posted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                with open(status_file, "w", encoding="utf-8") as sf:
                    json.dump(status_data, sf, indent=2)

                set_schedule_progress(
                    key=item_key1,
                    step="Confirmed: Reel published live to Instagram feed!",
                    status="success",
                    action="publish",
                    extra={"posted_at": clip_status["posted_at"]}
                )
                if item_key2 != item_key1:
                    set_schedule_progress(
                        key=item_key2,
                        step="Confirmed: Reel published live to Instagram feed!",
                        status="success",
                        action="publish",
                        extra={"posted_at": clip_status["posted_at"]}
                    )

                return {"success": True, "posted_at": clip_status["posted_at"], "ig_native": True}
            except Exception as e2:
                err_text = f"Graph API error: {e} | Browser error: {e2}"
                set_schedule_progress(key=item_key1, step=f"Failed: {err_text}", status="error", action="publish", error=err_text)
                if item_key2 != item_key1:
                    set_schedule_progress(key=item_key2, step=f"Failed: {err_text}", status="error", action="publish", error=err_text)
                raise HTTPException(status_code=500, detail=err_text)

        err_text = str(e)
        set_schedule_progress(key=item_key1, step=f"Failed: {err_text}", status="error", action="publish", error=err_text)
        if item_key2 != item_key1:
            set_schedule_progress(key=item_key2, step=f"Failed: {err_text}", status="error", action="publish", error=err_text)
        raise HTTPException(status_code=500, detail=err_text)


@router.get("/api/schedule-progress/{item_key}")
def api_get_schedule_progress(item_key: str):
    """Return live schedule/publish progress for a clip or repost."""
    return get_schedule_progress(item_key)


@router.get("/api/debug-screenshot")
def api_get_debug_screenshot():
    """Return the latest Instagram Playwright screenshot for debugging."""
    if SCREENSHOT_PATH.is_file():
        return FileResponse(str(SCREENSHOT_PATH), media_type="image/png", headers={"Cache-Control": "no-cache"})
    raise HTTPException(status_code=404, detail="No debug screenshot available")


@router.post("/api/clips/{batch}/{clip_slug}/publish-ig")
async def api_publish_clip_instagram(batch: str, clip_slug: str):
    """Backward-compatible alias for publish-now using URL parameters."""
    return await api_publish_clip_now(ClipPublishNowPayload(batch=batch, clip_id=clip_slug))


class ClipYoutubePublishRequest(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    privacy_status: Optional[str] = None
    schedule: Optional[bool] = False
    scheduled_ist: Optional[str] = None


@router.post("/api/clips/{batch}/{clip_slug}/publish-yt")
async def api_publish_clip_youtube(batch: str, clip_slug: str, req: Optional[ClipYoutubePublishRequest] = None):
    """Upload or schedule (via publishAt) an exported clip directly to YouTube Shorts."""
    from core.yt_publisher import execute_youtube_action
    from core.config_manager import get_active_profile

    b_dir = OUTPUT_DIR / batch
    if not b_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Batch '{batch}' not found")
    clip_file = find_clip_file_in_batch(b_dir, clip_slug)
    if not clip_file or not clip_file.is_file():
        raise HTTPException(status_code=404, detail=f"Clip '{clip_slug}' not found in '{batch}'")

    status_file = b_dir / "status.json"
    status_data = {}
    if status_file.exists():
        try:
            status_data = json.loads(status_file.read_text(encoding="utf-8"))
        except Exception:
            status_data = {}

    prof_key = status_data.get("_profile") or load_studio_config().get("active_profile", "global_general")
    _, prof_dict = get_active_profile(prof_key)
    yt_cfg = prof_dict.get("youtube", {}) if isinstance(prof_dict, dict) else {}

    clip_meta = status_data.get(clip_file.name, {})
    b_data = get_batch_data(batch) or {}
    clip_info = next((c for c in b_data.get("clips", []) if c.get("filename") == clip_file.name), {})

    title = (req.title if req and req.title else None) or clip_info.get("yt_title") or clip_meta.get("yt_title") or clip_file.stem
    desc = (req.description if req and req.description else None) or clip_info.get("yt_description") or clip_info.get("reels_caption") or ""
    privacy = (req.privacy_status if req and req.privacy_status else None) or yt_cfg.get("privacy_status", "public")
    do_sched = bool(req and req.schedule)
    sched_ist_in = (req.scheduled_ist or "").strip() if req else ""

    if clip_file.name not in status_data or not isinstance(status_data.get(clip_file.name), dict):
        status_data[clip_file.name] = {}

    try:
        res = await asyncio.to_thread(
            execute_youtube_action,
            clip_path=clip_file,
            title=title,
            description=desc,
            privacy_status=privacy,
            schedule=do_sched,
            scheduled_ist=sched_ist_in or clip_meta.get("yt_scheduled_ist") or clip_meta.get("scheduled_ist"),
            fallback_scheduled_at=clip_meta.get("yt_scheduled_at") or clip_meta.get("scheduled_at"),
            profile_name=prof_key,
        )
        status_data[clip_file.name].update(res.pop("state", {}))
        with open(status_file, "w", encoding="utf-8") as sf:
            json.dump(status_data, sf, indent=2)
        return res
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        status_data[clip_file.name]["yt_schedule_error"] = str(e)
        with open(status_file, "w", encoding="utf-8") as sf:
            json.dump(status_data, sf, indent=2)
        raise HTTPException(status_code=500, detail=f"YouTube upload failed: {e}")


@router.post("/api/schedule/recalculate")
def recalculate_schedule(req: RecalculateScheduleRequest):
    """
    Recalculate and assign future peak upload slots in IST across all unposted clips
    starting from the current IST clock, using the active schedule preset and pacing.
    """
    cfg = load_studio_config()
    cfg_updates = {}
    if req.pacing and req.pacing in ("2/day", "3/day"):
        pacing = req.pacing
        cfg_updates["pacing"] = pacing
    else:
        pacing = cfg.get("pacing", "2/day")

    if req.schedule_preset and req.schedule_preset in ("india_gaming", "dual_global"):
        schedule_preset = req.schedule_preset
        cfg_updates["schedule_preset"] = schedule_preset
    else:
        schedule_preset = cfg.get("schedule_preset", "india_gaming")

    if cfg_updates:
        save_studio_config(cfg_updates)

    batch_dirs = []
    if req.batch:
        b_dir = OUTPUT_DIR / req.batch
        if b_dir.is_dir():
            batch_dirs.append(b_dir)
        else:
            raise HTTPException(status_code=404, detail=f"Batch {req.batch} not found")
    else:
        batch_dirs = [d for d in OUTPUT_DIR.iterdir() if d.is_dir() and not d.name.startswith(".")]
        batch_dirs.sort(key=lambda d: d.stat().st_mtime)

    unposted_entries = []

    for b_dir in batch_dirs:
        b_data = get_batch_data(b_dir.name)
        if not b_data:
            continue
        status_file = b_dir / "status.json"
        s_data = {}
        if status_file.exists():
            try:
                with open(status_file, "r", encoding="utf-8") as sf:
                    s_data = json.load(sf)
            except Exception:
                pass

        for c in b_data.get("clips", []):
            fn = c["filename"]
            st = s_data.get(fn, {})
            if not st.get("posted", False):
                unposted_entries.append({
                    "batch_dir": b_dir,
                    "filename": fn,
                    "slug": c["slug"],
                    "virality_score": c["virality_score"],
                    "duration": c["duration"],
                    "yt_title": c.get("yt_title", ""),
                    "caption_title": c.get("reels_caption", ""),
                })

    if not unposted_entries:
        recalculate_schedule_state(pacing=pacing, schedule_preset=schedule_preset)
        return {
            "success": True,
            "pacing": pacing,
            "schedule_preset": schedule_preset,
            "updated_count": 0,
            "message": "No unposted clips to schedule"
        }

    unposted_entries.sort(key=lambda x: x["virality_score"], reverse=True)

    slots = calculate_schedule_slots(
        len(unposted_entries),
        pacing=pacing,
        start_from=None,
        enforce_prime_start=True,
        schedule_preset=schedule_preset
    )

    batches_to_update = set()
    for entry, slot_dt in zip(unposted_entries, slots):
        sched_disp = format_schedule_display(slot_dt)
        sched_iso = slot_dt.isoformat()
        b_dir = entry["batch_dir"]
        batches_to_update.add(b_dir)

        s_file = b_dir / "status.json"
        s_data = {}
        if s_file.exists():
            try:
                with open(s_file, "r", encoding="utf-8") as sf:
                    s_data = json.load(sf)
            except Exception:
                pass

        fn = entry["filename"]
        if fn not in s_data:
            s_data[fn] = {}
        s_data[fn]["schedule_display"] = sched_disp
        s_data[fn]["scheduled_at"] = sched_iso
        s_data[fn]["posted"] = False
        s_data[fn]["posted_at"] = None

        with open(s_file, "w", encoding="utf-8") as sf:
            json.dump(s_data, sf, indent=2)

    for b_dir in batches_to_update:
        b_data = get_batch_data(b_dir.name)
        if b_data and b_data.get("clips"):
            generate_post_ready_sheet(b_data["clips"], b_dir, pacing=pacing, schedule_preset=schedule_preset)

    recalculate_schedule_state(pacing=pacing, schedule_preset=schedule_preset)

    return {
        "success": True,
        "pacing": pacing,
        "schedule_preset": schedule_preset,
        "updated_count": len(unposted_entries),
        "message": f"Successfully reassigned {len(unposted_entries)} unposted clips ({schedule_preset}, {pacing})."
    }


@router.post("/api/clips/{batch}/{clip_slug}/schedule")
def update_clip_schedule(batch: str, clip_slug: str, req: UpdateClipScheduleRequest):
    """Update a single clip's scheduled date/time string in status.json and POST_READY.md."""
    batch_dir = OUTPUT_DIR / batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail="Batch folder not found")

    target_file = None
    for f in batch_dir.glob("*.mp4"):
        if clip_slug in f.stem:
            target_file = f
            break
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip matching '{clip_slug}' not found")

    status_path = batch_dir / "status.json"
    status_data = {}
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            pass

    if target_file.name not in status_data:
        status_data[target_file.name] = {}

    status_data[target_file.name]["schedule_display"] = req.schedule_display
    if req.scheduled_at:
        status_data[target_file.name]["scheduled_at"] = req.scheduled_at

    with open(status_path, "w", encoding="utf-8") as sf:
        json.dump(status_data, sf, indent=2)

    return {
        "success": True,
        "filename": target_file.name,
        "schedule_display": req.schedule_display,
        "scheduled_at": status_data[target_file.name].get("scheduled_at")
    }


@router.delete("/api/clips/{batch}/{clip_slug}")
def delete_clip(batch: str, clip_slug: str):
    """Delete clip MP4 and associated logs from disk."""
    batch_dir = OUTPUT_DIR / batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail="Batch not found")

    target_file = None
    for f in batch_dir.glob("*.mp4"):
        if clip_slug in f.stem:
            target_file = f
            break
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip matching '{clip_slug}' not found")

    try:
        target_file.unlink()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not delete file: {e}")

    for log_f in batch_dir.glob(f"*{clip_slug}*.log"):
        try:
            log_f.unlink()
        except Exception:
            pass

    status_path = batch_dir / "status.json"
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
            if target_file.name in status_data:
                del status_data[target_file.name]
                with open(status_path, "w", encoding="utf-8") as sf:
                    json.dump(status_data, sf, indent=2)
        except Exception:
            pass

    return {"success": True, "message": f"Deleted {target_file.name}"}


@router.post("/api/clips/{batch}/{slug}/cover")
def generate_clip_cover(batch: str, slug: str):
    """Generate and export a peak-expression _cover.jpg thumbnail for the clip."""
    batch_dir = OUTPUT_DIR / batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail="Batch not found")

    target_file = None
    for f in batch_dir.glob("*.mp4"):
        if slug in f.stem:
            target_file = f
            break
    if not target_file:
        raise HTTPException(status_code=404, detail=f"Clip matching '{slug}' not found")

    cover_path = batch_dir / f"{target_file.stem}_cover.jpg"
    success = export_peak_expression_cover(target_file, cover_path)
    if not success or not cover_path.exists():
        raise HTTPException(status_code=500, detail="Failed to generate peak-expression cover")

    return {
        "success": True,
        "cover_path": str(cover_path),
        "cover_url": f"/media/{batch}/{cover_path.name}"
    }


@router.post("/api/clips/{batch}/{slug}/copy-file")
async def copy_clip_file_to_clipboard(batch: str, slug: str):
    """Copy the clip's MP4 file directly into the Windows clipboard (FileDropList) so the user can Ctrl+V into web uploaders."""
    batch_dir = OUTPUT_DIR / batch
    if not batch_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Batch {batch} not found")

    target_file = None
    if (batch_dir / slug).is_file():
        target_file = batch_dir / slug
    else:
        for f in batch_dir.glob("*.mp4"):
            if f.stem == slug or f.stem.endswith(f"_{slug}") or f.name == slug:
                target_file = f
                break

    if not target_file or not target_file.exists():
        raise HTTPException(status_code=404, detail=f"Video file for '{slug}' not found in batch {batch}")

    abs_path = str(target_file.resolve())
    ps_cmd = [
        "powershell",
        "-NoProfile",
        "-Command",
        f"Set-Clipboard -Path '{abs_path}'"
    ]
    try:
        proc = subprocess.run(ps_cmd, capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            raise HTTPException(status_code=500, detail=f"PowerShell Set-Clipboard error: {proc.stderr}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to copy file to clipboard: {e}")

    return {
        "status": "ok",
        "message": f"Copied {target_file.name} to Windows clipboard (Ctrl+V ready)",
        "filename": target_file.name,
        "path": abs_path
    }


@router.get("/api/clips/{batch}/{clip_slug}/subtitles")
def get_clip_subtitles(batch: str, clip_slug: str):
    """Get spoken dialogue lines and words for the subtitle editor."""
    transcript_json = WORK_DIR / "transcript.json"
    if not transcript_json.exists():
        return {"lines": [], "start_sec": 0.0, "end_sec": 20.0}

    with open(transcript_json, "r", encoding="utf-8") as f:
        master = json.load(f)

    clips_json = WORK_DIR / "clips.json"
    start_sec = 0.0
    end_sec = 25.0
    if clips_json.exists():
        try:
            with open(clips_json, "r", encoding="utf-8") as cf:
                for c in json.load(cf):
                    if c.get("slug") == clip_slug:
                        start_sec = float(c.get("start_sec", 0.0))
                        end_sec = float(c.get("end_sec", 25.0))
                        break
        except Exception:
            pass

    lines = []
    for seg in master:
        s_start = seg.get("start", 0.0)
        s_end = seg.get("end", 0.0)
        if s_end >= start_sec and s_start <= end_sec:
            rel_start = max(0.0, round(s_start - start_sec, 2))
            rel_end = max(0.0, round(s_end - start_sec, 2))
            lines.append({
                "start": rel_start,
                "end": rel_end,
                "text": seg.get("text", "").strip()
            })

    return {
        "slug": clip_slug,
        "start_sec": round(start_sec, 2),
        "end_sec": round(end_sec, 2),
        "lines": lines
    }


def sync_rerender_clip(batch: str, clip_slug: str, req: ReRenderRequest) -> Dict[str, Any]:
    """Execute single-clip re-rendering with GPU NVENC and updated subtitles."""
    batch_dir = OUTPUT_DIR / batch
    source_path = WORK_DIR / "source.mp4"
    if not source_path.exists():
        raise FileNotFoundError("work/source.mp4 not found. Please ingest a source video first.")

    target_file = None
    for f in batch_dir.glob("*.mp4"):
        if clip_slug in f.stem:
            target_file = f
            break
    if not target_file:
        raise FileNotFoundError(f"Clip matching '{clip_slug}' not found in {batch}")

    master_transcript = []
    if (WORK_DIR / "transcript.json").exists():
        with open(WORK_DIR / "transcript.json", "r", encoding="utf-8") as f:
            master_transcript = json.load(f)

    start_sec = req.start_sec
    end_sec = req.end_sec
    if start_sec is None or end_sec is None:
        clips_json = WORK_DIR / "clips.json"
        if clips_json.exists():
            with open(clips_json, "r", encoding="utf-8") as cf:
                for c in json.load(cf):
                    if c.get("slug") == clip_slug:
                        if start_sec is None:
                            start_sec = float(c.get("start_sec", 0.0))
                        if end_sec is None:
                            end_sec = float(c.get("end_sec", 25.0))
                        break

    start_sec = start_sec if start_sec is not None else 0.0
    end_sec = end_sec if end_sec is not None else 25.0

    snapped_start, snapped_end = snap_clip_boundaries(start_sec, end_sec, master_transcript)

    temp_cut = WORK_DIR / f"temp_rerender_{clip_slug}.mp4"
    cut_cmd = [
        "ffmpeg", "-y",
        "-hwaccel", "cuda",
        "-ss", str(snapped_start),
        "-to", str(snapped_end),
        "-i", str(source_path),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
        "-c:a", "aac", "-avoid_negative_ts", "make_zero",
        str(temp_cut)
    ]
    subprocess.run(cut_cmd, check=True, capture_output=True)

    clip_words = []
    if req.subtitles_lines:
        for line in req.subtitles_lines:
            line_words = line.text.strip().split()
            if not line_words:
                continue
            l_dur = max(0.2, line.end - line.start)
            w_step = l_dur / len(line_words)
            for i, w in enumerate(line_words):
                clip_words.append({
                    "word": w,
                    "start": round(line.start + i * w_step, 3),
                    "end": round(line.start + (i + 1) * w_step, 3)
                })
    else:
        for seg in master_transcript:
            if seg.get("end", 0) < snapped_start or seg.get("start", 0) > snapped_end:
                continue
            for w in seg.get("words", []):
                ws = w.get("start", 0)
                we = w.get("end", 0)
                wt = w.get("word", "").strip()
                if not wt:
                    continue
                if (ws >= snapped_start and ws < snapped_end) or (we > snapped_start and we <= snapped_end):
                    clip_words.append({
                        "word": wt,
                        "start": max(0.0, round(ws - snapped_start, 3)),
                        "end": max(0.0, round(we - snapped_start, 3))
                    })

    clip_mode = "podcast"
    source_meta_path = WORK_DIR / "source_meta.json"
    if source_meta_path.exists():
        try:
            with open(source_meta_path, "r", encoding="utf-8") as smf:
                sm = json.load(smf)
                if sm.get("mode") == "gaming":
                    clip_mode = "gaming"
        except Exception:
            pass

    sub_y = 1420 if clip_mode == "gaming" else 1050
    temp_ass = WORK_DIR / f"temp_rerender_{clip_slug}.ass"
    build_ass_subtitles(clip_words, temp_ass, y_pos=sub_y, mode=clip_mode)

    dur = render_smart_vertical_crop(
        video_path=temp_cut,
        output_path=target_file,
        ass_path=temp_ass,
        mode=clip_mode,
        cq=18,
        preset="p4"
    )

    for tmp in [temp_cut, temp_ass]:
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass

    clips_json_path = WORK_DIR / "clips.json"
    if clips_json_path.exists():
        try:
            with open(clips_json_path, "r", encoding="utf-8") as f:
                c_list = json.load(f)
            for c in c_list:
                if c.get("slug") == clip_slug:
                    if req.yt_title:
                        c["yt_title"] = req.yt_title
                    if req.caption_title:
                        c["caption_title"] = req.caption_title
                    if req.virality_score:
                        c["virality_score"] = req.virality_score
                    c["start_sec"] = start_sec
                    c["end_sec"] = end_sec
            with open(clips_json_path, "w", encoding="utf-8") as f:
                json.dump(c_list, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    return {
        "success": True,
        "filename": target_file.name,
        "duration": dur,
        "message": f"Clip '{clip_slug}' successfully re-rendered with NVENC ({dur}s)!"
    }


@router.post("/api/clips/{batch}/{clip_slug}/re-render")
async def api_rerender_clip(batch: str, clip_slug: str, req: ReRenderRequest):
    """Trigger single-clip re-render offloaded to a worker thread."""
    try:
        res = await asyncio.to_thread(sync_rerender_clip, batch, clip_slug, req)
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/audio/sync")
async def api_sync_audio():
    """Sync trending gaming audio tracks from trending_audio_urls.txt via yt-dlp."""
    try:
        from core.trending_audio import sync_trending_audio
        result = await asyncio.to_thread(sync_trending_audio)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/audio/tracks")
def api_get_tracks():
    """Get list of trending gaming audio tracks from tracks.json."""
    try:
        from core.trending_audio import load_tracks_manifest
        return {"tracks": load_tracks_manifest()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/api/batches/{batch}")
def api_delete_batch(batch: str):
    """Safely delete an entire batch directory from output/ and recalculate remaining schedule slots."""
    try:
        res = delete_batch(batch)
        return res
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except FileNotFoundError as fe:
        raise HTTPException(status_code=404, detail=str(fe))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete batch: {e}")
