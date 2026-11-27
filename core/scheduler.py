"""
Scheduler Module for Autonomous Clip Farm
Handles IST (Asia/Kolkata) schedule calculations, profile slot isolation,
and generating ranked POST_READY.md sheets with copy-paste metadata.
"""

import os
import sys
import re
import json
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone

from core.config_manager import load_studio_config, get_active_profile, DEFAULT_PROFILES

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
OUTPUT_DIR = BASE_DIR / "output"
SCHEDULE_STATE_FILE = OUTPUT_DIR / "schedule_state.json"

IST = timezone(timedelta(hours=5, minutes=30))


def format_schedule_display(dt: datetime) -> str:
    """Format datetime in IST to clean human-readable schedule string like 'Thu, Nov 19 · 8:00 PM IST'."""
    dt_ist = dt.astimezone(IST)
    hour_12 = dt_ist.hour % 12 or 12
    am_pm = dt_ist.strftime("%p")
    return f"{dt_ist.strftime('%a, %b')} {dt_ist.day} · {hour_12}:{dt_ist.minute:02d} {am_pm} IST"


def extract_creator_credit(info: dict = None, target_url: str = "", default_title: str = "") -> dict:
    """
    Extracts original creator's name, @handle, source title, and URL
    from yt-dlp metadata across YouTube, Twitch, Kick, Instagram, and local files.
    """
    info = info or {}
    uploader = (info.get("uploader") or info.get("channel") or "").strip()
    uploader_id = (info.get("uploader_id") or "").strip()
    uploader_url = (info.get("uploader_url") or info.get("channel_url") or "").strip()
    title = (info.get("title") or default_title or "").strip()
    webpage_url = (info.get("webpage_url") or target_url or "").strip()

    handle = ""
    # 1. Check uploader_id if it's already an @handle
    if uploader_id.startswith("@"):
        handle = uploader_id

    # 2. Extract from URL patterns (/@handle on YouTube, /username on Twitch, Kick, Instagram)
    for url_candidate in [uploader_url, webpage_url, target_url]:
        if not url_candidate:
            continue
        # YouTube /@handle
        yt_match = re.search(r"/@([a-zA-Z0-9_\.-]+)", url_candidate)
        if yt_match:
            handle = f"@{yt_match.group(1)}"
            break
        # Twitch https://www.twitch.tv/username
        if "twitch.tv" in url_candidate:
            tw_match = re.search(r"twitch\.tv/([a-zA-Z0-9_]+)", url_candidate)
            if tw_match and tw_match.group(1).lower() not in ("videos", "directory", "p", "clip"):
                handle = f"@{tw_match.group(1)}"
                break
        # Kick https://kick.com/username
        if "kick.com" in url_candidate:
            kick_match = re.search(r"kick\.com/([a-zA-Z0-9_]+)", url_candidate)
            if kick_match and kick_match.group(1).lower() not in ("video", "categories", "clips"):
                handle = f"@{kick_match.group(1)}"
                break
        # Instagram https://www.instagram.com/username/
        if "instagram.com" in url_candidate:
            ig_match = re.search(r"instagram\.com/([a-zA-Z0-9_\.-]+)", url_candidate)
            if ig_match and ig_match.group(1).lower() not in ("p", "reel", "stories", "tv"):
                handle = f"@{ig_match.group(1)}"
                break

    # 3. Fallback to uploader if clean single-word username
    if not handle and uploader:
        clean_up = uploader.replace(" ", "")
        if re.match(r"^[a-zA-Z0-9_\.-]+$", clean_up) and len(clean_up) <= 30:
            handle = f"@{clean_up}"

    # Ensure handle starts with @ if non-empty
    if handle and not handle.startswith("@"):
        handle = f"@{handle}"

    return {
        "name": uploader,
        "handle": handle,
        "source_title": title,
        "source_url": webpage_url
    }


def format_credit_line(credit: dict) -> str:
    """Formats credit attribution string (e.g., 'Credit: @handle' or 'Credit: Name (@handle)')."""
    if not credit:
        return ""
    creator_name = (credit.get("name") or "").strip()
    creator_handle = (credit.get("handle") or "").strip()
    if creator_handle and not creator_handle.startswith("@"):
        creator_handle = f"@{creator_handle}"

    if creator_handle and creator_name and creator_name.lower() != creator_handle.lstrip("@").lower():
        return f"Credit: {creator_name} ({creator_handle})"
    elif creator_handle:
        return f"Credit: {creator_handle}"
    elif creator_name:
        return f"Credit: {creator_name}"
    return ""


def get_latest_scheduled_unposted_time(exclude_batch: str = None, profile: str = None) -> datetime:
    """
    Find the latest scheduled time among all unposted clips across all output/*/status.json
    for the given profile (or all if profile is None) so newly scheduled batches seamlessly append without time collision.
    """
    latest_dt = None
    if not OUTPUT_DIR.exists():
        return None

    for sfile in OUTPUT_DIR.glob("*/status.json"):
        if exclude_batch and sfile.parent.name == exclude_batch:
            continue
        try:
            with open(sfile, "r", encoding="utf-8") as f:
                data = json.load(f)
            b_prof = data.get("_profile") or data.get("profile")
            if profile and b_prof and b_prof != profile:
                continue
            for clip_name, clip_meta in data.items():
                if isinstance(clip_meta, dict):
                    if not clip_meta.get("posted", False) and clip_meta.get("scheduled_at"):
                        try:
                            s_dt = datetime.fromisoformat(clip_meta["scheduled_at"])
                            if s_dt.tzinfo is None:
                                s_dt = s_dt.replace(tzinfo=IST)
                            else:
                                s_dt = s_dt.astimezone(IST)
                            if latest_dt is None or s_dt > latest_dt:
                                latest_dt = s_dt
                        except Exception:
                            pass
        except Exception:
            pass
    return latest_dt


SCHEDULE_PRESETS = {
    "dual_global": {
        "name": "India + US Overlap",
        "2/day": [(20, 0), (24, 0)],           # 8:00 PM IST, 12:00 AM IST
        "3/day": [(13, 30), (20, 0), (24, 0)], # 1:30 PM, 8:00 PM, 12:00 AM IST
        "prime_slots": [(20, 0), (24, 0)]
    },
    "india_gaming": {
        "name": "Indian Gaming & IRL",
        "2/day": [(19, 30), (22, 30)],          # 7:30 PM IST, 10:30 PM IST
        "3/day": [(14, 0), (19, 30), (22, 30)],  # 2:00 PM, 7:30 PM, 10:30 PM IST
        "prime_slots": [(19, 30), (22, 30)]
    }
}


def get_schedule_preset(preset: str = None, profile: str = None) -> str:
    """Resolve active schedule preset ('india_gaming' | 'dual_global'). Defaults to profile preset or 'india_gaming'."""
    if preset and str(preset).lower() in SCHEDULE_PRESETS:
        return str(preset).lower()
    try:
        _, p_dict = get_active_profile(profile)
        val = p_dict.get("schedule_preset", "india_gaming")
        if str(val).lower() in SCHEDULE_PRESETS:
            return str(val).lower()
    except Exception:
        pass
    return "india_gaming"


def calculate_schedule_slots(
    count: int,
    pacing: str = "2/day",
    start_from: datetime = None,
    enforce_prime_start: bool = True,
    schedule_preset: str = None
) -> list:
    """
    Generate exact future upload slots in IST (Asia/Kolkata).
    Supports named presets:
      - 'india_gaming' (Indian Gaming & IRL):
          * 2/day: 7:30 PM IST & 10:30 PM IST
          * 3/day: 2:00 PM IST, 7:30 PM IST, & 10:30 PM IST
      - 'dual_global' (India + US Overlap):
          * 2/day: 8:00 PM IST & 12:00 AM IST
          * 3/day: 1:30 PM IST, 8:00 PM IST, & 12:00 AM IST
    """
    preset_key = get_schedule_preset(schedule_preset)
    preset = SCHEDULE_PRESETS.get(preset_key, SCHEDULE_PRESETS["india_gaming"])
    effective_pacing = "3/day" if pacing == "3/day" else "2/day"
    daily_times = preset[effective_pacing]
    prime_slots = preset["prime_slots"]

    now_ist = datetime.now(IST)
    min_time = now_ist + timedelta(minutes=30)

    if start_from:
        if start_from.tzinfo is None:
            start_from = start_from.replace(tzinfo=IST)
        else:
            start_from = start_from.astimezone(IST)
        if start_from > min_time:
            min_time = start_from

    candidate_slots = []
    curr_date = min_time.date()
    start_anchor_found = not enforce_prime_start or (start_from is not None)

    for day_offset in range(60):
        target_day = curr_date + timedelta(days=day_offset)
        for h, m in daily_times:
            if h == 24:
                slot_dt = datetime(target_day.year, target_day.month, target_day.day, 0, 0, tzinfo=IST) + timedelta(days=1)
            else:
                slot_dt = datetime(target_day.year, target_day.month, target_day.day, h, m, tzinfo=IST)

            if slot_dt <= min_time:
                continue

            if not start_anchor_found:
                if (h, m) in prime_slots:
                    start_anchor_found = True
                else:
                    continue

            if candidate_slots and slot_dt <= candidate_slots[-1]:
                continue

            candidate_slots.append(slot_dt)
            if len(candidate_slots) >= count:
                break
        if len(candidate_slots) >= count:
            break

    return candidate_slots[:count]


def assign_batch_schedule(
    output_dir: Path,
    sorted_clips: list,
    pacing: str = None,
    credit: dict = None,
    override_start_from: datetime = None,
    recalculate_unposted_only: bool = True,
    schedule_preset: str = None,
    profile: str = None
) -> list:
    """
    Assign future IST slots to clips in a batch, saving to batch status.json and updating schedule state.
    """
    profile_key, p_dict = get_active_profile(profile)
    cfg = load_studio_config()
    auto_tags = bool(cfg.get("auto_add_hashtags", False))
    effective_pacing = pacing or p_dict.get("pacing", "2/day")
    preset_key = get_schedule_preset(schedule_preset, profile=profile_key)

    status_file = output_dir / "status.json"
    status_data = {}
    if status_file.exists():
        try:
            with open(status_file, "r", encoding="utf-8") as sf:
                status_data = json.load(sf)
        except Exception:
            status_data = {}

    status_data["_profile"] = profile_key
    status_data["_schedule_preset"] = preset_key
    status_data["_pacing"] = effective_pacing

    if credit:
        status_data["_credit"] = credit
    elif "_credit" not in status_data:
        sm_path = WORK_DIR / "source_meta.json"
        if sm_path.exists():
            try:
                with open(sm_path, "r", encoding="utf-8") as smf:
                    sm = json.load(smf)
                    if sm.get("credit"):
                        status_data["_credit"] = sm["credit"]
            except Exception:
                pass

    unposted_clips = []
    for c in sorted_clips:
        fname = c["filename"]
        st = status_data.get(fname, {})
        is_posted = bool(st.get("posted", False))
        if is_posted and recalculate_unposted_only:
            c["schedule_display"] = st.get("schedule_display", "")
            c["scheduled_at"] = st.get("scheduled_at", "")
        else:
            unposted_clips.append(c)

    if unposted_clips:
        if override_start_from:
            start_from = override_start_from
        else:
            start_from = get_latest_scheduled_unposted_time(exclude_batch=output_dir.name, profile=profile_key)

        slots = calculate_schedule_slots(
            len(unposted_clips),
            pacing=effective_pacing,
            start_from=start_from,
            enforce_prime_start=True,
            schedule_preset=preset_key
        )

        for clip, slot_dt in zip(unposted_clips, slots):
            sched_disp = format_schedule_display(slot_dt)
            sched_iso = slot_dt.isoformat()
            clip["schedule_display"] = sched_disp
            clip["scheduled_at"] = sched_iso

            fname = clip["filename"]
            if fname not in status_data:
                status_data[fname] = {}
            status_data[fname]["schedule_display"] = sched_disp
            status_data[fname]["scheduled_at"] = sched_iso
            status_data[fname]["posted"] = bool(status_data[fname].get("posted", False))
            status_data[fname]["posted_at"] = status_data[fname].get("posted_at")
            if clip.get("trending_track"):
                status_data[fname]["trending_track"] = clip["trending_track"]

    for clip in sorted_clips:
        fname = clip["filename"]
        if fname in status_data and clip.get("trending_track"):
            status_data[fname]["trending_track"] = clip["trending_track"]

    try:
        with open(status_file, "w", encoding="utf-8") as sf:
            json.dump(status_data, sf, indent=2)
    except Exception as e:
        print(f"[!] Warning saving {status_file}: {e}", flush=True)

    try:
        recalculate_schedule_state(pacing=effective_pacing, schedule_preset=preset_key, profile=profile_key)
    except Exception as e:
        pass

    return sorted_clips


def recalculate_schedule_state(pacing: str = None, schedule_preset: str = None, profile: str = None) -> dict:
    """
    Recalculate future peak upload slots across all unposted clips across remaining batches in output/,
    isolating schedule queues per profile, updating each batch's status.json, and persisting output/schedule_state.json.
    """
    if not OUTPUT_DIR.exists():
        return {"total_unposted": 0, "slots": []}

    cfg = load_studio_config()
    active_prof_key = cfg.get("active_profile", "india_gaming")
    profiles_to_calc = [profile] if profile else list(cfg.get("profiles", DEFAULT_PROFILES).keys())

    batch_dirs = [d for d in OUTPUT_DIR.iterdir() if d.is_dir() and not d.name.startswith(".")]
    batch_dirs.sort(key=lambda d: d.stat().st_mtime)

    profile_entries = {p: [] for p in profiles_to_calc}
    batch_status_map = {}

    for b_dir in batch_dirs:
        status_file = b_dir / "status.json"
        if not status_file.exists():
            continue
        try:
            with open(status_file, "r", encoding="utf-8") as sf:
                s_data = json.load(sf)
                batch_status_map[b_dir.name] = (status_file, s_data)
        except Exception:
            continue

        b_prof = s_data.get("_profile") or s_data.get("profile") or active_prof_key
        if b_prof not in profile_entries:
            profile_entries[b_prof] = []

        # Prune stale keys from status.json where the exported .mp4 no longer exists on disk
        stale_keys = [
            fname for fname, clip_meta in s_data.items()
            if not fname.startswith("_") and isinstance(clip_meta, dict) and not (b_dir / fname).is_file()
        ]
        for sk in stale_keys:
            s_data.pop(sk, None)

        for fname, clip_meta in s_data.items():
            if fname.startswith("_") or not isinstance(clip_meta, dict):
                continue
            if not clip_meta.get("posted", False):
                profile_entries[b_prof].append({
                    "batch": b_dir.name,
                    "batch_dir": b_dir,
                    "filename": fname,
                    "meta": clip_meta
                })

    state_per_profile = {}
    total_unposted_all = 0
    all_summary_slots = []

    for p_key in profiles_to_calc:
        entries = profile_entries.get(p_key, [])
        total_unposted_all += len(entries)
        _, p_dict = get_active_profile(p_key)

        p_pacing = pacing if (profile == p_key and pacing) else p_dict.get("pacing", "2/day")
        p_preset = schedule_preset if (profile == p_key and schedule_preset) else p_dict.get("schedule_preset", "india_gaming")
        p_preset_key = get_schedule_preset(p_preset, profile=p_key)

        p_slots_summary = []
        if entries:
            slots = calculate_schedule_slots(
                len(entries),
                pacing=p_pacing,
                start_from=None,
                enforce_prime_start=True,
                schedule_preset=p_preset_key
            )
            for entry, slot_dt in zip(entries, slots):
                sched_disp = format_schedule_display(slot_dt)
                sched_iso = slot_dt.isoformat()
                b_name = entry["batch"]
                fn = entry["filename"]
                if b_name in batch_status_map:
                    _, s_data = batch_status_map[b_name]
                    if fn in s_data and isinstance(s_data[fn], dict):
                        s_data[fn]["schedule_display"] = sched_disp
                        s_data[fn]["scheduled_at"] = sched_iso
                p_slots_summary.append({
                    "batch": b_name,
                    "filename": fn,
                    "schedule_display": sched_disp,
                    "scheduled_at": sched_iso,
                    "profile": p_key
                })

        state_per_profile[p_key] = {
            "pacing": p_pacing,
            "schedule_preset": p_preset_key,
            "total_unposted": len(entries),
            "slots": p_slots_summary
        }
        all_summary_slots.extend(p_slots_summary)

    for b_name, (s_file, s_data) in batch_status_map.items():
        try:
            with open(s_file, "w", encoding="utf-8") as sf:
                json.dump(s_data, sf, indent=2)
        except Exception:
            pass

    overall_state = {
        "last_updated": datetime.now(IST).isoformat(),
        "active_profile": active_prof_key,
        "profiles": state_per_profile,
        "pacing": state_per_profile.get(active_prof_key, {}).get("pacing", "2/day"),
        "schedule_preset": state_per_profile.get(active_prof_key, {}).get("schedule_preset", "india_gaming"),
        "total_unposted": total_unposted_all,
        "slots": all_summary_slots
    }
    try:
        with open(SCHEDULE_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(overall_state, f, indent=2)
    except Exception as e:
        print(f"[!] Warning saving {SCHEDULE_STATE_FILE}: {e}", flush=True)

    return overall_state


def generate_post_ready_sheet(
    exported_clips: list,
    output_dir: Path,
    pacing: str = None,
    credit: dict = None,
    schedule_preset: str = None,
    profile: str = None
) -> Path:
    """
    Generate ranked POST_READY.md upload sheet listing exported clips
    ordered from highest to lowest virality score, with assigned Schedule (IST),
    Creator Credit, YouTube Shorts titles (<55 chars), Instagram Reels / TikTok captions with CTAs, and hashtags.
    """
    profile_key, p_dict = get_active_profile(profile)
    cfg = load_studio_config()
    auto_tags = bool(cfg.get("auto_add_hashtags", False))
    effective_pacing = pacing or p_dict.get("pacing", "2/day")
    preset_key = get_schedule_preset(schedule_preset, profile=profile_key)
    sorted_clips = sorted(
        exported_clips,
        key=lambda c: float(c.get("virality_score", 8.5)),
        reverse=True
    )

    # Resolve credit from parameter, status.json, or work/source_meta.json
    if credit is None:
        status_file = output_dir / "status.json"
        if status_file.exists():
            try:
                with open(status_file, "r", encoding="utf-8") as sf:
                    s_data = json.load(sf)
                    credit = s_data.get("_credit")
            except Exception:
                pass
        if not credit:
            sm_path = WORK_DIR / "source_meta.json"
            if sm_path.exists():
                try:
                    with open(sm_path, "r", encoding="utf-8") as smf:
                        sm = json.load(smf)
                        credit = sm.get("credit", {})
                except Exception:
                    pass
    credit = credit or {}
    credit_line = format_credit_line(credit)

    # Assign smart peak schedule in IST (Asia/Kolkata) with profile isolation
    assign_batch_schedule(output_dir, sorted_clips, pacing=effective_pacing, credit=credit, schedule_preset=preset_key, profile=profile_key)

    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"# 🚀 POST-READY VIRAL UPLOAD SHEET",
        f"",
        f"**Generated:** {now_str}  ",
        f"**Batch Directory:** `{output_dir.name}`  ",
        f"**Channel Profile:** `{p_dict.get('label', profile_key)}` (`{p_dict.get('watermark_handle', '')}`)  ",
        f"**Total Exported Clips:** {len(sorted_clips)}  ",
    ]
    if credit_line:
        lines.append(f"**Creator Attribution:** `{credit_line}`  ")
    has_trending = any(c.get("trending_track") for c in sorted_clips)
    sound_col_header = " Native Sound Search |" if has_trending else ""
    sound_col_divider = " :--- |" if has_trending else ""

    lines.extend([
        f"",
        f"---",
        f"",
        f"## 🏆 Virality Score Leaderboard",
        f"",
        f"| Rank | Virality Score | Exported Video | Duration | Schedule (IST) | Creator Credit |{sound_col_header} YouTube Shorts Title (<55 chars) |",
        f"| :---: | :---: | :--- | :---: | :--- | :--- |{sound_col_divider} :--- |",
    ])

    for rank_idx, clip in enumerate(sorted_clips, start=1):
        score = float(clip.get("virality_score", 8.5))
        fname = clip["filename"]
        dur = clip["duration"]
        sched_disp = clip.get("schedule_display", "TBD")
        yt_t = clip.get("yt_title") or clip.get("caption_title", "")
        clean_yt = re.sub(r"#\S+", "", yt_t).strip()
        if len(clean_yt) > 46:
            clean_yt = clean_yt[:43].rstrip() + "..."
        if not clean_yt.endswith("#shorts"):
            clean_yt = f"{clean_yt} #shorts"
        if len(clean_yt) > 54:
            clean_yt = clean_yt[:54]

        credit_disp = credit.get("handle") or credit.get("name") or "-"
        clip["clean_yt_title"] = clean_yt

        sound_cell = ""
        if has_trending:
            tr = clip.get("trending_track")
            if tr:
                q = tr.get("platform_query") or f"{tr.get('title', '')} - {tr.get('artist', '')}".strip(" -")
                sound_cell = f" `{q}` |"
            else:
                sound_cell = " `-` |"

        lines.append(f"| **#{rank_idx}** | **{score:.1f}/10** | [{fname}](./{fname}) | `{dur}s` | `{sched_disp}` | `{credit_disp}` |{sound_cell} `{clean_yt}` |")

    lines.extend([
        f"",
        f"---",
        f"",
        f"## 📋 Copy-Paste Upload Packages (Ranked Highest to Lowest)",
        f""
    ])

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}

    for rank_idx, clip in enumerate(sorted_clips, start=1):
        medal = medals.get(rank_idx, f"#{rank_idx}")
        score = float(clip.get("virality_score", 8.5))
        fname = clip["filename"]
        dur = clip["duration"]
        sched_disp = clip.get("schedule_display", "TBD")
        clean_yt = clip["clean_yt_title"]
        caption_title = clip.get("caption_title", "")

        prof_tags = list(p_dict.get("default_hashtags") or ["#shorts", "#viral", "#reels", "#fyp", "#trending"])
        clip_tags = [t for t in re.findall(r"#\w+", caption_title) if t.lower() not in [pt.lower() for pt in prof_tags]]
        combined_tags = prof_tags[:4] + clip_tags[:3]
        if not any(t.lower() == "#shorts" for t in combined_tags):
            combined_tags.append("#shorts")
        tag_str = " ".join(combined_tags[:8])

        raw_text = re.sub(r"#\S+", "", caption_title)
        raw_text = re.sub(r"(?i)\b(credit|via):\s*[^\n]+", "", raw_text)
        for cta_p in [
            r"Tag that one friend[^\n]+",
            r"Drop your honest reaction[^\n]+",
            r"Would you have done this[^\n]+",
            r"Save this so you don't[^\n]+",
            r"Share this with your group[^\n]+",
            r"Drop your reaction[^\n]+"
        ]:
            raw_text = re.sub(cta_p, "", raw_text)
        hook_text = raw_text.strip()
        if not hook_text:
            hook_text = clip["slug"].replace("_", " ").title()

        ctas = [
            "Tag that one friend who needs to see this 👇",
            "Drop your honest reaction in the comments 👇",
            "Would you have done this? Let us know below 👇",
            "Save this so you don't lose it later 📌",
            "Share this with your group chat right now 😭👇"
        ]
        cta = ctas[(rank_idx - 1) % len(ctas)]

        caption_parts = [f"{hook_text} 💀😭" if not any(c in hook_text for c in ["💀", "🔥", "😭", "😱"]) else hook_text, "", cta]
        if credit_line:
            caption_parts.extend(["", credit_line])
        if auto_tags and tag_str:
            caption_parts.extend(["", tag_str])
        reels_caption = "\n".join(caption_parts)

        yt_desc_lines = [
            f"{hook_text} 💀" if not any(c in hook_text for c in ["💀", "🔥", "😭", "😱"]) else hook_text,
            "",
            "Watch until the end! Don't forget to like & subscribe for daily viral clips."
        ]
        src_title = credit.get("source_title", "").strip()
        c_handle = credit.get("handle", "").strip()
        if src_title or c_handle:
            src_parts = []
            if src_title:
                src_parts.append(src_title)
            if c_handle:
                src_parts.append(f"({c_handle})")
            yt_desc_lines.extend(["", f"Source: {' '.join(src_parts)}"])
        if auto_tags and tag_str:
            yt_desc_lines.extend(["", tag_str])
        yt_description = "\n".join(yt_desc_lines)

        pinned_comment = clip.get("pinned_comment", "").strip()
        if not pinned_comment:
            pinned_comment = "What would you do in this situation? Let me know below 👇💀"

        clip["reels_caption"] = reels_caption
        clip["yt_description"] = yt_description

        clip_sound_line = ""
        if clip.get("trending_track"):
            tr = clip["trending_track"]
            q = tr.get("platform_query") or f"{tr.get('title', '')} - {tr.get('artist', '')}".strip(" -")
            clip_sound_line = f"- **🎵 Native Sound Search (Reels & Shorts):** `{q}` *(Attach in app & set volume to 1–3% for trending audio discovery)*\n"

        lines.extend([
            f"### {medal} Rank {rank_idx}: [{fname}](./{fname}) — Virality Score: **{score:.1f}/10**",
            f"- **File:** `{fname}`",
            f"- **Duration:** `{dur}s`",
            f"- **Schedule (IST):** `{sched_disp}`",
            f"- **Creator Credit:** `{credit_line or 'None'}`",
        ])
        if clip_sound_line:
            lines.append(clip_sound_line.strip())
        lines.extend([
            f"",
            f"#### 🔴 YouTube Shorts",
            f"- **Title (<55 chars):**",
            f"```text",
            f"{clean_yt}",
            f"```",
            f"- **Description:**",
            f"```text",
            f"{yt_description}",
            f"```",
            f"",
            f"#### 🟣 Instagram Reels & TikTok",
            f"- **Caption:**",
            f"```text",
            f"{reels_caption}",
            f"```",
            f"",
            f"#### 📌 Pinned Comment (Discussion Starter)",
            f"```text",
            f"{pinned_comment}",
            f"```",
            f"",
            f"---",
            f""
        ])

    post_ready_path = output_dir / "POST_READY.md"
    with open(post_ready_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(f"[+] Successfully generated ranked upload sheet: {post_ready_path.name}")
    return post_ready_path
