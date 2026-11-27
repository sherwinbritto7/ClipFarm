"""
Storage and Cleanup Module for Autonomous Clip Farm
Handles source file deletion, batch directory validation, safe deletion,
and all-posted batch cleanup with automatic schedule recalculation.
"""

import os
import sys
import shutil
import json
from pathlib import Path

from core.scheduler import recalculate_schedule_state

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
INPUT_DIR = BASE_DIR / "input"
OUTPUT_DIR = BASE_DIR / "output"


def command_clean(include_input: bool = False) -> int:
    """
    Delete raw source video files from work/ (and input/ if include_input is True)
    to reclaim disk space. Preserves output/, assets/, and gameplay_bg/.
    """
    patterns = [
        "source.*",
        "download_source.*",
        "temp_*",
        "*.part",
        "*.ytdl",
    ]
    files_to_delete = []
    for pat in patterns:
        for f in WORK_DIR.glob(pat):
            if f.is_file():
                files_to_delete.append(f)

    if include_input and INPUT_DIR.exists():
        for f in INPUT_DIR.iterdir():
            if f.is_file() and f.name != ".gitkeep":
                files_to_delete.append(f)

    unique_files = list({f.resolve(): f for f in files_to_delete}.values())
    total_bytes = sum(f.stat().st_size for f in unique_files if f.exists())

    deleted_count = 0
    for f in unique_files:
        try:
            f.unlink()
            deleted_count += 1
        except Exception as e:
            print(f"[!] Could not delete {f.name}: {e}", flush=True)

    if total_bytes >= 1024**3:
        formatted = f"{total_bytes / (1024**3):.2f} GB"
    elif total_bytes >= 1024**2:
        formatted = f"{total_bytes / (1024**2):.1f} MB"
    elif total_bytes >= 1024:
        formatted = f"{total_bytes / 1024:.1f} KB"
    else:
        formatted = f"{total_bytes} bytes"

    print(f"[CLEAN] Freed {formatted} of source video storage ({deleted_count} files removed).", flush=True)
    return total_bytes


def clean_browser_caches() -> dict:
    """
    Safely reclaim heavy Chrome/Chromium cache and downloaded ML packs inside work/ig_session_*/
    without touching authentication cookies (Default/Network/Cookies), Local State, or Login Data.
    """
    cache_dirs = [
        "component_crx_cache",
        "SODA",
        "SODALanguagePacks",
        "optimization_guide_model_store",
        "OptGuidePredictionModels",
        "OnDeviceHeadSuggestModel",
        "GrShaderCache",
        "ShaderCache",
        "BrowserMetrics",
        "WasmTtsEngine",
        "Crashpad",
        "extensions_crx_cache",
    ]
    sub_cache_dirs = [
        "Cache",
        "Code Cache",
        "GPUCache",
        "DawnGraphiteCache",
        "DawnWebGPUCache",
        "Service Worker/CacheStorage",
    ]

    freed_bytes = 0
    removed_dirs = 0
    if WORK_DIR.exists():
        for sess_dir in WORK_DIR.glob("ig_session_*"):
            if not sess_dir.is_dir():
                continue
            for cname in cache_dirs:
                cand = sess_dir / cname
                if cand.is_dir():
                    sz = get_directory_size_bytes(cand)
                    try:
                        shutil.rmtree(cand)
                        freed_bytes += sz
                        removed_dirs += 1
                    except Exception:
                        pass
            def_dir = sess_dir / "Default"
            if def_dir.is_dir():
                for sc in sub_cache_dirs:
                    cand = def_dir / sc
                    if cand.is_dir():
                        sz = get_directory_size_bytes(cand)
                        try:
                            shutil.rmtree(cand)
                            freed_bytes += sz
                            removed_dirs += 1
                        except Exception:
                            pass
            # Also purge leftover spare .pma crashpad files
            for pma in sess_dir.glob("*.pma"):
                if pma.is_file():
                    try:
                        sz = pma.stat().st_size
                        pma.unlink()
                        freed_bytes += sz
                    except Exception:
                        pass

    return {
        "freed_bytes": freed_bytes,
        "formatted_freed": format_bytes(freed_bytes),
        "removed_dirs": removed_dirs
    }


def prune_posted_batches(max_age_days: int = 7) -> dict:
    """
    Delete posted batch directories in output/ whose files are older than max_age_days.
    Only operates when max_age_days > 0 and 100% of clips in the batch are marked posted=True.
    """
    if not max_age_days or int(max_age_days) <= 0 or not OUTPUT_DIR.exists():
        return {"deleted_batches": [], "freed_bytes": 0, "formatted_freed": "0 B"}

    import time as _t
    cutoff = _t.time() - (int(max_age_days) * 86400)
    deleted_batches = []
    freed_bytes = 0

    for b_dir in OUTPUT_DIR.iterdir():
        if not b_dir.is_dir() or b_dir.name.startswith(".") or b_dir.name == "reposts":
            continue
        status_file = b_dir / "status.json"
        if not status_file.is_file():
            continue
        try:
            if status_file.stat().st_mtime > cutoff:
                continue
            s_data = json.loads(status_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        clip_items = [v for k, v in s_data.items() if not k.startswith("_") and isinstance(v, dict)]
        if clip_items and all(c.get("posted", False) for c in clip_items):
            sz = get_directory_size_bytes(b_dir)
            shutil.rmtree(b_dir)
            freed_bytes += sz
            deleted_batches.append(b_dir.name)

    if deleted_batches:
        recalculate_schedule_state()
    return {
        "deleted_batches": deleted_batches,
        "freed_bytes": freed_bytes,
        "formatted_freed": format_bytes(freed_bytes)
    }


def get_directory_size_bytes(dir_path: Path) -> int:
    """Recursively sum size of all files in directory."""
    total = 0
    if not dir_path.exists():
        return 0
    for root, _, files in os.walk(dir_path):
        for f in files:
            fp = Path(root) / f
            try:
                total += fp.stat().st_size
            except Exception:
                pass
    return total


def format_bytes(total_bytes: int) -> str:
    """Format byte count into human readable string (B, KB, MB, GB)."""
    if total_bytes >= 1024**3:
        return f"{total_bytes / (1024**3):.2f} GB"
    elif total_bytes >= 1024**2:
        return f"{total_bytes / (1024**2):.2f} MB"
    elif total_bytes >= 1024:
        return f"{total_bytes / 1024:.1f} KB"
    else:
        return f"{total_bytes} B"


def validate_batch_path(batch_name: str) -> Path:
    """
    Strictly validate that batch_name resolves inside OUTPUT_DIR.
    Prevents path traversal ('..'), absolute paths escaping OUTPUT_DIR, or deleting OUTPUT_DIR itself.
    """
    clean_name = str(batch_name).strip().strip("/\\")
    if not clean_name or clean_name in (".", ".."):
        raise ValueError("Invalid batch name")

    if ".." in clean_name or "/" in clean_name or "\\" in clean_name:
        raise ValueError("Path traversal attempt detected")

    target_dir = (OUTPUT_DIR / clean_name).resolve()
    resolved_output = OUTPUT_DIR.resolve()

    if target_dir == resolved_output or resolved_output not in target_dir.parents:
        raise ValueError("Target batch path escapes output directory")

    if not target_dir.exists() or not target_dir.is_dir():
        raise FileNotFoundError(f"Batch directory '{clean_name}' not found")

    return target_dir


def delete_batch(batch_name: str) -> dict:
    """
    Safely delete a batch directory from output/, recalculate overlapping unposted
    schedule slots in remaining batches and output/schedule_state.json, and return freed bytes.
    """
    target_dir = validate_batch_path(batch_name)
    b_name = target_dir.name

    size_bytes = get_directory_size_bytes(target_dir)
    freed_mb = size_bytes / (1024 * 1024)
    formatted = format_bytes(size_bytes)

    shutil.rmtree(target_dir)

    recalculate_schedule_state()

    print(f"[CLEAN] Deleted batch {b_name} (freed {freed_mb:.2f} MB).", flush=True)
    return {
        "deleted": b_name,
        "freed_bytes": size_bytes,
        "freed_mb": round(freed_mb, 2),
        "formatted_freed": formatted
    }


def delete_all_posted_batches() -> dict:
    """
    Find and delete all batches where 100% of the clips have been marked as posted.
    """
    if not OUTPUT_DIR.exists():
        print("[CLEAN] output/ directory does not exist.", flush=True)
        return {"deleted_batches": [], "total_freed_bytes": 0, "freed_mb": 0.0, "formatted_freed": "0 B"}

    batch_dirs = [d for d in OUTPUT_DIR.iterdir() if d.is_dir() and not d.name.startswith(".")]
    deleted_batches = []
    total_freed_bytes = 0

    for b_dir in batch_dirs:
        status_file = b_dir / "status.json"
        if not status_file.exists():
            continue
        try:
            with open(status_file, "r", encoding="utf-8") as sf:
                s_data = json.load(sf)
        except Exception:
            continue

        clip_items = [v for k, v in s_data.items() if not k.startswith("_") and isinstance(v, dict)]
        if clip_items and all(c.get("posted", False) for c in clip_items):
            b_size = get_directory_size_bytes(b_dir)
            b_name = b_dir.name
            shutil.rmtree(b_dir)
            total_freed_bytes += b_size
            deleted_batches.append(b_name)

    if deleted_batches:
        recalculate_schedule_state()
        freed_mb = total_freed_bytes / (1024 * 1024)
        formatted = format_bytes(total_freed_bytes)
        print(f"[CLEAN] Deleted {len(deleted_batches)} posted batch(es): {', '.join(deleted_batches)} (freed {freed_mb:.2f} MB).", flush=True)
        return {
            "deleted_batches": deleted_batches,
            "total_freed_bytes": total_freed_bytes,
            "freed_mb": round(freed_mb, 2),
            "formatted_freed": formatted
        }
    else:
        print("[CLEAN] No fully posted batches found to delete.", flush=True)
        return {
            "deleted_batches": [],
            "total_freed_bytes": 0,
            "freed_mb": 0.0,
            "formatted_freed": "0 B"
        }


def command_delete_batch(target_batch: str = None, all_posted: bool = False):
    """
    CLI handler for 'python clipfarm.py delete-batch <batch_name>' and '--all-posted'.
    """
    if all_posted:
        delete_all_posted_batches()
    elif target_batch:
        try:
            delete_batch(target_batch)
        except Exception as e:
            print(f"[!] Error deleting batch '{target_batch}': {e}", flush=True)
            sys.exit(1)
    else:
        print("Error: Target batch name required or specify --all-posted.")
        print("Usage: python clipfarm.py delete-batch <batch_name> [--all-posted]")
        sys.exit(1)
