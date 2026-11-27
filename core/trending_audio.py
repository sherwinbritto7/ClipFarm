"""
Trending Gaming Audio Manager for ClipFarm.
Manages downloading, metadata extraction, rotation, and native upload discovery
pairing for trending background audio tracks used in gaming shorts & reels.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
GAMING_AUDIO_DIR = BASE_DIR / "assets" / "gaming_audio"
TRACKS_FILE = GAMING_AUDIO_DIR / "tracks.json"
URLS_FILE = BASE_DIR / "trending_audio_urls.txt"

# Ensure directories exist
GAMING_AUDIO_DIR.mkdir(parents=True, exist_ok=True)


def clean_music_metadata(raw_title: str, raw_artist: str = "") -> Tuple[str, str]:
    """
    Clean YouTube music titles, removing bracketed clutter (e.g. Official Video, Lyrics, Slowed+Reverb)
    and parse Artist - Title formats cleanly.
    """
    title = (raw_title or "").strip()
    artist = (raw_artist or "").strip()

    # Remove hashtags and bracketed tags
    patterns_to_remove = [
        r"(?i)\(official\s*(music)?\s*(video|audio)?\)",
        r"(?i)\[official\s*(music)?\s*(video|audio)?\]",
        r"(?i)\(lyrics?\)",
        r"(?i)\[lyrics?\]",
        r"(?i)\[4k\]",
        r"(?i)\[hd\]",
        r"(?i)\(visualizer\)",
        r"(?i)\[visualizer\]",
        r"(?i)\(slowed(\s*\+\s*reverb)?\)",
        r"(?i)\[slowed(\s*\+\s*reverb)?\]",
        r"(?i)\(prod\.\s*[^)]+\)",
        r"(?i)\[prod\.\s*[^\]]+\]",
        r"(?i)\(sped\s*up\)",
        r"(?i)\[sped\s*up\]",
        r"#\S+",
    ]
    for pat in patterns_to_remove:
        title = re.sub(pat, "", title).strip()

    # Clean double spaces and edge dashes/quotes
    title = re.sub(r"\s+", " ", title).strip(" -\"'")

    # If title has "Artist - Song", split into artist and title
    if " - " in title:
        parts = title.split(" - ", 1)
        cand_artist = parts[0].strip(" -\"'")
        cand_title = parts[1].strip(" -\"'")
        if cand_artist and cand_title:
            artist = cand_artist
            title = cand_title
    elif " – " in title:  # en-dash
        parts = title.split(" – ", 1)
        cand_artist = parts[0].strip(" –\"'")
        cand_title = parts[1].strip(" –\"'")
        if cand_artist and cand_title:
            artist = cand_artist
            title = cand_title

    # Clean generic artist names (like "- Topic")
    if artist.endswith(" - Topic"):
        artist = artist[:-8].strip()

    if not artist and not title:
        title = "Trending Gaming Audio"
        artist = "Original Sound"
    elif not artist:
        artist = "Original Sound"

    return title, artist


def load_tracks_manifest() -> List[Dict[str, Any]]:
    """
    Load track entries from assets/gaming_audio/tracks.json.
    Auto-discovers any new .mp3 / .wav / .m4a files dropped into assets/gaming_audio/.
    """
    tracks: List[Dict[str, Any]] = []

    if TRACKS_FILE.exists():
        try:
            with open(TRACKS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    tracks = data
                elif isinstance(data, dict):
                    # Keyed by filename
                    tracks = list(data.values())
        except Exception as e:
            print(f"[!] Warning reading {TRACKS_FILE}: {e}")

    # Index existing by filename
    existing_files = {t.get("file"): t for t in tracks if t.get("file")}
    updated = False

    # Auto-discover loose audio files in assets/gaming_audio/
    audio_extensions = ("*.mp3", "*.wav", "*.m4a")
    found_files = []
    for ext in audio_extensions:
        found_files.extend(list(GAMING_AUDIO_DIR.glob(ext)))

    for fpath in found_files:
        fname = fpath.name
        if fname not in existing_files:
            stem = fpath.stem
            clean_t, clean_a = clean_music_metadata(stem.replace("_", " "))
            entry = {
                "file": fname,
                "title": clean_t,
                "artist": clean_a,
                "platform_query": f"{clean_t} - {clean_a}".strip(" -"),
            }
            tracks.append(entry)
            existing_files[fname] = entry
            updated = True

    # Filter out entries where file does not exist on disk
    valid_tracks = []
    for t in tracks:
        fn = t.get("file", "")
        if fn and (GAMING_AUDIO_DIR / fn).exists():
            valid_tracks.append(t)
        else:
            updated = True

    if updated or not TRACKS_FILE.exists():
        save_tracks_manifest(valid_tracks)

    return valid_tracks


def save_tracks_manifest(tracks: List[Dict[str, Any]]) -> Path:
    """Save tracks list to assets/gaming_audio/tracks.json formatted cleanly."""
    TRACKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(TRACKS_FILE, "w", encoding="utf-8") as f:
        json.dump(tracks, f, indent=2, ensure_ascii=False)
    return TRACKS_FILE


def ensure_urls_file() -> Path:
    """Ensure trending_audio_urls.txt exists with default instructions and starter links."""
    if not URLS_FILE.exists():
        template = """# Trending Gaming & Phonk Audio Watchlist
# Paste trending YouTube, YouTube Shorts, Reels, or TikTok audio URLs below (one per line).
# Run `python clipfarm.py sync-audio` or click "Sync Audio" in the web dashboard to download.

# High-Energy Gaming & Phonk Starters:
https://www.youtube.com/watch?v=sO45y8b5KTE
https://www.youtube.com/watch?v=F3_l8p2zOls
https://www.youtube.com/watch?v=AOeY-nDp7hI
"""
        with open(URLS_FILE, "w", encoding="utf-8") as f:
            f.write(template)
    return URLS_FILE


def download_trending_track(url: str, audio_dir: Path = GAMING_AUDIO_DIR) -> Optional[Dict[str, Any]]:
    """
    Download audio track from a URL via yt-dlp into audio_dir as .mp3,
    extract exact track/artist metadata, and return the track manifest dictionary.
    Includes 3-attempt exponential backoff retry loop (2s, 6s, 15s) with [NET-RETRY] logging.
    """
    import time
    import yt_dlp

    url = url.strip()
    if not url or url.startswith("#"):
        return None

    audio_dir.mkdir(parents=True, exist_ok=True)
    print(f"[*] Extracting trending audio from: {url}", flush=True)

    retry_delays = [2, 6, 15]
    for attempt, delay in enumerate(retry_delays, start=1):
        try:
            # 1. Probe metadata first without downloading to check if we already have it
            meta_opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": False,
                "skip_download": True,
                "socket_timeout": 15,
            }

            info = None
            try:
                with yt_dlp.YoutubeDL(meta_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
            except Exception as e:
                print(f"[!] Warning probing {url}: {e}", flush=True)

            if not info:
                raise RuntimeError(f"Unable to extract info from {url}")

            # Handle playlist/multi-entry (take first)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]

            video_id = info.get("id") or "audio"
            raw_title = info.get("track") or info.get("title") or "Trending Track"
            raw_artist = (
                info.get("artist")
                or info.get("creator")
                or info.get("uploader")
                or info.get("channel")
                or ""
            )

            clean_t, clean_a = clean_music_metadata(raw_title, raw_artist)
            platform_query = f"{clean_t} - {clean_a}".strip(" -")

            # Safe clean file slug
            slug = re.sub(r"[^\w\-]+", "_", clean_t.lower()).strip("_")[:40] or video_id
            dest_filename = f"{slug}.mp3"
            dest_path = audio_dir / dest_filename

            # Check if target file already exists
            if dest_path.exists() and dest_path.stat().st_size > 10000:
                print(f"[*] Audio file '{dest_filename}' already exists on disk. Skipping re-download.", flush=True)
                return {
                    "file": dest_filename,
                    "title": clean_t,
                    "artist": clean_a,
                    "platform_query": platform_query,
                    "source_url": url,
                }

            # 2. Download audio stream converted to MP3
            outtmpl_pattern = str(audio_dir / f"{slug}.%(ext)s")
            dl_opts = {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ],
                "outtmpl": outtmpl_pattern,
                "quiet": True,
                "no_warnings": True,
                "socket_timeout": 15,
            }

            try:
                with yt_dlp.YoutubeDL(dl_opts) as ydl:
                    ydl.download([url])
            except Exception as e:
                print(f"[!] Direct yt_dlp download failed, trying CLI subprocess: {e}", flush=True)
                # Subprocess fallback
                cmd = [
                    sys.executable,
                    "-m",
                    "yt_dlp",
                    "-x",
                    "--audio-format",
                    "mp3",
                    "--audio-quality",
                    "192K",
                    "--no-playlist",
                    "--socket-timeout",
                    "15",
                    "-o",
                    outtmpl_pattern,
                    url,
                ]
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)

            if not dest_path.exists():
                # Check if downloaded with video_id instead
                alt_matches = list(audio_dir.glob(f"*{slug}*.mp3")) or list(audio_dir.glob(f"*{video_id}*.mp3"))
                if alt_matches:
                    dest_path = alt_matches[0]
                    dest_filename = dest_path.name
                else:
                    raise FileNotFoundError(f"Target file '{dest_filename}' was not created.")

            print(f"[+] Downloaded & paired: '{clean_t}' by {clean_a} -> {dest_filename}", flush=True)

            return {
                "file": dest_filename,
                "title": clean_t,
                "artist": clean_a,
                "platform_query": platform_query,
                "source_url": url,
            }
        except Exception as e:
            if attempt < len(retry_delays):
                print(f"[NET-RETRY] Audio {url} attempt {attempt}/3 error: {e}. Retrying in {delay}s...", flush=True)
                time.sleep(delay)
            else:
                print(f"[NET-FAIL] Skipping audio {url} after 3 failed network attempts: {e}", flush=True)
                return None

    return None


def sync_trending_audio(urls_file: Path = URLS_FILE, audio_dir: Path = GAMING_AUDIO_DIR) -> Dict[str, Any]:
    """
    Read trending_audio_urls.txt, download new audio tracks,
    extract exact metadata, and update assets/gaming_audio/tracks.json.
    """
    ensure_urls_file()
    manifest_tracks = load_tracks_manifest()
    known_by_file = {t.get("file"): t for t in manifest_tracks if t.get("file")}
    known_by_url = {t.get("source_url"): t for t in manifest_tracks if t.get("source_url")}

    lines = []
    if urls_file.exists():
        try:
            lines = urls_file.read_text(encoding="utf-8").splitlines()
        except Exception as e:
            print(f"[!] Error reading {urls_file}: {e}")

    valid_urls = [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]

    synced_tracks = []
    skipped_tracks = []
    failed_urls = []

    print(f"[*] Syncing trending audio tracks from {urls_file.name} ({len(valid_urls)} URLs found)...", flush=True)

    for url in valid_urls:
        if url in known_by_url:
            existing = known_by_url[url]
            fn = existing.get("file")
            if fn and (audio_dir / fn).exists():
                skipped_tracks.append(existing)
                continue

        try:
            track_meta = download_trending_track(url, audio_dir=audio_dir)
            if track_meta:
                fn = track_meta.get("file")
                # Update or append
                if fn in known_by_file:
                    known_by_file[fn].update(track_meta)
                else:
                    manifest_tracks.append(track_meta)
                    known_by_file[fn] = track_meta
                known_by_url[url] = track_meta
                synced_tracks.append(track_meta)
            else:
                failed_urls.append(url)
        except Exception as e:
            print(f"[!] Error processing {url}: {e}", flush=True)
            failed_urls.append(url)

    # Save updated manifest
    save_tracks_manifest(manifest_tracks)

    print(f"[+] Sync Complete: {len(synced_tracks)} downloaded, {len(skipped_tracks)} existing, {len(failed_urls)} failed. Total active tracks: {len(manifest_tracks)}", flush=True)

    return {
        "synced_count": len(synced_tracks),
        "skipped_count": len(skipped_tracks),
        "failed_count": len(failed_urls),
        "total_tracks": len(manifest_tracks),
        "synced_tracks": synced_tracks,
        "tracks": manifest_tracks,
    }


def _get_recent_used_audio_files(max_batches: int = 4) -> List[str]:
    """Collect recently assigned trending track filenames from output/*/status.json to avoid back-to-back repeats."""
    out_dir = BASE_DIR / "output"
    recent: List[str] = []
    if not out_dir.exists():
        return recent
    try:
        dirs = sorted(
            [d for d in out_dir.iterdir() if d.is_dir() and not d.name.startswith(".")],
            key=lambda d: d.stat().st_mtime,
            reverse=True
        )[:max_batches]
        for b_dir in dirs:
            st_file = b_dir / "status.json"
            if not st_file.is_file():
                continue
            with open(st_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in data.items():
                    if not k.startswith("_") and isinstance(v, dict):
                        tr = v.get("trending_track")
                        if isinstance(tr, dict) and tr.get("file"):
                            recent.append(str(tr["file"]))
    except Exception:
        pass
    return recent


def get_trending_track_for_clip(
    clip_index: int = 0,
    profile_key: Optional[str] = None,
    recent_files: Optional[List[str]] = None
) -> Optional[Dict[str, Any]]:
    """
    Get the assigned trending audio track for a clip using playlist affinity and
    least-recently-used rotation across output/*/status.json so tracks don't repeat consecutively.
    Returns dictionary with file, title, artist, platform_query, and full path.
    """
    tracks = [t for t in load_tracks_manifest() if t.get("file") and (GAMING_AUDIO_DIR / t["file"]).exists()]
    if not tracks:
        return None

    # Filter by profile's configured audio_playlist if matching tagged tracks exist
    pool = tracks
    if profile_key:
        try:
            from core.config_manager import get_active_profile
            _, p_dict = get_active_profile(profile_key)
            target_pl = str(p_dict.get("audio_playlist") or "").strip().lower()
            if target_pl:
                matched = [
                    t for t in tracks
                    if target_pl in [str(x).lower() for x in (t.get("playlists") or [])]
                    or str(t.get("playlist") or "").lower() == target_pl
                ]
                if matched:
                    pool = matched
        except Exception:
            pass

    recent = list(recent_files or []) + _get_recent_used_audio_files()
    # Rank candidates by recency: tracks not used at all come first, then oldest-used
    def _recency_key(item: Dict[str, Any]) -> Tuple[int, int]:
        fn = item.get("file", "")
        if fn in recent:
            # Smaller index in recent == more recently used -> penalize higher
            return (1, len(recent) - recent.index(fn))
        return (0, 0)

    unused = [t for t in pool if t.get("file") not in recent]
    if unused:
        track = unused[clip_index % len(unused)]
    else:
        ordered = sorted(pool, key=_recency_key)
        track = ordered[clip_index % len(ordered)]

    fn = track.get("file", "")
    full_path = GAMING_AUDIO_DIR / fn
    if not full_path.exists():
        return None

    return {
        "file": track.get("file"),
        "title": track.get("title", "Trending Audio"),
        "artist": track.get("artist", "Original Sound"),
        "platform_query": track.get(
            "platform_query",
            f"{track.get('title', '')} - {track.get('artist', '')}".strip(" -"),
        ),
        "path": str(full_path.resolve()),
    }


def list_all_audio_assets() -> Dict[str, Any]:
    """Return inventory of standard background music (assets/music/) and gaming audio (assets/gaming_audio/)."""
    music_dir = BASE_DIR / "assets" / "music"
    sfx_dir = BASE_DIR / "assets" / "sfx"
    broll_dir = BASE_DIR / "assets" / "broll"
    gp_dir = BASE_DIR / "gameplay_bg"
    exts = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}
    vid_exts = {".mp4", ".mov", ".mkv", ".gif", ".webm"}
    return {
        "gaming_audio": load_tracks_manifest(),
        "music": sorted([f.name for f in music_dir.iterdir() if f.is_file() and f.suffix.lower() in exts]) if music_dir.exists() else [],
        "sfx": sorted([f.name for f in sfx_dir.iterdir() if f.is_file() and f.suffix.lower() in exts]) if sfx_dir.exists() else [],
        "broll": sorted([f.name for f in broll_dir.iterdir() if f.is_file() and f.suffix.lower() in vid_exts]) if broll_dir.exists() else [],
        "gameplay_bg": sorted([f.name for f in gp_dir.iterdir() if f.is_file() and f.suffix.lower() in vid_exts]) if gp_dir.exists() else [],
    }
