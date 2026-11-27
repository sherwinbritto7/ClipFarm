"""
API Ingest and Suggestions Routes for Clip Farm Studio
Handles video ingestion jobs, live SSE streaming logs, active livestream control,
and watched channel suggestion scanning (without auto-ingest).
"""

import json
import asyncio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from web.state import (
    ingest_manager,
    IngestRequest,
    DismissSuggestionRequest,
    WatchlistActionRequest,
    WORK_DIR
)
from core.watch_channels import (
    load_suggestions,
    get_grouped_suggestions,
    load_watchlist_channels,
    check_channels_for_suggestions,
    dismiss_suggestion,
    add_watchlist_channel,
    remove_watchlist_channel
)

router = APIRouter()


@router.post("/api/ingest")
async def start_ingest(req: IngestRequest):
    """Start video ingest, viral hook selection, and rendering pipeline in background (supports single URL or batch queue)."""
    targets = []
    if req.urls and isinstance(req.urls, list):
        targets = [u.strip() for u in req.urls if u and u.strip()]
    elif req.url:
        targets = [u.strip() for u in req.url.splitlines() if u.strip()]

    if not targets:
        raise HTTPException(status_code=400, detail="No valid URL(s) or file path(s) provided")

    mode = req.mode or "auto"
    auto_render = True if req.auto_render is None else bool(req.auto_render)
    clean_source = bool(req.clean_source) if req.clean_source is not None else False
    live_duration = req.live_duration or "vod"

    if ingest_manager.is_running:
        raise HTTPException(status_code=409, detail="A pipeline job is already running on the GPU")

    job_id = await ingest_manager.start_job(
        targets,
        mode=mode,
        auto_render=auto_render,
        clean_source=clean_source,
        live_duration=live_duration
    )
    return {
        "job_id": job_id,
        "status": "started",
        "targets": targets,
        "queue_size": len(targets),
        "mode": mode,
        "auto_render": auto_render,
        "clean_source": clean_source,
        "live_duration": live_duration
    }


@router.get("/api/ingest/status")
def get_ingest_status():
    """Check current status of the ingest job."""
    return {
        "is_running": ingest_manager.is_running,
        "job_id": ingest_manager.current_job_id,
        "url": ingest_manager.current_url,
        "exit_code": ingest_manager.exit_code,
        "logs_count": len(ingest_manager.log_history)
    }


@router.get("/api/ingest/checkpoint")
def get_ingest_checkpoint():
    """Check if there is an interrupted or resumable job in work/pipeline_state.json."""
    from core.ingest import get_resumable_job, load_pipeline_state
    job = get_resumable_job()
    state = load_pipeline_state()
    return {
        "has_resumable": bool(job),
        "job": job,
        "state": state
    }


@router.post("/api/ingest/resume")
async def resume_ingest():
    """Resume the incomplete or interrupted job from its checkpoint."""
    if ingest_manager.is_running:
        raise HTTPException(status_code=409, detail="A pipeline job is already running on the GPU")
    job_id = await ingest_manager.resume_job()
    return {
        "success": True,
        "job_id": job_id,
        "message": "Resumed pipeline job from checkpoint."
    }


@router.post("/api/ingest/checkpoint/clear")
def clear_ingest_checkpoint():
    """Dismiss/clear the incomplete checkpoint state."""
    from core.ingest import load_pipeline_state, save_pipeline_state
    state = load_pipeline_state()
    if state:
        state["completed"] = True
        save_pipeline_state(state)
    return {
        "success": True,
        "message": "Checkpoint dismissed."
    }


@router.get("/api/ingest/stream")
async def stream_ingest_logs(request: Request):
    """SSE endpoint streaming live stdout/stderr logs from clipfarm.py ingest."""
    q: asyncio.Queue = asyncio.Queue()
    ingest_manager.subscribers.add(q)

    async def event_generator():
        try:
            for prev_line in ingest_manager.log_history:
                safe_json = json.dumps(prev_line)
                yield f"data: {safe_json}\n\n"

            if not ingest_manager.is_running and ingest_manager.exit_code is not None:
                yield f"event: done\ndata: {json.dumps({'exit_code': ingest_manager.exit_code, 'was_cancelled': ingest_manager.was_cancelled})}\n\n"
                return

            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue

                if isinstance(item, dict) and "exit_code" in item:
                    yield f"event: done\ndata: {json.dumps(item)}\n\n"
                    break
                elif item is None:
                    yield f"event: done\ndata: {json.dumps({'exit_code': ingest_manager.exit_code, 'was_cancelled': ingest_manager.was_cancelled})}\n\n"
                    break
                else:
                    safe_json = json.dumps(item)
                    yield f"data: {safe_json}\n\n"
        finally:
            ingest_manager.subscribers.discard(q)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


@router.post("/api/ingest/cancel")
async def cancel_ingest():
    """Cancel the active ingest job."""
    if not ingest_manager.is_running:
        return {"success": False, "message": "No active ingest job to cancel"}
    success = await ingest_manager.cancel()
    return {"success": success, "message": "Ingest job cancelled" if success else "Failed to cancel"}


@router.post("/api/ingest/finish-capture")
async def finish_live_capture():
    """Signals active live stream capture in clipfarm.py to stop recording early and proceed to transcribe + render."""
    stop_file = WORK_DIR / ".stop_capture"
    stop_rec = WORK_DIR / ".stop_recording"
    try:
        stop_file.touch()
        stop_rec.touch()
        ingest_manager._log("[LIVE-REC] 'Stop Rec' requested. Stopping stream recorder while pipeline processes recorded video...")
        return {"success": True, "message": "Signal sent to finalize live capture early."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to signal live capture stop: {e}")


@router.post("/api/ingest/stop-recording")
async def stop_live_recording_endpoint():
    """Signals active livestream capture in clipfarm.py to stop stream recording and continue processing recorded footage."""
    stop_file = WORK_DIR / ".stop_capture"
    stop_rec = WORK_DIR / ".stop_recording"
    try:
        stop_file.touch()
        stop_rec.touch()
        ingest_manager._log("[LIVE-REC] 'Stop Rec' requested. Stopping stream recorder while pipeline processes recorded video...")
        return {"success": True, "message": "Stream recording stopped. Pipeline is transcribing & clipping recorded footage..."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to signal stop recording: {e}")


@router.post("/api/ingest/resume-recording")
async def resume_live_recording_endpoint():
    """
    Resumes recording from the live stream. If the pipeline is currently in paused standby,
    signals work/.resume_capture. If the job had completed, re-launches live monitoring.
    """
    resume_file = WORK_DIR / ".resume_capture"
    stop_file = WORK_DIR / ".stop_capture"
    stop_rec = WORK_DIR / ".stop_recording"

    try:
        if stop_file.exists():
            stop_file.unlink()
        if stop_rec.exists():
            stop_rec.unlink()
    except Exception:
        pass

    if ingest_manager.is_running and ingest_manager.process:
        try:
            resume_file.touch()
            ingest_manager._log("[LIVE-REC] 'Resume Recording' requested. Resuming live stream capture from stream...")
            return {"success": True, "message": "Resumed livestream recording."}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to signal resume: {e}")
    else:
        target = ingest_manager.last_targets[0] if ingest_manager.last_targets else ""
        if not target or target.startswith("Batch Queue"):
            meta_path = WORK_DIR / "source_meta.json"
            if meta_path.exists():
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        sm = json.load(f)
                        target = sm.get("target", "")
                except Exception:
                    pass
        if not target:
            target = ingest_manager.current_url or ""
        if not target:
            raise HTTPException(status_code=400, detail="No active or previous livestream URL found to resume.")

        job_id = await ingest_manager.start_job(
            targets=[target],
            mode=ingest_manager.last_mode or "auto",
            auto_render=ingest_manager.last_auto_render if ingest_manager.last_auto_render is not None else True,
            clean_source=False,
            live_duration="live_auto"
        )
        return {"success": True, "job_id": job_id, "message": f"Resumed livestream recording on {target}"}


@router.get("/api/suggestions")
def get_suggestions_endpoint():
    """Get active creator upload suggestions grouped by creator, plus watchlist."""
    return {
        "suggestions": load_suggestions(),
        "creators": get_grouped_suggestions(),
        "watchlist": load_watchlist_channels()
    }


@router.post("/api/suggestions/check")
async def check_suggestions_endpoint():
    """Poll channels in watchlist.txt for new uploads (suggestions only, NO auto-ingest)."""
    loop = asyncio.get_event_loop()
    items = await loop.run_in_executor(None, check_channels_for_suggestions)
    return {
        "suggestions": items,
        "creators": get_grouped_suggestions(),
        "watchlist": load_watchlist_channels(),
        "count": len(items)
    }


@router.post("/api/suggestions/dismiss")
def dismiss_suggestion_endpoint(req: DismissSuggestionRequest):
    """Dismiss a suggestion and mark ID as processed."""
    updated = dismiss_suggestion(req.id)
    return {
        "success": True,
        "suggestions": updated,
        "creators": get_grouped_suggestions(),
        "count": len(updated)
    }


@router.get("/api/watchlist")
def get_watchlist_endpoint():
    """Get list of watched creator channels."""
    return {"watchlist": load_watchlist_channels()}


@router.post("/api/watchlist/add")
def add_watchlist_endpoint(req: WatchlistActionRequest):
    """Add a creator channel to watchlist.txt."""
    success = add_watchlist_channel(req.url)
    return {
        "success": success,
        "watchlist": load_watchlist_channels(),
        "creators": get_grouped_suggestions()
    }


@router.post("/api/watchlist/remove")
def remove_watchlist_endpoint(req: WatchlistActionRequest):
    """Remove a creator channel from watchlist.txt and purge its pending suggestions."""
    success = remove_watchlist_channel(url=req.url or "", handle=req.handle or "")
    return {
        "success": success,
        "watchlist": load_watchlist_channels(),
        "creators": get_grouped_suggestions()
    }
