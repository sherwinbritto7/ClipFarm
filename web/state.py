"""
Web State and Background Process Manager for Clip Farm Studio
Manages pydantic models, Antigravity CLI discovery, async job management,
subscribers fan-out for SSE, and batch metadata assembly.
"""

import os
import sys
import re
import json
import time
import shutil
import asyncio
import threading
import subprocess
from pathlib import Path
from typing import Optional, List, Dict, Any, Set
from pydantic import BaseModel

from core.config_manager import load_studio_config, get_active_profile, DEFAULT_PROFILES
from core.trending_audio import load_tracks_manifest

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
INPUT_DIR = BASE_DIR / "input"
OUTPUT_DIR = BASE_DIR / "output"

# =====================================================================
# PYDANTIC MODELS
# =====================================================================
class IngestRequest(BaseModel):
    url: Optional[str] = ""
    urls: Optional[List[str]] = None
    mode: Optional[str] = "auto"
    auto_render: Optional[bool] = True
    clean_source: Optional[bool] = False
    live_duration: Optional[str] = "vod"

class PostStatusRequest(BaseModel):
    posted: Optional[bool] = None

class SubtitleLine(BaseModel):
    start: float
    end: float
    text: str

class ReRenderRequest(BaseModel):
    start_sec: Optional[float] = None
    end_sec: Optional[float] = None
    yt_title: Optional[str] = None
    caption_title: Optional[str] = None
    virality_score: Optional[float] = None
    subtitles_lines: Optional[List[SubtitleLine]] = None

class RecalculateScheduleRequest(BaseModel):
    pacing: Optional[str] = None
    schedule_preset: Optional[str] = None
    batch: Optional[str] = None

class UpdateClipScheduleRequest(BaseModel):
    schedule_display: str
    scheduled_at: Optional[str] = None

class DismissSuggestionRequest(BaseModel):
    id: str

class WatchlistActionRequest(BaseModel):
    url: Optional[str] = None
    handle: Optional[str] = None

class ConfigUpdateRequest(BaseModel):
    pacing: Optional[str] = None
    auto_clean_source: Optional[bool] = None
    cookie_browser: Optional[str] = None
    watermark_handle: Optional[str] = None
    burn_handle: Optional[bool] = None
    language_mode: Optional[str] = None
    schedule_preset: Optional[str] = None
    active_profile: Optional[str] = None
    headless_ig_scheduler: Optional[bool] = None
    auto_add_hashtags: Optional[bool] = None
    daily_ig_publish_limit: Optional[int] = None
    ig_min_cooldown_minutes: Optional[int] = None
    auto_poll_watchlist: Optional[bool] = None
    watchlist_poll_hours: Optional[int] = None
    auto_prune_posted_days: Optional[int] = None

class ProfileSwitchRequest(BaseModel):
    profile: str

class ProfileUpdateRequest(BaseModel):
    profile: Optional[str] = None
    watermark_handle: Optional[str] = None
    burn_handle: Optional[bool] = None
    default_hashtags: Optional[List[str]] = None
    default_mode: Optional[str] = None
    language_mode: Optional[str] = None
    schedule_preset: Optional[str] = None
    pacing: Optional[str] = None
    ig_user_id: Optional[str] = None
    ig_access_token: Optional[str] = None
    ig_enabled: Optional[bool] = None
    ig_auto_schedule: Optional[bool] = None
    instagram: Optional[Dict[str, Any]] = None
    youtube: Optional[Dict[str, Any]] = None

class AutoPublishRequest(BaseModel):
    auto_publish: Optional[bool] = None

class CreditUpdateRequest(BaseModel):
    handle: str
    name: Optional[str] = None


# =====================================================================
# AGY BINARY DISCOVERY
# =====================================================================
def find_agy_binary() -> Optional[str]:
    """Find Antigravity CLI binary across PATH, user profile, and AppData."""
    for name in ["agy", "agy.exe", "agy.cmd"]:
        found = shutil.which(name)
        if found:
            return found
    gemini_bin = Path.home() / ".gemini" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
    if gemini_bin.exists():
        return str(gemini_bin.resolve())
    appdata_bin = Path(os.environ.get("APPDATA", "")) / "Antigravity" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
    if appdata_bin.exists():
        return str(appdata_bin.resolve())
    return None


# =====================================================================
# STORAGE UTILITIES
# =====================================================================
def format_storage_bytes(total_bytes: int) -> str:
    """Format bytes into clean display string."""
    if total_bytes >= 1024**3:
        return f"{total_bytes / (1024**3):.2f} GB"
    elif total_bytes >= 1024**2:
        return f"{total_bytes / (1024**2):.1f} MB"
    elif total_bytes >= 1024:
        return f"{total_bytes / 1024:.1f} KB"
    else:
        return f"{total_bytes} B"


def get_source_storage_info() -> Dict[str, Any]:
    """Scan work/ and input/ for raw source files and calculate storage consumption."""
    patterns = [
        "source.*",
        "download_source.*",
        "temp_*",
        "test_gaming_crop.*",
        "*.part",
        "*.ytdl",
    ]
    files = []
    total_bytes = 0
    seen: Set[Path] = set()

    for pat in patterns:
        for f in WORK_DIR.glob(pat):
            if f.is_file() and f not in seen:
                seen.add(f)
                try:
                    st = f.stat()
                    total_bytes += st.st_size
                    files.append({
                        "name": f.name,
                        "path": str(f.resolve()),
                        "size_bytes": st.st_size,
                        "formatted_size": format_storage_bytes(st.st_size),
                        "folder": "work"
                    })
                except Exception:
                    pass

    input_bytes = 0
    input_files = []
    if INPUT_DIR.exists():
        for f in INPUT_DIR.iterdir():
            if f.is_file() and f.name != ".gitkeep" and f not in seen:
                seen.add(f)
                try:
                    st = f.stat()
                    input_bytes += st.st_size
                    total_bytes += st.st_size
                    item = {
                        "name": f.name,
                        "path": str(f.resolve()),
                        "size_bytes": st.st_size,
                        "formatted_size": format_storage_bytes(st.st_size),
                        "folder": "input"
                    }
                    files.append(item)
                    input_files.append(item)
                except Exception:
                    pass

    return {
        "files": files,
        "input_files": input_files,
        "work_bytes": total_bytes - input_bytes,
        "input_bytes": input_bytes,
        "total_bytes": total_bytes,
        "formatted_size": format_storage_bytes(total_bytes)
    }


def delete_source_storage(include_input: bool = False) -> Dict[str, Any]:
    """Safely purge raw source video files to reclaim disk space without touching output/ or assets/."""
    freed_bytes = 0
    deleted_files = []
    patterns = [
        "source.*",
        "download_source.*",
        "temp_*",
        "test_gaming_crop.*",
        "*.part",
        "*.ytdl",
    ]
    for pat in patterns:
        for f in WORK_DIR.glob(pat):
            if f.is_file():
                try:
                    sz = f.stat().st_size
                    f.unlink()
                    freed_bytes += sz
                    deleted_files.append(f.name)
                except Exception as e:
                    print(f"[!] Warning deleting {f}: {e}")

    if include_input and INPUT_DIR.exists():
        for f in INPUT_DIR.iterdir():
            if f.is_file() and f.name != ".gitkeep":
                try:
                    sz = f.stat().st_size
                    f.unlink()
                    freed_bytes += sz
                    deleted_files.append(f.name)
                except Exception as e:
                    print(f"[!] Warning deleting {f}: {e}")

    return {
        "freed_bytes": freed_bytes,
        "formatted_freed": format_storage_bytes(freed_bytes),
        "deleted_files": deleted_files
    }


def get_video_duration(path: Path) -> float:
    """Read precise duration using ffprobe."""
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path)
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return float(res.stdout.strip())
    except Exception:
        pass
    return 20.0


def parse_post_ready_md(md_path: Path) -> Dict[str, Dict[str, Any]]:
    """Parse POST_READY.md for rank, score, titles, descriptions, and captions."""
    if not md_path.exists():
        return {}
    results = {}
    try:
        content = md_path.read_text(encoding="utf-8")
        blocks = re.split(r"###\s+[^\n]*Rank\s+\d+:", content)
        for block in blocks[1:]:
            fn_match = re.search(r"\[([^\]]+\.mp4)\]", block)
            score_match = re.search(r"Virality Score:\s*\*\*([\d\.]+)/10\*\*", block)
            yt_title_match = re.search(r"####\s+🔴\s+YouTube Shorts\s*\n\s*-\s*\*\*Title[^\*]*\*\*:\s*\n```text\s*\n(.*?)\n```", block, re.DOTALL)
            yt_desc_match = re.search(r"-\s*\*\*Description:\*\*\s*\n```text\s*\n(.*?)\n```", block, re.DOTALL)
            reels_match = re.search(r"####\s+🟣\s+Instagram Reels[^\n]*\n\s*-\s*\*\*Caption:\*\*\s*\n```text\s*\n(.*?)\n```", block, re.DOTALL)
            pinned_match = re.search(r"####\s+📌\s+Pinned Comment[^\n]*\n```text\s*\n(.*?)\n```", block, re.DOTALL)
            sched_match = re.search(r"-\s*\*\*Schedule \(IST\):\*\*\s*`([^`]+)`", block)
            credit_match = re.search(r"-\s*\*\*Creator Credit:\*\*\s*`([^`]+)`", block)
            sound_match = re.search(r"-\s*\*\*🎵\s*Native Sound Search[^\*]*\*\*:\s*`([^`]+)`", block)

            if fn_match:
                fn = fn_match.group(1).strip()
                results[fn] = {
                    "virality_score": float(score_match.group(1)) if score_match else 8.5,
                    "schedule_display": sched_match.group(1).strip() if sched_match else "",
                    "creator_credit": credit_match.group(1).strip() if credit_match else "",
                    "native_sound": sound_match.group(1).strip() if sound_match else "",
                    "yt_title": yt_title_match.group(1).strip() if yt_title_match else "",
                    "yt_description": yt_desc_match.group(1).strip() if yt_desc_match else "",
                    "reels_caption": reels_match.group(1).strip() if reels_match else "",
                    "pinned_comment": pinned_match.group(1).strip() if pinned_match else "",
                }
    except Exception as e:
        print(f"[!] Warning parsing {md_path}: {e}")
    return results


def get_batch_data(batch_name: str) -> Optional[Dict[str, Any]]:
    """Assemble complete batch metadata including all clips, status, creator credit, and scores."""
    batch_dir = OUTPUT_DIR / batch_name
    if not batch_dir.is_dir():
        return None

    status_file = batch_dir / "status.json"
    status_data = {}
    if status_file.exists():
        try:
            with open(status_file, "r", encoding="utf-8") as f:
                status_data = json.load(f)
        except Exception:
            pass

    batch_credit = status_data.get("_credit")
    if not batch_credit:
        sm_path = WORK_DIR / "source_meta.json"
        if sm_path.exists():
            try:
                with open(sm_path, "r", encoding="utf-8") as smf:
                    sm = json.load(smf)
                    if sm.get("credit"):
                        batch_credit = sm["credit"]
            except Exception:
                pass
    batch_credit = batch_credit or {"name": "", "handle": "", "source_title": "", "source_url": ""}

    post_ready_clips = parse_post_ready_md(batch_dir / "POST_READY.md")

    clips_lookup = {}
    clips_json_path = WORK_DIR / "clips.json"
    if clips_json_path.exists():
        try:
            with open(clips_json_path, "r", encoding="utf-8") as f:
                for c in json.load(f):
                    clips_lookup[c.get("slug")] = c
                    if "id" in c:
                        clips_lookup[str(c["id"])] = c
        except Exception:
            pass

    mp4_files = sorted(batch_dir.glob("*.mp4"))
    clips = []

    for f in mp4_files:
        stem = f.stem
        parts = stem.split("_", 1)
        clip_id_str = parts[0] if (len(parts) > 1 and parts[0].isdigit()) else "1"
        slug = parts[1] if (len(parts) > 1 and parts[0].isdigit()) else stem

        size_mb = round(f.stat().st_size / (1024 * 1024), 1)
        duration = round(get_video_duration(f), 2)

        f_status = status_data.get(f.name, {})
        posted = bool(f_status.get("posted", False))
        posted_at = f_status.get("posted_at")

        pr = post_ready_clips.get(f.name, {})
        c_ref = clips_lookup.get(slug, {}) or clips_lookup.get(str(int(clip_id_str)), {})

        score = pr.get("virality_score") or float(c_ref.get("virality_score", 8.5))
        raw_yt = f_status.get("yt_title") or pr.get("yt_title") or c_ref.get("yt_title") or f"{slug.replace('_', ' ').title()} #shorts"
        raw_reels = f_status.get("reels_caption") or pr.get("reels_caption") or c_ref.get("caption_title") or f"{slug.replace('_', ' ').title()} 💀 #shorts #reels"
        raw_pinned = f_status.get("pinned_comment") or pr.get("pinned_comment") or c_ref.get("pinned_comment") or "Drop your honest reaction in the comments 👇"

        hook_type = "Bold Claim & Controversy" if score >= 9.2 else ("Curiosity Gap" if score >= 8.8 else "Humor & Reaction")

        trending_tr = f_status.get("trending_track") or c_ref.get("trending_track")
        if not trending_tr and pr.get("native_sound"):
            trending_tr = {
                "file": "",
                "title": pr["native_sound"].split(" - ")[0] if " - " in pr["native_sound"] else pr["native_sound"],
                "artist": pr["native_sound"].split(" - ")[1] if " - " in pr["native_sound"] else "",
                "platform_query": pr["native_sound"]
            }
        elif not trending_tr:
            try:
                all_t = load_tracks_manifest()
                if all_t:
                    c_idx = (int(clip_id_str) - 1) if clip_id_str.isdigit() else 0
                    t_cand = all_t[c_idx % len(all_t)]
                    trending_tr = {
                        "file": t_cand.get("file"),
                        "title": t_cand.get("title"),
                        "artist": t_cand.get("artist"),
                        "platform_query": t_cand.get("platform_query") or f"{t_cand.get('title', '')} - {t_cand.get('artist', '')}".strip(" -")
                    }
            except Exception:
                pass

        cover_cand = batch_dir / f"{f.stem}_cover.jpg"
        cover_url = f_status.get("cover_url") or (f"/media/{batch_name}/{cover_cand.name}" if cover_cand.exists() else "")
        sched_ist = f_status.get("scheduled_ist") or f_status.get("schedule_display") or pr.get("schedule_display") or ""

        k1 = f"{batch_name}_{slug}"
        k2 = f"{batch_name}_{f.stem}"
        prog = get_schedule_progress(k1)
        if not prog or prog.get("status") == "idle":
            prog = get_schedule_progress(k2)
        live_prog = prog if (prog and prog.get("status") in ("running", "success", "error")) else None

        clips.append({
            "id": int(clip_id_str) if clip_id_str.isdigit() else 1,
            "slug": slug,
            "filename": f.name,
            "path": str(f.resolve()),
            "video_url": f"/media/{batch_name}/{f.name}",
            "cover_url": cover_url,
            "size_mb": size_mb,
            "duration": duration,
            "virality_score": round(score, 1),
            "hook_type": hook_type,
            "yt_title": raw_yt,
            "reels_caption": raw_reels,
            "pinned_comment": raw_pinned,
            "posted": posted,
            "posted_at": posted_at,
            "ig_media_id": f_status.get("ig_media_id", ""),
            "auto_publish": bool(f_status.get("auto_publish", False)),
            "ig_native_scheduled": bool(f_status.get("ig_native_scheduled", False)),
            "schedule_error": f_status.get("schedule_error"),
            "yt_posted": bool(f_status.get("yt_posted", False)),
            "yt_posted_at": f_status.get("yt_posted_at"),
            "yt_scheduled": bool(f_status.get("yt_scheduled", False)),
            "yt_scheduled_ist": f_status.get("yt_scheduled_ist") or "",
            "yt_scheduled_at": f_status.get("yt_scheduled_at") or "",
            "yt_video_id": f_status.get("yt_video_id") or "",
            "yt_url": f_status.get("yt_url") or "",
            "yt_schedule_error": f_status.get("yt_schedule_error"),
            "live_progress": live_prog,
            "credit_handle": batch_credit.get("handle") or "",
            "trending_track": trending_tr,
            "schedule_display": f_status.get("schedule_display") or pr.get("schedule_display") or "",
            "scheduled_ist": sched_ist,
            "scheduled_at": f_status.get("scheduled_at") or pr.get("scheduled_at") or "",
            "start_sec": c_ref.get("start_sec"),
            "end_sec": c_ref.get("end_sec"),
        })

    clips.sort(key=lambda x: x["virality_score"], reverse=True)
    batch_profile = status_data.get("_profile") or status_data.get("profile") or "india_gaming"

    return {
        "id": batch_name,
        "name": batch_name,
        "path": str(batch_dir.resolve()),
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(batch_dir.stat().st_mtime)),
        "credit": batch_credit,
        "profile": batch_profile,
        "clips_count": len(clips),
        "clips": clips
    }


# =====================================================================
# ASYNC PIPELINE JOB MANAGER (SSE STREAMING & HEADLESS AGY RUNNER)
# =====================================================================
class IngestManager:
    """Manages background ingest, hook selection, and rendering with asyncio.Lock and SSE log fan-out."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.process: Optional[asyncio.subprocess.Process] = None
        self.is_running: bool = False
        self.was_cancelled: bool = False
        self.current_job_id: Optional[str] = None
        self.current_url: Optional[str] = None
        self.last_targets: List[str] = []
        self.last_mode: str = "auto"
        self.last_auto_render: bool = True
        self.last_clean_source: bool = False
        self.last_live_duration: str = "vod"
        self.log_history: List[str] = []
        self.subscribers: Set[asyncio.Queue] = set()
        self.exit_code: Optional[int] = None
        self._pipeline_task: Optional[asyncio.Task] = None

    def _log(self, text: str):
        self.log_history.append(text)
        for q in list(self.subscribers):
            try:
                q.put_nowait(text)
            except Exception:
                pass

    def _finish(self, exit_code: int):
        self.is_running = False
        self.exit_code = exit_code
        self.process = None
        done_payload = {
            "exit_code": exit_code if not self.was_cancelled else -1,
            "was_cancelled": self.was_cancelled
        }
        for q in list(self.subscribers):
            try:
                q.put_nowait(done_payload)
            except Exception:
                pass

    async def _run_subprocess(self, cmd: List[str], label: str, cwd: Optional[str] = None) -> int:
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        gemini_bin = str(Path.home() / ".gemini" / "bin")
        if gemini_bin not in env.get("PATH", ""):
            env["PATH"] = gemini_bin + os.pathsep + env.get("PATH", "")

        try:
            self.process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                cwd=cwd or str(BASE_DIR)
            )
        except Exception as e:
            self._log(f"[!] Failed to launch {label}: {e}")
            return -1

        buf = bytearray()
        last_line_time = time.time()

        async def heartbeat_worker():
            nonlocal last_line_time
            try:
                while self.is_running and self.process:
                    await asyncio.sleep(2.0)
                    if time.time() - last_line_time >= 25.0 and self.is_running and self.process:
                        self._log("[HEARTBEAT] GPU worker active on GTX 1650 · processing stage...")
                        last_line_time = time.time()
            except asyncio.CancelledError:
                pass

        hb_task = asyncio.create_task(heartbeat_worker())

        try:
            while self.process and self.process.stdout:
                chunk = await self.process.stdout.read(512)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    r_idx = buf.find(b'\r')
                    n_idx = buf.find(b'\n')
                    if r_idx == -1 and n_idx == -1:
                        break
                    if r_idx != -1 and (n_idx == -1 or r_idx < n_idx):
                        line_bytes = buf[:r_idx]
                        if r_idx + 1 < len(buf) and buf[r_idx + 1] == ord(b'\n'):
                            buf = buf[r_idx + 2:]
                        else:
                            buf = buf[r_idx + 1:]
                    else:
                        line_bytes = buf[:n_idx]
                        buf = buf[n_idx + 1:]
                    text = line_bytes.decode("utf-8", errors="replace").strip()
                    if text:
                        last_line_time = time.time()
                        self._log(text)
            if buf:
                rem = buf.decode("utf-8", errors="replace").strip()
                if rem:
                    last_line_time = time.time()
                    self._log(rem)

            if self.process:
                return await self.process.wait()
            return -1 if self.was_cancelled else 0
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError, OSError):
            if self.was_cancelled:
                return -1
            if self.process:
                try:
                    return await self.process.wait()
                except Exception:
                    return -1
            return -1
        except Exception as e:
            self._log(f"[!] Stream reader exception in {label}: {e}")
            return -1
        finally:
            hb_task.cancel()
            self.process = None

    async def _run_pipeline(self, targets: List[str], mode: str, auto_render: bool, clean_source: bool = False, live_duration: str = "vod"):
        total_targets = len(targets)
        try:
            self._log("========================================================")
            self._log("[*] AUTONOMOUS CLIP FARM PIPELINE STARTED")
            self._log(f"[*] Queue Size: {total_targets} | Mode: {mode.upper()} | Live Duration: {live_duration.upper()} | Auto-Render: {auto_render} | Clean Source: {clean_source}")
            self._log("========================================================")

            if os.name == "nt":
                venv_py = BASE_DIR / ".venv" / "Scripts" / "python.exe"
            else:
                venv_py = BASE_DIR / ".venv" / "bin" / "python"
            python_bin = str(venv_py.resolve()) if venv_py.exists() else sys.executable

            for q_idx, target in enumerate(targets, 1):
                if self.was_cancelled:
                    break

                self._log("\n========================================================")
                self._log(f"[*] [QUEUE {q_idx}/{total_targets}] Processing target: {target}")
                self._log("========================================================")

                if live_duration == "live_auto":
                    self._log(f"[*] Starting Continuous Live-Auto clipping monitor on: {target}")
                    live_cmd = [python_bin, "clipfarm.py", "live-auto", target]
                    if mode and mode != "auto":
                        live_cmd.extend(["--mode", mode])
                    code = await self._run_subprocess(live_cmd, f"clipfarm.py live-auto [{q_idx}/{total_targets}]")
                    if self.was_cancelled:
                        self._finish(-1)
                        return
                    if code != 0:
                        self._log(f"\n[!] Live-auto for target {q_idx} exited with code {code}")
                    continue

                ingest_cmd = [python_bin, "clipfarm.py", "ingest", target]
                if mode and mode != "auto":
                    ingest_cmd.extend(["--mode", mode])
                if live_duration == "15":
                    ingest_cmd.extend(["--live-minutes", "15"])
                elif live_duration == "30":
                    ingest_cmd.extend(["--live-minutes", "30"])
                elif live_duration == "from_start":
                    ingest_cmd.append("--live-from-start")

                code = await self._run_subprocess(ingest_cmd, f"clipfarm.py ingest [{q_idx}/{total_targets}]")
                if self.was_cancelled:
                    self._finish(-1)
                    return

                if code != 0:
                    self._log(f"\n[!] Ingest for target {q_idx} exited with error code {code}")
                    if total_targets == 1:
                        self._finish(code)
                        return
                    else:
                        self._log(f"[*] Continuing with remaining queue items...")
                        continue

                self._log(f"\n[+] [QUEUE {q_idx}/{total_targets}] Ingest & transcription complete!")

                if not auto_render:
                    self._log(f"[*] [QUEUE {q_idx}/{total_targets}] Auto-Render is disabled for this job.")
                    continue

                self._log(f"\n[*] [QUEUE {q_idx}/{total_targets}] Launching Antigravity CLI (agy) in workspace...")
                clean_flag = " --clean-source" if clean_source else ""
                agy_bin = find_agy_binary()
                if not agy_bin:
                    self._log("[!] WARNING: 'agy' (Antigravity CLI) was not found in PATH or ~/.gemini/bin/")
                    self._log("[*] Ingest finished successfully! One-click trigger prompt ready for Antigravity IDE:")
                    self._log(f"    Read work/source_meta.json and work/transcript.txt, generate work/clips.json, and run .venv/Scripts/python clipfarm.py render{clean_flag}")
                    continue

                agy_prompt = (
                    "Read work/source_meta.json and work/transcript.txt (plus any work/chunk_*.txt files), "
                    "generate work/clips.json following all viral retention and gaming/standard rules in AGENTS.md, "
                    f"and then run .venv/Scripts/python clipfarm.py render{clean_flag}. Do not ask for confirmation."
                )

                agy_cmd = [
                    agy_bin,
                    "-p", agy_prompt,
                    "--dangerously-skip-permissions"
                ]

                self._log(f"[*] Running: agy -p \"{agy_prompt[:65]}...\"")
                agy_code = await self._run_subprocess(agy_cmd, f"agy runner [{q_idx}/{total_targets}]")
                if self.was_cancelled:
                    self._finish(-1)
                    return

                if agy_code == 0:
                    self._log(f"\n[+] [QUEUE {q_idx}/{total_targets}] Pipeline complete for this item!")
                else:
                    self._log(f"\n[!] [QUEUE {q_idx}/{total_targets}] agy finished with exit code {agy_code}")

            final_msg = "[DONE] All pipeline items finished successfully." if not self.was_cancelled else "[!] Pipeline was cancelled."
            self._log(f"\n========================================================\n{final_msg}\n========================================================")
            self._finish(0 if not self.was_cancelled else -1)
        except Exception as e:
            self._log(f"\n[!] Unexpected pipeline error: {e}")
            self._finish(1)

    async def start_job(self, targets: List[str], mode: str = "auto", auto_render: bool = True, clean_source: bool = False, live_duration: str = "vod") -> str:
        async with self.lock:
            if self.is_running:
                from fastapi import HTTPException
                raise HTTPException(status_code=409, detail="A pipeline job is already running on the GPU")

            job_id = f"job_{int(time.time())}"
            self.current_job_id = job_id
            self.current_url = targets[0] if len(targets) == 1 else f"Batch Queue ({len(targets)} URLs)"
            self.last_targets = list(targets)
            self.last_mode = mode
            self.last_auto_render = auto_render
            self.last_clean_source = clean_source
            self.last_live_duration = live_duration
            self.log_history = []
            self.exit_code = None
            self.was_cancelled = False
            self.is_running = True

            self._pipeline_task = asyncio.create_task(self._run_pipeline(targets, mode, auto_render, clean_source, live_duration))
            return job_id

    async def resume_job(self) -> str:
        """Resume an interrupted or incomplete pipeline job from work/pipeline_state.json."""
        from core.ingest import get_resumable_job
        job = get_resumable_job()
        if not job or not job.get("url"):
            from fastapi import HTTPException
            raise HTTPException(status_code=400, detail="No incomplete or resumable job found in pipeline_state.json")
        target_url = job["url"]
        mode = job.get("mode", "auto")
        return await self.start_job([target_url], mode=mode, auto_render=True)

    async def cancel(self) -> bool:
        async with self.lock:
            if not self.is_running:
                return False
            self.was_cancelled = True
            if self.process:
                try:
                    self.process.terminate()
                except Exception as e:
                    self._log(f"[!] Error cancelling process: {e}")
            self._log("[!] Pipeline cancelled by user.")
            return True


ingest_manager = IngestManager()
gpu_render_lock = asyncio.Lock()

# Live Playwright / Instagram schedule & publish progress
live_schedule_progress: Dict[str, Dict[str, Any]] = {}
_progress_lock = threading.Lock()


def set_schedule_progress(
    key: str,
    step: str,
    status: str = "running",
    action: str = "schedule",
    error: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None
):
    with _progress_lock:
        data = live_schedule_progress.get(key, {})
        data.update({
            "key": key,
            "status": status,  # "running" | "success" | "error"
            "step": step,
            "action": action,  # "schedule" | "publish"
            "error": error,
            "updated_at": time.time(),
        })
        if extra:
            data.update(extra)
        live_schedule_progress[key] = data


def get_schedule_progress(key: str) -> Dict[str, Any]:
    with _progress_lock:
        return dict(live_schedule_progress.get(key, {"key": key, "status": "idle", "step": ""}))


def clear_schedule_progress(key: str):
    with _progress_lock:
        live_schedule_progress.pop(key, None)
