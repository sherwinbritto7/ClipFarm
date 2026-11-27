#!/usr/bin/env python3
"""
Creator Watchlist Checker
Polls channels in watchlist.txt for recent uploads and saves them to work/suggestions.json.
SUGGESTIONS ONLY: Does NOT trigger ingest or render.
"""

import os
import sys
import json
import time
import subprocess
from pathlib import Path
from typing import List, Dict, Any, Set

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
WATCHLIST_FILE = BASE_DIR / "watchlist.txt"
PROCESSED_IDS_FILE = WORK_DIR / "processed_ids.txt"
SUGGESTIONS_FILE = WORK_DIR / "suggestions.json"

WORK_DIR.mkdir(parents=True, exist_ok=True)


def get_channel_handle(url: str) -> str:
    """Extract clean creator handle from URL, e.g. @jasontheweenlive."""
    clean = url.strip().rstrip("/")
    if not clean:
        return ""
    parts = [p for p in clean.split("/") if p]
    if not parts:
        return ""
    last = parts[-1]
    if last.lower() in ("videos", "live", "streams", "featured"):
        last = parts[-2] if len(parts) >= 2 else last
    if not last.startswith("@") and not last.startswith("http"):
        return f"@{last}"
    return last


def format_channel_display_name(handle: str, fallback: str = "") -> str:
    """Format clean display name from handle or channel string."""
    name = (fallback or handle).strip().lstrip("@")
    if name.lower() in ("", "na", "none", "unknown", "null"):
        return handle.strip().lstrip("@") or "Creator"
    return name


def load_processed_ids() -> Set[str]:
    """Load video IDs that have already been ingested or dismissed."""
    if not PROCESSED_IDS_FILE.exists():
        return set()
    try:
        with open(PROCESSED_IDS_FILE, "r", encoding="utf-8") as f:
            return {line.strip() for line in f if line.strip() and not line.startswith("#")}
    except Exception:
        return set()


def add_processed_id(video_id: str) -> None:
    """Record a video ID as processed/dismissed so it never appears again."""
    if not video_id:
        return
    with open(PROCESSED_IDS_FILE, "a", encoding="utf-8") as f:
        f.write(f"{video_id.strip()}\n")


def load_watchlist_channels(profile_filter: str = None) -> List[Dict[str, str]]:
    """
    Return list of channels from watchlist.txt with url, handle, display name, and optional section profile.
    Supports optional `# [india_gaming]` / `# [global_general]` / `# [all]` headers in watchlist.txt.
    """
    if not WATCHLIST_FILE.exists():
        return []
    channels = []
    current_prof = "all"
    try:
        with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                if s.startswith("#"):
                    hdr = s.lstrip("#").strip().lower()
                    if hdr in ("[india_gaming]", "[global_general]", "[all]"):
                        current_prof = hdr.strip("[]")
                    continue
                if profile_filter and current_prof != "all" and current_prof != profile_filter.lower():
                    continue
                handle = get_channel_handle(s)
                name = format_channel_display_name(handle)
                channels.append({
                    "url": s,
                    "handle": handle,
                    "name": name,
                    "profile": current_prof
                })
    except Exception as e:
        print(f"[!] Error loading watchlist: {e}", flush=True)
    return channels


def add_watchlist_channel(url: str) -> bool:
    """Add a channel URL to watchlist.txt if not already present."""
    url = url.strip()
    if not url:
        return False
    existing = [c["url"].lower() for c in load_watchlist_channels()]
    if url.lower() in existing:
        return False
    try:
        with open(WATCHLIST_FILE, "a", encoding="utf-8") as f:
            f.write(f"\n{url}\n")
        return True
    except Exception as e:
        print(f"[!] Error appending to watchlist.txt: {e}", flush=True)
        return False


def remove_watchlist_channel(url: str, handle: str = "") -> bool:
    """
    Remove a creator channel from watchlist.txt AND purge all associated suggestions.
    Matches by URL, handle (@handle), or clean creator name so removal always succeeds
    even if the creator has pending links in work/suggestions.json.
    """
    url_clean = (url or "").strip()
    handle_clean = (handle or "").strip()

    # Resolve target handle and normalized URLs
    target_handle = handle_clean or get_channel_handle(url_clean)
    if target_handle and not target_handle.startswith("@") and not "://" in target_handle:
        target_handle = f"@{target_handle}"
    target_handle_lower = target_handle.lower() if target_handle else ""
    url_lower = url_clean.lower().rstrip("/")
    clean_name = target_handle_lower.lstrip("@")

    removed_from_watchlist = False

    # 1. Remove matching channel from watchlist.txt
    if WATCHLIST_FILE.exists():
        try:
            lines = []
            with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        lines.append(line)
                        continue

                    line_lower = stripped.lower().rstrip("/")
                    line_handle = get_channel_handle(stripped).lower()

                    matches = False
                    if url_lower and (line_lower == url_lower or line_lower in url_lower or url_lower in line_lower):
                        matches = True
                    elif target_handle_lower and line_handle == target_handle_lower:
                        matches = True

                    if matches:
                        removed_from_watchlist = True
                        continue

                    lines.append(line)

            if removed_from_watchlist:
                with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
                    f.writelines(lines)
        except Exception as e:
            print(f"[!] Error removing from watchlist.txt: {e}", flush=True)

    # 2. Purge any pending suggestions associated with this creator
    purged_count = 0
    try:
        current_suggestions = load_suggestions()
        remaining_suggestions = []
        for s in current_suggestions:
            s_handle = (s.get("channel_handle") or "").lower()
            s_ch_url = (s.get("channel_url") or "").lower().rstrip("/")
            s_ch_name = (s.get("channel") or "").lower().strip()
            s_url_handle = get_channel_handle(s.get("url") or "").lower()
            s_ch_url_handle = get_channel_handle(s.get("channel_url") or "").lower()

            is_match = False
            if target_handle_lower:
                if (s_handle == target_handle_lower or 
                    s_url_handle == target_handle_lower or 
                    s_ch_url_handle == target_handle_lower or 
                    (clean_name and s_ch_name == clean_name)):
                    is_match = True

            if not is_match and url_lower:
                if s_ch_url == url_lower or url_lower in s_ch_url or s_ch_url in url_lower:
                    is_match = True

            if is_match:
                vid_id = s.get("id")
                if vid_id:
                    add_processed_id(vid_id)
                purged_count += 1
            else:
                remaining_suggestions.append(s)

        if purged_count > 0:
            save_suggestions(remaining_suggestions)
            print(f"[WATCHLIST] Purged {purged_count} suggestion link(s) for creator {target_handle or url_clean}.", flush=True)
    except Exception as e:
        print(f"[!] Error purging suggestions for creator: {e}", flush=True)

    return removed_from_watchlist or (purged_count > 0)


def load_suggestions() -> List[Dict[str, Any]]:
    """Load currently active suggestions from work/suggestions.json."""
    if not SUGGESTIONS_FILE.exists():
        return []
    try:
        with open(SUGGESTIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def save_suggestions(suggestions: List[Dict[str, Any]]) -> None:
    """Save suggestions list to work/suggestions.json."""
    with open(SUGGESTIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(suggestions, f, indent=2)


def get_grouped_suggestions() -> List[Dict[str, Any]]:
    """
    Group active suggestions strictly by Creator.
    Returns list of creators with their details and child suggestions.
    """
    suggestions = load_suggestions()
    watchlist_channels = load_watchlist_channels()

    creators_map: Dict[str, Dict[str, Any]] = {}

    # Pre-populate all channels configured in watchlist.txt
    for ch in watchlist_channels:
        key = ch["handle"].lower()
        creators_map[key] = {
            "name": ch["name"],
            "handle": ch["handle"],
            "url": ch["url"],
            "count": 0,
            "suggestions": []
        }

    # Group each suggestion under its creator
    for s in suggestions:
        handle = s.get("channel_handle") or ""
        if not handle:
            ch_raw = s.get("channel") or ""
            handle = get_channel_handle(s.get("url") or "") or (f"@{ch_raw}" if ch_raw and not ch_raw.startswith("@") else ch_raw)
        if not handle or handle.lower() in ("@na", "na", "@none", "@unknown"):
            handle = "@Creator"

        key = handle.lower()
        if key not in creators_map:
            display_name = s.get("channel") or handle.lstrip("@")
            if display_name.upper() in ("NA", "NONE", "UNKNOWN", "NULL"):
                display_name = handle.lstrip("@")
            creators_map[key] = {
                "name": display_name,
                "handle": handle,
                "url": s.get("channel_url") or "",
                "count": 0,
                "suggestions": []
            }

        creators_map[key]["suggestions"].append(s)
        creators_map[key]["count"] = len(creators_map[key]["suggestions"])

    result = list(creators_map.values())
    # Sort creators: those with pending suggestions first, then alphabetically
    result.sort(key=lambda c: (-c["count"], c["name"].lower()))
    return result


def check_channels_for_suggestions() -> List[Dict[str, Any]]:
    """
    Check each channel in watchlist.txt via yt-dlp flat playlist extraction.
    Skips IDs in work/processed_ids.txt.
    Returns the complete updated suggestions list.
    """
    if not WATCHLIST_FILE.exists():
        print(f"[!] {WATCHLIST_FILE.name} not found. Creating default empty watchlist.", flush=True)
        with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
            f.write("# Add creator channel URLs (1 per line)\n")
        return []

    channels = []
    with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                channels.append(line)

    if not channels:
        print("[*] No channels configured in watchlist.txt.", flush=True)
        return load_suggestions()

    processed_ids = load_processed_ids()
    existing_suggestions = load_suggestions()
    existing_ids = {s.get("id") for s in existing_suggestions if s.get("id")}

    new_suggestions_count = 0
    print(f"[*] Checking {len(channels)} channels from watchlist.txt...", flush=True)

    for ch_url in channels:
        handle = get_channel_handle(ch_url)
        ch_name = handle.lstrip("@")

        print(f"[*] Polling channel: {handle} ({ch_url})...", flush=True)

        cmd = [
            "yt-dlp",
            "--flat-playlist",
            "--playlist-end", "3",
            "--print", "%(id)s|%(title)s|%(webpage_url)s|%(duration_string)s|%(channel)s",
            "--ignore-errors",
            "--no-warnings",
            ch_url
        ]

        retry_delays = [2, 6, 15]
        channel_success = False
        for attempt, delay in enumerate(retry_delays, start=1):
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
                if res.returncode == 0:
                    lines = res.stdout.strip().splitlines()
                    for line in lines:
                        parts = line.split("|")
                        if len(parts) >= 3:
                            vid_id = parts[0].strip()
                            title = parts[1].strip()
                            webpage_url = parts[2].strip()
                            dur_str = parts[3].strip() if len(parts) > 3 and parts[3].strip() else "N/A"
                            raw_channel = parts[4].strip() if len(parts) > 4 else ""

                            if not raw_channel or raw_channel.upper() in ("NA", "NONE", "UNKNOWN", "NULL"):
                                channel_title = ch_name
                            else:
                                channel_title = raw_channel

                            if not vid_id or vid_id in processed_ids or vid_id in existing_ids:
                                continue

                            new_item = {
                                "id": vid_id,
                                "title": title,
                                "url": webpage_url,
                                "duration": dur_str,
                                "channel": channel_title,
                                "channel_handle": handle,
                                "channel_url": ch_url,
                                "discovered_at": time.strftime("%Y-%m-%d %H:%M:%S")
                            }
                            existing_suggestions.insert(0, new_item)
                            existing_ids.add(vid_id)
                            new_suggestions_count += 1
                            print(f"    [+] New suggestion: [{vid_id}] {title[:48]}... ({dur_str})", flush=True)
                    channel_success = True
                    break
                else:
                    print(f"[NET-RETRY] Channel {handle} attempt {attempt}/3 returned code {res.returncode}. Retrying in {delay}s...", flush=True)
                    time.sleep(delay)
            except subprocess.TimeoutExpired:
                print(f"[NET-RETRY] Channel {handle} attempt {attempt}/3 timed out (25s). Retrying in {delay}s...", flush=True)
                time.sleep(delay)
            except Exception as e:
                print(f"[NET-RETRY] Channel {handle} attempt {attempt}/3 error: {e}. Retrying in {delay}s...", flush=True)
                time.sleep(delay)

        if not channel_success:
            print(f"[NET-FAIL] Skipping channel {handle} after 3 failed network attempts.", flush=True)

    save_suggestions(existing_suggestions)
    print(f"[WATCHLIST] Check complete. Added {new_suggestions_count} new suggestion(s). Total active: {len(existing_suggestions)}.", flush=True)
    return existing_suggestions


def dismiss_suggestion(video_id: str) -> List[Dict[str, Any]]:
    """Remove a suggestion from suggestions.json and log its ID to processed_ids.txt."""
    add_processed_id(video_id)
    current = load_suggestions()
    updated = [s for s in current if s.get("id") != video_id]
    save_suggestions(updated)
    return updated


def main():
    check_channels_for_suggestions()


if __name__ == "__main__":
    main()
