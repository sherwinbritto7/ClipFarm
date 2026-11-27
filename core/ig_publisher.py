"""
Instagram Reels Publisher & Background Scheduler for ClipFarm.
Uses official Meta Graph API v21.0 + ephemeral Cloudflare Quick Tunnel (cloudflared)
to safely publish vertical 9:16 Reels directly to Instagram with zero proxy ban risk.
"""

import os
import sys
import re
import json
import time
import shutil
import asyncio
import subprocess
import urllib.request
import urllib.parse
import urllib.error
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
WORK_DIR = BASE_DIR / "work"
BIN_DIR = BASE_DIR / "bin"
IST = timezone(timedelta(hours=5, minutes=30))

from core.config_manager import load_studio_config, get_active_profile


def save_custom_thumbnail(image_bytes: bytes, dest_cover_path: Path | str) -> Path:
    """
    Validates uploaded .jpg/.png/.webp image bytes, center-crops and resizes to 1080x1920 RGB,
    and writes it cleanly to dest_cover_path (_cover.jpg) with high JPEG quality.
    """
    import io
    from PIL import Image

    dest_path = Path(dest_cover_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        img = Image.open(io.BytesIO(image_bytes))
        img = img.convert("RGB")
    except Exception as e:
        raise ValueError(f"Invalid or corrupted image format: {e}")

    orig_w, orig_h = img.size
    target_w, target_h = 1080, 1920
    target_ratio = target_w / target_h  # 9/16 = 0.5625
    orig_ratio = orig_w / orig_h

    # Center-crop to 9:16 aspect ratio
    if orig_ratio > target_ratio:
        # Image is wider than 9:16 -> crop left/right
        crop_w = int(orig_h * target_ratio)
        crop_h = orig_h
        left = (orig_w - crop_w) // 2
        top = 0
        right = left + crop_w
        bottom = orig_h
    else:
        # Image is taller than 9:16 -> crop top/bottom
        crop_w = orig_w
        crop_h = int(orig_w / target_ratio)
        left = 0
        top = (orig_h - crop_h) // 2
        right = orig_w
        bottom = top + crop_h

    cropped = img.crop((left, top, right, bottom))
    resized = cropped.resize((target_w, target_h), Image.Resampling.LANCZOS)
    resized.save(dest_path, "JPEG", quality=95, optimize=True)
    return dest_path


def parse_scheduled_datetime(scheduled_at: Optional[str], scheduled_ist: Optional[str]) -> Optional[datetime]:
    """Parse scheduled timestamp to timezone-aware IST datetime."""
    if scheduled_at and str(scheduled_at).strip():
        try:
            s_dt = datetime.fromisoformat(str(scheduled_at).strip())
            if s_dt.tzinfo is None:
                return s_dt.replace(tzinfo=IST)
            return s_dt.astimezone(IST)
        except Exception:
            pass

    if scheduled_ist and str(scheduled_ist).strip():
        val = str(scheduled_ist).strip().replace("T", " ")
        m = re.search(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})", val)
        if m:
            try:
                dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M")
                return dt.replace(tzinfo=IST)
            except Exception:
                pass
        for fmt in ["%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M"]:
            try:
                dt = datetime.strptime(val[:16], fmt[:14])
                return dt.replace(tzinfo=IST)
            except Exception:
                pass

    return None


def find_cloudflared_binary() -> str:
    """
    Locates cloudflared binary across PATH, bin/, or AppData.
    Auto-downloads the official standalone binary to bin/cloudflared.exe if missing.
    """
    # 1. Check PATH
    for name in ["cloudflared", "cloudflared.exe"]:
        found = shutil.which(name)
        if found:
            return found

    # 2. Check local workspace bin/
    local_bin = BIN_DIR / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    if local_bin.exists():
        return str(local_bin.resolve())

    # 3. Check ~/.gemini/bin
    gemini_bin = Path.home() / ".gemini" / "bin" / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    if gemini_bin.exists():
        return str(gemini_bin.resolve())

    # 4. Auto-download official standalone binary
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    target_path = BIN_DIR / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    if os.name == "nt":
        dl_url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    elif sys.platform == "darwin":
        dl_url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-amd64"
    else:
        dl_url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"

    print(f"[*] Downloading official cloudflared binary to {target_path}...", flush=True)
    try:
        req = urllib.request.Request(dl_url, headers={"User-Agent": "ClipFarm/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(target_path, "wb") as out_f:
            shutil.copyfileobj(resp, out_f)
        if os.name != "nt":
            target_path.chmod(0o755)
        print(f"[+] Downloaded cloudflared binary ({target_path.stat().st_size} bytes).", flush=True)
        return str(target_path.resolve())
    except Exception as e:
        raise RuntimeError(f"Could not locate or download cloudflared binary: {e}")


class CloudflareQuickTunnel:
    """
    Context manager to spin up a temporary accountless Cloudflare Quick Tunnel
    exposing the local FastAPI server (http://127.0.0.1:8000) and tear it down cleanly.
    """
    def __init__(self, local_port: int = 8000, timeout_sec: int = 35):
        self.local_port = local_port
        self.timeout_sec = timeout_sec
        self.cloudflared_bin = find_cloudflared_binary()
        self.process: Optional[subprocess.Popen] = None
        self.tunnel_url: Optional[str] = None

    def __enter__(self) -> str:
        return self.start()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()

    def start(self) -> str:
        """Launch cloudflared and capture the public *.trycloudflare.com URL."""
        cmd = [
            self.cloudflared_bin,
            "tunnel",
            "--url", f"http://127.0.0.1:{self.local_port}"
        ]
        print(f"[*] Starting ephemeral Cloudflare Quick Tunnel to port {self.local_port}...", flush=True)
        
        # Start subprocess
        self.process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )

        start_time = time.time()
        url_pattern = re.compile(r"https://[a-zA-Z0-9\-]+\.trycloudflare\.com")
        
        while time.time() - start_time < self.timeout_sec:
            if self.process.poll() is not None:
                raise RuntimeError(f"cloudflared exited unexpectedly with code {self.process.returncode}")
            line = self.process.stdout.readline()
            if not line:
                time.sleep(0.1)
                continue
            
            match = url_pattern.search(line)
            if match:
                self.tunnel_url = match.group(0).strip()
                print(f"[+] Cloudflare Quick Tunnel established: {self.tunnel_url}", flush=True)
                return self.tunnel_url

        self.stop()
        raise TimeoutError(f"Timed out waiting for Cloudflare Quick Tunnel URL after {self.timeout_sec}s")

    def stop(self):
        """Immediately terminate the cloudflared process."""
        if self.process:
            try:
                self.process.terminate()
                self.process.wait(timeout=4)
            except Exception:
                try:
                    self.process.kill()
                except Exception:
                    pass
            self.process = None
            print("[*] Cloudflare Quick Tunnel closed.", flush=True)


def meta_graph_api_call(method: str, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Execute a Meta Graph API v21.0 request with clean error reporting."""
    base_api = "https://graph.facebook.com/v21.0"
    url = f"{base_api}/{endpoint.lstrip('/')}"
    headers = {"User-Agent": "ClipFarm-Reels-Publisher/1.0"}

    encoded_data = None
    if method.upper() == "POST" and params is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        encoded_data = urllib.parse.urlencode(params).encode("utf-8")
    elif method.upper() == "GET" and params is not None:
        qs = urllib.parse.urlencode(params)
        url = f"{url}?{qs}" if "?" not in url else f"{url}&{qs}"

    req = urllib.request.Request(url, data=encoded_data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body)
    except urllib.error.HTTPError as he:
        err_body = he.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_body)
            err_msg = err_json.get("error", {}).get("message", err_body)
            err_code = err_json.get("error", {}).get("code", he.code)
            raise RuntimeError(f"Meta Graph API error (Code {err_code}): {err_msg}")
        except json.JSONDecodeError:
            raise RuntimeError(f"Meta Graph API HTTP {he.code}: {err_body}")
    except Exception as e:
        raise RuntimeError(f"Network error calling Meta Graph API: {e}")


def get_graph_token_diagnostics(profile_key: Optional[str] = None) -> Dict[str, Any]:
    """
    Validate the configured Meta Graph API credentials for a profile and return
    clear diagnostic details (valid, username, expired/error reason) without raising.
    """
    prof_key, prof = get_active_profile(profile_key)
    ig = prof.get("instagram", {}) if isinstance(prof, dict) else {}
    enabled = bool(ig.get("enabled", False))
    user_id = (ig.get("ig_user_id") or "").strip()
    token = (ig.get("access_token") or "").strip()

    if not user_id or not token:
        return {
            "profile": prof_key,
            "configured": False,
            "enabled": enabled,
            "valid": False,
            "user_id": user_id,
            "username": None,
            "error": "Missing ig_user_id or access_token in config.json."
        }

    try:
        resp = meta_graph_api_call("GET", user_id, {"fields": "id,username", "access_token": token})
        return {
            "profile": prof_key,
            "configured": True,
            "enabled": enabled,
            "valid": True,
            "user_id": resp.get("id", user_id),
            "username": resp.get("username"),
            "error": None
        }
    except Exception as e:
        err_str = str(e)
        return {
            "profile": prof_key,
            "configured": True,
            "enabled": enabled,
            "valid": False,
            "user_id": user_id,
            "username": None,
            "error": err_str
        }


def publish_reel_to_instagram(
    clip_path: Path | str,
    caption: str = "",
    cover_path: Optional[Path | str] = None,
    profile_name: Optional[str] = None,
    local_port: int = 8000
) -> Dict[str, Any]:
    """
    Publish a vertical 9:16 clip to Instagram Reels via Meta Graph API v21.0:
    1. Resolves profile credentials (ig_user_id & access_token) from config.json.
    2. Opens an ephemeral Cloudflare Quick Tunnel to expose the media file.
    3. Initiates container creation (POST /{ig_user_id}/media).
    4. Polls status until FINISHED.
    5. Publishes container (POST /{ig_user_id}/media_publish).
    6. Tears down tunnel and marks clip posted in status.json.
    """
    clip_file = Path(clip_path).resolve()
    if not clip_file.exists():
        raise FileNotFoundError(f"Clip video file not found: {clip_file}")

    # Determine batch folder and relative media path
    batch_dir = clip_file.parent
    batch_name = batch_dir.name

    # Determine cover thumbnail
    if not cover_path or not Path(cover_path).exists():
        cand_cover = batch_dir / f"{clip_file.stem}_cover.jpg"
        if cand_cover.exists():
            cover_path = cand_cover
        else:
            try:
                from core.smart_crop import export_peak_expression_cover
                export_peak_expression_cover(clip_file, cand_cover)
                if cand_cover.exists():
                    cover_path = cand_cover
            except Exception:
                cover_path = None

    # Resolve profile config & Instagram credentials
    cfg = load_studio_config()
    prof_key = profile_name or cfg.get("active_profile", "india_gaming")
    prof_dict = cfg.get("profiles", {}).get(prof_key, {})
    ig_cfg = prof_dict.get("instagram", {})

    ig_user_id = str(ig_cfg.get("ig_user_id", "")).strip()
    access_token = str(ig_cfg.get("access_token", "")).strip()

    if not ig_user_id or not access_token:
        raise ValueError(
            f"Instagram credentials missing for profile '{prof_key}'. "
            "Please paste your IG User ID and Access Token in Settings."
        )

    print(f"\n========================================================", flush=True)
    print(f"[*] INSTAGRAM REELS PUBLISHER", flush=True)
    print(f"[*] Profile: {prof_dict.get('label', prof_key)} | Clip: {clip_file.name}", flush=True)
    print(f"========================================================", flush=True)

    with CloudflareQuickTunnel(local_port=local_port) as tunnel_url:
        video_url = f"{tunnel_url}/media/{batch_name}/{clip_file.name}"
        cover_url = f"{tunnel_url}/media/{batch_name}/{Path(cover_path).name}" if cover_path and Path(cover_path).exists() else None

        print(f"[*] Public Video URL: {video_url}", flush=True)
        if cover_url:
            print(f"[*] Public Cover URL: {cover_url}", flush=True)

        # 1. Create Reels Media Container
        print(f"[*] Creating Reels media container on Instagram (User ID: {ig_user_id})...", flush=True)
        container_payload = {
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption or clip_file.stem,
            "share_to_feed": "true",
            "access_token": access_token
        }
        if cover_url:
            container_payload["cover_url"] = cover_url

        create_res = meta_graph_api_call("POST", f"{ig_user_id}/media", container_payload)
        container_id = create_res.get("id")
        if not container_id:
            raise RuntimeError(f"Failed to create media container: {create_res}")
        print(f"[+] Container created: {container_id}. Polling processing status...", flush=True)

        # 2. Poll Container Status until FINISHED
        poll_start = time.time()
        timeout_poll = 180  # 3 minutes max processing window on Meta
        status_code = "IN_PROGRESS"

        while time.time() - poll_start < timeout_poll:
            time.sleep(5)
            status_res = meta_graph_api_call("GET", container_id, {
                "fields": "status_code,status",
                "access_token": access_token
            })
            status_code = status_res.get("status_code", "IN_PROGRESS")
            print(f"    Container status: {status_code} ({int(time.time() - poll_start)}s elapsed)", flush=True)

            if status_code == "FINISHED":
                break
            elif status_code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Instagram media processing failed: {status_res}")

        if status_code != "FINISHED":
            raise TimeoutError(f"Instagram media processing timed out ({timeout_poll}s) with status {status_code}")

        # 3. Publish Media Container
        print(f"[*] Publishing media container {container_id}...", flush=True)
        publish_payload = {
            "creation_id": container_id,
            "access_token": access_token
        }
        publish_res = meta_graph_api_call("POST", f"{ig_user_id}/media_publish", publish_payload)
        media_id = publish_res.get("id")
        if not media_id:
            raise RuntimeError(f"Failed to publish media container: {publish_res}")

        print(f"[+] REEL PUBLISHED SUCCESSFULLY! Instagram Media ID: {media_id}", flush=True)

    # 4. Update status.json and mark clip posted
    status_file = batch_dir / "status.json"
    status_data = {}
    if status_file.exists():
        try:
            with open(status_file, "r", encoding="utf-8") as f:
                status_data = json.load(f)
        except Exception:
            pass

    if clip_file.name not in status_data:
        status_data[clip_file.name] = {}

    posted_at_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    now_ist_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    status_data[clip_file.name]["posted"] = True
    status_data[clip_file.name]["posted_at"] = posted_at_str
    status_data[clip_file.name]["published_at_ist"] = now_ist_str
    status_data[clip_file.name]["ig_media_id"] = str(media_id)
    status_data[clip_file.name]["auto_publish"] = False

    try:
        with open(status_file, "w", encoding="utf-8") as f:
            json.dump(status_data, f, indent=2)
    except Exception as e:
        print(f"[!] Warning writing {status_file}: {e}", flush=True)

    # If it's a repost, also update output/reposts/reposts.json
    if batch_name == "reposts":
        try:
            from core.repost import load_reposts_db, save_reposts_db
            db = load_reposts_db()
            for item in db:
                if item.get("filename") == clip_file.name or item.get("id") == clip_file.stem:
                    item["posted"] = True
                    item["posted_at"] = posted_at_str
                    item["published_at_ist"] = now_ist_str
                    item["ig_media_id"] = str(media_id)
                    item["auto_publish"] = False
                    break
            save_reposts_db(db)
        except Exception as e:
            print(f"[!] Warning updating reposts db: {e}", flush=True)

    return {
        "success": True,
        "media_id": str(media_id),
        "container_id": str(container_id),
        "profile": prof_key,
        "filename": clip_file.name,
        "batch": batch_name,
        "posted_at": posted_at_str,
        "published_at_ist": now_ist_str
    }


def check_and_publish_due_clips() -> List[Dict[str, Any]]:
    """
    Scans both batch status.json files and output/reposts/reposts.json for any unposted
    clips whose scheduled IST timestamp has arrived and auto_publish is enabled, publishing
    them via Meta Graph API using their saved _cover.jpg thumbnail.
    """
    if not OUTPUT_DIR.exists():
        return []

    now_ist = datetime.now(IST)
    published_results = []
    cfg = load_studio_config()

    # 1. Check all standard/live batch directories in output/
    for batch_dir in OUTPUT_DIR.iterdir():
        if not batch_dir.is_dir() or not (batch_dir.name.startswith("run_") or batch_dir.name.startswith("live_")):
            continue

        status_file = batch_dir / "status.json"
        if not status_file.exists():
            continue

        try:
            with open(status_file, "r", encoding="utf-8") as f:
                status_data = json.load(f)
        except Exception:
            continue

        batch_prof = status_data.get("_profile") or status_data.get("profile") or cfg.get("active_profile", "india_gaming")
        prof_cfg = cfg.get("profiles", {}).get(batch_prof, {})
        ig_cfg = prof_cfg.get("instagram", {})

        # If Instagram publishing is completely disabled or unconfigured for this profile, skip
        if not ig_cfg.get("enabled", False) or not ig_cfg.get("ig_user_id") or not ig_cfg.get("access_token"):
            continue

        # Look for POST_READY.md to extract rich captions
        post_ready_md = batch_dir / "POST_READY.md"
        from web.state import parse_post_ready_md
        post_ready_clips = parse_post_ready_md(post_ready_md) if post_ready_md.exists() else {}

        for clip_name, clip_meta in list(status_data.items()):
            if not isinstance(clip_meta, dict) or clip_name.startswith("_"):
                continue

            # Must be unposted and have auto_publish enabled
            if clip_meta.get("posted", False) or not clip_meta.get("auto_publish", False):
                continue

            # If it was scheduled natively via browser on Instagram, Instagram server handles publishing
            if clip_meta.get("ig_native_scheduled", False):
                continue

            # Do not auto-publish if previous attempt or schedule had an error
            if clip_meta.get("schedule_error"):
                continue

            s_dt = parse_scheduled_datetime(clip_meta.get("scheduled_at"), clip_meta.get("scheduled_ist"))
            if not s_dt:
                continue

            # Has the scheduled IST timestamp arrived?
            if s_dt <= now_ist:
                clip_path = batch_dir / clip_name
                if not clip_path.exists():
                    continue

                pr_entry = post_ready_clips.get(clip_name, {})
                caption = pr_entry.get("reels_caption") or clip_meta.get("reels_caption") or clip_path.stem

                cover_path = batch_dir / f"{clip_path.stem}_cover.jpg"
                if not cover_path.exists():
                    cover_path = None

                print(f"[IG-SCHED] Due slot reached for {clip_name} ({s_dt.strftime('%Y-%m-%d %H:%M IST')}). Publishing to Instagram...", flush=True)
                try:
                    res = publish_reel_to_instagram(
                        clip_path=clip_path,
                        caption=caption,
                        cover_path=cover_path,
                        profile_name=batch_prof
                    )
                    published_results.append(res)
                    print(f"[IG-SCHED] Successfully auto-published {clip_name} (ID: {res.get('media_id')})", flush=True)
                except Exception as e:
                    print(f"[IG-SCHED] Auto-publish failed for {clip_name}: {e}", flush=True)

    # 2. Check saved reposts in output/reposts/reposts.json
    reposts_db_file = OUTPUT_DIR / "reposts" / "reposts.json"
    if reposts_db_file.exists():
        try:
            with open(reposts_db_file, "r", encoding="utf-8") as f:
                reposts_list = json.load(f)
            if isinstance(reposts_list, list):
                for repost in reposts_list:
                    if repost.get("posted", False) or not repost.get("auto_publish", False):
                        continue

                    # If it was scheduled natively via browser on Instagram, Instagram server handles publishing
                    if repost.get("ig_native_scheduled", False):
                        continue

                    # Do not auto-publish if previous attempt or schedule had an error
                    if repost.get("schedule_error"):
                        continue

                    s_dt = parse_scheduled_datetime(repost.get("scheduled_at"), repost.get("scheduled_ist"))
                    if not s_dt:
                        continue

                    if s_dt <= now_ist:
                        mp4_path = Path(repost.get("mp4_path") or "")
                        if not mp4_path.is_file():
                            continue

                        cover_path = Path(repost.get("cover_path") or "")
                        if not cover_path.is_file():
                            cand = OUTPUT_DIR / "reposts" / f"{repost.get('id')}_cover.jpg"
                            cover_path = cand if cand.is_file() else None

                        rep_prof = repost.get("profile") or cfg.get("active_profile", "india_gaming")
                        prof_cfg = cfg.get("profiles", {}).get(rep_prof, {})
                        ig_cfg = prof_cfg.get("instagram", {})
                        if not ig_cfg.get("enabled", False) or not ig_cfg.get("ig_user_id") or not ig_cfg.get("access_token"):
                            continue

                        caption = repost.get("caption", "") or mp4_path.stem
                        print(f"[IG-SCHED] Due slot reached for repost {repost.get('id')} ({s_dt.strftime('%Y-%m-%d %H:%M IST')}). Publishing to Instagram...", flush=True)
                        try:
                            res = publish_reel_to_instagram(
                                clip_path=mp4_path,
                                caption=caption,
                                cover_path=cover_path,
                                profile_name=rep_prof
                            )
                            published_results.append(res)
                            print(f"[IG-SCHED] Successfully auto-published repost {repost.get('id')} (ID: {res.get('media_id')})", flush=True)
                        except Exception as e:
                            print(f"[IG-SCHED] Auto-publish failed for repost {repost.get('id')}: {e}", flush=True)
        except Exception as e:
            print(f"[IG-SCHED] Error scanning reposts db: {e}", flush=True)

    return published_results


def _sync_single_entry(entry: Dict[str, Any], now_ist: datetime) -> bool:
    """Promote elapsed native Instagram or YouTube scheduled entries in place. Returns True if modified."""
    changed = False
    if not entry.get("posted") and entry.get("ig_native_scheduled"):
        s_dt = parse_scheduled_datetime(entry.get("scheduled_at"), entry.get("scheduled_ist") or entry.get("schedule_display"))
        if s_dt and now_ist >= s_dt:
            entry["posted"] = True
            entry["posted_at"] = s_dt.strftime("%Y-%m-%d %H:%M:%S")
            entry["published_at_ist"] = s_dt.strftime("%Y-%m-%d %H:%M")
            entry["ig_native_scheduled"] = False
            entry["auto_publish"] = False
            entry["schedule_error"] = None
            changed = True
    if not entry.get("yt_posted") and entry.get("yt_scheduled"):
        yt_dt = parse_scheduled_datetime(entry.get("yt_scheduled_at"), entry.get("yt_scheduled_ist"))
        if yt_dt and now_ist >= yt_dt:
            entry["yt_posted"] = True
            entry["yt_posted_at"] = yt_dt.strftime("%Y-%m-%d %H:%M:%S")
            entry["yt_scheduled"] = False
            entry["yt_schedule_error"] = None
            changed = True
    return changed


def sync_scheduled_posts_state() -> Dict[str, Any]:
    """
    Synchronizes the posted state of native server-side scheduled items (Instagram & YouTube)
    once their scheduled IST timestamp has passed.
    """
    now_ist = datetime.now(IST)
    updated_reposts = 0
    updated_clips = 0

    # 1. Sync Reposts
    reposts_dir = OUTPUT_DIR / "reposts"
    reposts_file = reposts_dir / "reposts.json"
    active_repost_filenames = set()
    if reposts_file.exists():
        try:
            with open(reposts_file, "r", encoding="utf-8") as f:
                reposts = json.load(f)
            if isinstance(reposts, list):
                dirty = False
                for r in reposts:
                    if r.get("filename"):
                        active_repost_filenames.add(r.get("filename"))
                    if _sync_single_entry(r, now_ist):
                        dirty = True
                        updated_reposts += 1
                if dirty:
                    with open(reposts_file, "w", encoding="utf-8") as f:
                        json.dump(reposts, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[SYNC] Error syncing reposts: {e}", flush=True)

    # Keep output/reposts/status.json synchronized with output/reposts/reposts.json
    reposts_status_file = reposts_dir / "status.json"
    if reposts_status_file.exists():
        try:
            with open(reposts_status_file, "r", encoding="utf-8") as sf:
                rs_data = json.load(sf)
            if isinstance(rs_data, dict):
                stale_rs = [
                    k for k, v in rs_data.items()
                    if not k.startswith("_") and isinstance(v, dict)
                    and (not (reposts_dir / k).is_file() or (active_repost_filenames and k not in active_repost_filenames))
                ]
                if stale_rs:
                    for sk in stale_rs:
                        rs_data.pop(sk, None)
                    with open(reposts_status_file, "w", encoding="utf-8") as sf:
                        json.dump(rs_data, sf, indent=2)
        except Exception as e:
            print(f"[SYNC] Error pruning reposts status.json: {e}", flush=True)

    # 2. Sync Clips in all batches
    if OUTPUT_DIR.exists():
        for batch_dir in OUTPUT_DIR.iterdir():
            if not batch_dir.is_dir() or batch_dir.name == "reposts":
                continue
            status_file = batch_dir / "status.json"
            if not status_file.exists():
                continue
            try:
                with open(status_file, "r", encoding="utf-8") as f:
                    status_data = json.load(f)
                if isinstance(status_data, dict):
                    dirty = False
                    for clip_name, clip_info in status_data.items():
                        if not isinstance(clip_info, dict) or clip_name.startswith("_"):
                            continue
                        if _sync_single_entry(clip_info, now_ist):
                            dirty = True
                            updated_clips += 1
                    if dirty:
                        with open(status_file, "w", encoding="utf-8") as f:
                            json.dump(status_data, f, indent=2)
            except Exception as e:
                print(f"[SYNC] Error syncing batch {batch_dir.name}: {e}", flush=True)

    return {"updated_reposts": updated_reposts, "updated_clips": updated_clips}


async def run_ig_scheduler_loop(interval_sec: int = 30):
    """
    Background worker task started inside dashboard.py lifespan.
    Checks every interval_sec (default 30s) in Asia/Kolkata IST for clips due for automated Instagram Reels publishing
    and syncs scheduled post states once their scheduled slot passes.
    """
    print(f"[*] Instagram Reels Auto-Scheduler active (polling interval: {interval_sec}s)...", flush=True)
    while True:
        try:
            await asyncio.to_thread(check_and_publish_due_clips)
            await asyncio.to_thread(sync_scheduled_posts_state)
        except asyncio.CancelledError:
            print("[*] Instagram Reels Auto-Scheduler task cancelled.", flush=True)
            break
        except Exception as e:
            print(f"[IG-SCHED] Exception in background loop: {e}", flush=True)
        await asyncio.sleep(interval_sec)
