"""
Autonomous Clip Farm CLI Entry Point
Clean, modular CLI router delegating to core package modules.
"""

import os
import sys
from pathlib import Path

# Core processing modules
from core.ingest import command_ingest, command_live_auto
from core.renderer import command_render
from core.storage import command_clean, command_delete_batch, delete_batch
from core.scheduler import recalculate_schedule_state, generate_post_ready_sheet
from core.trending_audio import (
    sync_trending_audio,
    download_trending_track,
    load_tracks_manifest,
    save_tracks_manifest
)
from core.config_manager import load_studio_config, save_studio_config, get_active_profile
from core.hardware import get_hardware_profile


def command_sync_audio(target_url: str = None):
    """
    Sync trending gaming background tracks from trending_audio_urls.txt
    or download a single track URL into assets/gaming_audio/ and update tracks.json.
    """
    print("[*] Starting ClipFarm Trending Audio Sync...", flush=True)
    if target_url:
        print(f"[*] Downloading single audio track from URL: {target_url}", flush=True)
        res = download_trending_track(target_url)
        if res:
            tracks = load_tracks_manifest()
            if not any(t.get("file") == res.get("file") for t in tracks):
                tracks.append(res)
                save_tracks_manifest(tracks)
            print(f"[+] Successfully added track: '{res['title']}' by {res['artist']} ({res['file']})", flush=True)
            print(f"    Platform Search Query: {res.get('platform_query')}", flush=True)
        else:
            print(f"[!] Failed to download audio from {target_url}", flush=True)
    else:
        result = sync_trending_audio()
        print(f"\n[+] Trending Audio Sync Complete:", flush=True)
        print(f"    Downloaded: {result['synced_count']} new track(s)", flush=True)
        print(f"    Skipped:    {result['skipped_count']} existing track(s)", flush=True)
        print(f"    Failed:     {result['failed_count']} URL(s)", flush=True)
        print(f"    Total in tracks.json: {result['total_tracks']} track(s)\n", flush=True)
        for idx, t in enumerate(result.get("tracks", []), start=1):
            print(f"    #{idx} '{t.get('title')}' by {t.get('artist')} -> {t.get('platform_query')} ({t.get('file')})", flush=True)


def print_help():
    print("Usage:")
    print("  python clipfarm.py ingest \"<url_or_file>\" [--profile india_gaming|global_general] [--mode auto|gaming|standard] [--live-minutes 20] [--live-from-start]")
    print("  python clipfarm.py live-auto \"<url>\" [--profile india_gaming|global_general] [--mode auto|gaming|standard]")
    print("  python clipfarm.py resume [--profile india_gaming|global_general]")
    print("  python clipfarm.py render [--profile india_gaming|global_general] [--mode auto|gaming|podcast] [--schedule-preset india_gaming|dual_global] [--clean-source]")
    print("  python clipfarm.py sync-audio [--url \"<single_audio_url>\"]")
    print("  python clipfarm.py login-ig [--profile india_gaming|global_general]")
    print("  python clipfarm.py delete-batch <batch_name> [--all-posted]")
    print("  python clipfarm.py clean [--include-input]")


def main():
    if len(sys.argv) < 2 or sys.argv[1].lower() in ("--help", "-h", "help"):
        print_help()
        sys.exit(0 if len(sys.argv) > 1 else 1)

    cmd = sys.argv[1].lower()

    cli_mode = "auto"
    cli_preset = None
    cli_profile = None
    clean_source = "--clean-source" in [a.lower() for a in sys.argv]
    include_input = "--include-input" in [a.lower() for a in sys.argv]
    live_from_start = "--live-from-start" in [a.lower() for a in sys.argv]
    live_minutes = None

    for idx, arg in enumerate(sys.argv):
        arg_l = arg.lower()
        if arg_l == "--mode" and idx + 1 < len(sys.argv):
            cli_mode = sys.argv[idx + 1].lower()
        elif arg_l.startswith("--mode="):
            cli_mode = arg_l.split("=", 1)[1]
        elif arg_l in ("gaming", "podcast", "standard", "auto") and idx > 1:
            cli_mode = arg_l
        elif arg_l in ("--schedule-preset", "--preset") and idx + 1 < len(sys.argv):
            cli_preset = sys.argv[idx + 1].lower()
        elif arg_l.startswith("--schedule-preset="):
            cli_preset = arg_l.split("=", 1)[1].lower()
        elif arg_l.startswith("--preset="):
            cli_preset = arg_l.split("=", 1)[1].lower()
        elif arg_l in ("--profile", "-p") and idx + 1 < len(sys.argv):
            cli_profile = sys.argv[idx + 1].lower()
        elif arg_l.startswith("--profile="):
            cli_profile = arg_l.split("=", 1)[1].lower()
        elif arg_l == "--live-minutes" and idx + 1 < len(sys.argv):
            try:
                live_minutes = float(sys.argv[idx + 1])
            except ValueError:
                live_minutes = 20.0
        elif arg_l.startswith("--live-minutes="):
            try:
                live_minutes = float(arg_l.split("=", 1)[1])
            except ValueError:
                live_minutes = 20.0

    if cmd == "ingest":
        if len(sys.argv) < 3:
            print("Error: Target URL or file path required for ingest.")
            print_help()
            sys.exit(1)
        command_ingest(sys.argv[2], mode=cli_mode, live_minutes=live_minutes, live_from_start=live_from_start, profile=cli_profile)
    elif cmd == "live-auto":
        if len(sys.argv) < 3:
            print("Error: Target livestream URL required for live-auto.")
            print_help()
            sys.exit(1)
        command_live_auto(sys.argv[2], mode=cli_mode, profile=cli_profile)
    elif cmd == "render":
        command_render(mode=cli_mode, clean_source=clean_source, schedule_preset=cli_preset, profile=cli_profile)
    elif cmd in ("sync-audio", "sync_audio"):
        target_audio_url = None
        for idx, arg in enumerate(sys.argv):
            if arg in ("--url", "-u") and idx + 1 < len(sys.argv):
                target_audio_url = sys.argv[idx + 1]
            elif arg.startswith("--url="):
                target_audio_url = arg.split("=", 1)[1]
            elif idx > 1 and not arg.startswith("-") and (arg.startswith("http://") or arg.startswith("https://")):
                target_audio_url = arg
        command_sync_audio(target_url=target_audio_url)
    elif cmd in ("delete-batch", "delete_batch"):
        all_posted = "--all-posted" in [a.lower() for a in sys.argv]
        target_batch = None
        for arg in sys.argv[2:]:
            if not arg.startswith("-"):
                target_batch = arg
                break
        command_delete_batch(target_batch=target_batch, all_posted=all_posted)
    elif cmd == "clean":
        command_clean(include_input=include_input)
    elif cmd in ("login-ig", "login_ig", "login", "ig-login", "ig_login"):
        from core.ig_native_scheduler import open_ig_login_session
        target_prof = None
        for a in sys.argv[2:]:
            if not a.startswith("-"):
                target_prof = a
                break
        prof = target_prof or cli_profile or get_active_profile() or "global_general"
        open_ig_login_session(prof)
    elif cmd in ("login-yt", "login_yt", "yt-login", "yt_login"):
        from core.yt_publisher import authenticate_youtube_oauth
        target_prof = None
        for a in sys.argv[2:]:
            if not a.startswith("-"):
                target_prof = a
                break
        prof = target_prof or cli_profile or get_active_profile() or "global_general"
        authenticate_youtube_oauth(prof)
    elif cmd == "resume":
        from core.ingest import get_resumable_job, command_ingest
        job = get_resumable_job()
        if not job:
            print("[*] No interrupted or incomplete job found in work/pipeline_state.json to resume.", flush=True)
            sys.exit(0)
        target = job.get("url")
        mode = job.get("mode", "auto")
        print(f"[*] Resuming interrupted job from checkpoint: {target} (Mode: {mode})", flush=True)
        command_ingest(target, mode=mode, profile=cli_profile)
    else:
        print(f"Unknown command: '{cmd}'. Supported commands: ingest, live-auto, resume, render, sync-audio, delete-batch, clean")
        sys.exit(1)


if __name__ == "__main__":
    main()
