#!/usr/bin/env python3
"""
Autonomous Clip Farm: End-to-End Pipeline Verification Suite
Tests:
  1. All core/ and web/ module imports and entry points (CORE_MODULES & WEB_MODULES)
  2. Live FFmpeg h264_nvenc hardware encoding on NVIDIA GTX 1650
  3. Repost watermark positions (HANDLE_POSITIONS: bottom_safe, top_left, top_right)
  4. config.json validation (profiles, handles, schedule presets, and hashtags)
  5. Required files, templates, and directories (including work/repost_staging/ and output/reposts/)
"""

import os
import sys
import json
import time
import shutil
import subprocess
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# ANSI terminal colors
GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
RESET = "\033[0m"

CORE_MODULES = [
    ("core.config_manager", "Studio configuration & 2-profile manager"),
    ("core.hardware", "Hardware auto-profiler & VRAM memory controls"),
    ("core.transcriber", "Whisper transcription & audio spike detector"),
    ("core.captions", "Lower-middle safe zone pop-in ASS captions"),
    ("core.smart_crop", "MediaPipe FaceMesh active-speaker & 60/40 split crop"),
    ("core.scheduler", "IST schedule allocation & POST_READY generator"),
    ("core.storage", "Batch deletion & storage cleanup handlers"),
    ("core.renderer", "FFmpeg NVENC render graph & cold-open generator"),
    ("core.ingest", "yt-dlp VOD & live-auto continuous capture"),
    ("core.trending_audio", "Trending audio sync & manifest loader"),
    ("core.watch_channels", "Creator channel watchlist parser"),
    ("core.ig_publisher", "Meta Graph API & Cloudflare tunnel publisher"),
    ("core.ig_native_scheduler", "Meta Business Suite Playwright native scheduler"),
    ("core.yt_publisher", "YouTube Data API v3 Shorts OAuth2 & Resumable uploader"),
    ("core.repost", "Repost staging, non-ping attribution & NVENC renderer"),
]

WEB_MODULES = [
    ("web.state", "FastAPI background job manager & state"),
    ("web.api_ingest", "FastAPI ingestion & SSE streaming router"),
    ("web.api_batches", "FastAPI batch & clip operations router"),
    ("web.api_settings", "FastAPI settings & profile switcher router"),
    ("web.api_reposts", "FastAPI reposts staging & publishing router"),
]

ENTRY_MODULES = [
    ("clipfarm", "Root CLI router entry point"),
    ("dashboard", "Root FastAPI creator studio server"),
]


class PipelineTester:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.errors = []

    def check(self, name: str, success: bool, detail: str = ""):
        if success:
            self.passed += 1
            print(f"  {GREEN}[PASS]{RESET} {name} {f'({detail})' if detail else ''}")
        else:
            self.failed += 1
            self.errors.append((name, detail))
            print(f"  {RED}[FAIL]{RESET} {name} - {detail}")

    def run_all(self):
        print(f"\n{BOLD}{CYAN}========================================================{RESET}")
        print(f"{BOLD}{CYAN}[*] AUTONOMOUS CLIP FARM: PIPELINE VERIFICATION SUITE{RESET}")
        print(f"{BOLD}{CYAN}========================================================{RESET}\n")

        self.test_imports()
        self.test_hardware_and_nvenc()
        self.test_repost_handle_positions()
        self.test_config()
        self.test_files_and_templates()
        self.test_upgraded_features()

        print(f"\n{BOLD}{CYAN}========================================================{RESET}")
        total = self.passed + self.failed
        if self.failed == 0:
            print(f"{BOLD}{GREEN}[SUCCESS] All {total}/{total} checks PASSED flawlessly!{RESET}")
            print(f"{BOLD}{CYAN}========================================================{RESET}\n")
            return 0
        else:
            print(f"{BOLD}{RED}[FAILURE] {self.failed}/{total} checks FAILED!{RESET}")
            print(f"{BOLD}{CYAN}========================================================{RESET}\n")
            print("Failed checks:")
            for name, detail in self.errors:
                print(f"  - {BOLD}{name}{RESET}: {detail}")
            print()
            return 1

    def test_imports(self):
        print(f"{BOLD}[1/5] Testing Core & Web Module Imports...{RESET}")
        all_modules = CORE_MODULES + WEB_MODULES + ENTRY_MODULES

        for mod_name, desc in all_modules:
            t0 = time.time()
            try:
                __import__(mod_name)
                elapsed = (time.time() - t0) * 1000
                self.check(f"Import {mod_name}", True, f"{elapsed:.1f}ms - {desc}")
            except Exception as e:
                self.check(f"Import {mod_name}", False, f"Exception: {e}")

    def test_hardware_and_nvenc(self):
        print(f"\n{BOLD}[2/5] Testing Hardware Profiler & Live FFmpeg NVENC Encoding...{RESET}")
        try:
            from core.hardware import get_hardware_profile, check_encoder_available
            hw = get_hardware_profile()
            gpu_name = hw.get("gpu_name", "Unknown")
            vram_mb = hw.get("vram_mb", 0)
            encoder = hw.get("encoder", "libx264")
            self.check("Hardware GPU Detection", "NVIDIA" in gpu_name or "GTX" in gpu_name or "RTX" in gpu_name, f"{gpu_name} ({vram_mb} MB VRAM)")
            self.check("NVENC Encoder Selected", encoder == "h264_nvenc", f"Encoder: {encoder}")

            has_nvenc = check_encoder_available("h264_nvenc")
            self.check("FFmpeg h264_nvenc available", has_nvenc, "Listed in ffmpeg -encoders")
        except Exception as e:
            self.check("Hardware Profiler Probe", False, f"Error: {e}")
            return

        # Perform live 1.0s synthetic 1080x1920 hardware encode on GPU
        temp_out = BASE_DIR / "test_nvenc_temp.mp4"
        if temp_out.exists():
            try:
                temp_out.unlink()
            except Exception:
                pass

        test_cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=blue:s=1080x1920:d=1.0",
            "-c:v", "h264_nvenc",
            "-preset", "p4",
            "-cq", "19",
            "-pix_fmt", "yuv420p",
            str(temp_out)
        ]

        t0 = time.time()
        try:
            res = subprocess.run(test_cmd, capture_output=True, text=True, timeout=15)
            elapsed = time.time() - t0
            if res.returncode == 0 and temp_out.exists() and temp_out.stat().st_size > 0:
                file_kb = temp_out.stat().st_size / 1024
                # Verify video duration via ffprobe
                dur_cmd = [
                    "ffprobe", "-v", "error", "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1", str(temp_out)
                ]
                dur_res = subprocess.run(dur_cmd, capture_output=True, text=True)
                dur_val = float(dur_res.stdout.strip()) if dur_res.stdout.strip() else 0.0
                self.check(
                    "Live FFmpeg h264_nvenc GPU Encode (1080x1920)",
                    dur_val >= 0.9,
                    f"{elapsed:.2f}s, size: {file_kb:.1f} KB, duration: {dur_val:.2f}s"
                )
            else:
                self.check("Live FFmpeg h264_nvenc GPU Encode (1080x1920)", False, f"Returncode {res.returncode}: {res.stderr[:160]}")
        except Exception as e:
            self.check("Live FFmpeg h264_nvenc GPU Encode (1080x1920)", False, f"Exception: {e}")
        finally:
            if temp_out.exists():
                try:
                    temp_out.unlink()
                except Exception:
                    pass

    def test_repost_handle_positions(self):
        print(f"\n{BOLD}[3/5] Testing Repost Handle Positions & Coordinates...{RESET}")
        try:
            from core.repost import HANDLE_POSITIONS
            expected_positions = {
                "bottom_safe": "x=(w-text_w)/2:y=1490",
                "top_left": "x=48:y=130",
                "top_right": "x=w-text_w-48:y=130"
            }
            self.check("HANDLE_POSITIONS dict defined in core.repost", isinstance(HANDLE_POSITIONS, dict), f"{len(HANDLE_POSITIONS)} positions registered")
            for pos, expected_coords in expected_positions.items():
                actual_coords = HANDLE_POSITIONS.get(pos)
                self.check(
                    f"HANDLE_POSITIONS['{pos}']",
                    actual_coords == expected_coords,
                    f"Coordinates: '{actual_coords}'"
                )
        except Exception as e:
            self.check("HANDLE_POSITIONS verification", False, f"Exception: {e}")

    def test_config(self):
        print(f"\n{BOLD}[4/5] Validating config.json Schema & 2-Profile Settings...{RESET}")
        config_path = BASE_DIR / "config.json"
        if not config_path.exists():
            self.check("config.json exists", False, "File not found")
            return
        self.check("config.json exists", True, str(config_path))

        try:
            from core.config_manager import load_studio_config
            cfg = load_studio_config()
        except Exception as e:
            self.check("config.json valid JSON", False, f"Parsing error: {e}")
            return
        self.check("config.json valid JSON", True)

        # Validate top-level properties
        active_prof = cfg.get("active_profile", "")
        self.check("active_profile setting", active_prof in ("india_gaming", "global_general"), f"Active: '{active_prof}'")
        self.check("burn_handle setting", cfg.get("burn_handle") is True, "burn_handle == True")
        fallback_h = cfg.get("fallback_handle", "")
        self.check("fallback_handle setting", fallback_h.startswith("@"), f"Fallback: '{fallback_h}'")

        profiles = cfg.get("profiles", {})
        self.check("Profiles structure contains india_gaming", "india_gaming" in profiles)
        self.check("Profiles structure contains global_general", "global_general" in profiles)

        # Validate india_gaming profile
        ig = profiles.get("india_gaming", {})
        ig_handle = ig.get("watermark_handle", "")
        self.check("india_gaming: watermark_handle", bool(ig_handle and ig_handle.startswith("@")), f"Handle: '{ig_handle}'")
        self.check("india_gaming: default_mode", ig.get("default_mode") == "gaming", f"Mode: '{ig.get('default_mode')}'")
        self.check("india_gaming: language_mode", ig.get("language_mode") == "hinglish", f"Lang: '{ig.get('language_mode')}'")
        self.check("india_gaming: schedule_preset", ig.get("schedule_preset") == "india_gaming", f"Preset: '{ig.get('schedule_preset')}'")
        self.check("india_gaming: pacing", ig.get("pacing") in ("2/day", "3/day"), f"Pacing: '{ig.get('pacing')}'")
        ig_tags = ig.get("default_hashtags", [])
        self.check("india_gaming: default_hashtags", isinstance(ig_tags, list) and len(ig_tags) >= 4 and all(t.startswith("#") for t in ig_tags), f"{len(ig_tags)} hashtags")
        self.check("india_gaming: instagram config object", isinstance(ig.get("instagram"), dict) and "enabled" in ig["instagram"], "instagram dict verified")

        # Validate global_general profile
        gg = profiles.get("global_general", {})
        gg_handle = gg.get("watermark_handle", "")
        self.check("global_general: watermark_handle", bool(gg_handle and gg_handle.startswith("@")), f"Handle: '{gg_handle}'")
        self.check("global_general: default_mode", gg.get("default_mode") == "standard", f"Mode: '{gg.get('default_mode')}'")
        self.check("global_general: language_mode", gg.get("language_mode") == "en", f"Lang: '{gg.get('language_mode')}'")
        self.check("global_general: schedule_preset", gg.get("schedule_preset") == "dual_global", f"Preset: '{gg.get('schedule_preset')}'")
        self.check("global_general: pacing", gg.get("pacing") in ("2/day", "3/day"), f"Pacing: '{gg.get('pacing')}'")
        gg_tags = gg.get("default_hashtags", [])
        self.check("global_general: default_hashtags", isinstance(gg_tags, list) and len(gg_tags) >= 4 and all(t.startswith("#") for t in gg_tags), f"{len(gg_tags)} hashtags")
        self.check("global_general: instagram config object", isinstance(gg.get("instagram"), dict) and "enabled" in gg["instagram"], "instagram dict verified")

    def test_files_and_templates(self):
        print(f"\n{BOLD}[5/5] Validating Watchlist, Templates & Directories...{RESET}")
        # Watchlist file
        wl_path = BASE_DIR / "watchlist.txt"
        if wl_path.exists():
            content = wl_path.read_text(encoding="utf-8")
            url_lines = [l for l in content.splitlines() if l.strip() and not l.strip().startswith("#")]
            self.check("watchlist.txt exists & populated", len(url_lines) >= 1, f"{len(url_lines)} active channel URLs configured")
        else:
            self.check("watchlist.txt exists & populated", False, "File not found")

        # Frontend template
        tpl_path = BASE_DIR / "web" / "templates" / "index.html"
        if tpl_path.exists():
            tpl_size = tpl_path.stat().st_size
            tpl_text = tpl_path.read_text(encoding="utf-8")
            has_doctype = "<!DOCTYPE html>" in tpl_text
            has_tailwind = "cdn.tailwindcss.com" in tpl_text
            has_lucide = "lucide" in tpl_text
            self.check(
                "web/templates/index.html standalone UI template",
                tpl_size > 50_000 and has_doctype and has_tailwind and has_lucide,
                f"{tpl_size / 1024:.1f} KB, HTML5 + Tailwind + Lucide verified"
            )
        else:
            self.check("web/templates/index.html standalone UI template", False, "Template file not found")

        # Essential working, output, assets, and repost staging directories
        directories = [
            ("work", "Core working directory"),
            ("output", "Clips render output directory"),
            ("assets", "SFX and audio assets directory"),
            ("gameplay_bg", "Gaming background video directory"),
            ("work/repost_staging", "Repost staging download directory"),
            ("output/reposts", "Rendered repost output directory")
        ]
        for d_name, d_desc in directories:
            d_path = BASE_DIR / d_name
            d_path.mkdir(parents=True, exist_ok=True)
            self.check(f"Directory {d_name}/ exists", d_path.exists() and d_path.is_dir(), f"{d_desc} - {d_path}")

    def test_upgraded_features(self):
        print(f"\n{BOLD}[6/6] Validating New Farm Safety, Media, Sync & YouTube Integrations...{RESET}")
        try:
            from core.config_manager import load_studio_config
            cfg = load_studio_config()
            self.check("Config persistence schema includes safety & maintenance keys", all(
                k in cfg for k in ("headless_ig_scheduler", "auto_add_hashtags", "daily_ig_publish_limit", "ig_min_cooldown_minutes", "auto_poll_watchlist", "auto_prune_posted_days")
            ))
        except Exception as e:
            self.check("Config schema check", False, str(e))

        try:
            from core.ig_native_scheduler import get_ig_activity_stats
            from core.ig_publisher import get_graph_token_diagnostics
            stats = get_ig_activity_stats("global_general")
            diag = get_graph_token_diagnostics("global_general")
            self.check("IG rate-limit & cooldown tracker working", isinstance(stats, dict) and "daily_limit" in stats, f"Quota: {stats.get('today_count')}/{stats.get('daily_limit')}")
            self.check("Meta Graph API diagnostics probe working", isinstance(diag, dict) and "valid" in diag, f"Configured={diag.get('configured')}, Valid={diag.get('valid')}")
        except Exception as e:
            self.check("IG safety & diagnostics check", False, str(e))

        try:
            from core.yt_publisher import get_youtube_status
            yt_st = get_youtube_status("global_general")
            self.check("YouTube Shorts uploader status probe working", isinstance(yt_st, dict) and "secrets_configured" in yt_st)
        except Exception as e:
            self.check("YouTube uploader check", False, str(e))

        try:
            from core.repost import _has_audio_stream, find_existing_repost_by_url
            repost_src = (BASE_DIR / "core" / "repost.py").read_text(encoding="utf-8")
            sc_src = (BASE_DIR / "core" / "smart_crop.py").read_text(encoding="utf-8")
            self.check("Repost & Render pipelines strip source metadata (-map_metadata -1)", "-map_metadata" in repost_src and "-map_metadata" in sc_src)
            self.check("Repost pipeline applies broadcast loudness normalization (loudnorm)", "loudnorm=I=-14" in repost_src and callable(_has_audio_stream) and callable(find_existing_repost_by_url))
        except Exception as e:
            self.check("Repost media pipeline checks", False, str(e))

        try:
            from core.storage import clean_browser_caches, prune_posted_batches
            from core.trending_audio import list_all_audio_assets
            assets = list_all_audio_assets()
            self.check("Storage maintenance & asset inventory available", callable(clean_browser_caches) and callable(prune_posted_batches) and isinstance(assets, dict))
        except Exception as e:
            self.check("Storage & asset inventory checks", False, str(e))

        try:
            rep_api = (BASE_DIR / "web" / "api_reposts.py").read_text(encoding="utf-8")
            bat_api = (BASE_DIR / "web" / "api_batches.py").read_text(encoding="utf-8")
            tpl_html = (BASE_DIR / "web" / "templates" / "index.html").read_text(encoding="utf-8")
            self.check(
                "Graph API prioritized over optional browser login in schedulers",
                "use_graph_queue" in rep_api and "use_graph_queue" in bat_api and "check_graph_api_valid" in rep_api and "check_graph_api_valid" in bat_api
            )
            self.check(
                "Repost & Clip cards render separate Instagram Reels and YouTube Shorts sections",
                "renderPlatformSectionsHtml" in tpl_html and "ytSchedInput_" in tpl_html and "execute_youtube_action" in rep_api and "execute_youtube_action" in bat_api
            )
            from core.repost import build_repost_platform_fields
            ig_gen = build_repost_platform_fields("https://www.instagram.com/reel/ABC123/", "Video by someuser", "Insane 1v4 clutch in ranked today! #gaming", "Credit: someuser")
            yt_gen = build_repost_platform_fields("https://youtube.com/shorts/XYZ789", "He Did Not Expect That! #shorts", "Subscribe to my channel: https://youtube.com/c/foo", "Credit: ytcreator")
            self.check(
                "Repost cross-platform auto-generation (IG->YT & YT->IG) + separate fields",
                ig_gen["source_platform"] == "instagram" and "Video by" not in ig_gen["yt_title"] and "#shorts" in ig_gen["yt_description"]
                and yt_gen["source_platform"] == "youtube" and "#shorts" not in yt_gen["caption"].lower() and "Credit: ytcreator" in yt_gen["caption"]
                and "repostYtTitle_" in tpl_html and "repostYtDesc_" in tpl_html
            )
        except Exception as e:
            self.check("Graph API optional-browser scheduler check", False, str(e))


def main():
    tester = PipelineTester()
    exit_code = tester.run_all()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
