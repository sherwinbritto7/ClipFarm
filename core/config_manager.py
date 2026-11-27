"""
Config Manager: Loads, saves, and manages 2-profile configurations (india_gaming vs global_general),
watermark handles, burn toggles, and default hashtags.
"""

import json
from pathlib import Path
from typing import Dict, Any, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILE = BASE_DIR / "config.json"
WORK_DIR = BASE_DIR / "work"

DEFAULT_PROFILES = {
    "india_gaming": {
        "label": "India Gaming",
        "watermark_handle": "@yourindiangaminghandle",
        "burn_handle": True,
        "default_mode": "gaming",
        "language_mode": "hinglish",
        "schedule_preset": "india_gaming",
        "pacing": "2/day",
        "audio_playlist": "desi_gaming",
        "default_hashtags": [
            "#indiangaming",
            "#bgmi",
            "#hindigaming",
            "#gamingindia",
            "#desigamer",
            "#valorantindia",
            "#shorts",
            "#reelsindia"
        ],
        "instagram": {
            "enabled": False,
            "ig_user_id": "",
            "access_token": "",
            "auto_schedule_on_render": False,
            "browser_connected": False
        },
        "youtube": {
            "enabled": False,
            "privacy_status": "public",
            "auto_publish": False,
            "connected": False
        }
    },
    "global_general": {
        "label": "Global Clips",
        "watermark_handle": "@itstoptakes",
        "burn_handle": True,
        "default_mode": "standard",
        "language_mode": "en",
        "schedule_preset": "dual_global",
        "pacing": "2/day",
        "audio_playlist": "global_gaming",
        "default_hashtags": [
            "#gaming",
            "#clips",
            "#viral",
            "#twitch",
            "#streamer",
            "#shorts",
            "#reels"
        ],
        "instagram": {
            "enabled": False,
            "ig_user_id": "",
            "access_token": "",
            "auto_schedule_on_render": False,
            "browser_connected": False
        },
        "youtube": {
            "enabled": False,
            "privacy_status": "public",
            "auto_publish": False,
            "connected": False
        }
    }
}


def load_studio_config() -> Dict[str, Any]:
    """Load config.json with full 2-profile schema and fallback defaults."""
    default_cfg = {
        "active_profile": "india_gaming",
        "burn_handle": True,
        "fallback_handle": "@itstoptakes",
        "auto_clean_source": False,
        "cookie_browser": "none",
        "headless_ig_scheduler": True,
        "auto_add_hashtags": False,
        "daily_ig_publish_limit": 6,
        "ig_min_cooldown_minutes": 8,
        "auto_poll_watchlist": False,
        "watchlist_poll_hours": 6,
        "auto_prune_posted_days": 0,
        "profiles": {**DEFAULT_PROFILES}
    }
    loaded = {}
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    loaded = data
        except Exception:
            pass

    cfg = {**default_cfg, **loaded}
    if "profiles" not in cfg or not isinstance(cfg["profiles"], dict):
        cfg["profiles"] = {**DEFAULT_PROFILES}
    else:
        for k, v in DEFAULT_PROFILES.items():
            if k not in cfg["profiles"]:
                cfg["profiles"][k] = v
            else:
                # Ensure instagram object exists with all fields
                p_ig = cfg["profiles"][k].get("instagram", {})
                d_ig = v.get("instagram", {})
                cfg["profiles"][k]["instagram"] = {
                    "enabled": bool(p_ig.get("enabled", d_ig.get("enabled", False))),
                    "ig_user_id": str(p_ig.get("ig_user_id", d_ig.get("ig_user_id", ""))),
                    "access_token": str(p_ig.get("access_token", d_ig.get("access_token", ""))),
                    "auto_schedule_on_render": bool(p_ig.get("auto_schedule_on_render", d_ig.get("auto_schedule_on_render", False))),
                    "browser_connected": bool(p_ig.get("browser_connected", d_ig.get("browser_connected", False)))
                }
                p_yt = cfg["profiles"][k].get("youtube", {})
                d_yt = v.get("youtube", {})
                cfg["profiles"][k]["youtube"] = {
                    "enabled": bool(p_yt.get("enabled", d_yt.get("enabled", False))),
                    "privacy_status": str(p_yt.get("privacy_status", d_yt.get("privacy_status", "public"))),
                    "auto_publish": bool(p_yt.get("auto_publish", d_yt.get("auto_publish", False))),
                    "connected": bool(p_yt.get("connected", d_yt.get("connected", False)))
                }

    active_key = cfg.get("active_profile", "india_gaming")
    if active_key not in cfg["profiles"]:
        active_key = "india_gaming"
        cfg["active_profile"] = active_key

    active_p = cfg["profiles"][active_key]
    for k in ["watermark_handle", "burn_handle", "language_mode", "schedule_preset", "pacing", "default_mode", "audio_playlist", "default_hashtags", "label", "instagram", "youtube"]:
        if k in active_p:
            cfg[k] = active_p[k]

    return cfg


def save_studio_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Update and persist settings to config.json."""
    current = load_studio_config()
    current.update(cfg)

    active_key = current.get("active_profile", "india_gaming")
    if "profiles" in current and active_key in current["profiles"]:
        for k in ["watermark_handle", "burn_handle", "language_mode", "schedule_preset", "pacing", "default_mode", "audio_playlist", "default_hashtags", "instagram", "youtube"]:
            if k in cfg:
                current["profiles"][active_key][k] = cfg[k]

    to_save = {
        "active_profile": current.get("active_profile", "india_gaming"),
        "burn_handle": bool(current.get("burn_handle", True)),
        "fallback_handle": current.get("fallback_handle", "@itstoptakes"),
        "auto_clean_source": bool(current.get("auto_clean_source", False)),
        "cookie_browser": current.get("cookie_browser", "none"),
        "headless_ig_scheduler": bool(current.get("headless_ig_scheduler", True)),
        "auto_add_hashtags": bool(current.get("auto_add_hashtags", False)),
        "daily_ig_publish_limit": int(current.get("daily_ig_publish_limit", 6)),
        "ig_min_cooldown_minutes": int(current.get("ig_min_cooldown_minutes", 8)),
        "auto_poll_watchlist": bool(current.get("auto_poll_watchlist", False)),
        "watchlist_poll_hours": int(current.get("watchlist_poll_hours", 6)),
        "auto_prune_posted_days": int(current.get("auto_prune_posted_days", 0)),
        "profiles": current.get("profiles", DEFAULT_PROFILES)
    }

    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(to_save, f, indent=2)
        cached_hw = WORK_DIR / "hw_profile.json"
        if cached_hw.exists():
            try:
                cached_hw.unlink()
            except Exception:
                pass
    except Exception as e:
        print(f"[!] Error saving config: {e}")
    return load_studio_config()


def get_active_profile(profile_override: str = None) -> Tuple[str, dict]:
    """
    Resolve active profile key and its configuration dict.
    If profile_override is given, uses that. Otherwise uses config.json active_profile.
    Enforces non-empty watermark_handle (with fallback) and burn_handle flag.
    Returns (profile_key, profile_dict).
    """
    cfg = load_studio_config()
    key = profile_override or cfg.get("active_profile") or "india_gaming"
    key = str(key).strip().lower()
    profiles = cfg.get("profiles", {})
    if key not in profiles:
        key = "india_gaming" if "india_gaming" in profiles else list(profiles.keys())[0]
    p_dict = dict(profiles.get(key, DEFAULT_PROFILES.get(key, {})))

    fallback = cfg.get("fallback_handle") or "@itstoptakes"
    if not p_dict.get("watermark_handle") or not str(p_dict.get("watermark_handle")).strip():
        p_dict["watermark_handle"] = fallback
    if "burn_handle" not in p_dict:
        p_dict["burn_handle"] = cfg.get("burn_handle", True)
    return key, p_dict


def get_watermark_handle(profile_override: str = None) -> str:
    """Convenience lookup for active profile's @handle."""
    _, p = get_active_profile(profile_override)
    h = str(p.get("watermark_handle", "")).strip()
    if h and not h.startswith("@"):
        h = f"@{h}"
    return h
