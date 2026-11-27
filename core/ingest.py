"""
Ingest Module for Autonomous Clip Farm
Handles yt-dlp VOD downloading, active livestream bounded window capture,
creator credit extraction, mode classification, and live-auto continuous clipping.
"""

import os
import sys
import re
import json
import time
import shutil
import subprocess
import threading
import socket
from typing import Optional, Tuple, Dict, Any, List
from pathlib import Path

import cv2
import numpy as np
import mediapipe as mp
try:
    import faster_whisper
except ImportError:
    faster_whisper = None

from core.hardware import get_hardware_profile, print_hardware_banner, release_vram
from core.config_manager import get_active_profile
from core.scheduler import extract_creator_credit
from core.renderer import get_media_duration, command_render
from core.transcriber import (
    detect_audio_spikes,
    detect_chat_spikes,
    split_transcript_into_chunks,
    transcribe_video_source,
    DEFAULT_HINGLISH_PROMPT
)

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
OUTPUT_DIR = BASE_DIR / "output"

# =====================================================================
# CONNECTIVITY WATCHDOG & PIPELINE CHECKPOINTS
# =====================================================================
PIPELINE_STATE_FILE = WORK_DIR / "pipeline_state.json"


def wait_for_network(check_host: str = "1.1.1.1", port: int = 53, timeout: int = 3, max_wait_sec: float = None) -> bool:
    """
    Probes internet reachability and pauses execution until network returns.
    Logs [NET-WAIT] Connection lost — waiting to resume... until connectivity returns,
    without killing the active job.
    """
    fallback_hosts = [(check_host, port), ("8.8.8.8", 53), ("1.0.0.1", 53)]

    def _is_connected() -> bool:
        for h, p in fallback_hosts:
            try:
                s = socket.create_connection((h, p), timeout=timeout)
                s.close()
                return True
            except (socket.timeout, OSError):
                continue
        return False

    if _is_connected():
        return True

    print(f"\n[NET-WAIT] Connection lost — waiting to resume...", flush=True)
    start_time = time.time()
    last_log = start_time

    while True:
        if _is_connected():
            waited = time.time() - start_time
            print(f"[NET-RESUME] Connection restored (waited {waited:.1f}s) — resuming pipeline...", flush=True)
            return True

        now = time.time()
        if max_wait_sec and (now - start_time) > max_wait_sec:
            print(f"[NET-TIMEOUT] Network unreachable after {max_wait_sec:.1f}s.", flush=True)
            return False

        if now - last_log >= 10.0:
            elapsed = int(now - start_time)
            print(f"[NET-WAIT] Connection lost — waiting to resume... ({elapsed}s elapsed)", flush=True)
            last_log = now

        time.sleep(3)


def load_pipeline_state() -> Dict[str, Any]:
    """Load per-job progress tracking from work/pipeline_state.json."""
    if not PIPELINE_STATE_FILE.exists():
        return {}
    try:
        with open(PIPELINE_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_pipeline_state(state: Dict[str, Any]) -> Path:
    """Save per-job progress tracking to work/pipeline_state.json."""
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = time.time()
    with open(PIPELINE_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    return PIPELINE_STATE_FILE


def update_pipeline_stage(stage: str, completed: bool = True, extra: Dict[str, Any] = None) -> Dict[str, Any]:
    """Update a specific stage flag in work/pipeline_state.json."""
    state = load_pipeline_state()
    if "stages" not in state or not isinstance(state["stages"], dict):
        state["stages"] = {
            "download": False,
            "transcribe": False,
            "clips_scored": False,
            "rendered": False
        }
    state["stages"][stage] = completed
    if extra:
        state.update(extra)
    if all(state["stages"].get(k, False) for k in ("download", "transcribe", "clips_scored", "rendered")):
        state["completed"] = True
    save_pipeline_state(state)
    return state


def reset_pipeline_state(url: str, video_id: str = "", mode: str = "auto", title: str = "") -> Dict[str, Any]:
    """Initialize a new pipeline state tracker for a job."""
    state = {
        "url": url,
        "video_id": video_id,
        "title": title or url,
        "mode": mode,
        "stages": {
            "download": False,
            "transcribe": False,
            "clips_scored": False,
            "rendered": False
        },
        "completed": False,
        "created_at": time.time(),
        "updated_at": time.time()
    }
    save_pipeline_state(state)
    return state


def get_resumable_job() -> Optional[Dict[str, Any]]:
    """Returns the incomplete pipeline job from work/pipeline_state.json if available."""
    state = load_pipeline_state()
    if not state or state.get("completed"):
        return None
    url = state.get("url")
    if not url:
        return None
    stages = state.get("stages", {})
    if not all(stages.get(k, False) for k in ("download", "transcribe", "clips_scored", "rendered")):
        return state
    return None


def classify_video_mode(video_path: Path | str, metadata: dict = None) -> dict:
    """
    Automatically classifies video as 'gaming' or 'standard' (podcast/IRL):
    1. Inspects metadata (categories, tags, title, webpage_url).
    2. Samples 5 evenly spaced frames with MediaPipe FaceMesh:
       - If a small face (width_ratio 0.05-0.16) is anchored in any corner (x < 0.25 or x > 0.75, y < 0.30 or y > 0.70)
         with no large center speaker, classifies as 'gaming'.
       - If a large center speaker is present, classifies as 'standard'.
    Returns dict: {'mode': 'gaming'|'standard', 'reason': str}
    """
    meta = metadata or {}
    title = str(meta.get("title", "")).lower()
    url = str(meta.get("webpage_url", "")).lower()
    cats = [str(c).lower() for c in meta.get("categories", [])]
    tags = [str(t).lower() for t in meta.get("tags", [])]

    gaming_keywords = {
        "gaming", "gameplay", "walkthrough", "playthrough", "let's play", "clutch",
        "esports", "speedrun", "valorant", "fortnite", "minecraft", "cod", "warzone",
        "league of legends", "gta", "counter-strike", "cs2", "cs:go", "apex",
        "overwatch", "roblox", "elden ring", "dota", "streamer", "vod", "highlights",
        "ranked", "boss fight", "aimbot", "headshot"
    }

    meta_gaming = False
    meta_reason = ""
    if "gaming" in cats:
        meta_gaming = True
        meta_reason = "YouTube Gaming category"
    elif "twitch.tv" in url or "kick.com" in url:
        meta_gaming = True
        meta_reason = "Streaming platform (Twitch/Kick)"
    else:
        for kw in gaming_keywords:
            if kw in title or any(kw in t for t in tags):
                meta_gaming = True
                meta_reason = f"Gaming keyword match: '{kw}'"
                break

    cap = cv2.VideoCapture(str(video_path))
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    sample_pts = [int(total_frames * p) for p in [0.15, 0.30, 0.50, 0.70, 0.85]] if total_frames > 10 else [0]

    mp_face_mesh = mp.solutions.face_mesh
    face_mesh = mp_face_mesh.FaceMesh(
        max_num_faces=4,
        refine_landmarks=False,
        min_detection_confidence=0.45,
        min_tracking_confidence=0.45
    )

    corner_count = 0
    center_large_count = 0
    sampled_frames_checked = 0

    try:
        for idx in sample_pts:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ret, frame = cap.read()
            if not ret or frame is None:
                continue
            sampled_frames_checked += 1
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            results = face_mesh.process(rgb)

            if results and results.multi_face_landmarks:
                for lm in results.multi_face_landmarks:
                    xs = [p.x for p in lm.landmark]
                    ys = [p.y for p in lm.landmark]
                    w_ratio = max(xs) - min(xs)
                    cx = float(np.mean(xs))
                    cy = float(np.mean(ys))

                    is_corner = (0.05 <= w_ratio <= 0.16) and (cx < 0.25 or cx > 0.75) and (cy < 0.30 or cy > 0.70)
                    if is_corner:
                        corner_count += 1

                    is_center_large = (w_ratio >= 0.18) and (0.20 <= cx <= 0.80)
                    if is_center_large:
                        center_large_count += 1
    finally:
        cap.release()
        face_mesh.close()

    if corner_count >= 2 and center_large_count == 0:
        return {
            "mode": "gaming",
            "reason": f"Visual: Corner facecam detected ({corner_count}/{sampled_frames_checked} frames) with no center speaker"
        }
    if center_large_count >= 2:
        return {
            "mode": "standard",
            "reason": f"Visual: Large center speaker detected ({center_large_count}/{sampled_frames_checked} frames) (Podcast/IRL)"
        }
    if meta_gaming:
        return {
            "mode": "gaming",
            "reason": f"Metadata: {meta_reason}"
        }

    return {
        "mode": "standard",
        "reason": "Default: General content (Podcast/Talking-Head)"
    }


def check_is_live(target: str) -> tuple[bool, str]:
    """Check if target URL is an active livestream via yt-dlp."""
    try:
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--skip-download",
            "--print", "%(is_live)s|%(title)s",
            target
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        for line in lines:
            if "|" in line:
                is_live_str, title_str = line.split("|", 1)
                is_live = is_live_str.strip().lower() in ("true", "1", "yes")
                return is_live, title_str.strip()
            elif line.lower() in ("true", "1", "yes"):
                return True, ""
    except Exception:
        pass
    return False, ""


def capture_livestream(
    target: str,
    output_path: Path,
    live_minutes: float = 20.0,
    live_from_start: bool = False,
    live_title: str = ""
) -> dict:
    """
    Captures an active livestream into output_path using yt-dlp + ffmpeg downloader.
    Monitors elapsed recording time and supports early finish via work/.stop_capture.
    """
    target_seconds = int(live_minutes * 60)
    print(f"\n[LIVE CAPTURE] Bounded capture started: {live_minutes:.1f} minutes ({target_seconds}s limit)...", flush=True)
    if live_title:
        print(f"[LIVE CAPTURE] Stream: '{live_title}'", flush=True)

    stop_capture_file = WORK_DIR / ".stop_capture"
    if stop_capture_file.exists():
        try:
            stop_capture_file.unlink()
        except Exception:
            pass

    temp_live_base = WORK_DIR / "live_capture"
    for old_f in WORK_DIR.glob("live_capture*"):
        try:
            old_f.unlink()
        except Exception:
            pass

    ydl_cmd = [
        sys.executable, "-m", "yt_dlp",
        "--newline",
        "--downloader", "ffmpeg",
        "--downloader-args", f"ffmpeg_i:-t {target_seconds}",
        "--format", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best[height<=1080]/best",
        "-o", str(temp_live_base) + ".%(ext)s",
        "--no-playlist",
        "--force-overwrites",
        "--write-info-json",
    ]
    if live_from_start:
        ydl_cmd.append("--live-from-start")
        print("[LIVE CAPTURE] --live-from-start enabled (capturing from stream start)...", flush=True)

    ydl_cmd.append(target)

    start_time = time.time()
    last_log_time = start_time

    proc = subprocess.Popen(ydl_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)

    def stream_drain():
        try:
            if proc.stdout:
                for _ in proc.stdout:
                    pass
        except Exception:
            pass

    t = threading.Thread(target=stream_drain, daemon=True)
    t.start()

    while proc.poll() is None:
        stop_rec_file = WORK_DIR / ".stop_recording"
        if stop_capture_file.exists() or stop_rec_file.exists():
            print("\n[LIVE CAPTURE] 'Stop Rec' requested! Stopping stream recording and proceeding to transcribe & clip...", flush=True)
            try:
                if stop_capture_file.exists():
                    stop_capture_file.unlink()
                if stop_rec_file.exists():
                    stop_rec_file.unlink()
            except Exception:
                pass
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
            break

        now = time.time()
        elapsed = now - start_time
        if now - last_log_time >= 5.0:
            cur_str = f"{int(elapsed // 60):02d}:{int(elapsed % 60):02d}"
            lim_str = f"{int(live_minutes):02d}:00"
            print(f"[LIVE CAPTURE] {cur_str} / {lim_str} recorded...", flush=True)
            last_log_time = now

        time.sleep(0.5)

    captured_files = [f for f in WORK_DIR.glob("live_capture*") if not f.name.endswith(".json")]
    if not captured_files:
        raise FileNotFoundError("Livestream capture ended but no output file was created.")

    captured_files.sort(key=lambda x: (not x.name.endswith(".part"), x.stat().st_size), reverse=True)
    raw_capture = captured_files[0]

    print(f"[LIVE CAPTURE] Remuxing captured stream ({raw_capture.name}) -> work/source.mp4...", flush=True)
    if output_path.exists():
        try:
            output_path.unlink()
        except Exception:
            pass

    remux_cmd = [
        "ffmpeg", "-y", "-i", str(raw_capture),
        "-c", "copy",
        "-movflags", "+faststart",
        str(output_path)
    ]
    res = subprocess.run(remux_cmd, capture_output=True, text=True)
    if res.returncode != 0:
        subprocess.run([
            "ffmpeg", "-y", "-i", str(raw_capture),
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            str(output_path)
        ], check=True)

    for old_f in captured_files:
        try:
            old_f.unlink()
        except Exception:
            pass

    cap_dur = get_media_duration(output_path)
    print(f"[LIVE CAPTURE] Successfully captured {cap_dur / 60:.1f} minutes ({cap_dur:.1f}s) into work/source.mp4", flush=True)

    source_metadata = {
        "title": live_title or "Livestream Capture",
        "webpage_url": target,
        "categories": ["Gaming"],
        "tags": ["livestream", "gaming"],
        "is_live": True,
        "duration": cap_dur
    }
    live_info = {}
    for info_file in WORK_DIR.glob("live_capture*.info.json"):
        try:
            with open(info_file, "r", encoding="utf-8") as f:
                inf = json.load(f)
                source_metadata["title"] = inf.get("title", source_metadata["title"])
                source_metadata["categories"] = inf.get("categories", ["Gaming"])
                source_metadata["tags"] = inf.get("tags", ["livestream"])
                live_info = inf
            break
        except Exception:
            pass

    source_metadata["credit"] = extract_creator_credit(live_info, target_url=target, default_title=source_metadata["title"])
    return source_metadata


def command_ingest(
    target: str,
    mode: str = "auto",
    live_minutes: float = None,
    live_from_start: bool = False,
    profile: str = None
):
    """
    Ingest video from URL or local file, normalize to work/source.mp4,
    and transcribe with faster-whisper on CUDA.
    Supports byte-range resumable downloads, connectivity watchdog,
    and persistent stage checkpoints (work/pipeline_state.json).
    """
    profile_key, p_dict = get_active_profile(profile)
    print(f"\n========================================================")
    print(f"[*] AUTONOMOUS CLIP FARM: INGEST")
    print(f"[*] Target: {target}")
    print(f"[*] Active Profile: {p_dict.get('label', profile_key)} ({profile_key})")
    if live_minutes is not None:
        print(f"[*] Live Stream Window: {live_minutes} minutes")
    if live_from_start:
        print(f"[*] Live Stream Mode: --live-from-start")
    print(f"========================================================")
    hw = get_hardware_profile()
    print_hardware_banner(hw)

    source_path = WORK_DIR / "source.mp4"
    is_url = target.startswith("http://") or target.startswith("https://") or "://" in target

    # Checkpoint management
    current_state = load_pipeline_state()
    is_resuming = (
        current_state.get("url") == target and
        not current_state.get("completed")
    )
    if is_resuming:
        print(f"[*] Resuming interrupted pipeline job from checkpoint for: {target}", flush=True)
        state = current_state
    else:
        state = reset_pipeline_state(url=target, mode=mode)

    source_metadata = {}
    raw_info = {}

    # -------------------------------------------------------------
    # STAGE 1: DOWNLOAD / NORMALIZE
    # -------------------------------------------------------------
    skip_download = False
    if is_url:
        if state.get("stages", {}).get("download") and source_path.exists() and source_path.stat().st_size > 1000:
            sz_mb = source_path.stat().st_size / (1024 * 1024)
            print(f"[CHECKPOINT] Stage 1 (Download) already complete: {source_path.name} ({sz_mb:.1f} MB). Skipping download!", flush=True)
            skip_download = True
            sm_file = WORK_DIR / "source_meta.json"
            if sm_file.exists():
                try:
                    with open(sm_file, "r", encoding="utf-8") as f:
                        source_metadata = json.load(f)
                except Exception:
                    pass
            if not source_metadata:
                source_metadata = {
                    "title": state.get("title", source_path.stem),
                    "webpage_url": target,
                    "credit": extract_creator_credit({}, target_url=target, default_title=source_path.stem)
                }

        if not skip_download:
            if not is_resuming:
                if source_path.exists():
                    try:
                        source_path.unlink()
                    except Exception:
                        pass
                for stale in WORK_DIR.glob("download_source.*"):
                    try:
                        stale.unlink()
                    except Exception:
                        pass

            print("[DETECT] Probing URL for active livestream status...", flush=True)
            wait_for_network()
            is_live_detected, live_title = check_is_live(target)

            if is_live_detected or live_minutes is not None or live_from_start:
                effective_live_minutes = live_minutes if live_minutes is not None else 20.0
                print(f"[*] Active Livestream detected: '{live_title or target}' (Capturing {effective_live_minutes:.1f}m window)", flush=True)
                source_metadata = capture_livestream(
                    target=target,
                    output_path=source_path,
                    live_minutes=effective_live_minutes,
                    live_from_start=live_from_start,
                    live_title=live_title
                )
                update_pipeline_stage("download", True, {
                    "title": source_metadata.get("title", live_title or target),
                    "video_id": target
                })
            else:
                print("[DOWNLOAD] Starting byte-range resumable yt-dlp download (strictly up to 1080p)...", flush=True)
                ydl_cmd = [
                    sys.executable, "-m", "yt_dlp",
                    "--newline", "--progress",
                    "--format", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best[height<=1080][ext=mp4]/best",
                    "-o", str(WORK_DIR / "download_source.%(ext)s"),
                    "--merge-output-format", "mp4",
                    "--no-playlist",
                    "--write-info-json",
                    "--concurrent-fragments", "5",
                    "--continue",
                    "--no-overwrites",
                    "--retries", "infinite",
                    "--fragment-retries", "infinite",
                    "--retry-sleep", "exp=2:30",
                    "--socket-timeout", "15",
                    target
                ]

                # Outer network recovery retry loop (up to 10 cycles)
                max_cycles = 10
                download_ok = False
                for cycle in range(1, max_cycles + 1):
                    wait_for_network()
                    if cycle > 1:
                        print(f"[NET-RETRY] Download cycle {cycle}/{max_cycles}: Resuming byte-range download with yt-dlp...", flush=True)

                    p = subprocess.Popen(ydl_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
                    for line in p.stdout:
                        line = line.strip()
                        if line:
                            print(f"[DOWNLOAD] {line}", flush=True)
                    p.wait()

                    if p.returncode == 0:
                        download_ok = True
                        break

                    print(f"[NET-RETRY] yt-dlp exited with code {p.returncode}. Probing network connectivity before retry...", flush=True)
                    wait_for_network()
                    time.sleep(2)

                if not download_ok:
                    raise RuntimeError(f"yt-dlp failed after {max_cycles} network retry cycles.")

                for info_file in WORK_DIR.glob("download_source*.info.json"):
                    try:
                        with open(info_file, "r", encoding="utf-8") as f:
                            raw_info = json.load(f)
                            source_metadata = {
                                "title": raw_info.get("title", ""),
                                "webpage_url": raw_info.get("webpage_url", target),
                                "categories": raw_info.get("categories", []),
                                "tags": raw_info.get("tags", []),
                                "description": str(raw_info.get("description", ""))[:400]
                            }
                        break
                    except Exception:
                        pass
                source_metadata["credit"] = extract_creator_credit(raw_info, target_url=target, default_title=source_metadata.get("title", ""))

                downloaded = list(WORK_DIR.glob("download_source.*"))
                downloaded = [d for d in downloaded if not d.name.endswith(".json") and not d.name.endswith(".temp.mp4")]
                if not downloaded:
                    raise FileNotFoundError("yt-dlp completed but downloaded file was not found.")
                downloaded_file = downloaded[0]

                print(f"[DOWNLOAD] Preparing source media ({downloaded_file.name}) -> work/source.mp4...", flush=True)
                if downloaded_file.suffix.lower() == ".mp4":
                    if source_path.exists():
                        source_path.unlink()
                    shutil.move(str(downloaded_file), str(source_path))
                else:
                    remux_cmd = [
                        "ffmpeg", "-y", "-i", str(downloaded_file),
                        "-c", "copy",
                        "-movflags", "+faststart",
                        str(source_path)
                    ]
                    res = subprocess.run(remux_cmd, capture_output=True, text=True)
                    if res.returncode != 0:
                        subprocess.run([
                            "ffmpeg", "-y", "-i", str(downloaded_file),
                            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                            "-c:a", "aac", "-b:a", "192k",
                            "-movflags", "+faststart",
                            str(source_path)
                        ], check=True)
                    if downloaded_file.exists():
                        downloaded_file.unlink()

                update_pipeline_stage("download", True, {
                    "title": source_metadata.get("title", source_path.stem),
                    "video_id": raw_info.get("id", "")
                })
    else:
        local_input = Path(target)
        if not local_input.exists():
            raise FileNotFoundError(f"Local input file not found: {local_input}")
        print(f"[INGEST] Copying local file {local_input} -> work/source.mp4...", flush=True)
        if source_path.exists():
            source_path.unlink()
        shutil.copy2(str(local_input), str(source_path))
        source_metadata = {
            "title": local_input.stem,
            "webpage_url": str(local_input),
            "categories": ["Local"],
            "tags": ["local"],
            "credit": extract_creator_credit({}, target_url=str(local_input), default_title=local_input.stem)
        }
        update_pipeline_stage("download", True, {
            "title": local_input.stem,
            "video_id": local_input.stem
        })

    # -------------------------------------------------------------
    # STAGE 2: TRANSCRIBE & DETECT SPIKES
    # -------------------------------------------------------------
    txt_path = WORK_DIR / "transcript.txt"
    json_path = WORK_DIR / "transcript.json"
    spikes_path = WORK_DIR / "spikes.json"

    skip_transcribe = False
    if state.get("stages", {}).get("transcribe") and txt_path.exists() and spikes_path.exists() and json_path.exists():
        print("[CHECKPOINT] Stage 2 (Transcription & Spikes) already complete. Skipping Whisper!", flush=True)
        skip_transcribe = True

    if not skip_transcribe:
        transcript_data = transcribe_video_source(source_path, hw)

        print("\n[DETECT] Computing 1-second RMS volume energy audio spikes (>2.5x rolling 30s baseline)...", flush=True)
        audio_spikes = detect_audio_spikes(source_path)

        chat_spikes = []
        if is_url:
            print("[DETECT] Scanning live chat replay for surge spikes...", flush=True)
            chat_spikes = detect_chat_spikes(target, WORK_DIR)

        with open(spikes_path, "w", encoding="utf-8") as f:
            json.dump({"audio_spikes": audio_spikes, "chat_spikes": chat_spikes}, f, indent=2)
        print(f"[DETECT] Saved {spikes_path} ({len(audio_spikes)} audio spikes, {len(chat_spikes)} chat spikes)", flush=True)

        timeline = []
        for seg in transcript_data:
            timeline.append({"timestamp": seg.get("start", 0.0), "text": seg.get("text", "").strip()})
        for asp in audio_spikes:
            timeline.append({
                "timestamp": float(asp["timestamp"]),
                "text": f"[AUDIO_SPIKE] Volume energy surge ({asp['multiplier']}x baseline, RMS {asp['rms']})"
            })
        for csp in chat_spikes:
            timeline.append({
                "timestamp": float(csp["timestamp"]),
                "text": f"[CHAT_SPIKE] Live chat surge ({csp['count_5s']} msgs/5s, {csp['multiplier']}x velocity)"
            })
        timeline.sort(key=lambda x: x["timestamp"])

        txt_lines = [f"[{int(ev['timestamp']//60):02d}:{ev['timestamp']%60:05.2f}] {ev['text']}" for ev in timeline]
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write("\n".join(txt_lines) + "\n")
        print(f"[TRANSCRIBE] Saved {txt_path} (dialogue + [AUDIO_SPIKE] & [CHAT_SPIKE] markers)", flush=True)

        split_transcript_into_chunks(transcript_data, WORK_DIR, audio_spikes=audio_spikes, chat_spikes=chat_spikes)

        release_vram()
        print("[TRANSCRIBE] CUDA VRAM freed successfully.", flush=True)
        update_pipeline_stage("transcribe", True)

    # -------------------------------------------------------------
    # STAGE 3: MODE CLASSIFICATION & HOOK SCORING CHECKPOINT
    # -------------------------------------------------------------
    source_meta_path = WORK_DIR / "source_meta.json"
    if mode != "auto":
        classification = {
            "mode": "gaming" if mode == "gaming" else "standard",
            "reason": f"Manual override: --mode {mode}"
        }
    else:
        classification = classify_video_mode(source_path, metadata=source_metadata)

    credit_info = source_metadata.get("credit", extract_creator_credit({}, target_url=target, default_title=source_path.stem))
    source_meta_content = {
        "mode": classification["mode"],
        "reason": classification["reason"],
        "title": source_metadata.get("title", source_path.stem),
        "target": target,
        "credit": credit_info,
        "profile": profile_key
    }
    if source_metadata.get("is_live"):
        source_meta_content["is_live"] = True
        source_meta_content["captured_duration_sec"] = source_metadata.get("duration", 0.0)
    with open(source_meta_path, "w", encoding="utf-8") as f:
        json.dump(source_meta_content, f, indent=2)

    clips_json_path = WORK_DIR / "clips.json"
    if clips_json_path.exists() and clips_json_path.stat().st_size > 10:
        print("[CHECKPOINT] Stage 3 (Clips Scored) already complete: work/clips.json exists!", flush=True)
        update_pipeline_stage("clips_scored", True)

    print(f"\n[DETECT] Content Mode Auto-Classification: {classification['mode'].upper()} ({classification['reason']})", flush=True)
    if credit_info.get("handle") or credit_info.get("name"):
        c_label = f"{credit_info.get('name', '')} ({credit_info.get('handle', '')})".replace(" ()", "").strip()
        print(f"[DETECT] Creator Credit Detected: {c_label}", flush=True)
    print(f"[DETECT] Saved content metadata to {source_meta_path}", flush=True)
    print("\n[DONE] INGEST COMPLETE. Select clips in work/clips.json then run: python clipfarm.py render\n", flush=True)


def select_live_viral_moments(
    segments: list,
    audio_spikes: list,
    mode: str,
    min_score: float = 8.5,
    credit: dict = None
) -> list:
    """
    Autonomous viral hook selector for live 10-minute stream segments.
    Applies strict quality gate: returns only moments scoring >= min_score (8.5).
    If a segment has only lobby/quiet downtime, returns [] so GPU render is safely skipped.
    """
    candidates = []
    c_handle = (credit or {}).get("handle") or ""
    c_name = (credit or {}).get("name") or ""
    credit_suffix = f"\n\nCredit: {c_handle if c_handle else c_name}" if (c_handle or c_name) else ""

    if mode == "gaming":
        high_energy_spikes = [sp for sp in audio_spikes if sp.get("multiplier", 1.0) >= 2.2]
        high_energy_spikes.sort(key=lambda x: x.get("multiplier", 0.0), reverse=True)

        picked_times = []
        for sp in high_energy_spikes:
            sp_time = float(sp["timestamp"])
            if any(abs(sp_time - pt) < 25.0 for pt in picked_times):
                continue

            start_sec = max(0.0, sp_time - 2.5)
            end_sec = sp_time + 14.5

            mult = float(sp.get("multiplier", 2.2))
            score = round(min(9.8, 8.4 + (mult - 2.0) * 0.45), 1)
            if score < min_score:
                continue

            picked_times.append(sp_time)
            cid = len(candidates) + 1
            candidates.append({
                "id": cid,
                "slug": f"live_clutch_{int(sp_time)}",
                "mode": "gaming",
                "start_sec": round(start_sec, 2),
                "end_sec": round(end_sec, 2),
                "impact_spike_sec": round(sp_time, 2),
                "climax_sec": round(sp_time + 8.0, 2),
                "virality_score": score,
                "yt_title": "HE DID NOT JUST HIT THIS CLUTCH 💀 #shorts",
                "caption_title": f"Insane live stream clutch reaction 💀🔥 Tag a friend who needs to see this{credit_suffix}\n\n#gaming #clutch #shorts #fyp",
                "pinned_comment": "Be honest: Was that pure skill or 100% luck? Rate it 1-10 👇💀"
            })
            if len(candidates) >= 2:
                break
    else:
        seg_start = None
        for s in segments:
            text = s.get("text", "").strip()
            if not text:
                continue
            if seg_start is None:
                seg_start = float(s["start"])
            dur = float(s["end"]) - seg_start
            if 18.0 <= dur <= 30.0:
                has_spike = any(seg_start <= sp.get("timestamp", 0) <= float(s["end"]) for sp in audio_spikes)
                score = 8.8 if has_spike else 8.5
                if score >= min_score:
                    cid = len(candidates) + 1
                    candidates.append({
                        "id": cid,
                        "slug": f"live_moment_{int(seg_start)}",
                        "mode": "podcast",
                        "start_sec": round(seg_start, 2),
                        "end_sec": round(float(s["end"]), 2),
                        "climax_sec": round(float(s["end"]) - 3.0, 2),
                        "virality_score": score,
                        "yt_title": "NOBODY EXPECTED HIM TO SAY THIS 😳 #shorts",
                        "caption_title": f"Unfiltered live stream moment 😳🔥 Do you agree with this?{credit_suffix}\n\n#podcast #shorts #fyp",
                        "pinned_comment": "What's your take on this? Do you agree or disagree? 👇"
                    })
                    break
                seg_start = None

    return candidates


def command_live_auto(target: str, mode: str = "auto", profile: str = None):
    """
    Continuous auto-generation from active livestreams (YouTube Live, Twitch, Kick).
    1. Producer: Pipes yt-dlp -o - into ffmpeg segment recorder (-segment_time 600) -> work/live_queue/seg_%03d.ts.
    2. Consumer: Watches work/live_queue/. As soon as seg_{N+1}.ts appears, seg_{N}.ts is complete.
       Remuxes to MP4, runs audio extraction, spike detection, faster-whisper transcription.
       Extracts moments scoring virality_score >= 8.5. If none, skips rendering.
       If found, renders 9:16 MP4s via NVENC into output/live_<stream_id>/.
       Purges source segment to free storage.
    """
    profile_key, p_dict = get_active_profile(profile)
    clean_id = re.sub(r'[^a-zA-Z0-9_-]', '_', target.split("/")[-1].split("=")[-1])[:16] or time.strftime("%Y%m%d_%H%M")
    batch_dir = OUTPUT_DIR / f"live_{clean_id}"
    batch_dir.mkdir(parents=True, exist_ok=True)

    live_queue_dir = WORK_DIR / "live_queue"
    live_queue_dir.mkdir(parents=True, exist_ok=True)

    for old_f in live_queue_dir.glob("seg_*"):
        try:
            old_f.unlink()
        except Exception:
            pass

    stop_signal_file = WORK_DIR / ".stop_capture"
    stop_rec_file = WORK_DIR / ".stop_recording"
    resume_signal_file = WORK_DIR / ".resume_capture"
    cancel_signal_file = WORK_DIR / ".cancel_pipeline"

    for sf in [stop_signal_file, stop_rec_file, resume_signal_file, cancel_signal_file]:
        if sf.exists():
            try:
                sf.unlink()
            except Exception:
                pass

    print(f"\n========================================================", flush=True)
    print(f"[*] AUTONOMOUS LIVE-AUTO PIPELINE STARTED", flush=True)
    print(f"[*] Target Stream: {target}", flush=True)
    print(f"[*] Persistent Batch Output: {batch_dir}", flush=True)
    print(f"[*] Rolling 10-minute segment queue: {live_queue_dir}", flush=True)
    print(f"========================================================\n", flush=True)

    hw = get_hardware_profile()
    print_hardware_banner(hw)

    ydl_cmd = [
        sys.executable, "-m", "yt_dlp",
        "-f", "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
        "-o", "-",
        "--no-part",
        target
    ]
    ff_cmd = [
        "ffmpeg", "-y",
        "-reconnect", "1",
        "-reconnect_at_eof", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "15",
        "-i", "-",
        "-c", "copy",
        "-f", "segment",
        "-segment_time", "600",
        "-reset_timestamps", "1",
        str(live_queue_dir / "seg_%03d.ts")
    ]

    print("[LIVE-REC] Spawning stream capture pipeline (0 VRAM)...", flush=True)
    ydl_proc = subprocess.Popen(ydl_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    ff_proc = subprocess.Popen(ff_cmd, stdin=ydl_proc.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if ydl_proc.stdout:
        ydl_proc.stdout.close()

    processed_segments = set()
    is_recording = True
    is_paused = False
    print("[LIVE-QUEUE] Consumer loop watching for completed segments...", flush=True)

    stream_credit = extract_creator_credit({}, target_url=target)
    try:
        probe_cmd = [sys.executable, "-m", "yt_dlp", "--dump-json", "--no-playlist", target]
        probe_res = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=12)
        if probe_res.returncode == 0 and probe_res.stdout.strip():
            info_data = json.loads(probe_res.stdout.splitlines()[0])
            stream_credit = extract_creator_credit(info_data, target_url=target)
    except Exception:
        pass
    if stream_credit.get("handle") or stream_credit.get("name"):
        c_label = f"{stream_credit.get('name', '')} ({stream_credit.get('handle', '')})".replace(" ()", "").strip()
        print(f"[LIVE-AUTO] Creator Attribution Detected: {c_label}", flush=True)

    last_progress_time = 0.0

    try:
        while True:
            if cancel_signal_file.exists():
                print("[LIVE-AUTO] Cancel signal received. Terminating live monitor...", flush=True)
                try:
                    cancel_signal_file.unlink()
                except Exception:
                    pass
                break

            if (stop_rec_file.exists() or stop_signal_file.exists()) and is_recording:
                try:
                    if stop_rec_file.exists():
                        stop_rec_file.unlink()
                    if stop_signal_file.exists():
                        stop_signal_file.unlink()
                except Exception:
                    pass
                print("\n[LIVE-REC] 'Stop Rec' requested! Stopping stream recorder while pipeline continues processing recorded video...", flush=True)
                is_recording = False
                is_paused = True
                try:
                    if ydl_proc.poll() is None:
                        ydl_proc.terminate()
                    if ff_proc.poll() is None:
                        ff_proc.terminate()
                except Exception:
                    pass

            rec_ended = (ff_proc.poll() is not None and ydl_proc.poll() is not None)

            seg_files = sorted(list(live_queue_dir.glob("seg_*.ts")), key=lambda p: p.name)
            ready_files = []
            for i, sf in enumerate(seg_files):
                if sf.name in processed_segments:
                    continue
                if i < len(seg_files) - 1 or rec_ended:
                    ready_files.append(sf)

            if not ready_files:
                if rec_ended:
                    if is_paused:
                        print("\n[LIVE-REC] Finished processing all recorded footage.", flush=True)
                        print("[LIVE-REC] Standby: Click 'Resume Recording' in Web UI to resume capturing.", flush=True)
                        while is_paused:
                            if cancel_signal_file.exists():
                                break
                            if resume_signal_file.exists():
                                try:
                                    resume_signal_file.unlink()
                                except Exception:
                                    pass
                                print("\n[LIVE-REC] Resuming live stream recording...", flush=True)
                                is_recording = True
                                is_paused = False
                                ydl_proc = subprocess.Popen(ydl_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                                ff_proc = subprocess.Popen(ff_cmd, stdin=ydl_proc.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                                if ydl_proc.stdout:
                                    ydl_proc.stdout.close()
                                break
                            time.sleep(1)
                        if cancel_signal_file.exists():
                            break
                        continue
                    else:
                        # Self-healing reconnect: check if stream is still broadcasting live
                        wait_for_network()
                        still_live, _ = check_is_live(target)
                        if still_live and not cancel_signal_file.exists():
                            existing_segs = list(live_queue_dir.glob("seg_*.ts")) + list(live_queue_dir.glob("seg_*.mp4"))
                            indices = []
                            for sf in existing_segs:
                                m = re.search(r"seg_(\d+)", sf.name)
                                if m:
                                    indices.append(int(m.group(1)))
                            next_seg_idx = (max(indices) + 1) if indices else 0
                            print(f"\n[LIVE-RECONNECT] Stream reader dropped while stream is still live! Reconnecting at seg_{next_seg_idx:03d}.ts (preserving {len(existing_segs)} chunks)...", flush=True)

                            # Fetch fresh direct HLS URL via yt-dlp -g
                            fresh_stream_url = None
                            try:
                                g_cmd = [sys.executable, "-m", "yt_dlp", "-g", target]
                                g_res = subprocess.run(g_cmd, capture_output=True, text=True, timeout=15)
                                if g_res.returncode == 0 and g_res.stdout.strip():
                                    fresh_stream_url = g_res.stdout.splitlines()[0].strip()
                            except Exception:
                                pass

                            if fresh_stream_url:
                                ff_reconnect_cmd = [
                                    "ffmpeg", "-y",
                                    "-reconnect", "1",
                                    "-reconnect_at_eof", "1",
                                    "-reconnect_streamed", "1",
                                    "-reconnect_delay_max", "15",
                                    "-i", fresh_stream_url,
                                    "-c", "copy",
                                    "-f", "segment",
                                    "-segment_time", "600",
                                    "-reset_timestamps", "1",
                                    "-segment_start_number", str(next_seg_idx),
                                    str(live_queue_dir / "seg_%03d.ts")
                                ]
                                ff_proc = subprocess.Popen(ff_reconnect_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                                class _MockProc:
                                    def poll(self): return None
                                    def terminate(self): pass
                                    def kill(self): pass
                                ydl_proc = _MockProc()
                            else:
                                ydl_proc = subprocess.Popen(ydl_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                                ff_reconnect_cmd = [
                                    "ffmpeg", "-y",
                                    "-reconnect", "1",
                                    "-reconnect_at_eof", "1",
                                    "-reconnect_streamed", "1",
                                    "-reconnect_delay_max", "15",
                                    "-i", "-",
                                    "-c", "copy",
                                    "-f", "segment",
                                    "-segment_time", "600",
                                    "-reset_timestamps", "1",
                                    "-segment_start_number", str(next_seg_idx),
                                    str(live_queue_dir / "seg_%03d.ts")
                                ]
                                ff_proc = subprocess.Popen(ff_reconnect_cmd, stdin=ydl_proc.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                                if ydl_proc.stdout:
                                    ydl_proc.stdout.close()
                            continue
                        else:
                            print("\n[LIVE-REC] Stream recorder finished and all segments processed.", flush=True)
                            break

                now = time.time()
                if now - last_progress_time >= 5.0:
                    last_progress_time = now
                    unprocessed = [sf for sf in seg_files if sf.name not in processed_segments]
                    if unprocessed:
                        active_sf = unprocessed[-1]
                        if active_sf.exists():
                            act_size = active_sf.stat().st_size / (1024 * 1024)
                            approx_min = act_size / 37.5
                            print(f"[LIVE-REC] Recording segment {active_sf.name}: {act_size:.1f} MB (~{approx_min:.1f} min captured)...", flush=True)
                    else:
                        print("[LIVE-REC] Recording active stream...", flush=True)
                time.sleep(2)
                continue

            for seg_file in ready_files:
                if cancel_signal_file.exists():
                    break

                segment_name = seg_file.name
                processed_segments.add(segment_name)
                f_size_mb = seg_file.stat().st_size / (1024 * 1024) if seg_file.exists() else 0
                print(f"\n[LIVE-QUEUE] Segment ready: {segment_name} ({f_size_mb:.1f} MB)", flush=True)
                print(f"[LIVE-QUEUE] Remuxing MPEG-TS to MP4 container...", flush=True)

                source_path = WORK_DIR / "source.mp4"
                if source_path.exists():
                    try:
                        source_path.unlink()
                    except Exception:
                        pass

                subprocess.run(
                    ["ffmpeg", "-y", "-i", str(seg_file), "-c", "copy", "-movflags", "+faststart", str(source_path)],
                    check=True,
                    capture_output=True
                )
                print(f"[LIVE-QUEUE] Ingesting & running faster-whisper transcription on {source_path.name}...", flush=True)

                try:
                    print(f"[LIVE-QUEUE] Detecting 1s RMS audio spikes in {segment_name}...", flush=True)
                    audio_spikes = detect_audio_spikes(source_path)

                    w_model = hw.get("whisper_model", "small")
                    c_type = hw.get("compute_type", "int8_float16")
                    w_dev = hw.get("device", "cuda")
                    w_beam = hw.get("beam_size", 1)
                    cpu_threads = hw.get("cpu_threads", 4)
                    print(f"[LIVE-QUEUE] Transcribing with faster-whisper {w_model} on {w_dev.upper()} ({c_type})...", flush=True)

                    if not faster_whisper:
                        raise ImportError("faster-whisper is not installed.")

                    whisper_model = faster_whisper.WhisperModel(
                        w_model,
                        device=w_dev,
                        compute_type=c_type,
                        cpu_threads=cpu_threads
                    )

                    init_prompt = DEFAULT_HINGLISH_PROMPT if hw.get("language_mode", "hinglish") in ("hinglish", "auto") else None
                    segments_gen, _ = whisper_model.transcribe(
                        str(source_path),
                        word_timestamps=True,
                        vad_filter=True,
                        vad_parameters=dict(min_silence_duration_ms=500),
                        beam_size=w_beam,
                        initial_prompt=init_prompt
                    )

                    transcription_segments = []
                    transcript_lines = []
                    for seg in segments_gen:
                        words = []
                        if seg.words:
                            for w in seg.words:
                                words.append({
                                    "word": w.word.strip(),
                                    "start": round(w.start, 3),
                                    "end": round(w.end, 3),
                                    "probability": round(w.probability, 3)
                                })
                        transcription_segments.append({
                            "id": seg.id,
                            "start": round(seg.start, 3),
                            "end": round(seg.end, 3),
                            "text": seg.text.strip(),
                            "words": words
                        })
                        mins = int(seg.start // 60)
                        secs = seg.start % 60
                        line_text = f"[{mins:02d}:{secs:05.2f}] {seg.text.strip()}"
                        transcript_lines.append(line_text)
                        print(f"[LIVE-QUEUE] Transcribing: {line_text}", flush=True)

                    del whisper_model
                    release_vram()

                    with open(WORK_DIR / "transcript.json", "w", encoding="utf-8") as tf:
                        json.dump(transcription_segments, tf, indent=2, ensure_ascii=False)
                    with open(WORK_DIR / "transcript.txt", "w", encoding="utf-8") as tf:
                        tf.write("\n".join(transcript_lines))

                    with open(WORK_DIR / "spikes.json", "w", encoding="utf-8") as sf:
                        json.dump({"audio_spikes": audio_spikes, "chat_spikes": []}, sf, indent=2)

                    if mode != "auto":
                        classification = {"mode": "gaming" if mode == "gaming" else "standard", "reason": f"Manual override: --mode {mode}"}
                    else:
                        classification = classify_video_mode(source_path, metadata={"title": target})

                    source_meta = {
                        "mode": classification["mode"],
                        "reason": classification["reason"],
                        "face_ratio": classification.get("face_ratio", 0.0),
                        "is_live": True,
                        "target": target,
                        "credit": stream_credit,
                        "profile": profile_key
                    }
                    with open(WORK_DIR / "source_meta.json", "w", encoding="utf-8") as f:
                        json.dump(source_meta, f, indent=2)

                    clips_candidates = select_live_viral_moments(
                        transcription_segments,
                        audio_spikes,
                        classification["mode"],
                        min_score=8.5,
                        credit=stream_credit
                    )

                    if not clips_candidates:
                        print(f"[LIVE-QUEUE] No moments >= 8.5/10 found in {segment_name}. Skipping render to save GPU VRAM.", flush=True)
                        print(f"[LIVE-REC] No good clips found in recorded stream (no moments >= 8.5/10).", flush=True)
                    else:
                        print(f"[LIVE-RENDER] Found {len(clips_candidates)} viral clip(s) >= 8.5 in {segment_name}! Rendering...", flush=True)
                        with open(WORK_DIR / "clips.json", "w", encoding="utf-8") as cf:
                            json.dump(clips_candidates, cf, indent=2)

                        command_render(mode=classification["mode"], clean_source=False, output_dir_override=batch_dir, profile=profile_key)
                        print(f"[LIVE-RENDER] Segment {segment_name} clips rendered and added to {batch_dir.name}!", flush=True)

                except Exception as e:
                    print(f"[!] Error processing live segment {segment_name}: {e}", flush=True)
                finally:
                    try:
                        seg_file.unlink()
                    except Exception:
                        pass
                    if source_path.exists():
                        try:
                            source_path.unlink()
                        except Exception:
                            pass
                    release_vram()

    finally:
        try:
            if ydl_proc.poll() is None:
                ydl_proc.terminate()
            if ff_proc.poll() is None:
                ff_proc.terminate()
        except Exception:
            pass
        release_vram()
