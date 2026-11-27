"""
YouTube Shorts Publisher for ClipFarm (Pure-Stdlib YouTube Data API v3).
Supports Desktop OAuth2 authentication, automatic refresh-token renewal,
4 MB chunked Resumable Media Upload, and native YouTube scheduled publishAt.
"""

import json
import time
import threading
import webbrowser
import urllib.request
import urllib.parse
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, Tuple, List

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
IST = timezone(timedelta(hours=5, minutes=30))

YOUTUBE_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
YT_UPLOAD_INIT_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"

from core.config_manager import load_studio_config, save_studio_config, get_active_profile


def get_yt_secrets_path(profile_key: Optional[str] = None) -> Optional[Path]:
    """Locate Google OAuth client_secret JSON in work/ or assets/ (profile-specific or shared)."""
    p_key = (profile_key or "").strip().lower()
    candidates = []
    if p_key:
        candidates.extend([
            WORK_DIR / f"yt_client_secrets_{p_key}.json",
            BASE_DIR / f"client_secret_{p_key}.json",
        ])
    candidates.extend([
        WORK_DIR / "yt_client_secrets.json",
        BASE_DIR / "client_secrets.json",
        BASE_DIR / "yt_client_secrets.json",
        BASE_DIR / "assets" / "yt_client_secrets.json",
    ])
    for cand in candidates:
        if cand.is_file() and cand.stat().st_size > 0:
            return cand
    return None


def get_yt_token_path(profile_key: Optional[str] = None) -> Path:
    """Return path for profile-isolated YouTube OAuth token JSON."""
    prof_key, _ = get_active_profile(profile_key)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    return WORK_DIR / f"yt_token_{prof_key}.json"


def load_yt_client_credentials(profile_key: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """Extract (client_id, client_secret) from Google OAuth JSON file."""
    sec_path = get_yt_secrets_path(profile_key)
    if not sec_path:
        return None
    try:
        data = json.loads(sec_path.read_text(encoding="utf-8"))
        block = data.get("installed") or data.get("web") or data
        cid = (block.get("client_id") or "").strip()
        csec = (block.get("client_secret") or "").strip()
        if cid and csec:
            return cid, csec
    except Exception:
        pass
    return None


def save_yt_client_secrets_json(raw_json_bytes: bytes, profile_key: Optional[str] = None) -> Path:
    """Validate and store uploaded Google OAuth client_secrets JSON under work/."""
    try:
        parsed = json.loads(raw_json_bytes.decode("utf-8"))
        block = parsed.get("installed") or parsed.get("web") or parsed
        if not block.get("client_id") or not block.get("client_secret"):
            raise ValueError("Missing client_id or client_secret inside JSON file.")
    except Exception as e:
        raise ValueError(f"Invalid Google OAuth client_secrets JSON: {e}")

    WORK_DIR.mkdir(parents=True, exist_ok=True)
    target = WORK_DIR / (f"yt_client_secrets_{profile_key.strip().lower()}.json" if profile_key else "yt_client_secrets.json")
    target.write_bytes(raw_json_bytes)
    return target


def get_youtube_status(profile_key: Optional[str] = None) -> Dict[str, Any]:
    """Return YouTube OAuth connection & credentials status for a profile."""
    prof_key, prof = get_active_profile(profile_key)
    sec_path = get_yt_secrets_path(prof_key)
    tok_path = get_yt_token_path(prof_key)
    yt_cfg = prof.get("youtube", {}) if isinstance(prof, dict) else {}

    token_data = {}
    if tok_path.is_file():
        try:
            token_data = json.loads(tok_path.read_text(encoding="utf-8"))
        except Exception:
            token_data = {}

    has_refresh = bool((token_data.get("refresh_token") or "").strip())
    return {
        "profile": prof_key,
        "secrets_configured": sec_path is not None,
        "secrets_path": str(sec_path) if sec_path else None,
        "connected": has_refresh,
        "channel_title": token_data.get("channel_title"),
        "channel_id": token_data.get("channel_id"),
        "enabled": bool(yt_cfg.get("enabled", False)),
        "privacy_status": yt_cfg.get("privacy_status", "public"),
        "auto_publish": bool(yt_cfg.get("auto_publish", False)),
    }


def _http_form_post(url: str, params: Dict[str, str]) -> Dict[str, Any]:
    encoded = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "ClipFarm-YT/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Google OAuth HTTP {he.code}: {body}")


def _fetch_yt_channel_info(access_token: str) -> Tuple[Optional[str], Optional[str]]:
    url = "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            items = data.get("items") or []
            if items:
                ch = items[0]
                return ch.get("id"), ch.get("snippet", {}).get("title")
    except Exception:
        pass
    return None, None


def authenticate_youtube_oauth(profile_key: Optional[str] = None, timeout_sec: int = 180) -> Dict[str, Any]:
    """
    Launch local OAuth2 loopback callback server and open Google OAuth consent screen
    in the user's browser to save a persistent refresh token for YouTube Shorts uploads.
    """
    prof_key, _ = get_active_profile(profile_key)
    creds = load_yt_client_credentials(prof_key)
    if not creds:
        raise RuntimeError(
            "YouTube OAuth client_secrets JSON not found. Save Google Cloud Desktop OAuth JSON to "
            "work/yt_client_secrets.json (or upload it in Settings > YouTube Shorts)."
        )
    client_id, client_secret = creds

    auth_result: Dict[str, Any] = {"code": None, "error": None}
    done_event = threading.Event()

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if "code" in qs:
                auth_result["code"] = qs["code"][0]
                msg = b"<h2>YouTube connected to ClipFarm!</h2><p>You can close this tab and return to ClipFarm Studio.</p>"
            else:
                auth_result["error"] = qs.get("error", ["Authorization denied"])[0]
                msg = b"<h2>YouTube authorization failed.</h2><p>Return to ClipFarm Studio for details.</p>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(msg)
            done_event.set()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/callback"

    auth_params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": YOUTUBE_UPLOAD_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
    }
    auth_url = f"{GOOGLE_AUTH_URI}?{urllib.parse.urlencode(auth_params)}"

    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    print(f"[*] Opening Google OAuth sign-in for profile '{prof_key}': {auth_url}", flush=True)
    try:
        from core.ig_native_scheduler import is_running_on_interactive_desktop
        interactive, _ = is_running_on_interactive_desktop()
        if interactive:
            webbrowser.open(auth_url)
    except Exception:
        pass

    got_callback = done_event.wait(timeout=timeout_sec)
    server.shutdown()
    server.server_close()

    if not got_callback:
        raise TimeoutError(f"YouTube OAuth sign-in timed out after {timeout_sec}s.")
    if auth_result.get("error"):
        err_code = auth_result["error"]
        if str(err_code).lower() == "access_denied":
            raise RuntimeError(
                "Google OAuth 403 access_denied: App is in Testing mode and this Google account is not listed as a Test User. "
                "Go to Google Cloud Console -> Google Auth Platform (OAuth consent screen) -> Audience -> Test users -> '+ Add users', "
                "add the Gmail address for your YouTube channel, save, and click Connect YouTube again."
            )
        raise RuntimeError(f"YouTube OAuth error: {err_code}")

    tokens = _http_form_post(
        GOOGLE_TOKEN_URI,
        {
            "code": auth_result["code"],
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
    )
    access_token = tokens.get("access_token", "")
    refresh_token = tokens.get("refresh_token", "")
    expires_in = int(tokens.get("expires_in", 3600))
    ch_id, ch_title = _fetch_yt_channel_info(access_token)

    tok_payload = {
        "profile": prof_key,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(time.time()) + expires_in - 60,
        "channel_id": ch_id,
        "channel_title": ch_title,
        "updated_at": datetime.now(IST).isoformat(),
    }
    tok_path = get_yt_token_path(prof_key)
    tok_path.write_text(json.dumps(tok_payload, indent=2), encoding="utf-8")

    # Mark connected in config.json
    cfg = load_studio_config()
    profiles = cfg.get("profiles", {})
    if prof_key in profiles:
        yt_obj = profiles[prof_key].get("youtube", {})
        yt_obj["connected"] = bool(refresh_token)
        yt_obj["enabled"] = True
        profiles[prof_key]["youtube"] = yt_obj
        save_studio_config({"profiles": profiles})

    print(f"[+] YouTube authenticated for '{prof_key}' (Channel: {ch_title or ch_id or 'Connected'})", flush=True)
    return get_youtube_status(prof_key)


def refresh_youtube_access_token(profile_key: Optional[str] = None) -> str:
    """Return a valid YouTube OAuth access token, refreshing automatically when needed."""
    prof_key, _ = get_active_profile(profile_key)
    tok_path = get_yt_token_path(prof_key)
    if not tok_path.is_file():
        raise RuntimeError(f"YouTube is not connected for '{prof_key}'. Authenticate via Settings > YouTube Shorts or run 'clipfarm.py yt-login'.")

    tok_data = json.loads(tok_path.read_text(encoding="utf-8"))
    if tok_data.get("access_token") and int(tok_data.get("expires_at", 0)) > int(time.time()):
        return str(tok_data["access_token"])

    refresh_tok = (tok_data.get("refresh_token") or "").strip()
    creds = load_yt_client_credentials(prof_key)
    if not refresh_tok or not creds:
        raise RuntimeError("Missing YouTube refresh_token or client_secrets. Please reconnect YouTube.")

    client_id, client_secret = creds
    refreshed = _http_form_post(
        GOOGLE_TOKEN_URI,
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_tok,
            "grant_type": "refresh_token",
        },
    )
    tok_data["access_token"] = refreshed["access_token"]
    tok_data["expires_at"] = int(time.time()) + int(refreshed.get("expires_in", 3600)) - 60
    tok_data["updated_at"] = datetime.now(IST).isoformat()
    tok_path.write_text(json.dumps(tok_data, indent=2), encoding="utf-8")
    return str(tok_data["access_token"])


def publish_short_to_youtube(
    clip_path: Path | str,
    title: str,
    description: str = "",
    tags: Optional[List[str]] = None,
    privacy_status: str = "public",
    publish_at_iso: Optional[str] = None,
    profile_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Upload a vertical 9:16 MP4 directly as a YouTube Short using YouTube Data API v3
    Resumable Upload (4 MB chunks). If publish_at_iso is in the future, automatically schedules
    via privacyStatus='private' + status.publishAt (RFC 3339).
    """
    mp4 = Path(clip_path)
    if not mp4.is_file():
        raise FileNotFoundError(f"Video file not found: {mp4}")

    prof_key, prof = get_active_profile(profile_name)
    access_token = refresh_youtube_access_token(prof_key)

    clean_title = (title or mp4.stem).strip()
    if len(clean_title) > 95:
        clean_title = clean_title[:92].rstrip() + "..."
    clean_desc = (description or "").strip()
    if "#shorts" not in clean_title.lower() and "#shorts" not in clean_desc.lower():
        clean_desc = f"{clean_desc}\n\n#Shorts".strip()

    status_block: Dict[str, Any] = {
        "privacyStatus": privacy_status if privacy_status in ("public", "unlisted", "private") else "public",
        "selfDeclaredMadeForKids": False,
    }

    scheduled_utc_iso = None
    if publish_at_iso:
        try:
            dt = datetime.fromisoformat(str(publish_at_iso).strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            if dt > datetime.now(timezone.utc) + timedelta(minutes=10):
                scheduled_utc_iso = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                status_block["privacyStatus"] = "private"
                status_block["publishAt"] = scheduled_utc_iso
        except Exception:
            pass

    body = {
        "snippet": {
            "title": clean_title,
            "description": clean_desc,
            "tags": [t.lstrip("#") for t in (tags or ["Shorts"])][:15],
            "categoryId": "20" if prof.get("default_mode") == "gaming" else "24",
        },
        "status": status_block,
    }

    file_size = mp4.stat().st_size
    init_req = urllib.request.Request(
        YT_UPLOAD_INIT_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(file_size),
            "X-Upload-Content-Type": "video/mp4",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(init_req, timeout=30) as init_resp:
            upload_url = init_resp.headers.get("Location")
    except urllib.error.HTTPError as he:
        err_b = he.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"YouTube upload session failed ({he.code}): {err_b}")

    if not upload_url:
        raise RuntimeError("YouTube API did not return a resumable Location header.")

    chunk_size = 4 * 1024 * 1024  # 4 MB chunks
    offset = 0
    uploaded_resp: Optional[Dict[str, Any]] = None

    with open(mp4, "rb") as f:
        while offset < file_size:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            end_byte = offset + len(chunk) - 1
            put_req = urllib.request.Request(
                upload_url,
                data=chunk,
                headers={
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end_byte}/{file_size}",
                    "Content-Type": "video/mp4",
                },
                method="PUT",
            )
            try:
                with urllib.request.urlopen(put_req, timeout=120) as put_resp:
                    resp_text = put_resp.read().decode("utf-8", errors="replace")
                    if resp_text.strip():
                        uploaded_resp = json.loads(resp_text)
                    break
            except urllib.error.HTTPError as he:
                if he.code in (308,):
                    offset += len(chunk)
                    continue
                err_b = he.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"YouTube chunk upload HTTP {he.code}: {err_b}")
            offset += len(chunk)

    video_id = (uploaded_resp or {}).get("id", "")
    short_url = f"https://youtube.com/shorts/{video_id}" if video_id else ""
    print(f"[+] Uploaded Short to YouTube -> {short_url} (Scheduled: {scheduled_utc_iso or 'Immediate'})", flush=True)
    return {
        "success": True,
        "video_id": video_id,
        "url": short_url,
        "title": clean_title,
        "privacy_status": status_block["privacyStatus"],
        "publish_at": scheduled_utc_iso,
        "profile": prof_key,
    }


def execute_youtube_action(
    clip_path: Path | str,
    title: str,
    description: str = "",
    privacy_status: str = "public",
    schedule: bool = False,
    scheduled_ist: Optional[str] = None,
    fallback_scheduled_at: Optional[str] = None,
    profile_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Shared handler for immediate ('Post Now') or scheduled ('Schedule') YouTube Shorts upload.
    Returns both the upload API response and status fields ready to merge into status.json / reposts.json.
    """
    from core.ig_publisher import parse_scheduled_datetime
    now_ist = datetime.now(IST)
    pub_at_iso = None
    sched_ist_str = ""
    sched_at_iso = ""

    if schedule:
        target_dt = parse_scheduled_datetime(None, scheduled_ist) if scheduled_ist else None
        if not target_dt and fallback_scheduled_at:
            target_dt = parse_scheduled_datetime(fallback_scheduled_at, None)
        if not target_dt:
            target_dt = now_ist + timedelta(hours=2)
        if target_dt < now_ist + timedelta(minutes=10):
            earliest = (now_ist + timedelta(minutes=10)).strftime("%I:%M %p")
            raise ValueError(f"YouTube scheduled time must be at least 10 minutes in the future (earliest: {earliest} IST).")
        pub_at_iso = target_dt.isoformat()
        sched_ist_str = target_dt.strftime("%Y-%m-%d %H:%M")
        sched_at_iso = target_dt.isoformat()

    res = publish_short_to_youtube(
        clip_path=clip_path,
        title=title,
        description=description,
        privacy_status=privacy_status,
        publish_at_iso=pub_at_iso,
        profile_name=profile_name,
    )

    is_sched = bool(schedule and res.get("publish_at"))
    state_fields = {
        "yt_posted": not is_sched,
        "yt_posted_at": None if is_sched else now_ist.strftime("%Y-%m-%d %H:%M:%S"),
        "yt_scheduled": is_sched,
        "yt_scheduled_ist": sched_ist_str if is_sched else "",
        "yt_scheduled_at": sched_at_iso if is_sched else "",
        "yt_video_id": res.get("video_id", ""),
        "yt_url": res.get("url", ""),
        "yt_schedule_error": None,
    }
    return {**res, "state": state_fields}
