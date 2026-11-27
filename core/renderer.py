"""
Renderer Module for Autonomous Clip Farm
Handles pre-trimming, dynamic captions, smart split/vertical crop assembly,
FFmpeg NVENC render graphs, trending audio mixing, @handle watermark,
and flash-forward cold-open variant rendering.
"""

import os
import sys
import json
import time
import random
import subprocess
from pathlib import Path

import cv2
try:
    import faster_whisper
except ImportError:
    faster_whisper = None

from core.hardware import get_hardware_profile, print_hardware_banner, release_vram
from core.captions import snap_clip_boundaries, build_ass_subtitles
from core.smart_crop import render_smart_vertical_crop
from core.trending_audio import get_trending_track_for_clip
from core.transcriber import DEFAULT_HINGLISH_PROMPT
from core.scheduler import generate_post_ready_sheet, get_schedule_preset, SCHEDULE_PRESETS
from core.storage import command_clean
from core.config_manager import load_studio_config, get_active_profile

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
OUTPUT_DIR = BASE_DIR / "output"
GAMEPLAY_DIR = BASE_DIR / "gameplay_bg"
ASSETS_DIR = BASE_DIR / "assets"
ASSETS_MUSIC_DIR = ASSETS_DIR / "music"
ASSETS_GAMING_AUDIO_DIR = ASSETS_DIR / "gaming_audio"
ASSETS_SFX_DIR = ASSETS_DIR / "sfx"


def get_media_duration(file_path: Path | str) -> float:
    """Extract total media duration in seconds via ffprobe or cv2 fallback."""
    try:
        cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(file_path)
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return float(res.stdout.strip())
    except Exception:
        try:
            cap = cv2.VideoCapture(str(file_path))
            fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
            cap.release()
            return float(frames / fps) if fps > 0 else 0.0
        except Exception:
            return 0.0


def run_ffmpeg_with_progress(cmd: list, label: str, duration_sec: float = None):
    """Run FFmpeg command with -progress pipe:1 and stream [RENDER] progress every 20%."""
    out_file = cmd[-1]
    cmd_with_prog = list(cmd[:-1]) + ["-progress", "pipe:1", "-nostats", out_file]
    try:
        p = subprocess.Popen(
            cmd_with_prog,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1
        )
        total_us = (duration_sec * 1_000_000) if (duration_sec and duration_sec > 0) else 0
        last_pct = -1

        for line in p.stdout:
            line = line.strip()
            if not line:
                continue
            if line.startswith("out_time_us="):
                try:
                    us = int(line.split("=", 1)[1])
                    if total_us > 0:
                        pct = int(min(100.0, (us / total_us) * 100))
                        step = (pct // 20) * 20
                        if step > last_pct and step > 0:
                            last_pct = step
                            print(f"[RENDER] {label}: {step}%", flush=True)
                except Exception:
                    pass
            elif line == "progress=end":
                if last_pct < 100:
                    last_pct = 100
                    print(f"[RENDER] {label}: 100%", flush=True)

        p.wait()
        if p.returncode != 0:
            err = p.stderr.read()
            raise RuntimeError(f"FFmpeg command failed with code {p.returncode}: {err}")
    except Exception:
        subprocess.run(cmd, check=True, capture_output=True)


def render_cold_open_variant(
    source_clip_path: Path,
    output_coldopen_path: Path,
    duration: float,
    spike_t: float = None,
) -> float:
    """
    Renders a flash-forward cold-open variant of the #1 highest-scoring clip.
    Extracts the peak 2.5s punchline or [AUDIO_SPIKE] climax at 0:00,
    blends into the main video with a crisp 0.15s white flash transition (fadewhite + acrossfade),
    and exports as _coldopen.mp4.
    """
    teaser_len = 2.50
    trans_d = 0.15

    if spike_t is not None and spike_t > 0:
        c_start = max(0.0, float(spike_t) - 1.25)
        c_end = min(duration, c_start + teaser_len)
        c_start = max(0.0, c_end - teaser_len)
    else:
        c_end = min(duration, max(teaser_len, duration - 1.0))
        c_start = max(0.0, c_end - teaser_len)

    filter_str = (
        f"[0:v]trim=start={c_start:.2f}:end={c_end:.2f},setpts=PTS-STARTPTS[tv];"
        f"[0:a]atrim=start={c_start:.2f}:end={c_end:.2f},asetpts=PTS-STARTPTS[ta];"
        f"[0:v]setpts=PTS-STARTPTS[mv];"
        f"[0:a]asetpts=PTS-STARTPTS[ma];"
        f"[tv][mv]xfade=transition=fadewhite:duration={trans_d}:offset={teaser_len - trans_d:.2f}[vout];"
        f"[ta][ma]acrossfade=d={trans_d}[aout]"
    )

    cmd = [
        "ffmpeg", "-y",
        "-hwaccel", "cuda",
        "-i", str(source_clip_path),
        "-filter_complex", filter_str,
        "-map", "[vout]",
        "-map", "[aout]",
        "-map_metadata", "-1",
        "-movflags", "+faststart",
        "-c:v", "h264_nvenc",
        "-preset", "p4",
        "-cq", "18",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "160k",
        str(output_coldopen_path)
    ]

    print(f"\n[RENDER] Generating Flash-Forward Cold-Open Variant -> {output_coldopen_path.name}...", flush=True)
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not output_coldopen_path.exists() or output_coldopen_path.stat().st_size == 0:
        print(f"[!] Warning: Cold-open variant render failed: {res.stderr[:200]}", flush=True)
        return duration

    cold_dur = get_media_duration(output_coldopen_path) or (duration + teaser_len - trans_d)
    print(f"[RENDER] Cold-Open Variant ready: {output_coldopen_path.name} ({cold_dur:.2f}s | Hook Climax at 0:00)", flush=True)
    return round(cold_dur, 2)


def command_render(
    mode: str = "auto",
    clean_source: bool = False,
    output_dir_override: Path | None = None,
    schedule_preset: str = None,
    profile: str = None
):
    """
    Render viral vertical clips defined in work/clips.json.
    Auto-detects split mode (with gameplay_bg/) vs single mode vs gaming mode.
    """
    source_meta_path = WORK_DIR / "source_meta.json"
    sm_profile = None
    if source_meta_path.exists():
        try:
            with open(source_meta_path, "r", encoding="utf-8") as f:
                sm = json.load(f)
                sm_profile = sm.get("profile")
        except Exception:
            pass

    profile_key, p_dict = get_active_profile(profile or sm_profile)
    effective_mode = mode
    if effective_mode == "auto":
        if source_meta_path.exists():
            try:
                with open(source_meta_path, "r", encoding="utf-8") as f:
                    sm = json.load(f)
                    detected_m = sm.get("mode") or p_dict.get("default_mode", "standard")
                    effective_mode = "gaming" if detected_m == "gaming" else "podcast"
                    print(f"[*] Auto-Routing Mode from source_meta.json: {effective_mode.upper()} ({sm.get('reason', '')})")
            except Exception as e:
                print(f"[!] Warning reading source_meta.json: {e}")
                effective_mode = "gaming" if p_dict.get("default_mode") == "gaming" else "podcast"
        else:
            effective_mode = "gaming" if p_dict.get("default_mode") == "gaming" else "podcast"

    cfg = load_studio_config()
    resolved_preset = get_schedule_preset(schedule_preset, profile=profile_key)
    cfg_pacing = p_dict.get("pacing", "2/day")
    watermark_handle = p_dict.get("watermark_handle", "").strip() or cfg.get("fallback_handle", "@itstoptakes")
    burn_handle = bool(p_dict.get("burn_handle", cfg.get("burn_handle", True)))

    print(f"\n========================================================")
    print(f"[*] AUTONOMOUS CLIP FARM: RENDER (Mode: {effective_mode.upper()})")
    print(f"[*] Active Profile: {p_dict.get('label', profile_key)} ({profile_key}) | Handle: {watermark_handle or 'None'} (Burn: {'ON' if burn_handle else 'OFF'})")
    print(f"[*] Schedule Preset: {SCHEDULE_PRESETS[resolved_preset]['name']} ({resolved_preset}) | Pacing: {cfg_pacing}")
    print(f"========================================================")
    hw = get_hardware_profile()
    print_hardware_banner(hw)

    source_path = WORK_DIR / "source.mp4"
    if not source_path.exists():
        raise FileNotFoundError(f"Source video not found: {source_path}. Run ingest first.")

    clips_json_path = WORK_DIR / "clips.json"
    if not clips_json_path.exists():
        raise FileNotFoundError(f"Clips specification not found: {clips_json_path}")

    with open(clips_json_path, "r", encoding="utf-8") as f:
        clips = json.load(f)

    if not clips:
        print("[!] work/clips.json is empty. No clips to render.")
        return

    gameplay_files = list(GAMEPLAY_DIR.glob("*.mp4"))
    use_split_mode = len(gameplay_files) > 0 and effective_mode != "gaming"
    mode_name = "SPLIT MODE (Top 55% Speaker + Bottom 45% Gameplay)" if use_split_mode else ("GAMING MODE (Dual-Cam / Faceless HUD)" if effective_mode == "gaming" else "SINGLE MODE (1080x1920 Full Vertical)")
    print(f"[*] Detected Render Mode: {mode_name}")
    if use_split_mode:
        print(f"[*] Found {len(gameplay_files)} gameplay background file(s) in gameplay_bg/")

    music_files = (
        list(ASSETS_MUSIC_DIR.glob("*.mp3"))
        + list(ASSETS_MUSIC_DIR.glob("*.wav"))
        + list(ASSETS_MUSIC_DIR.glob("*.m4a"))
    )
    has_music = len(music_files) > 0
    if has_music:
        print(f"[*] Found {len(music_files)} background music track(s) in assets/music/")

    gaming_audio_files = (
        list(ASSETS_GAMING_AUDIO_DIR.glob("*.mp3"))
        + list(ASSETS_GAMING_AUDIO_DIR.glob("*.wav"))
        + list(ASSETS_GAMING_AUDIO_DIR.glob("*.m4a"))
    )
    has_gaming_audio = len(gaming_audio_files) > 0
    if has_gaming_audio:
        print(f"[*] Found {len(gaming_audio_files)} trending gaming audio track(s) in assets/gaming_audio/")

    sfx_files = (
        list(ASSETS_SFX_DIR.glob("*.mp3"))
        + list(ASSETS_SFX_DIR.glob("*.wav"))
        + list(ASSETS_SFX_DIR.glob("*.m4a"))
    )
    has_sfx = len(sfx_files) > 0
    if has_sfx:
        print(f"[*] Found {len(sfx_files)} sound effect track(s) in assets/sfx/")

    if watermark_handle and burn_handle:
        print(f"[*] Always-On Profile Handle Watermark Active: '{watermark_handle}' (FFmpeg drawtext bold sans-serif)", flush=True)

    master_transcript = []
    transcript_json_path = WORK_DIR / "transcript.json"
    if transcript_json_path.exists():
        with open(transcript_json_path, "r", encoding="utf-8") as f:
            master_transcript = json.load(f)

    spikes_data = {}
    spikes_json_path = WORK_DIR / "spikes.json"
    if spikes_json_path.exists():
        try:
            with open(spikes_json_path, "r", encoding="utf-8") as f:
                spikes_data = json.load(f)
        except Exception:
            pass
    all_audio_spikes = spikes_data.get("audio_spikes", [])

    if output_dir_override:
        run_output_dir = output_dir_override
    else:
        run_timestamp = time.strftime("%Y%m%d_%H%M%S")
        run_output_dir = OUTPUT_DIR / f"run_{run_timestamp}"
    run_output_dir.mkdir(parents=True, exist_ok=True)
    print(f"[*] Output destination: {run_output_dir}")

    exported_clips = []
    total_clips = len(clips)

    for clip_idx, clip in enumerate(clips, start=1):
        clip_id = clip.get("id", clip_idx)
        slug = clip.get("slug", f"clip_{clip_id}")
        raw_start_sec = float(clip["start_sec"])
        raw_end_sec = float(clip["end_sec"])
        caption_title = clip.get("caption_title", f"{slug} #shorts #viral")
        clip_mode = clip.get("mode", effective_mode)

        start_sec, end_sec = snap_clip_boundaries(raw_start_sec, raw_end_sec, master_transcript)
        duration = end_sec - start_sec

        print(f"\n--------------------------------------------------------", flush=True)
        print(f"[RENDER] Clip {clip_idx}/{total_clips}: Starting '{slug}' (Mode: {clip_mode.upper()})", flush=True)
        print(f"[AUTO-EDITOR] Snapped Boundaries: {raw_start_sec:.2f}s -> {start_sec:.2f}s | {raw_end_sec:.2f}s -> {end_sec:.2f}s (Dur: {duration:.2f}s)", flush=True)
        print(f"--------------------------------------------------------", flush=True)

        raw_cut_path = WORK_DIR / f"temp_cut_{clip_id}.mp4"
        cut_cmd = [
            "ffmpeg", "-y",
            "-ss", str(start_sec),
            "-to", str(end_sec),
            "-i", str(source_path),
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            str(raw_cut_path)
        ]
        res_cut = subprocess.run(cut_cmd, capture_output=True, text=True)
        if res_cut.returncode != 0 or not raw_cut_path.exists() or raw_cut_path.stat().st_size == 0:
            fallback_cut = [
                "ffmpeg", "-y",
                "-ss", str(start_sec),
                "-to", str(end_sec),
                "-i", str(source_path),
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                "-c:a", "aac", "-avoid_negative_ts", "make_zero",
                str(raw_cut_path)
            ]
            run_ffmpeg_with_progress(fallback_cut, f"Clip {clip_idx}/{total_clips} slice", duration_sec=duration)
        else:
            print(f"[PRE-TRIM] Fast-cut clip {clip_idx}/{total_clips} [{start_sec:.2f}s - {end_sec:.2f}s] via -c copy ({duration:.2f}s) for FaceMesh", flush=True)

        clip_words = []
        if master_transcript:
            for seg in master_transcript:
                if seg.get("end", 0) < start_sec or seg.get("start", 0) > end_sec:
                    continue
                for w in seg.get("words", []):
                    ws = w.get("start", 0)
                    we = w.get("end", 0)
                    wt = w.get("word", "").strip()
                    if not wt:
                        continue
                    if (ws >= start_sec and ws < end_sec) or (we > start_sec and we <= end_sec) or (ws <= start_sec and we >= end_sec):
                        clip_words.append({
                            "word": wt,
                            "start": max(0.0, round(ws - start_sec, 3)),
                            "end": max(0.0, round(we - start_sec, 3))
                        })

        if not clip_words and faster_whisper:
            print(f"[TRANSCRIBE] Extracting word timestamps with faster-whisper directly on clip {clip_idx}/{total_clips}...", flush=True)
            try:
                w_model = hw.get("whisper_model", "small")
                c_type = hw.get("compute_type", "int8_float16")
                w_dev = hw.get("device", "cuda")
                whisper_model = faster_whisper.WhisperModel(w_model, device=w_dev, compute_type=c_type)
                init_prompt = DEFAULT_HINGLISH_PROMPT if hw.get("language_mode", "hinglish") in ("hinglish", "auto") else None
                clip_segs, _ = whisper_model.transcribe(
                    str(raw_cut_path),
                    word_timestamps=True,
                    vad_filter=True,
                    vad_parameters=dict(min_silence_duration_ms=500),
                    beam_size=hw.get("beam_size", 1),
                    initial_prompt=init_prompt
                )
                for s in clip_segs:
                    if s.words:
                        for w in s.words:
                            clip_words.append({
                                "word": w.word.strip(),
                                "start": round(w.start, 3),
                                "end": round(w.end, 3)
                            })
                del whisper_model
                release_vram()
            except Exception as e:
                print(f"[!] Whisper fallback error: {e}", flush=True)

        print(f"[AUTO-EDITOR] Loaded {len(clip_words)} spoken word timestamps locked to cut audio.", flush=True)
        active_video_path = raw_cut_path

        clip_impact_spikes = []
        if "impact_spike_sec" in clip:
            clip_impact_spikes = [float(clip["impact_spike_sec"])]
        else:
            for asp in all_audio_spikes:
                ts = float(asp.get("timestamp", 0.0))
                if start_sec <= ts <= end_sec:
                    clip_impact_spikes.append(round(ts - start_sec, 2))

        sub_y = 1420 if clip_mode == "gaming" else 1050
        ass_path = WORK_DIR / f"temp_{clip_id}.ass"
        build_ass_subtitles(clip_words, ass_path, y_pos=sub_y, watermark_handle="", mode=clip_mode)

        final_clip_filename = f"{clip_id:02d}_{slug}.mp4"
        final_clip_path = run_output_dir / final_clip_filename

        chosen_sfx = random.choice(sfx_files) if has_sfx else None
        chosen_track_meta = None
        used_in_batch = [
            c.get("trending_track", {}).get("file")
            for c in exported_clips
            if isinstance(c.get("trending_track"), dict) and c["trending_track"].get("file")
        ]
        if clip_mode == "gaming":
            try:
                chosen_track_meta = get_trending_track_for_clip(
                    clip_idx - 1,
                    profile_key=profile_key,
                    recent_files=used_in_batch
                )
            except Exception as e:
                print(f"[!] Warning loading trending audio track: {e}", flush=True)
                chosen_track_meta = None

            if chosen_track_meta and Path(chosen_track_meta["path"]).exists():
                chosen_music = Path(chosen_track_meta["path"])
                print(f"[*] Gaming Audio Mix: '{chosen_track_meta['title']}' by {chosen_track_meta['artist']} (5% volume bed, amix normalize=0)", flush=True)
            elif has_gaming_audio:
                chosen_music = random.choice(gaming_audio_files)
            elif has_music:
                chosen_music = random.choice(music_files)
            else:
                chosen_music = None
        elif has_music:
            chosen_music = random.choice(music_files)
        else:
            chosen_music = None

        climax_t = None
        if "climax_sec" in clip:
            climax_t = float(clip["climax_sec"])
        elif clip_impact_spikes:
            climax_t = clip_impact_spikes[0]

        riser_path = ASSETS_SFX_DIR / "riser.mp3"
        if not riser_path.exists():
            alt = Path("assets/sfx/riser.mp3")
            riser_path = alt if alt.exists() else None

        clip_dur = render_smart_vertical_crop(
            video_path=active_video_path,
            output_path=final_clip_path,
            ass_path=ass_path,
            mode=clip_mode,
            impact_spikes=clip_impact_spikes,
            climax_sec=climax_t,
            use_split_mode=use_split_mode,
            gameplay_files=gameplay_files if use_split_mode else None,
            sfx_path=chosen_sfx,
            music_path=chosen_music,
            riser_path=riser_path,
            broll_overlays=clip.get("broll_overlays", None),
            encoder=hw.get("encoder"),
            preset=hw.get("preset"),
            cq=hw.get("cq"),
            clip_idx=clip_idx,
            total_clips=total_clips,
            watermark_handle=watermark_handle,
            burn_handle=burn_handle,
        )

        for tmp_f in [raw_cut_path, ass_path]:
            if tmp_f.exists():
                try:
                    tmp_f.unlink()
                except Exception:
                    pass

        virality_score = float(clip.get("virality_score", 8.5))
        exported_clips.append({
            "id": clip_id,
            "slug": slug,
            "filename": final_clip_filename,
            "path": str(final_clip_path),
            "caption_title": caption_title,
            "yt_title": clip.get("yt_title"),
            "virality_score": virality_score,
            "duration": clip_dur,
            "pinned_comment": clip.get("pinned_comment", ""),
            "trending_track": chosen_track_meta
        })
        print(f"[RENDER] Exported Clip #{clip_id} -> {final_clip_path.name} ({clip_dur}s | Score: {virality_score:.1f}/10)", flush=True)

    if exported_clips:
        rank_1_clip = max(exported_clips, key=lambda c: float(c.get("virality_score", 0.0)))
        rank_1_path = Path(rank_1_clip["path"])
        if rank_1_path.exists():
            coldopen_filename = f"{rank_1_path.stem}_coldopen.mp4"
            coldopen_path = run_output_dir / coldopen_filename

            sp_t = None
            for c_spec in clips:
                if str(c_spec.get("id")) == str(rank_1_clip["id"]) or c_spec.get("slug") == rank_1_clip["slug"]:
                    if "impact_spike_sec" in c_spec:
                        sp_t = float(c_spec["impact_spike_sec"])
                    break

            coldopen_dur = render_cold_open_variant(
                source_clip_path=rank_1_path,
                output_coldopen_path=coldopen_path,
                duration=float(rank_1_clip["duration"]),
                spike_t=sp_t
            )

            exported_clips.append({
                "id": rank_1_clip["id"],
                "slug": f"{rank_1_clip['slug']}_coldopen",
                "filename": coldopen_filename,
                "path": str(coldopen_path),
                "caption_title": f"[COLD-OPEN HOOK] {rank_1_clip['caption_title']}",
                "yt_title": f"[A/B HOOK] {rank_1_clip.get('yt_title', '')}",
                "virality_score": rank_1_clip["virality_score"],
                "duration": coldopen_dur,
                "pinned_comment": rank_1_clip.get("pinned_comment", ""),
                "is_coldopen": True,
                "trending_track": rank_1_clip.get("trending_track")
            })

    post_ready_file = generate_post_ready_sheet(exported_clips, run_output_dir, pacing=cfg_pacing, schedule_preset=resolved_preset, profile=profile_key)

    if clean_source:
        print("[*] Verifying exported clips with ffprobe before auto-cleanup...", flush=True)
        all_valid = True
        for c in exported_clips:
            clip_path = Path(c["path"])
            if not clip_path.exists() or clip_path.stat().st_size == 0:
                all_valid = False
                break
            try:
                cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(clip_path)]
                res = subprocess.run(cmd, capture_output=True, text=True)
                if not res.stdout.strip() or float(res.stdout.strip()) <= 0:
                    all_valid = False
                    break
            except Exception:
                all_valid = False
                break

        if all_valid and len(exported_clips) > 0:
            print("[CLEAN] All exported clips verified. Auto-purging raw source video from work/...", flush=True)
            command_clean(include_input=False)
        else:
            print("[!] Skipping source auto-cleanup: some clips failed verification.", flush=True)

    try:
        from core.ingest import update_pipeline_stage
        update_pipeline_stage("rendered", True, {"completed": True, "output_dir": str(run_output_dir)})
    except Exception:
        pass

    print(f"\n========================================================", flush=True)
    print(f"[DONE] RENDERING COMPLETE! {len(exported_clips)} clips exported.", flush=True)
    print(f"[*] Subfolder: {run_output_dir}", flush=True)
    print(f"[*] Upload Sheet: {post_ready_file}", flush=True)
    print(f"========================================================\n", flush=True)

    print(f"{'Clip #':<8}{'Score':<8}{'Filename':<35}{'Duration':<10}")
    print("-" * 62)
    for c in exported_clips:
        score_str = f"{c['virality_score']:.1f}/10"
        print(f"{c['id']:<8}{score_str:<8}{c['filename']:<35}{str(c['duration']) + 's':<10}")
        print(f"   Caption: {c['caption_title']}\n")

    print("-" * 62)
    print(f"[*] Launch Web Review Studio:")
    print(f"    .\\.venv\\Scripts\\python dashboard.py -> http://127.0.0.1:8000\n")
