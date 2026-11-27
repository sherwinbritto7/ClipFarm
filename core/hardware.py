"""
Hardware Auto-Profiler and Execution Optimizer for ClipFarm.
Detects GPU, VRAM, CPU cores, and FFmpeg hardware encoders to configure
faster-whisper, MediaPipe FaceMesh, and FFmpeg for maximum throughput
without VRAM out-of-memory crashes.
"""

import os
import sys
import json
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
PROFILE_PATH = WORK_DIR / "hw_profile.json"


def _load_language_mode() -> str:
    """Read language_mode from config_manager ('hinglish' | 'auto' | 'en'), default 'hinglish'."""
    try:
        from core.config_manager import load_studio_config
        cfg = load_studio_config()
        return str(cfg.get("language_mode", "hinglish")).lower()
    except Exception:
        return "hinglish"


def _detect_gpu_via_smi() -> Optional[tuple[str, int]]:
    """Probe NVIDIA GPU name and total VRAM in MB via nvidia-smi."""
    try:
        cmd = ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if res.returncode == 0 and res.stdout.strip():
            first_line = res.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in first_line.split(",")]
            if len(parts) >= 2:
                name = parts[0]
                vram_mb = int(float(parts[1]))
                return name, vram_mb
    except Exception:
        pass
    return None


def _detect_gpu_via_torch() -> Optional[tuple[str, int]]:
    """Fallback probe using torch.cuda if available."""
    try:
        import torch
        if torch.cuda.is_available():
            name = torch.cuda.get_device_name(0)
            vram_mb = int(torch.cuda.get_device_properties(0).total_memory / (1024 * 1024))
            return name, vram_mb
    except Exception:
        pass
    return None


def _detect_gpu_via_ctranslate2() -> bool:
    """Check if ctranslate2 has CUDA device support."""
    try:
        import ctranslate2
        return "cuda" in ctranslate2.get_supported_devices()
    except Exception:
        return False


def _detect_ffmpeg_encoders() -> set[str]:
    """Check which h264 video encoders are compiled into the system FFmpeg."""
    encoders = set()
    try:
        cmd = ["ffmpeg", "-hide_banner", "-encoders"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                line_lower = line.lower()
                for target in ["h264_nvenc", "h264_amf", "h264_qsv", "libx264"]:
                    if target in line_lower:
                        encoders.add(target)
    except Exception:
        pass
    return encoders


def check_encoder_available(encoder_name: str) -> bool:
    """Check if a specific encoder (e.g. 'h264_nvenc') is available in system FFmpeg."""
    available = _detect_ffmpeg_encoders()
    return encoder_name.lower() in available



def _format_badge_text(gpu_name: str, vram_mb: int, encoder: str, cpu_cores: int, language_mode: str = "hinglish") -> str:
    """Format compact monospace badge for dashboard (e.g. 'GTX 1650 · 4GB · NVENC · Hinglish')."""
    short_gpu = gpu_name
    for prefix in ["NVIDIA GeForce ", "NVIDIA ", "GeForce "]:
        if short_gpu.startswith(prefix):
            short_gpu = short_gpu[len(prefix):].strip()
            break

    if vram_mb > 0:
        vram_gb = round(vram_mb / 1024.0)
        vram_str = f"{int(vram_gb)}GB"
    else:
        vram_str = f"{cpu_cores}C"

    if "nvenc" in encoder.lower():
        enc_str = "NVENC"
    elif "amf" in encoder.lower():
        enc_str = "AMF"
    elif "qsv" in encoder.lower():
        enc_str = "QSV"
    else:
        enc_str = "x264"

    lang_str = "EN" if language_mode == "en" else "Hinglish"
    return f"{short_gpu} · {vram_str} · {enc_str} · {lang_str}"


def probe_hardware() -> Dict[str, Any]:
    """
    Run full hardware profiling and select optimal execution profile.
    Returns:
        dict containing hardware parameters and optimized configuration.
    """
    cpu_cores = os.cpu_count() or 4
    encoders = _detect_ffmpeg_encoders()
    lang_mode = _load_language_mode()

    gpu_info = _detect_gpu_via_smi()
    if not gpu_info:
        gpu_info = _detect_gpu_via_torch()

    is_multilingual = lang_mode in ("hinglish", "auto")

    if gpu_info:
        gpu_name, vram_mb = gpu_info
        vram_gb = vram_mb / 1024.0

        if "h264_nvenc" in encoders:
            encoder = "h264_nvenc"
        elif "h264_amf" in encoders:
            encoder = "h264_amf"
        elif "h264_qsv" in encoders:
            encoder = "h264_qsv"
        else:
            encoder = "libx264"

        if vram_gb <= 4.5:
            # <= 4.5 GB NVIDIA VRAM (e.g., GTX 1650 4GB)
            whisper_m = "small" if is_multilingual else "small.en"
            profile = {
                "gpu_name": gpu_name,
                "vram_mb": vram_mb,
                "vram_gb": round(vram_gb, 2),
                "cpu_cores": cpu_cores,
                "has_cuda": True,
                "device": "cuda",
                "whisper_model": whisper_m,
                "compute_type": "int8_float16",
                "beam_size": 1,
                "parallel_renders": 1,
                "encoder": encoder,
                "preset": "p4",
                "cq": "19",
                "strict_vram_unload": True,
                "language_mode": lang_mode,
            }
        elif vram_gb < 10.0:
            whisper_m = "medium" if is_multilingual else "medium.en"
            profile = {
                "gpu_name": gpu_name,
                "vram_mb": vram_mb,
                "vram_gb": round(vram_gb, 2),
                "cpu_cores": cpu_cores,
                "has_cuda": True,
                "device": "cuda",
                "whisper_model": whisper_m,
                "compute_type": "float16",
                "beam_size": 2,
                "parallel_renders": 2,
                "encoder": encoder,
                "preset": "p5",
                "cq": "18",
                "strict_vram_unload": False,
                "language_mode": lang_mode,
            }
        else:
            profile = {
                "gpu_name": gpu_name,
                "vram_mb": vram_mb,
                "vram_gb": round(vram_gb, 2),
                "cpu_cores": cpu_cores,
                "has_cuda": True,
                "device": "cuda",
                "whisper_model": "large-v3-turbo",
                "compute_type": "float16",
                "beam_size": 3,
                "parallel_renders": 3,
                "encoder": encoder,
                "preset": "p6",
                "cq": "17",
                "strict_vram_unload": False,
                "language_mode": lang_mode,
            }
    else:
        if "h264_amf" in encoders:
            encoder = "h264_amf"
            preset = "speed"
        elif "h264_qsv" in encoders:
            encoder = "h264_qsv"
            preset = "veryfast"
        else:
            encoder = "libx264"
            preset = "veryfast"

        whisper_m = "base" if is_multilingual else "base.en"
        profile = {
            "gpu_name": "CPU Fallback",
            "vram_mb": 0,
            "vram_gb": 0.0,
            "cpu_cores": cpu_cores,
            "has_cuda": False,
            "device": "cpu",
            "whisper_model": whisper_m,
            "compute_type": "int8",
            "beam_size": 1,
            "parallel_renders": 1,
            "encoder": encoder,
            "preset": preset,
            "cq": "20",
            "strict_vram_unload": False,
            "cpu_threads": cpu_cores,
            "language_mode": lang_mode,
        }

    profile["encoders_available"] = sorted(list(encoders))
    profile["badge_text"] = _format_badge_text(
        profile["gpu_name"],
        profile["vram_mb"],
        profile["encoder"],
        profile["cpu_cores"],
        profile["language_mode"]
    )

    try:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        with open(PROFILE_PATH, "w", encoding="utf-8") as f:
            json.dump(profile, f, indent=2)
    except Exception:
        pass

    return profile


def get_hardware_profile(force_refresh: bool = False) -> Dict[str, Any]:
    """Retrieve cached hardware profile, or re-probe if missing/forced."""
    if not force_refresh and PROFILE_PATH.exists():
        try:
            with open(PROFILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if "badge_text" in data and "encoder" in data:
                    return data
        except Exception:
            pass
    return probe_hardware()


def print_hardware_banner(profile: Optional[Dict[str, Any]] = None) -> None:
    """Print standardized hardware banner."""
    if profile is None:
        profile = get_hardware_profile()

    gpu_label = profile.get("gpu_name", "Unknown GPU")
    vram_mb = profile.get("vram_mb", 0)
    w_model = profile.get("whisper_model", "small.en")
    c_type = profile.get("compute_type", "int8_float16")
    enc = profile.get("encoder", "h264_nvenc")
    preset = profile.get("preset", "p4")

    print(
        f"[HARDWARE] Detected {gpu_label} ({vram_mb} MB) | "
        f"Whisper: {w_model} ({c_type}) | "
        f"Encoder: {enc} ({preset})",
        flush=True
    )


def release_vram() -> None:
    """Explicitly force Python garbage collection and release cached PyTorch CUDA memory."""
    import gc
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            if hasattr(torch.cuda, "ipc_collect"):
                torch.cuda.ipc_collect()
    except Exception:
        pass


def prevent_system_sleep() -> None:
    """Prevent Windows from sleeping during heavy rendering or continuous stream capture."""
    if os.name == "nt":
        try:
            import ctypes
            ES_CONTINUOUS = 0x80000000
            ES_SYSTEM_REQUIRED = 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        except Exception:
            pass


def allow_system_sleep() -> None:
    """Restore normal sleep behavior on Windows."""
    if os.name == "nt":
        try:
            import ctypes
            ES_CONTINUOUS = 0x80000000
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        except Exception:
            pass
