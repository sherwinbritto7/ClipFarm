"""
API Reposts Router for ClipFarm Studio
Handles staging Instagram Reels & YouTube Shorts with non-pinging creator attribution,
GPU NVENC rendering with subtle watermark, and Instagram publishing / scheduling.
"""

import time
import asyncio
import threading
import subprocess
from pathlib import Path
from typing import Optional, List, Dict, Any
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, File, UploadFile

from web.state import gpu_render_lock, set_schedule_progress, get_schedule_progress
from core.repost import (
    stage_repost,
    finalize_repost,
    list_reposts,
    delete_repost,
    load_reposts_db,
    save_reposts_db,
    REPOSTS_OUTPUT_DIR
)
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
    check_graph_api_valid
)
from core.scheduler import calculate_schedule_slots, format_schedule_display

router = APIRouter()


class RepostFetchRequest(BaseModel):
    url: str
    profile: Optional[str] = None
    force: Optional[bool] = False


class RepostSaveRequest(BaseModel):
    staging_id: str
    caption: str
    yt_title: Optional[str] = None
    yt_description: Optional[str] = None
    burn_live_captions: Optional[bool] = False
    profile: Optional[str] = None
    handle_position: Optional[str] = "bottom_safe"


class RepostMetadataUpdateRequest(BaseModel):
    caption: Optional[str] = None
    yt_title: Optional[str] = None
    yt_description: Optional[str] = None


class RepostScheduleRequest(BaseModel):
    scheduled_ist: Optional[str] = None
    scheduled_at: Optional[str] = None
    caption: Optional[str] = None


class RepostPublishNowRequest(BaseModel):
    caption: Optional[str] = None


class RecalculateRepostScheduleRequest(BaseModel):
    profile: Optional[str] = None
    pacing: Optional[str] = None
    schedule_preset: Optional[str] = None


@router.post("/api/reposts/fetch")
async def api_stage_repost(req: RepostFetchRequest):
    """
    Downloads a Reel or Short into work/repost_staging/ and extracts metadata,
    generating an editable caption with non-pinging creator attribution.
    """
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL cannot be empty")

    try:
        staging_data = await asyncio.to_thread(
            stage_repost,
            url,
            profile_key=req.profile,
            allow_duplicate=bool(req.force)
        )
        return staging_data
    except ValueError as ve:
        msg = str(ve)
        if "Duplicate video detected" in msg:
            raise HTTPException(status_code=409, detail=msg)
        raise HTTPException(status_code=400, detail=msg)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to stage repost video: {e}")


@router.post("/api/reposts/save")
async def api_save_repost(req: RepostSaveRequest):
    """
    Finalizes and renders the staged repost with GTX 1650 NVENC under GPU lock,
    burning your profile watermark (never creator on screen), and saving to output/reposts/.
    """
    staging_id = req.staging_id.strip()
    if not staging_id:
        raise HTTPException(status_code=400, detail="staging_id cannot be empty")

    async with gpu_render_lock:
        try:
            entry = await asyncio.to_thread(
                finalize_repost,
                staging_id=staging_id,
                edited_caption=req.caption,
                burn_live_captions=bool(req.burn_live_captions),
                profile_key=req.profile,
                handle_position=req.handle_position or "bottom_safe",
                edited_yt_title=req.yt_title,
                edited_yt_description=req.yt_description,
            )
            return {"success": True, "repost": entry}
        except FileNotFoundError as fe:
            raise HTTPException(status_code=404, detail=str(fe))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to finalize repost: {e}")


@router.get("/api/reposts")
def api_list_reposts(profile: Optional[str] = None):
    """List all saved reposts, optionally filtered by profile."""
    try:
        sync_scheduled_posts_state()
    except Exception as se:
        print(f"[REPOSTS] Sync scheduled state note: {se}", flush=True)

    items = list_reposts(profile_key=profile)
    for r in items:
        rid = r.get("id")
        if rid:
            prog = get_schedule_progress(f"repost_{rid}")
            if prog and prog.get("status") in ("running", "success", "error"):
                r["live_progress"] = prog
    return {"reposts": items, "count": len(items)}


@router.post("/api/reposts/{repost_id}/thumbnail")
async def api_upload_repost_thumbnail(repost_id: str, file: UploadFile = File(...)):
    """
    Accepts multipart/form-data (file) and center-crops/resizes to 1080x1920,
    overwriting output/reposts/<repost_id>_cover.jpg.
    """
    db = load_reposts_db()
    target = None
    for item in db:
        if item.get("id") == repost_id:
            target = item
            break

    if not target:
        raise HTTPException(status_code=404, detail=f"Repost {repost_id} not found")

    dest_cover = REPOSTS_OUTPUT_DIR / f"{repost_id}_cover.jpg"
    try:
        content = await file.read()
        if not content:
            raise ValueError("Uploaded file is empty")
        save_custom_thumbnail(content, dest_cover)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to process custom thumbnail: {e}")

    target["cover_path"] = str(dest_cover.resolve())
    target["cover_url"] = f"/media/reposts/{dest_cover.name}"
    save_reposts_db(db)

    return {
        "success": True,
        "repost_id": repost_id,
        "cover_url": f"/media/reposts/{dest_cover.name}?t={int(time.time())}"
    }


@router.post("/api/reposts/{repost_id}/publish-now")
async def api_publish_repost_now(repost_id: str, req: Optional[RepostPublishNowRequest] = None):
    """
    Publishes a saved repost immediately to Instagram Reels using Meta Graph API + Cloudflare Quick Tunnel.
    """
    db = load_reposts_db()
    target = None
    for item in db:
        if item.get("id") == repost_id:
            target = item
            break

    if not target:
        raise HTTPException(status_code=404, detail=f"Repost {repost_id} not found")

    mp4_str = (target.get("mp4_path") or "").strip()
    if not mp4_str or not Path(mp4_str).is_file():
        raise HTTPException(status_code=404, detail=f"Repost video file {mp4_str} not found on disk")
    mp4_path = Path(mp4_str)

    cover_str = (target.get("cover_path") or "").strip()
    cover_path = Path(cover_str) if cover_str and Path(cover_str).is_file() else None
    if not cover_path:
        cand = REPOSTS_OUTPUT_DIR / f"{repost_id}_cover.jpg"
        if cand.is_file():
            cover_path = cand

    if req and req.caption and req.caption.strip():
        target["caption"] = req.caption.strip()
        save_reposts_db(db)
    caption = target.get("caption", "")
    profile_name = target.get("profile")
    item_key = f"repost_{repost_id}"

    set_schedule_progress(
        key=item_key,
        step="Initiating Instagram publishing...",
        status="running",
        action="publish"
    )

    try:
        res = await asyncio.to_thread(
            publish_reel_to_instagram,
            clip_path=mp4_path,
            caption=caption,
            cover_path=cover_path,
            profile_name=profile_name
        )

        target["posted"] = True
        target["posted_at"] = res.get("posted_at")
        target["published_at_ist"] = res.get("published_at_ist") or res.get("posted_at")
        target["ig_media_id"] = res.get("media_id")
        target["auto_publish"] = False
        save_reposts_db(db)

        set_schedule_progress(
            key=item_key,
            step="Confirmed: Reel published live to Instagram feed!",
            status="success",
            action="publish",
            extra={"published_at_ist": target["published_at_ist"]}
        )

        return {
            "success": True,
            "media_id": res.get("media_id"),
            "posted_at": res.get("posted_at"),
            "published_at_ist": target["published_at_ist"],
            "repost": target
        }
    except Exception as e:
        if is_playwright_authenticated(profile_name or "india_gaming"):
            try:
                res_native = await asyncio.to_thread(
                    schedule_reel_on_instagram,
                    mp4_path=mp4_path,
                    cover_path=cover_path,
                    caption=caption,
                    scheduled_ist=time.strftime("%Y-%m-%d %H:%M"),
                    profile_key=profile_name or "india_gaming",
                    publish_now=True,
                    progress_callback=lambda msg: set_schedule_progress(
                        key=item_key,
                        step=msg,
                        status="running",
                        action="publish"
                    )
                )
                target["posted"] = True
                target["posted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                target["published_at_ist"] = target["posted_at"]
                target["auto_publish"] = False
                save_reposts_db(db)

                set_schedule_progress(
                    key=item_key,
                    step="Confirmed: Reel published live to Instagram feed!",
                    status="success",
                    action="publish",
                    extra={"published_at_ist": target["published_at_ist"]}
                )

                return {
                    "success": True,
                    "posted_at": target["posted_at"],
                    "published_at_ist": target["published_at_ist"],
                    "repost": target,
                    "ig_native": True
                }
            except Exception as e2:
                err_text = f"Graph API error: {e} | Browser error: {e2}"
                set_schedule_progress(
                    key=item_key,
                    step=f"Failed: {err_text}",
                    status="error",
                    action="publish",
                    error=err_text
                )
                raise HTTPException(status_code=500, detail=err_text)

        err_text = f"Instagram publishing error: {e}"
        set_schedule_progress(
            key=item_key,
            step=f"Failed: {err_text}",
            status="error",
            action="publish",
            error=err_text
        )
        raise HTTPException(status_code=500, detail=err_text)


@router.post("/api/reposts/{repost_id}/publish")
async def api_publish_repost(repost_id: str):
    """Backward-compatible alias for publish-now."""
    return await api_publish_repost_now(repost_id)


@router.post("/api/reposts/{repost_id}/schedule")
def api_schedule_repost(repost_id: str, req: RepostScheduleRequest):
    """Update scheduled IST display slot and schedule directly on Instagram via Meta Business Suite."""
    db = load_reposts_db()
    target = None
    for item in db:
        if item.get("id") == repost_id:
            target = item
            break

    if not target:
        raise HTTPException(status_code=404, detail=f"Repost {repost_id} not found")

    from datetime import datetime, timezone, timedelta
    IST = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(IST)

    ist_input = (req.scheduled_ist or "").strip()
    parsed_dt = None
    if ist_input:
        parsed_dt = parse_scheduled_datetime(None, ist_input)
    if not parsed_dt:
        parsed_dt = parse_scheduled_datetime(target.get("scheduled_at"), target.get("scheduled_ist") or target.get("schedule_display"))
    if not parsed_dt:
        slots = calculate_schedule_slots(1, pacing="2/day", start_from=None)
        parsed_dt = slots[0] if slots else (now_ist + timedelta(hours=2))

    profile_key = target.get("profile") or "india_gaming"
    has_graph = check_graph_api_valid(profile_key)
    has_browser = is_playwright_authenticated(profile_key)

    if not has_graph and not has_browser:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Instagram publishing is not configured for profile '{profile_key}'. "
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

    target["scheduled_ist"] = scheduled_ist_str
    target["scheduled_at"] = scheduled_iso
    target["schedule_display"] = scheduled_display
    target["auto_publish"] = True
    target["ig_native_scheduled"] = False
    target["schedule_error"] = None
    if req.caption and req.caption.strip():
        target["caption"] = req.caption.strip()
    save_reposts_db(db)

    item_key = f"repost_{repost_id}"

    # Graph API Auto-Publisher Queue (preferred: no browser automation needed)
    if use_graph_queue:
        set_schedule_progress(
            key=item_key,
            step=f"Queued for Meta Graph API Auto-Publisher ({scheduled_ist_str} IST)",
            status="success",
            action="schedule",
            extra={"scheduled_ist": scheduled_ist_str, "mode": "graph_api"}
        )
        return {
            "success": True,
            "status": "scheduled",
            "mode": "graph_api",
            "repost_id": repost_id,
            "scheduled_ist": scheduled_ist_str,
            "schedule_display": scheduled_display,
            "auto_publish": True,
            "ig_native_scheduled": False,
            "caption": target.get("caption") or target.get("title", ""),
            "repost": target
        }

    # Resolve mp4, cover, caption, and profile for optional Playwright fallback
    mp4_str = (target.get("mp4_path") or "").strip()
    mp4_path = Path(mp4_str) if mp4_str and Path(mp4_str).is_file() else None
    if not mp4_path:
        cand = REPOSTS_OUTPUT_DIR / f"{repost_id}.mp4"
        if cand.is_file():
            mp4_path = cand

    cover_str = (target.get("cover_path") or "").strip()
    cover_path = Path(cover_str) if cover_str and Path(cover_str).is_file() else None
    if not cover_path:
        cand = REPOSTS_OUTPUT_DIR / f"{repost_id}_cover.jpg"
        if cand.is_file():
            cover_path = cand

    caption = target.get("caption") or target.get("title", "")

    set_schedule_progress(
        key=item_key,
        step="Initializing Instagram scheduler...",
        status="running",
        action="schedule",
        extra={"scheduled_ist": scheduled_ist_str}
    )

    was_already_scheduled = bool(target.get("ig_native_scheduled"))
    old_scheduled_ist = target.get("scheduled_ist")

    # Run Playwright in background worker
    def _bg_native_repost():
        try:
            if was_already_scheduled:
                set_schedule_progress(
                    key=item_key,
                    step="Updating schedule on Instagram servers...",
                    status="running",
                    action="schedule",
                    extra={"scheduled_ist": scheduled_ist_str}
                )
                try:
                    reschedule_reel_on_instagram(
                        profile_key=profile_key,
                        scheduled_ist=scheduled_ist_str,
                        old_scheduled_ist=old_scheduled_ist,
                        caption_snippet=caption,
                        progress_callback=lambda msg: set_schedule_progress(
                            key=item_key,
                            step=msg,
                            status="running",
                            action="schedule",
                            extra={"scheduled_ist": scheduled_ist_str}
                        )
                    )
                except Exception as re_err:
                    if "not found" in str(re_err).lower():
                        set_schedule_progress(
                            key=item_key,
                            step="Reel not found on Instagram, scheduling fresh upload...",
                            status="running",
                            action="schedule",
                            extra={"scheduled_ist": scheduled_ist_str}
                        )
                        schedule_reel_on_instagram(
                            mp4_path=mp4_path,
                            cover_path=cover_path,
                            caption=caption,
                            scheduled_ist=scheduled_ist_str,
                            profile_key=profile_key,
                            publish_now=False,
                            progress_callback=lambda msg: set_schedule_progress(
                                key=item_key,
                                step=msg,
                                status="running",
                                action="schedule",
                                extra={"scheduled_ist": scheduled_ist_str}
                            )
                        )
                    else:
                        raise re_err
            else:
                schedule_reel_on_instagram(
                    mp4_path=mp4_path,
                    cover_path=cover_path,
                    caption=caption,
                    scheduled_ist=scheduled_ist_str,
                    profile_key=profile_key,
                    publish_now=False,
                    progress_callback=lambda msg: set_schedule_progress(
                        key=item_key,
                        step=msg,
                        status="running",
                        action="schedule",
                        extra={"scheduled_ist": scheduled_ist_str}
                    )
                )
            fresh_db = load_reposts_db()
            for r in fresh_db:
                if r.get("id") == repost_id:
                    r["ig_native_scheduled"] = True
                    r["scheduled_ist"] = scheduled_ist_str
                    r["scheduled_at"] = scheduled_iso
                    r["schedule_display"] = scheduled_display
                    r["auto_publish"] = False
                    r["schedule_error"] = None
                    break
            save_reposts_db(fresh_db)

            set_schedule_progress(
                key=item_key,
                step=f"Confirmed on Instagram Servers ({scheduled_ist_str} IST)",
                status="success",
                action="schedule",
                extra={"scheduled_ist": scheduled_ist_str}
            )
        except Exception as e:
            err_msg = str(e)
            print(f"[!] Instagram native scheduler repost error: {err_msg}", flush=True)
            fresh_db = load_reposts_db()
            for r in fresh_db:
                if r.get("id") == repost_id:
                    r["ig_native_scheduled"] = False
                    r["auto_publish"] = False
                    r["schedule_error"] = f"{err_msg} (Inspect work/last_ig_schedule.png)"
                    break
            save_reposts_db(fresh_db)

            set_schedule_progress(
                key=item_key,
                step=f"Failed: {err_msg}",
                status="error",
                action="schedule",
                error=err_msg
            )

    threading.Thread(target=_bg_native_repost, daemon=True).start()

    return {
        "success": True,
        "status": "scheduled",
        "repost_id": repost_id,
        "scheduled_ist": scheduled_ist_str,
        "schedule_display": scheduled_display,
        "auto_publish": True,
        "ig_native_scheduled": target.get("ig_native_scheduled", False),
        "caption": caption,
        "repost": target
    }


@router.post("/api/reposts/{repost_id}/unschedule")
def api_unschedule_repost(repost_id: str):
    """Sets auto_publish: false for a repost and deletes scheduled Reel from Instagram server."""
    db = load_reposts_db()
    target = None
    for item in db:
        if item.get("id") == repost_id:
            target = item
            break

    if not target:
        raise HTTPException(status_code=404, detail=f"Repost {repost_id} not found")

    was_ig_scheduled = bool(target.get("ig_native_scheduled"))
    profile_key = target.get("profile") or "global_general"
    old_scheduled_ist = target.get("scheduled_ist")
    caption = target.get("caption", "")
    item_key = f"repost_{repost_id}"

    target["auto_publish"] = False
    target["ig_native_scheduled"] = False
    target["schedule_error"] = None
    save_reposts_db(db)

    bg_deleting = bool(was_ig_scheduled and is_playwright_authenticated(profile_key))
    if bg_deleting:
        set_schedule_progress(
            key=item_key,
            step="Cancelling schedule: removing Reel from Instagram servers...",
            status="running",
            action="delete"
        )

        def _bg_repost_delete():
            try:
                res = delete_scheduled_reel_on_instagram(
                    profile_key=profile_key,
                    scheduled_ist=old_scheduled_ist,
                    caption_snippet=caption,
                    progress_callback=lambda msg: set_schedule_progress(
                        key=item_key,
                        step=msg,
                        status="running",
                        action="delete"
                    )
                )
                succ_msg = "Confirmed: Reel deleted from Instagram server." if res.get("deleted") else "Cancelled locally (no scheduled content found on Instagram)."
                set_schedule_progress(
                    key=item_key,
                    step=succ_msg,
                    status="success",
                    action="delete"
                )
            except Exception as e:
                set_schedule_progress(
                    key=item_key,
                    step=f"Server deletion note: {e}",
                    status="error",
                    action="delete",
                    error=str(e)
                )

        threading.Thread(target=_bg_repost_delete, daemon=True).start()
    else:
        set_schedule_progress(
            key=item_key,
            step="Scheduled auto-post cancelled.",
            status="idle",
            action="delete"
        )

    return {
        "success": True,
        "status": "unscheduled",
        "bg_deleting": bg_deleting,
        "repost_id": repost_id,
        "auto_publish": False,
        "ig_native_scheduled": False,
        "repost": target
    }


@router.post("/api/reposts/{repost_id}/delete-instagram")
def api_delete_repost_from_instagram(repost_id: str):
    """
    Deletes the Reel directly from Instagram servers/account:
    - If already published (posted=True): deletes published Reel from user's Instagram profile (or via Graph API).
    - If scheduled (ig_native_scheduled=True): deletes scheduled Reel from Instagram's scheduled content calendar.
    """
    db = load_reposts_db()
    target = None
    for item in db:
        if item.get("id") == repost_id:
            target = item
            break

    if not target:
        raise HTTPException(status_code=404, detail=f"Repost {repost_id} not found")

    is_posted = bool(target.get("posted"))
    profile_key = target.get("profile") or "global_general"
    item_key = f"repost_{repost_id}"

    action_label = "published Reel" if is_posted else "scheduled Reel"
    set_schedule_progress(
        key=item_key,
        step=f"Deleting {action_label} from Instagram...",
        status="running",
        action="delete"
    )

    def _bg_delete():
        try:
            res = delete_reel_from_instagram(
                profile_key=profile_key,
                item_meta=target,
                is_posted=is_posted,
                progress_callback=lambda msg: set_schedule_progress(
                    key=item_key,
                    step=msg,
                    status="running",
                    action="delete"
                )
            )
            fresh_db = load_reposts_db()
            for r in fresh_db:
                if r.get("id") == repost_id:
                    if is_posted:
                        r["posted"] = False
                        r["deleted_from_ig_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        r["ig_media_id"] = None
                    else:
                        r["ig_native_scheduled"] = False
                        r["auto_publish"] = False
                        r["deleted_from_ig_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    r["schedule_error"] = None
                    break
            save_reposts_db(fresh_db)

            del_msg = f"Confirmed: Reel deleted from Instagram ({'Profile' if is_posted else 'Scheduled content'})."
            set_schedule_progress(
                key=item_key,
                step=del_msg,
                status="success",
                action="delete"
            )
        except Exception as e:
            err_msg = str(e)
            print(f"[!] Error deleting repost from Instagram: {err_msg}", flush=True)
            set_schedule_progress(
                key=item_key,
                step=f"Failed to delete from Instagram: {err_msg}",
                status="error",
                action="delete",
                error=err_msg
            )

    threading.Thread(target=_bg_delete, daemon=True).start()

    return {
        "success": True,
        "message": f"Initiated deletion of {action_label} from Instagram",
        "repost_id": repost_id
    }


@router.delete("/api/reposts/{repost_id}")
def api_delete_repost(repost_id: str):
    """Delete repost files and entry from output/reposts/reposts.json."""
    success = delete_repost(repost_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Repost {repost_id} not found")
    return {"success": True, "message": f"Deleted repost {repost_id}"}


@router.post("/api/reposts/{repost_id}/copy-file")
async def api_copy_repost_file(repost_id: str):
    """Copy the repost's MP4 file directly into Windows clipboard for Ctrl+V upload."""
    db = load_reposts_db()
    target = None
    for item in db:
        if item.get("id") == repost_id:
            target = item
            break

    if not target:
        raise HTTPException(status_code=404, detail=f"Repost {repost_id} not found")

    mp4_str = (target.get("mp4_path") or "").strip()
    if not mp4_str or not Path(mp4_str).is_file():
        raise HTTPException(status_code=404, detail=f"Repost video file {mp4_str} not found on disk")
    mp4_path = Path(mp4_str)

    abs_path = str(mp4_path.resolve())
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

    return {"success": True, "message": f"Copied {mp4_path.name} to clipboard", "path": abs_path}


@router.post("/api/reposts/schedule/recalculate")
def api_recalculate_repost_schedule(req: Optional[RecalculateRepostScheduleRequest] = None):
    """
    Recalculate and assign future peak upload slots in IST across all unposted reposts
    starting from the current IST clock, using the profile's schedule preset and pacing.
    """
    db = load_reposts_db()
    if not db:
        return {
            "success": True,
            "updated_count": 0,
            "message": "No saved reposts found"
        }

    target_profile = (req.profile if req and req.profile else None)

    # Filter unposted reposts
    unposted = []
    for r in db:
        if r.get("posted"):
            continue
        if target_profile and (r.get("profile") or "india_gaming") != target_profile:
            continue
        unposted.append(r)

    if not unposted:
        return {
            "success": True,
            "updated_count": 0,
            "message": "No unposted reposts to schedule"
        }

    from core.config_manager import get_active_profile
    prof_name, prof_dict = get_active_profile(target_profile)

    pacing = (req.pacing if req and req.pacing else prof_dict.get("pacing", "2/day"))
    if pacing not in ("2/day", "3/day"):
        pacing = "2/day"

    schedule_preset = (req.schedule_preset if req and req.schedule_preset else prof_dict.get("schedule_preset", "india_gaming"))
    if schedule_preset not in ("india_gaming", "dual_global"):
        schedule_preset = "india_gaming"

    slots = calculate_schedule_slots(
        count=len(unposted),
        pacing=pacing,
        start_from=None,
        enforce_prime_start=True,
        schedule_preset=schedule_preset
    )

    for r, slot_dt in zip(unposted, slots):
        r["scheduled_at"] = slot_dt.isoformat()
        r["scheduled_ist"] = slot_dt.strftime("%Y-%m-%d %H:%M")
        r["schedule_display"] = format_schedule_display(slot_dt)
        r["posted"] = False
        r["posted_at"] = None
        r["published_at_ist"] = None
        r["schedule_error"] = None

    save_reposts_db(db)

    preset_label = "India Gaming (7:30 PM, 10:30 PM, 2:00 PM IST)" if schedule_preset == "india_gaming" else "India + US (8:00 PM, 12:00 AM, 1:30 PM IST)"
    return {
        "success": True,
        "updated_count": len(unposted),
        "pacing": pacing,
        "schedule_preset": schedule_preset,
        "message": f"Reassigned {len(unposted)} unposted repost(s) in IST ({pacing} · {preset_label})"
    }


class RepostYoutubePublishRequest(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    privacy_status: Optional[str] = None
    schedule: Optional[bool] = False
    scheduled_ist: Optional[str] = None


@router.post("/api/reposts/{repost_id}/metadata")
def api_update_repost_metadata(repost_id: str, req: RepostMetadataUpdateRequest):
    """Persist edited Instagram caption, YouTube title, and YouTube description for a repost."""
    db = load_reposts_db()
    target = next((r for r in db if r.get("id") == repost_id), None)
    if not target:
        raise HTTPException(status_code=404, detail=f"Repost {repost_id} not found")

    if req.caption is not None:
        target["caption"] = req.caption.strip()
    if req.yt_title is not None:
        target["yt_title"] = req.yt_title.strip()
    if req.yt_description is not None:
        target["yt_description"] = req.yt_description.strip()
    save_reposts_db(db)
    return {"success": True, "repost": target}


@router.post("/api/reposts/{repost_id}/publish-yt")
async def api_publish_repost_youtube(repost_id: str, req: Optional[RepostYoutubePublishRequest] = None):
    """Upload or schedule (via publishAt) a finalized repost directly on YouTube Shorts."""
    from core.yt_publisher import execute_youtube_action
    from core.config_manager import get_active_profile

    db = load_reposts_db()
    target = next((r for r in db if r.get("id") == repost_id), None)
    if not target:
        raise HTTPException(status_code=404, detail=f"Repost {repost_id} not found")

    mp4_str = (target.get("mp4_path") or "").strip()
    if not mp4_str or not Path(mp4_str).is_file():
        raise HTTPException(status_code=404, detail=f"Repost video file {mp4_str} not found on disk")

    prof_key = target.get("profile") or "global_general"
    _, prof_dict = get_active_profile(prof_key)
    yt_cfg = prof_dict.get("youtube", {}) if isinstance(prof_dict, dict) else {}

    title = (req.title if req and req.title else None) or target.get("yt_title") or target.get("title") or "Viral Short #shorts"
    desc = (req.description if req and req.description else None) or target.get("yt_description") or target.get("caption") or ""
    if req and req.title is not None and req.title.strip():
        target["yt_title"] = req.title.strip()
    if req and req.description is not None and req.description.strip():
        target["yt_description"] = req.description.strip()
    privacy = (req.privacy_status if req and req.privacy_status else None) or yt_cfg.get("privacy_status", "public")
    do_sched = bool(req and req.schedule)
    sched_ist_in = (req.scheduled_ist or "").strip() if req else ""

    try:
        res = await asyncio.to_thread(
            execute_youtube_action,
            clip_path=mp4_str,
            title=title,
            description=desc,
            privacy_status=privacy,
            schedule=do_sched,
            scheduled_ist=sched_ist_in or target.get("yt_scheduled_ist") or target.get("scheduled_ist"),
            fallback_scheduled_at=target.get("yt_scheduled_at") or target.get("scheduled_at"),
            profile_name=prof_key,
        )
        target.update(res.pop("state", {}))
        save_reposts_db(db)
        return {"success": True, "repost": target, **res}
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        target["yt_schedule_error"] = str(e)
        save_reposts_db(db)
        raise HTTPException(status_code=500, detail=f"YouTube upload failed: {e}")
