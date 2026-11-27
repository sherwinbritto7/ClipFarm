"""
Repost Staging, Non-Pinging Attribution & GPU NVENC Rendering for ClipFarm.
Completely separate workflow for staging Instagram Reels & YouTube Shorts,
stripping creator @ mentions to avoid notification pings, burning subtle user watermark,
and publishing or scheduling directly to Instagram Reels.
"""

import os
import sys
import re
import json
import time
import uuid
import shutil
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
OUTPUT_DIR = BASE_DIR / "output"
REPOST_STAGING_DIR = WORK_DIR / "repost_staging"
REPOSTS_OUTPUT_DIR = OUTPUT_DIR / "reposts"
REPOSTS_DB_FILE = REPOSTS_OUTPUT_DIR / "reposts.json"

IST = timezone(timedelta(hours=5, minutes=30))

# Ensure working and output directories exist
REPOST_STAGING_DIR.mkdir(parents=True, exist_ok=True)
REPOSTS_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# Configurable handle watermark positions for 1080x1920 vertical video
HANDLE_POSITIONS: Dict[str, str] = {
    "bottom_safe": "x=(w-text_w)/2:y=1490",
    "top_left": "x=48:y=130",
    "top_right": "x=w-text_w-48:y=130"
}

from core.config_manager import load_studio_config, get_active_profile
from core.scheduler import format_schedule_display, calculate_schedule_slots


def load_reposts_db() -> List[Dict[str, Any]]:
    """Load list of saved reposts from output/reposts/reposts.json."""
    if not REPOSTS_DB_FILE.exists():
        return []
    try:
        with open(REPOSTS_DB_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def save_reposts_db(items: List[Dict[str, Any]]) -> Path:
    """Save reposts list to output/reposts/reposts.json."""
    REPOSTS_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(REPOSTS_DB_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2, ensure_ascii=False)
    return REPOSTS_DB_FILE


def clean_non_pinging_credit(uploader_name: str, handle_candidate: str = "") -> str:
    """
    Format a clean non-mentioning creator credit line:
    Explicitly strips '@' from the owner's handle/name so Instagram never sends a mention notification.
    e.g. 'Credit: streamer_name' or 'Via: creator_handle'.
    """
    # Prefer handle_candidate if not purely numeric/empty
    cleaned = (handle_candidate or "").lstrip("@").strip()
    if not cleaned or cleaned.isdigit() or cleaned.lower() in ("na", "none", "unknown", "user"):
        cleaned = (uploader_name or "").lstrip("@").strip()
    if not cleaned or cleaned.isdigit() or cleaned.lower() in ("na", "none", "unknown", "user"):
        cleaned = (handle_candidate or "").lstrip("@").strip()

    if not cleaned or cleaned.lower() in ("na", "none", "unknown", "user"):
        return ""
    return f"Credit: {cleaned}"


def clean_media_url(raw_url: str) -> str:
    """
    Cleans tracking, referral, and routing query parameters from Instagram Reels and YouTube Shorts URLs.
    e.g. https://www.instagram.com/reel/Df2IDepIkRS/?gwpx=NTc4MTIwNjQ2YQ== -> https://www.instagram.com/reel/Df2IDepIkRS/
    """
    url = (raw_url or "").strip()
    if not url:
        return ""
    try:
        from urllib.parse import urlparse, urlunparse
        parsed = urlparse(url)
        netloc = parsed.netloc.lower()
        if "instagram.com" in netloc:
            m = re.match(r"^/(reel|reels|p|tv)/([^/?#]+)", parsed.path)
            if m:
                clean_path = f"/{m.group(1)}/{m.group(2)}/"
                return urlunparse((parsed.scheme or "https", parsed.netloc, clean_path, "", "", ""))
        elif "youtube.com" in netloc or "youtu.be" in netloc:
            m = re.match(r"^/shorts/([^/?#]+)", parsed.path)
            if m:
                clean_path = f"/shorts/{m.group(1)}"
                return urlunparse((parsed.scheme or "https", parsed.netloc, clean_path, "", "", ""))
    except Exception:
        pass
    clean_url = re.sub(r"[?&](gwpx|igsh|utm_[a-zA-Z0-9_]+|feature|src|ref)=[^&#]*", "", url)
    return re.sub(r"[?&]$", "", clean_url)


def _has_audio_stream(video_path: Path) -> bool:
    """Return True if video_path contains at least one audio stream."""
    if not video_path.exists():
        return False
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(video_path)],
            capture_output=True, text=True, timeout=8
        )
        return "audio" in (res.stdout or "").lower()
    except Exception:
        return True


def _extract_media_shortcode(url: str) -> str:
    """Extract canonical Reel/Shorts/video ID from URL for reliable duplicate detection."""
    u = (url or "").strip()
    if not u:
        return ""
    for pat in (
        r"instagram\.com/(?:reel|reels|p|tv)/([^/?#]+)",
        r"(?:youtube\.com/shorts/|youtu\.be/)([^/?#]+)",
        r"[?&]v=([^&#]+)",
    ):
        m = re.search(pat, u, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return ""


def find_existing_repost_by_url(clean_url: str) -> Optional[Dict[str, Any]]:
    """Return existing repost entry from reposts.json if clean_url or shortcode matches a saved file."""
    target_clean = clean_media_url(clean_url).lower().rstrip("/")
    target_code = _extract_media_shortcode(clean_url).lower()
    if not target_clean and not target_code:
        return None

    for item in load_reposts_db():
        mp4_p = Path((item.get("mp4_path") or "").strip())
        if not mp4_p.is_file():
            continue
        item_clean = clean_media_url(item.get("clean_url") or item.get("source_url") or "").lower().rstrip("/")
        item_code = _extract_media_shortcode(item.get("clean_url") or item.get("source_url") or "").lower()
        if (target_clean and item_clean == target_clean) or (target_code and item_code == target_code):
            return item
    return None


def probe_media_duration(video_path: Path) -> float:
    """Probes media duration using ffprobe with safe fallback."""
    if not video_path.exists():
        return 20.0
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video_path)
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=10)
        dur = float(res.stdout.strip())
        if dur > 0:
            return round(dur, 2)
    except Exception:
        pass
    return 20.0


def extract_caption_and_hashtags(description: str, default_hashtags: List[str] = None) -> Tuple[str, List[str]]:
    """
    Separates main body text from trailing hashtags in the original caption.
    """
    desc = (description or "").strip()
    hashtags = re.findall(r"#\w+", desc)
    # Remove existing hashtags from the main prose text
    cleaned_text = re.sub(r"#\w+", "", desc).strip()
    # Clean excessive newlines
    cleaned_text = re.sub(r"\n{3,}", "\n\n", cleaned_text).strip()

    merged_tags = []
    seen = set()
    for t in hashtags:
        norm = t.lower()
        if norm not in seen:
            seen.add(norm)
            merged_tags.append(t)

    if default_hashtags:
        for t in default_hashtags:
            norm = t.lower()
            if norm not in seen:
                seen.add(norm)
                merged_tags.append(t)

    return cleaned_text, merged_tags


def detect_repost_source_platform(url: str) -> str:
    """Detect source platform ('instagram', 'youtube', or 'other') from a repost URL."""
    u = (url or "").strip().lower()
    if "instagram.com" in u:
        return "instagram"
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    return "other"


def _is_generic_ig_title(title: str) -> bool:
    """Return True if yt-dlp returned Instagram's generic placeholder title ('Video by user')."""
    t = (title or "").strip().lower()
    if not t:
        return True
    return bool(re.match(r"^(video|reel|post)\s+by\s+", t))


def _trim_hook_title(text: str, max_len: int = 58, append_shorts_tag: bool = True) -> str:
    """Build a crisp <= max_len YouTube Shorts title from prose text without breaking words."""
    clean = re.sub(r"https?://\S+", "", text or "")
    clean = re.sub(r"@[\w.]+", "", clean)
    clean = re.sub(r"#\w+", "", clean)
    clean = re.sub(r"\s+", " ", clean).strip(" -|•·\n\t")

    if clean:
        parts = [p.strip() for p in re.split(r"(?<=[.!?！？⁉️\n])\s+|\n+", clean) if p.strip()]
        cand = parts[0] if parts else clean
        limit = (max_len - 8) if append_shorts_tag else max_len
        if len(cand) > limit:
            cut = cand[:limit].rstrip()
            if " " in cut and len(cut.rsplit(" ", 1)[0]) >= max(12, limit // 2):
                cut = cut.rsplit(" ", 1)[0]
            cand = cut.rstrip(".,;:!?- ") + "…"
    else:
        cand = "Wait for the ending 😳"

    if append_shorts_tag and "#shorts" not in cand.lower():
        if len(cand) + 8 <= 95:
            cand = f"{cand} #shorts"
    return cand[:98].strip()


def generate_yt_from_instagram(
    raw_title: str,
    cleaned_prose: str,
    credit_line: str = "",
    tags: Optional[List[str]] = None
) -> Tuple[str, str]:
    """Auto-generate YouTube Shorts title and description from an Instagram Reel source."""
    hook_source = cleaned_prose if cleaned_prose else ("" if _is_generic_ig_title(raw_title) else raw_title)
    yt_title = _trim_hook_title(hook_source, max_len=58, append_shorts_tag=True)

    desc_parts = []
    if cleaned_prose:
        desc_parts.append(cleaned_prose)
    elif not _is_generic_ig_title(raw_title):
        desc_parts.append(raw_title.strip())
    else:
        desc_parts.append("Watch till the end! What do you think?")

    if credit_line:
        desc_parts.append(credit_line)

    yt_tags = ["#shorts", "#ytshorts"]
    if tags:
        for t in tags[:4]:
            nt = t if t.startswith("#") else f"#{t}"
            if nt.lower() not in {"#shorts", "#ytshorts", "#reels", "#reelsinstagram", "#instareels"}:
                yt_tags.append(nt)
    desc_parts.append(" ".join(yt_tags))

    return yt_title, "\n\n".join(desc_parts).strip()


def generate_ig_caption_from_youtube(
    raw_title: str,
    cleaned_desc: str,
    credit_line: str = "",
    auto_tags: bool = False,
    default_tags: Optional[List[str]] = None
) -> str:
    """Auto-generate an Instagram Reels caption (zero #shorts/YT links) from a YouTube Short source."""
    # Clean YT title into a conversational IG hook
    hook = re.sub(r"#(?:shorts|youtubeshorts|ytshorts|viral|trending|fyp)\b", "", raw_title or "", flags=re.IGNORECASE)
    hook = re.sub(r"https?://\S+", "", hook)
    hook = re.sub(r"@[\w.]+", "", hook)
    hook = re.sub(r"\s+", " ", hook).strip(" -|•·")

    # Filter YouTube promo noise (subscribe prompts, links, timestamps) out of description context
    extra_lines = []
    for line in (cleaned_desc or "").splitlines():
        ln = re.sub(r"https?://\S+", "", line).strip()
        if not ln:
            continue
        low = ln.lower()
        if any(k in low for k in ("subscribe", "youtu.be", "youtube.com", "discord.gg", "business email", "sponsor")):
            continue
        if re.match(r"^\d{1,2}:\d{2}\b", ln):
            continue
        if ln.lower() == hook.lower():
            continue
        ln = re.sub(r"@[\w.]+", "", ln).strip()
        if ln and len(ln) >= 6:
            extra_lines.append(ln)
        if len(extra_lines) >= 2:
            break

    parts = []
    if hook:
        parts.append(hook)
    if extra_lines:
        body = " ".join(extra_lines).strip()
        if body and body.lower() not in (hook or "").lower():
            parts.append(body[:260].strip())
    if len(parts) <= 1:
        parts.append("What are your thoughts on this? 👇")
    if credit_line:
        parts.append(credit_line)
    if auto_tags and default_tags:
        ig_tags = [t if t.startswith("#") else f"#{t}" for t in default_tags[:5] if t.lower() not in ("#shorts", "#ytshorts")]
        if ig_tags:
            parts.append(" ".join(ig_tags))

    return "\n\n".join(parts).strip()


def build_repost_platform_fields(
    source_url: str,
    raw_title: str,
    raw_desc: str,
    credit_line: str = "",
    auto_tags: bool = False,
    default_tags: Optional[List[str]] = None
) -> Dict[str, Any]:
    """
    Build separate Instagram caption and YouTube title/description for a Repost,
    cross-generating whichever platform metadata is missing based on the source link.
    """
    source_platform = detect_repost_source_platform(source_url)
    cleaned_text, raw_hashtags = extract_caption_and_hashtags(raw_desc, None)

    if source_platform == "instagram":
        # Instagram source: preserve/format Instagram caption & auto-generate YT title + description
        ig_parts = []
        if cleaned_text:
            ig_parts.append(cleaned_text)
        if credit_line:
            ig_parts.append(credit_line)
        if auto_tags:
            _, merged_tags = extract_caption_and_hashtags(raw_desc, (default_tags or [])[:5])
            if merged_tags:
                ig_parts.append(" ".join(merged_tags))
        ig_caption = "\n\n".join(ig_parts).strip()
        yt_title, yt_description = generate_yt_from_instagram(raw_title, cleaned_text, credit_line, raw_hashtags)
        auto_gen_for = "youtube"
    elif source_platform == "youtube":
        # YouTube source: use YT title + description & auto-generate Instagram caption
        clean_yt_t = re.sub(r"\s+", " ", (raw_title or "")).strip()
        if not clean_yt_t:
            clean_yt_t = _trim_hook_title(cleaned_text, max_len=58, append_shorts_tag=True)
        yt_title = clean_yt_t[:98]
        yt_desc_parts = []
        if cleaned_text and cleaned_text.lower() != clean_yt_t.lower():
            yt_desc_parts.append(cleaned_text)
        if credit_line and credit_line.lower() not in (cleaned_text or "").lower():
            yt_desc_parts.append(credit_line)
        yt_tags = [t for t in raw_hashtags if len(t) > 1][:5]
        if not any(t.lower() == "#shorts" for t in yt_tags):
            yt_tags.insert(0, "#shorts")
        yt_desc_parts.append(" ".join(yt_tags))
        yt_description = "\n\n".join(yt_desc_parts).strip()

        ig_caption = generate_ig_caption_from_youtube(
            raw_title=raw_title,
            cleaned_desc=cleaned_text,
            credit_line=credit_line,
            auto_tags=auto_tags,
            default_tags=default_tags
        )
        auto_gen_for = "instagram"
    else:
        ig_parts = [p for p in (cleaned_text, credit_line) if p]
        ig_caption = "\n\n".join(ig_parts).strip()
        yt_title, yt_description = generate_yt_from_instagram(raw_title, cleaned_text, credit_line, raw_hashtags)
        auto_gen_for = "youtube"

    return {
        "source_platform": source_platform,
        "auto_generated_for": auto_gen_for,
        "caption": ig_caption,
        "yt_title": yt_title,
        "yt_description": yt_description,
    }


def stage_repost(url: str, profile_key: Optional[str] = None, allow_duplicate: bool = False) -> Dict[str, Any]:
    """
    Downloads the Instagram Reel or YouTube Short into work/repost_staging/<id>.mp4 via yt-dlp,
    extracts metadata, formats a non-mentioning credit line, and prepares the editable caption.
    Checks output/reposts/reposts.json for duplicate URLs unless allow_duplicate=True.
    """
    import yt_dlp

    url = url.strip()
    if not url:
        raise ValueError("URL cannot be empty")

    clean_url = clean_media_url(url)

    if not allow_duplicate:
        existing = find_existing_repost_by_url(clean_url)
        if existing:
            state_lbl = "already posted" if existing.get("posted") else f"already queued ({existing.get('scheduled_ist', 'unposted')})"
            raise ValueError(f"Duplicate video detected: '{existing.get('title', 'Repost')}' ({existing.get('id')}) is {state_lbl}.")

    cfg = load_studio_config()
    prof_name = profile_key or cfg.get("active_profile", "india_gaming")
    prof_dict = cfg.get("profiles", {}).get(prof_name, {})
    cookie_browser = cfg.get("cookie_browser")

    # Check for dedicated cookies file if present
    cookie_file = None
    for cand in [BASE_DIR / "cookies.txt", BASE_DIR / "assets" / "cookies.txt"]:
        if cand.is_file() and cand.stat().st_size > 0:
            cookie_file = str(cand.resolve())
            break

    staging_id = f"repost_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    outtmpl_pattern = str(REPOST_STAGING_DIR / f"{staging_id}.%(ext)s")

    print(f"[*] Staging repost from: {clean_url} (Profile: {prof_name})...", flush=True)

    info = None
    download_success = False

    # Tier 1: Direct yt-dlp download without browser cookies (avoids Windows Chrome App-Bound DPAPI crashes)
    ydl_opts: Dict[str, Any] = {
        "outtmpl": outtmpl_pattern,
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 5,
        "continuedl": True
    }
    if cookie_file:
        ydl_opts["cookiefile"] = cookie_file

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_url, download=True)
            download_success = True
    except Exception as e_direct:
        print(f"[!] Direct yt-dlp download notice: {e_direct}. Evaluating fallbacks...", flush=True)

        # Tier 2: If browser cookies configured and not 'none', try only if cookie file not present
        if cookie_browser and str(cookie_browser).lower() != "none" and not cookie_file:
            try:
                print(f"[*] Attempting with browser cookies from: {cookie_browser}...", flush=True)
                opts_browser = dict(ydl_opts)
                opts_browser["cookiesfrombrowser"] = (cookie_browser,)
                with yt_dlp.YoutubeDL(opts_browser) as ydl_b:
                    info = ydl_b.extract_info(clean_url, download=True)
                    download_success = True
            except Exception as e_b:
                print(f"[!] Browser cookies failed: {e_b}. Trying clean subprocess...", flush=True)

        # Tier 3: Subprocess fallback without browser cookies
        if not download_success:
            cmd = [
                sys.executable, "-m", "yt_dlp",
                "--no-playlist",
                "--socket-timeout", "20",
                "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "--merge-output-format", "mp4",
                "-o", outtmpl_pattern,
                clean_url
            ]
            if cookie_file:
                cmd.extend(["--cookies", cookie_file])

            res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            if res.returncode != 0:
                # Try simple single stream best format
                cmd_fallback = [
                    sys.executable, "-m", "yt_dlp",
                    "--no-playlist",
                    "--socket-timeout", "20",
                    "-f", "best[ext=mp4]/best",
                    "-o", outtmpl_pattern,
                    clean_url
                ]
                if cookie_file:
                    cmd_fallback.extend(["--cookies", cookie_file])
                subprocess.run(cmd_fallback, check=True, timeout=90)
            download_success = True

    # Locate downloaded mp4 file
    staged_mp4 = REPOST_STAGING_DIR / f"{staging_id}.mp4"
    if not staged_mp4.exists():
        cands = list(REPOST_STAGING_DIR.glob(f"{staging_id}*.mp4"))
        if cands:
            staged_mp4 = cands[0]
        else:
            # Check if any other container was output (.webm, .mkv) and remux
            other_cands = list(REPOST_STAGING_DIR.glob(f"{staging_id}*.*"))
            for cand_src in other_cands:
                if cand_src.suffix.lower() not in (".json", ".part"):
                    try:
                        subprocess.run(["ffmpeg", "-y", "-i", str(cand_src), "-c", "copy", str(staged_mp4)], check=True)
                        cand_src.unlink()
                        break
                    except Exception:
                        pass

    if not staged_mp4.exists():
        raise FileNotFoundError(f"Failed to stage repost video for {url}")

    # If info is missing or partial, probe metadata
    if not info or not isinstance(info, dict):
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "skip_download": True}) as ydl:
                info = ydl.extract_info(clean_url, download=False)
        except Exception:
            info = {}

    raw_desc = (info.get("description") or info.get("title") or "").strip()
    title = (info.get("title") or "Repost Reel").strip()
    channel = (info.get("channel") or "").strip()
    uploader = (info.get("uploader") or channel or info.get("uploader_id") or "").strip()

    # Accurate duration check with ffprobe fallback
    dur_val = info.get("duration")
    if dur_val is not None and float(dur_val) > 0:
        duration = float(dur_val)
    else:
        duration = probe_media_duration(staged_mp4)

    # Format non-pinging creator credit line (prefer channel handle over numeric uploader_id)
    handle_cand = channel or info.get("uploader_id", "")
    credit_line = clean_non_pinging_credit(uploader, handle_cand)

    # Separate prose from hashtags and build platform-specific IG caption + YT title/description
    cfg = load_studio_config()
    auto_tags = bool(cfg.get("auto_add_hashtags", False))
    default_tags = prof_dict.get("default_hashtags", ["#shorts", "#reels", "#viral"])

    meta_fields = build_repost_platform_fields(
        source_url=clean_url or url,
        raw_title=title,
        raw_desc=raw_desc,
        credit_line=credit_line,
        auto_tags=auto_tags,
        default_tags=default_tags,
    )

    staging_record = {
        "staging_id": staging_id,
        "source_url": url,
        "clean_url": clean_url,
        "source_platform": meta_fields["source_platform"],
        "auto_generated_for": meta_fields["auto_generated_for"],
        "video_path": str(staged_mp4.resolve()),
        "preview_url": f"/staging_media/{staged_mp4.name}",
        "mp4_url": f"/staging_media/{staged_mp4.name}",
        "filename": staged_mp4.name,
        "title": meta_fields["yt_title"] or title,
        "yt_title": meta_fields["yt_title"],
        "yt_description": meta_fields["yt_description"],
        "uploader": uploader,
        "channel": channel,
        "creator_name": uploader or channel,
        "creator_handle": channel or uploader,
        "non_ping_credit": credit_line,
        "original_caption": raw_desc,
        "caption": meta_fields["caption"],
        "duration": round(duration, 1),
        "profile": prof_name,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }

    # Save staging record JSON
    json_path = REPOST_STAGING_DIR / f"{staging_id}.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(staging_record, f, indent=2, ensure_ascii=False)

    print(f"[+] Staged repost {staging_id}: '{title[:40]}' ({round(duration, 1)}s)", flush=True)
    return staging_record


def finalize_repost(
    staging_id: str,
    edited_caption: str,
    burn_live_captions: bool = False,
    profile_key: Optional[str] = None,
    handle_position: str = "bottom_safe",
    edited_yt_title: Optional[str] = None,
    edited_yt_description: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Renders the staged video to 1080x1920 with GPU NVENC (p4/cq19), burning active profile's @handle
    as a subtle watermark at configured position (never mentioning the original creator on-screen),
    optionally generating bold word-by-word subtitles, exports peak-expression cover,
    and commits to output/reposts/reposts.json.
    """
    staging_json = REPOST_STAGING_DIR / f"{staging_id}.json"
    if not staging_json.exists():
        raise FileNotFoundError(f"Staging record for {staging_id} not found")

    with open(staging_json, "r", encoding="utf-8") as f:
        meta = json.load(f)

    video_path_str = (meta.get("video_path") or "").strip()
    if video_path_str:
        staged_mp4 = Path(video_path_str)
    else:
        staged_mp4 = REPOST_STAGING_DIR / f"{staging_id}.mp4"

    if not staged_mp4.is_file():
        staged_mp4 = REPOST_STAGING_DIR / f"{staging_id}.mp4"

    if not staged_mp4.is_file():
        raise FileNotFoundError(f"Staged video file {staged_mp4} not found")

    cfg = load_studio_config()
    prof_name = profile_key or meta.get("profile") or cfg.get("active_profile", "india_gaming")
    prof_dict = cfg.get("profiles", {}).get(prof_name, {})

    out_filename = f"{staging_id}.mp4"
    out_mp4 = REPOSTS_OUTPUT_DIR / out_filename
    out_cover = REPOSTS_OUTPUT_DIR / f"{staging_id}_cover.jpg"

    # 1. Handle live captions if requested
    temp_ass = None
    if burn_live_captions:
        try:
            from core.transcriber import transcribe_audio
            from core.captions import build_ass_subtitles
            lang_mode = prof_dict.get("language_mode", "en")
            print(f"[*] Transcribing staged audio for live captions (Mode: {lang_mode})...", flush=True)
            res = transcribe_audio(staged_mp4, language_mode=lang_mode)
            words = []
            for seg in res.get("segments", []):
                for w in seg.get("words", []):
                    wt = w.get("word", "").strip()
                    if wt:
                        words.append({
                            "word": wt,
                            "start": float(w.get("start", 0)),
                            "end": float(w.get("end", 0))
                        })
            if words:
                temp_ass = WORK_DIR / f"temp_{staging_id}.ass"
                build_ass_subtitles(words, temp_ass, y_pos=1420, mode="standard")
        except Exception as e:
            print(f"[!] Warning generating live captions: {e}. Proceeding without subtitles.", flush=True)
            temp_ass = None

    # 2. Watermark overlay filter (active profile watermark only - never creator on screen)
    watermark_handle = str(prof_dict.get("watermark_handle") or cfg.get("fallback_handle") or "@itstoptakes").strip()
    if not watermark_handle.startswith("@"):
        watermark_handle = f"@{watermark_handle}"

    escaped_handle = watermark_handle.replace(":", "\\:").replace("'", "\\'").replace("@", "\\@")
    from core.smart_crop import get_system_font_file
    font_path = get_system_font_file()
    font_arg = f":fontfile='{font_path}'" if font_path else ":font='Arial'"

    # Map handle_position to exact 1080x1920 coordinates
    pos_key = (handle_position or "bottom_safe").lower().strip()
    if pos_key not in HANDLE_POSITIONS:
        pos_key = "bottom_safe"
    coords = HANDLE_POSITIONS[pos_key]

    drawtext_filter = f"drawtext=text='{escaped_handle}'{font_arg}:fontsize=24:fontcolor=white@0.32:shadowcolor=black@0.55:shadowx=1.5:shadowy=1.5:{coords}"

    filters = [
        "scale=1080:1920:force_original_aspect_ratio=decrease",
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black"
    ]

    if temp_ass and temp_ass.exists():
        escaped_ass = str(temp_ass.resolve()).replace("\\", "/").replace(":", "\\:")
        filters.append(f"ass='{escaped_ass}'")

    filters.append(drawtext_filter)
    vf_graph = ",".join(filters)

    # 3. Render via FFmpeg h264_nvenc with broadcast loudness normalization & stripped source metadata
    has_audio = _has_audio_stream(staged_mp4)
    audio_args = (
        ["-af", "highpass=f=80,acompressor=threshold=-18dB:ratio=3:attack=5:release=50,alimiter=limit=0.9:attack=2:release=50,loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "192k"]
        if has_audio else ["-an"]
    )
    print(f"[*] Rendering finalized repost with GTX 1650 NVENC (audio={'loudnorm -14 LUFS' if has_audio else 'muted'}) -> {out_mp4.name}...", flush=True)
    render_cmd = [
        "ffmpeg", "-y",
        "-hwaccel", "cuda",
        "-i", str(staged_mp4),
        "-vf", vf_graph,
        "-map_metadata", "-1",
        "-movflags", "+faststart",
        "-c:v", "h264_nvenc",
        "-preset", "p4",
        "-cq", "19",
        *audio_args,
        "-avoid_negative_ts", "make_zero",
        str(out_mp4)
    ]

    try:
        subprocess.run(render_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as e:
        print(f"[!] NVENC render error: {e.stderr.decode('utf-8', errors='ignore')[:180]}. Falling back to CPU libx264...", flush=True)
        fallback_cmd = [
            "ffmpeg", "-y",
            "-i", str(staged_mp4),
            "-vf", vf_graph,
            "-map_metadata", "-1",
            "-movflags", "+faststart",
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "19",
            *audio_args,
            "-avoid_negative_ts", "make_zero",
            str(out_mp4)
        ]
        subprocess.run(fallback_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # 4. Generate peak-expression cover thumbnail
    try:
        from core.smart_crop import export_peak_expression_cover
        export_peak_expression_cover(out_mp4, out_cover)
    except Exception as e:
        print(f"[!] Warning generating cover: {e}", flush=True)

    # 5. Calculate next non-colliding IST upload slot using active profile pacing
    db = load_reposts_db()
    now_ist = datetime.now(IST)
    effective_pacing = str(prof_dict.get("pacing") or "2/day")
    latest_unposted_dt = None
    try:
        from core.ig_publisher import parse_scheduled_datetime
        for r_item in db:
            if r_item.get("posted"):
                continue
            if (r_item.get("profile") or prof_name) != prof_name:
                continue
            s_dt = parse_scheduled_datetime(r_item.get("scheduled_at"), r_item.get("scheduled_ist"))
            if s_dt and s_dt > now_ist and (latest_unposted_dt is None or s_dt > latest_unposted_dt):
                latest_unposted_dt = s_dt
    except Exception:
        pass

    slots = calculate_schedule_slots(
        1,
        pacing=effective_pacing,
        start_from=latest_unposted_dt,
        enforce_prime_start=(latest_unposted_dt is None),
        schedule_preset=prof_dict.get("schedule_preset", "india_gaming")
    )
    slot_dt = slots[0] if slots else (now_ist + timedelta(hours=3))
    scheduled_display = format_schedule_display(slot_dt)
    scheduled_iso = slot_dt.isoformat()

    # 6. Build entry & persist to output/reposts/reposts.json
    final_yt_title = (edited_yt_title or "").strip() or (meta.get("yt_title") or meta.get("title") or "").strip()
    final_yt_desc = (edited_yt_description or "").strip() if edited_yt_description is not None else (meta.get("yt_description") or "").strip()
    if not final_yt_desc:
        _, fallback_desc = generate_yt_from_instagram(final_yt_title, edited_caption, meta.get("non_ping_credit", ""))
        final_yt_desc = fallback_desc

    entry = {
        "id": staging_id,
        "filename": out_filename,
        "title": final_yt_title or meta.get("title", "Repost Reel"),
        "yt_title": final_yt_title,
        "yt_description": final_yt_desc,
        "source_url": meta.get("source_url", ""),
        "clean_url": meta.get("clean_url", ""),
        "source_platform": meta.get("source_platform") or detect_repost_source_platform(meta.get("clean_url") or meta.get("source_url", "")),
        "auto_generated_for": meta.get("auto_generated_for", ""),
        "mp4_path": str(out_mp4.resolve()),
        "cover_path": str(out_cover.resolve()) if out_cover.exists() else "",
        "video_url": f"/media/reposts/{out_filename}",
        "cover_url": f"/media/reposts/{out_cover.name}" if out_cover.exists() else "",
        "caption": edited_caption.strip(),
        "profile": prof_name,
        "watermark_handle": watermark_handle.lstrip("@"),
        "handle_position": pos_key,
        "credit_line": meta.get("non_ping_credit", ""),
        "non_ping_credit": meta.get("non_ping_credit", ""),
        "has_live_captions": bool(burn_live_captions),
        "duration": meta.get("duration", 20.0),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "posted": False,
        "posted_at": None,
        "published_at_ist": None,
        "auto_publish": False,
        "scheduled_at": scheduled_iso,
        "scheduled_ist": scheduled_display
    }

    # Prepend newest
    db.insert(0, entry)
    save_reposts_db(db)

    # 7. Clean up staging files
    try:
        if staged_mp4.exists():
            staged_mp4.unlink()
        if staging_json.exists():
            staging_json.unlink()
        if temp_ass and temp_ass.exists():
            temp_ass.unlink()
    except Exception:
        pass

    print(f"[+] Finalized repost {staging_id} committed to output/reposts/reposts.json.", flush=True)
    return entry


def list_reposts(profile_key: Optional[str] = None) -> List[Dict[str, Any]]:
    """List saved reposts, filtered by profile if specified."""
    db = load_reposts_db()
    valid_entries = []
    updated = False

    for item in db:
        p_str = (item.get("mp4_path") or "").strip()
        mp4_p = Path(p_str) if p_str else None
        if mp4_p and mp4_p.is_file():
            if not profile_key or profile_key.lower() == "all" or item.get("profile") == profile_key:
                # Populate missing separate YT title/description for older repost entries
                if not item.get("yt_title") or not item.get("yt_description"):
                    cleaned_c, _ = extract_caption_and_hashtags(item.get("caption", ""), None)
                    gen_t, gen_d = generate_yt_from_instagram(
                        item.get("title", ""),
                        cleaned_c,
                        item.get("credit_line") or item.get("non_ping_credit", ""),
                    )
                    if not item.get("yt_title"):
                        item["yt_title"] = gen_t if _is_generic_ig_title(item.get("title", "")) else (item.get("title") or gen_t)
                    if not item.get("yt_description"):
                        item["yt_description"] = gen_d
                valid_entries.append(item)
        else:
            updated = True

    if updated:
        # Re-save cleaned entries that still exist
        existing = [i for i in db if i.get("mp4_path") and Path(i["mp4_path"]).is_file()]
        save_reposts_db(existing)

    return valid_entries


def delete_repost(repost_id: str) -> bool:
    """Delete repost MP4, cover, and metadata entry."""
    db = load_reposts_db()
    remaining = []
    found = False

    for item in db:
        if item.get("id") == repost_id:
            found = True
            try:
                mp4_str = (item.get("mp4_path") or "").strip()
                if mp4_str and Path(mp4_str).is_file():
                    Path(mp4_str).unlink()
                cover_str = (item.get("cover_path") or "").strip()
                if cover_str and Path(cover_str).is_file():
                    Path(cover_str).unlink()
            except Exception as e:
                print(f"[!] Error deleting files for {repost_id}: {e}")
        else:
            remaining.append(item)

    if found:
        save_reposts_db(remaining)
    return found
