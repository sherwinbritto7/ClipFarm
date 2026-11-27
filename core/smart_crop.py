#!/usr/bin/env python3
"""
Smart Vertical Crop Engine with Active-Speaker Lip-Movement Detection.
Features:
- MediaPipe FaceMesh (max_num_faces=4, refine_landmarks=False) run every 2nd frame.
- Close-up face filter (width_ratio >= 0.11).
- Mouth Aspect Ratio (MAR) computed from inner lips (13 & 14) and corners (78 & 308).
- 0.5-second rolling lip-motion variance (mean(abs(diff(mar_history)))) per spatial speaker track.
- 1.4-second speaker hysteresis hold timer to eliminate camera ping-ponging.
- 18% dead-zone freeze for zero sub-pixel jitter on head nods.
- Hard scene-cut snap (64x36 grayscale diff > 28.0) to prevent panning across cuts.
- Critically damped spring glide (stiffness=0.06, damping=0.78) for same-shot cinematic pans.
- 14-second sinusoidal Ken Burns horizontal pan fallback across middle 70% when no face for >0.7s.
- Raw bgr24 frame pipe directly to h264_nvenc (-cq 18, preset p4) for maximum GTX 1650 speed.
"""

import os
import sys

# Force unbuffered line-by-line output globally
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)

import math
import time
import random
import warnings
from pathlib import Path
from collections import deque
import subprocess

# Suppress harmless protobuf deprecation warnings
warnings.filterwarnings("ignore", category=UserWarning)

# Set up Windows DLL search path for PyTorch / CUDA / cuBLAS / cuDNN
try:
    import torch
    torch_lib = os.path.join(os.path.dirname(torch.__file__), "lib")
    if os.path.exists(torch_lib):
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(torch_lib)
        os.environ["PATH"] = torch_lib + os.pathsep + os.environ.get("PATH", "")
except Exception:
    pass

import cv2
cv2.setNumThreads(4)
import numpy as np
import mediapipe as mp


class SpatialSpeakerTrack:
    """
    Maintains a spatial track of an individual speaker across frames,
    recording a 0.5-second rolling history of Mouth Aspect Ratio (MAR) values
    to compute active lip-motion variance.
    """
    def __init__(self, track_id: int, initial_cx: float, initial_mar: float, t: float, frame_idx: int):
        self.track_id = track_id
        self.cx = initial_cx
        self.mar_history = deque([(t, initial_mar)])  # (timestamp, mar)
        self.last_seen_t = t
        self.last_seen_frame = frame_idx

    def update(self, new_cx: float, new_mar: float, t: float, frame_idx: int):
        # Smooth spatial position to track subtle natural head movement
        self.cx = 0.7 * self.cx + 0.3 * new_cx
        self.mar_history.append((t, new_mar))
        self.last_seen_t = t
        self.last_seen_frame = frame_idx
        self.prune(t)

    def prune(self, current_t: float):
        """Keep only the last 0.5 seconds of MAR values."""
        while self.mar_history and self.mar_history[0][0] < (current_t - 0.5):
            self.mar_history.popleft()

    def get_lip_variance(self) -> float:
        """
        Compute 0.5-second rolling lip-motion variance:
        mean(abs(diff(mar_history)))
        Higher variance indicates active speech syllables;
        near-zero variance indicates static smiling, neutral pose, or silence.
        """
        if len(self.mar_history) < 2:
            return 0.0
        values = [m for _, m in self.mar_history]
        diffs = np.abs(np.diff(values))
        return float(np.mean(diffs))


def calculate_mar(landmarks, img_w: int, img_h: int) -> float:
    """
    Calculate Mouth Aspect Ratio (MAR) using canonical inner-lip landmarks:
    - Inner upper lip: 13
    - Inner lower lip: 14
    - Left mouth corner: 78
    - Right mouth corner: 308
    MAR = dist(13, 14) / dist(78, 308)
    """
    p13 = landmarks[13]
    p14 = landmarks[14]
    p78 = landmarks[78]
    p308 = landmarks[308]

    v_dist = math.hypot((p14.x - p13.x) * img_w, (p14.y - p13.y) * img_h)
    h_dist = math.hypot((p308.x - p78.x) * img_w, (p308.y - p78.y) * img_h)

    return v_dist / max(1e-6, h_dist)


def crop_and_resize(frame: np.ndarray, target_w: int, target_h: int, center_x_norm: float = 0.5, zoom: float = 1.0) -> np.ndarray:
    """
    Crops frame around center_x_norm with target aspect ratio and zoom factor,
    then resizes to target_w x target_h. Handles landscape, square, and vertical videos.
    """
    fh, fw = frame.shape[:2]
    target_aspect = target_w / target_h
    current_aspect = fw / fh

    if current_aspect > target_aspect:
        base_h = fh
        base_w = int(fh * target_aspect)
    else:
        base_w = fw
        base_h = int(fw / target_aspect)

    crop_w = int(base_w / max(0.5, zoom))
    crop_h = int(base_h / max(0.5, zoom))
    crop_w = min(fw, crop_w & ~1)
    crop_h = min(fh, crop_h & ~1)

    cx_px = int(center_x_norm * fw)
    x1 = max(0, min(fw - crop_w, cx_px - crop_w // 2))
    x1 = x1 & ~1

    y1 = max(0, min(fh - crop_h, int(0.35 * (fh - crop_h))))
    y1 = y1 & ~1

    cropped = frame[y1 : y1 + crop_h, x1 : x1 + crop_w]
    return cv2.resize(cropped, (target_w, target_h), interpolation=cv2.INTER_LINEAR)


def compute_camera_trajectory(video_path: Path | str, target_aspect: float = 9.0 / 16.0) -> tuple[list[float], int, float, int, int]:
    """
    First-pass analysis to compute smooth, jitter-free camera trajectory using:
    - MediaPipe FaceMesh (max_num_faces=4, refine_landmarks=False) every 2nd frame
    - Close-up face filter: width_ratio >= 0.11
    - 0.5s rolling MAR lip-motion variance ranking
    - 1.4s speaker hysteresis hold timer
    - 18% dead-zone freeze
    - Hard scene-cut snap (64x36 grayscale diff > 28.0)
    - Critically damped spring glide (stiffness=0.06, damping=0.78, max_vel=0.035)
    - 14s sinusoidal Ken Burns pan fallback when no face for >0.7s
    """
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise IOError(f"Cannot open video file: {video_path}")

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    orig_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    orig_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

    base_crop_w = min(orig_w, int(orig_h * target_aspect)) if (orig_w / orig_h > target_aspect) else orig_w
    crop_norm_w = base_crop_w / orig_w
    half_deadzone = 0.09 * crop_norm_w  # 18% total dead-zone
    kb_amp = 0.35 * max(0.01, 0.5 - crop_norm_w / 2.0)

    # Initialize MediaPipe FaceMesh
    mp_face_mesh = mp.solutions.face_mesh
    face_mesh = mp_face_mesh.FaceMesh(
        max_num_faces=4,
        refine_landmarks=False,
        min_detection_confidence=0.45,
        min_tracking_confidence=0.45
    )

    # Tracking states
    tracks: list[SpatialSpeakerTrack] = []
    next_track_id = 1
    prev_thumb = None
    scene_cuts = []
    frame_active_faces = []  # Detected dominant active-speaker X position per frame
    last_detected_faces = []

    frame_idx = 0
    while True:
        ret, frame = cap.read()
        if not ret:
            break

        t = frame_idx / fps

        # 1. Hard Scene-Cut Detection via 64x36 downsampled grayscale difference (> 28.0)
        small_gray = cv2.cvtColor(cv2.resize(frame, (64, 36), interpolation=cv2.INTER_NEAREST), cv2.COLOR_BGR2GRAY)
        is_cut = False
        if prev_thumb is not None:
            diff = float(np.mean(np.abs(small_gray.astype(np.float32) - prev_thumb.astype(np.float32))))
            if diff > 28.0:
                is_cut = True
                # Reset tracks on hard scene cut
                tracks.clear()
        prev_thumb = small_gray
        scene_cuts.append(is_cut)

        # 2. Run FaceMesh every 2nd frame for 50% CPU reduction while preserving trajectory quality
        if frame_idx % 2 == 0:
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            results = face_mesh.process(rgb)

            current_frame_faces = []
            if results and results.multi_face_landmarks:
                for lm in results.multi_face_landmarks:
                    xs = [p.x for p in lm.landmark]
                    face_min_x = min(xs)
                    face_max_x = max(xs)
                    width_ratio = face_max_x - face_min_x

                    # Filter: ignore any face bounding box whose width is smaller than 11% of frame width
                    if width_ratio >= 0.11:
                        cx = float(np.clip((face_min_x + face_max_x) / 2.0, 0.0, 1.0))
                        mar = calculate_mar(lm.landmark, orig_w, orig_h)
                        current_frame_faces.append({"cx": cx, "mar": mar, "width": width_ratio})

            last_detected_faces = current_frame_faces
        else:
            # Re-use previous frame detections on odd frames
            current_frame_faces = last_detected_faces

        # 3. Associate detected faces with spatial speaker tracks
        matched_track_ids = set()
        for face_info in current_frame_faces:
            fcx = face_info["cx"]
            fmar = face_info["mar"]

            # Find closest existing track within 0.16 normalized horizontal distance
            best_track = None
            best_dist = 0.16
            for trk in tracks:
                if trk.track_id not in matched_track_ids:
                    dist = abs(fcx - trk.cx)
                    if dist < best_dist:
                        best_dist = dist
                        best_track = trk

            if best_track is not None:
                best_track.update(fcx, fmar, t, frame_idx)
                matched_track_ids.add(best_track.track_id)
            else:
                new_trk = SpatialSpeakerTrack(next_track_id, fcx, fmar, t, frame_idx)
                next_track_id += 1
                tracks.append(new_trk)
                matched_track_ids.add(new_trk.track_id)

        # Prune dead tracks not seen for > 1.0s
        tracks = [trk for trk in tracks if (t - trk.last_seen_t) <= 1.0]

        # 4. Rank detected close-up faces by rolling lip-motion variance
        if current_frame_faces and tracks:
            # Find active tracks present in this frame
            active_tracks = [trk for trk in tracks if trk.track_id in matched_track_ids]
            if active_tracks:
                # Rank by lip-motion variance
                active_tracks.sort(key=lambda trk: trk.get_lip_variance(), reverse=True)
                top_track = active_tracks[0]
                frame_active_faces.append(top_track.cx)
            else:
                frame_active_faces.append(None)
        else:
            frame_active_faces.append(None)

        frame_idx += 1
        if frame_idx % 60 == 0 or (total_frames > 0 and frame_idx == total_frames):
            pct = int(min(100.0, (frame_idx / max(1, total_frames)) * 100))
            print(f"[DETECT] Active-speaker tracking: {pct}% ({frame_idx}/{total_frames})", flush=True)

    cap.release()
    face_mesh.close()

    actual_frames = len(frame_active_faces)
    if actual_frames == 0:
        return [0.5], 1, fps, orig_w, orig_h

    # Phase 2: Compute smooth camera trajectory with hysteresis, dead-zone, and spring physics
    camera_positions = []
    default_start_x = 0.5
    for face_x in frame_active_faces:
        if face_x is not None:
            default_start_x = face_x
            break

    current_x = default_start_x
    anchor_x = default_start_x
    locked_speaker_x = default_start_x
    velocity = 0.0

    pending_switch_frames = 0
    no_face_frames = 0

    # Physics & hysteresis constants
    stiffness = 0.06
    damping = 0.78
    max_vel = 0.035
    switch_threshold_frames = int(fps * 1.4)  # 1.4-second speaker hysteresis hold timer
    no_face_threshold_frames = int(fps * 0.7)  # 0.7-second fallback threshold

    for f_idx in range(actual_frames):
        t = f_idx / fps
        detected_x = frame_active_faces[f_idx]
        is_cut = scene_cuts[f_idx]

        if detected_x is not None:
            no_face_frames = 0
            diff_speaker = abs(detected_x - locked_speaker_x)

            # 1.4-second Speaker Lock Hysteresis
            if diff_speaker > 0.15:
                pending_switch_frames += 1
                if pending_switch_frames >= switch_threshold_frames:
                    locked_speaker_x = detected_x
                    pending_switch_frames = 0
            else:
                # Same speaker moving smoothly
                pending_switch_frames = 0
                locked_speaker_x = detected_x

            # 18% Dead-Zone Freeze
            diff_anchor = locked_speaker_x - anchor_x
            if abs(diff_anchor) <= half_deadzone:
                target_x = anchor_x
            else:
                if diff_anchor > half_deadzone:
                    anchor_x = locked_speaker_x - half_deadzone
                else:
                    anchor_x = locked_speaker_x + half_deadzone
                target_x = anchor_x
        else:
            no_face_frames += 1
            if no_face_frames > no_face_threshold_frames:
                # 14-second sinusoidal horizontal Ken Burns pan across middle 70% range
                target_x = 0.5 + kb_amp * np.sin(2.0 * np.pi * t / 14.0)
                anchor_x = target_x
            else:
                target_x = anchor_x

        if is_cut:
            # Hard scene-cut snap: immediately snap to target position with zero velocity
            current_x = target_x
            anchor_x = target_x
            velocity = 0.0
            pending_switch_frames = 0
        else:
            # Critically damped spring glide
            force = stiffness * (target_x - current_x)
            velocity = damping * velocity + force
            velocity = float(np.clip(velocity, -max_vel, max_vel))
            current_x += velocity

        # Clamp camera center to maintain valid crop window within source width
        current_x = float(np.clip(current_x, crop_norm_w / 2.0, 1.0 - crop_norm_w / 2.0))
        camera_positions.append(current_x)

    return camera_positions, actual_frames, fps, orig_w, orig_h


def detect_corner_facecam(video_path: Path | str, max_samples: int = 30) -> dict | None:
    """
    Scans the 4 corners of a 16:9 source frame using MediaPipe FaceMesh
    to detect if the streamer has a corner facecam overlay.
    Returns dict with crop coordinates {'corner': str, 'crop_box': (x1, y1, x2, y2)} or None if faceless.
    """
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return None

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    orig_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    orig_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

    if total_frames <= 0 or orig_w <= 0 or orig_h <= 0:
        cap.release()
        return None

    sample_interval = max(6, int(fps * 0.5))  # Sample every 0.5s
    max_frames_to_read = min(total_frames, int(fps * 18))  # Sample from first 18 seconds

    mp_face_mesh = mp.solutions.face_mesh
    face_mesh = mp_face_mesh.FaceMesh(
        max_num_faces=4,
        refine_landmarks=False,
        min_detection_confidence=0.45,
        min_tracking_confidence=0.45
    )

    corner_detections = {
        "top-left": [],
        "top-right": [],
        "bottom-left": [],
        "bottom-right": []
    }

    f_read = 0
    sampled_count = 0
    try:
        while f_read < max_frames_to_read and sampled_count < max_samples:
            ret, frame = cap.read()
            if not ret or frame is None:
                break

            if f_read % sample_interval == 0:
                sampled_count += 1
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                results = face_mesh.process(rgb)

                if results and results.multi_face_landmarks:
                    for lm in results.multi_face_landmarks:
                        xs = [p.x for p in lm.landmark]
                        ys = [p.y for p in lm.landmark]
                        cx = float(np.mean(xs))
                        cy = float(np.mean(ys))
                        min_x, max_x = min(xs), max(xs)
                        min_y, max_y = min(ys), max(ys)
                        fw = max_x - min_x
                        fh = max_y - min_y

                        # Streamer facecams are usually <= 40% of frame width
                        if fw > 0.40:
                            continue

                        corner = None
                        if cx < 0.40 and cy < 0.48:
                            corner = "top-left"
                        elif cx > 0.60 and cy < 0.48:
                            corner = "top-right"
                        elif cx < 0.40 and cy > 0.52:
                            corner = "bottom-left"
                        elif cx > 0.60 and cy > 0.52:
                            corner = "bottom-right"

                        if corner:
                            corner_detections[corner].append({
                                "cx": cx, "cy": cy,
                                "min_x": min_x, "max_x": max_x,
                                "min_y": min_y, "max_y": max_y,
                                "fw": fw, "fh": fh
                            })
            f_read += 1
    finally:
        cap.release()
        face_mesh.close()

    # Find dominant corner with >= 20% detection rate across samples
    threshold = max(3, int(max(1, sampled_count) * 0.20))
    best_corner = None
    max_count = 0
    for corner, dets in corner_detections.items():
        if len(dets) >= threshold and len(dets) > max_count:
            max_count = len(dets)
            best_corner = corner

    if not best_corner:
        print("[*] No streamer corner facecam detected -> Faceless Gameplay Mode.")
        return None

    dets = corner_detections[best_corner]
    med_cx = float(np.median([d["cx"] for d in dets]))
    med_cy = float(np.median([d["cy"] for d in dets]))
    med_min_y = float(np.median([d["min_y"] for d in dets]))
    med_fw = float(np.median([d["fw"] for d in dets]))
    med_fh = float(np.median([d["fh"] for d in dets]))

    print(f"[+] Detected streamer facecam in {best_corner.upper()} corner ({len(dets)}/{sampled_count} sampled frames)")

    # Target bottom facecam aspect: 1080 x 768 (bottom 40% of 9:16)
    target_aspect = 1080.0 / 768.0
    crop_w_px = max(int(med_fw * orig_w * 2.8), int(orig_w * 0.22))
    crop_h_px = int(crop_w_px / target_aspect)

    if crop_h_px > orig_h:
        crop_h_px = orig_h
        crop_w_px = int(crop_h_px * target_aspect)

    center_x_px = int(med_cx * orig_w)
    x1 = max(0, min(orig_w - crop_w_px, center_x_px - crop_w_px // 2))
    x2 = x1 + crop_w_px

    top_head_px = int(med_min_y * orig_h)
    y1 = max(0, min(orig_h - crop_h_px, top_head_px - int(0.20 * crop_h_px)))
    y2 = y1 + crop_h_px

    return {
        "corner": best_corner,
        "crop_box": (x1, y1, x2, y2),
        "med_cx": med_cx,
        "med_cy": med_cy,
        "med_fw": med_fw,
        "med_fh": med_fh,
        "crop_w_px": crop_w_px,
        "crop_h_px": crop_h_px
    }


def get_system_font_file() -> str:
    """Find system bold sans-serif font file for crisp FFmpeg drawtext rendering."""
    candidates = [
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("C:/Windows/Fonts/segoeuib.ttf"),
        Path("C:/Windows/Fonts/calibrib.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"),
        Path("/System/Library/Fonts/Helvetica.ttc"),
        Path("/Library/Fonts/Arial Bold.ttf"),
    ]
    for c in candidates:
        if c.exists():
            return str(c.resolve()).replace("\\", "/").replace(":", "\\:")
    return ""


def build_handle_drawtext_filter(handle: str, mode: str = "standard") -> str:
    r"""
    Build FFmpeg drawtext filter string for crisp bold sans-serif handle watermark.
    - Gaming split-screen (mode == "gaming"): Centered horizontally (x=(w-text_w)/2) at y=1112 (just above gameplay/facecam seam)
    - Standard vertical (mode == "standard"): Centered horizontally (x=(w-text_w)/2) at y=1485 (below captions, above mobile safe zone)
    Properly escapes special characters (@, :, ', \) for Windows FFmpeg filtergraphs.
    """
    if not handle or not str(handle).strip():
        return ""
    clean_handle = str(handle).strip()
    if not clean_handle.startswith("@"):
        clean_handle = f"@{clean_handle}"

    font_path = get_system_font_file()
    font_arg = f":fontfile='{font_path}'" if font_path else ":font='Arial'"

    # FFmpeg drawtext escaping:
    # 1. Backslash \ -> \\
    # 2. Single quote ' -> '\''
    # 3. Colon : -> \:
    # 4. Percent % -> \%
    escaped_text = clean_handle.replace("\\", "\\\\").replace("'", "'\\''").replace(":", "\\:").replace("%", "\\%")

    is_gaming = (mode.lower() == "gaming")
    y_pos = 1112 if is_gaming else 1485

    return (
        f"drawtext=text='{escaped_text}'{font_arg}"
        f":fontsize=28:fontcolor=white@0.35:shadowcolor=black@0.55:shadowx=1.5:shadowy=1.5"
        f":x=(w-text_w)/2:y={y_pos}"
    )


def render_smart_vertical_crop(
    video_path: Path | str,
    output_path: Path | str,
    ass_path: Path | str,
    mode: str = "podcast",
    impact_spikes: list = None,
    climax_sec: float = None,
    use_split_mode: bool = False,
    gameplay_files: list = None,
    sfx_path: Path | str = None,
    music_path: Path | str = None,
    riser_path: Path | str = None,
    broll_overlays: list = None,
    cq: int = None,
    preset: str = None,
    encoder: str = None,
    clip_idx: int = None,
    total_clips: int = None,
    watermark_handle: str = "",
    burn_handle: bool = True,
) -> float:
    """
    Renders the final vertical video using:
    - Active-speaker FaceMesh tracking and smooth camera trajectory.
    - 5px sleek top retention progress bar at y=0.
    - 0.4s opening focus pull (1.12x -> 1.0x smooth settle).
    - Dynamic 4.5s pattern interrupt cuts (1.0x <-> 1.08x).
    - Split screen mode (top 55% 1080x1056 speaker + bottom 45% 1080x864 gameplay) when active.
    - Studio voice mastering chain (highpass 80Hz + compressor + loudnorm).
    - Optional SFX hook at 0.0s (25% vol) and BGM loop (12% vol).
    - Raw bgr24 pipe directly to FFmpeg hardware encoder.
    Returns: duration in seconds of exported video.
    """
    video_path = Path(video_path)
    output_path = Path(output_path)
    ass_path = Path(ass_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Resolve hardware profile settings
    try:
        from hardware import get_hardware_profile
        hw = get_hardware_profile()
    except Exception:
        hw = {}

    if encoder is None:
        encoder = hw.get("encoder", "h264_nvenc")
    if preset is None:
        preset = hw.get("preset", "p4")
    if cq is None:
        cq = hw.get("cq", 18)
    has_cuda = hw.get("has_cuda", True)

    final_w, final_h = 1080, 1920
    speaker_w = 1080
    speaker_h = 1056 if use_split_mode else 1920
    gameplay_w = 1080
    gameplay_h = 864
    target_aspect = speaker_w / speaker_h

    is_gaming = (mode.lower() == "gaming")
    facecam_info = None

    if is_gaming:
        print("[*] Gaming Mode active: Scanning 4 frame corners for streamer facecam...")
        facecam_info = detect_corner_facecam(video_path)
        cap_probe = cv2.VideoCapture(str(video_path))
        fps = cap_probe.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = int(cap_probe.get(cv2.CAP_PROP_FRAME_COUNT))
        orig_w = int(cap_probe.get(cv2.CAP_PROP_FRAME_WIDTH))
        orig_h = int(cap_probe.get(cv2.CAP_PROP_FRAME_HEIGHT))
        cap_probe.release()
        camera_positions = []
    else:
        # Step 1: Compute camera trajectory for podcasts/interviews
        print("[*] Computing active-speaker trajectory with MediaPipe FaceMesh & MAR lip variance...")
        camera_positions, total_frames, fps, orig_w, orig_h = compute_camera_trajectory(video_path, target_aspect)

    # Facecam geometry parameters
    has_facecam = (is_gaming and facecam_info is not None)
    mp_corner_mesh = None
    if has_facecam:
        fx1, fy1, fx2, fy2 = facecam_info["crop_box"]
        crop_face_w = facecam_info.get("crop_w_px", fx2 - fx1)
        crop_face_h = facecam_info.get("crop_h_px", fy2 - fy1)
        center_face_x = (fx1 + fx2) // 2
        center_face_y = (fy1 + fy2) // 2
        best_corner = facecam_info.get("corner", "bottom-right")

        if best_corner == "top-left":
            roi_x1, roi_y1, roi_x2, roi_y2 = 0, 0, int(orig_w * 0.45), int(orig_h * 0.50)
        elif best_corner == "top-right":
            roi_x1, roi_y1, roi_x2, roi_y2 = int(orig_w * 0.55), 0, orig_w, int(orig_h * 0.50)
        elif best_corner == "bottom-left":
            roi_x1, roi_y1, roi_x2, roi_y2 = 0, int(orig_h * 0.50), int(orig_w * 0.45), orig_h
        else:  # bottom-right
            roi_x1, roi_y1, roi_x2, roi_y2 = int(orig_w * 0.55), int(orig_h * 0.50), orig_w, orig_h

        mp_corner_mesh = mp.solutions.face_mesh.FaceMesh(
            max_num_faces=1,
            refine_landmarks=False,
            min_detection_confidence=0.40,
            min_tracking_confidence=0.40
        )
        fc_curr_x = float(center_face_x)
        fc_curr_y = float(center_face_y)
        fc_target_x = float(center_face_x)
        fc_target_y = float(center_face_y)
        fc_vel_x = 0.0
        fc_vel_y = 0.0

    # Step 2: Open input video stream
    cap = cv2.VideoCapture(str(video_path))
    gameplay_cap = None
    if use_split_mode and gameplay_files:
        chosen_gameplay = random.choice(gameplay_files)
        gameplay_cap = cv2.VideoCapture(str(chosen_gameplay))
        g_total = int(gameplay_cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if g_total > total_frames:
            rand_start = random.randint(0, g_total - total_frames)
            gameplay_cap.set(cv2.CAP_PROP_POS_FRAMES, rand_start)

    # Step 3: Configure FFmpeg output pipe with hardware encoder and optional CUDA hwaccel
    ffmpeg_cmd = ["ffmpeg", "-y"]
    if has_cuda:
        ffmpeg_cmd.extend(["-hwaccel", "cuda"])
    ffmpeg_cmd.extend([
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-s", f"{final_w}x{final_h}",
        "-pix_fmt", "bgr24",
        "-r", str(fps),
        "-i", "-",  # Video stdin
    ])
    if has_cuda:
        ffmpeg_cmd.extend(["-hwaccel", "cuda"])
    ffmpeg_cmd.extend([
        "-i", str(video_path),  # Voice track [1:a]
    ])

    audio_inputs_count = 1
    sfx_input_idx = -1
    bgm_input_idx = -1
    riser_input_idx = -1

    if sfx_path and Path(sfx_path).exists():
        ffmpeg_cmd.extend(["-i", str(sfx_path)])
        audio_inputs_count += 1
        sfx_input_idx = audio_inputs_count

    if music_path and Path(music_path).exists():
        ffmpeg_cmd.extend(["-stream_loop", "-1", "-i", str(music_path)])
        audio_inputs_count += 1
        bgm_input_idx = audio_inputs_count

    if riser_path and Path(riser_path).exists() and climax_sec is not None and float(climax_sec) >= 0.5:
        ffmpeg_cmd.extend(["-i", str(riser_path)])
        audio_inputs_count += 1
        riser_input_idx = audio_inputs_count

    voice_chain = "highpass=f=80,acompressor=threshold=-18dB:ratio=3:attack=5:release=50,alimiter=limit=0.9:attack=2:release=50"
    loudnorm_chain = "loudnorm=I=-14:TP=-1.5:LRA=11"

    # OLED Contrast Pop & Sharpening (eq=contrast=1.06:saturation=1.12,unsharp=5:5:0.6:5:5:0.0)
    oled_filter = "eq=contrast=1.06:saturation=1.12,unsharp=5:5:0.6:5:5:0.0"
    v_filters = [oled_filter]

    has_ass = bool(ass_path and Path(ass_path).is_file())
    if has_ass:
        escaped_ass = str(Path(ass_path).resolve()).replace("\\", "/").replace(":", "\\:")
        v_filters.append(f"ass='{escaped_ass}'")

    # Always-On Profile Handle Watermark (y=1112 for gaming, y=1485 for standard)
    if burn_handle and watermark_handle and str(watermark_handle).strip():
        dt_filter = build_handle_drawtext_filter(watermark_handle, mode="gaming" if is_gaming else "standard")
        if dt_filter:
            v_filters.append(dt_filter)

    v_filter = f"[0:v]{','.join(v_filters)}[vout]"

    # Background music scaling: 5% for gaming audio, 12% for podcasts
    if is_gaming:
        bgm_filter_expr = "volume=0.05"
        if climax_sec is not None and float(climax_sec) > 0:
            c_t = float(climax_sec)
            bgm_filter_expr = f"volume=0.05,volume=0:enable='between(t,{c_t:.2f},{c_t+0.15:.2f})'"
    else:
        bgm_filter_expr = "volume=0.12"
        if climax_sec is not None and float(climax_sec) > 0:
            c_t = float(climax_sec)
            bgm_filter_expr = f"volume=0.12,volume=0:enable='between(t,{c_t:.2f},{c_t+0.15:.2f})'"

    # Assemble dynamic audio mixing graph
    audio_mix_branches = ["[voice]"]
    filter_parts = [f"[1:a]{voice_chain}[voice]"]

    if sfx_input_idx > 0:
        filter_parts.append(f"[{sfx_input_idx}:a]volume=0.25[sfx]")
        audio_mix_branches.append("[sfx]")

    if bgm_input_idx > 0:
        filter_parts.append(f"[{bgm_input_idx}:a]{bgm_filter_expr}[bgm]")
        audio_mix_branches.append("[bgm]")

    if riser_input_idx > 0:
        c_t = float(climax_sec)
        riser_start = max(0.0, c_t - 2.0)
        delay_ms = int(riser_start * 1000)
        filter_parts.append(f"[{riser_input_idx}:a]atrim=0:2.0,asetpts=PTS-STARTPTS,volume=0.15,adelay={delay_ms}:all=1[riser]")
        audio_mix_branches.append("[riser]")

    if len(audio_mix_branches) > 1:
        mix_inputs = "".join(audio_mix_branches)
        if is_gaming:
            filter_parts.append(f"{mix_inputs}amix=inputs={len(audio_mix_branches)}:duration=first:normalize=0,{loudnorm_chain}[aout]")
        else:
            filter_parts.append(f"{mix_inputs}amix=inputs={len(audio_mix_branches)}:duration=first:dropout_transition=2,{loudnorm_chain}[aout]")
        a_filter = ";".join(filter_parts)
    else:
        a_filter = f"[1:a]{voice_chain},{loudnorm_chain}[aout]"

    filter_complex_str = f"{v_filter};{a_filter}"

    ffmpeg_cmd.extend([
        "-filter_complex", filter_complex_str,
        "-map", "[vout]",
        "-map", "[aout]",
        "-map_metadata", "-1",
        "-movflags", "+faststart",
    ])

    if encoder == "h264_nvenc":
        ffmpeg_cmd.extend([
            "-c:v", "h264_nvenc",
            "-preset", str(preset),
            "-cq", str(cq),
            "-rc", "vbr",
            "-spatial-aq", "1",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "160k",
            "-shortest",
            str(output_path)
        ])
    elif encoder == "libx264":
        ffmpeg_cmd.extend([
            "-c:v", "libx264",
            "-preset", str(preset if preset not in ["p1", "p2", "p3", "p4", "p5", "p6", "p7"] else "veryfast"),
            "-crf", str(cq if int(cq) > 10 else 20),
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "160k",
            "-shortest",
            str(output_path)
        ])
    else:
        ffmpeg_cmd.extend([
            "-c:v", str(encoder),
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "160k",
            "-shortest",
            str(output_path)
        ])

    # Pre-load optional keyword B-Roll / reaction video overlays
    active_brolls = []
    if broll_overlays:
        for ov in broll_overlays:
            fname = ov.get("file", "")
            if not fname:
                continue
            candidates = [
                Path("assets/broll") / fname,
                Path(__file__).resolve().parent / "assets" / "broll" / fname,
                Path(fname)
            ]
            fpath = None
            for cand in candidates:
                if cand.exists():
                    fpath = cand
                    break
            if fpath:
                cap_ov = cv2.VideoCapture(str(fpath))
                if cap_ov.isOpened():
                    start_off = float(ov.get("start_offset", 0.0))
                    duration = float(ov.get("duration", 2.0))
                    active_brolls.append({
                        "file": fname,
                        "cap": cap_ov,
                        "start_t": start_off,
                        "end_t": start_off + duration
                    })
                    print(f"[*] Loaded B-Roll overlay '{fname}' for window [{start_off:.2f}s - {start_off+duration:.2f}s]")

    log_path = output_path.parent / f"ffmpeg_render_{output_path.stem}.log"
    print(f"[*] Encoding with {encoder} (preset {preset}, cq/crf {cq}) -> {output_path.name}...")

    with open(log_path, "w", encoding="utf-8") as ffmpeg_log:
        proc = subprocess.Popen(
            ffmpeg_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=ffmpeg_log
        )

        f_count = 0
        t_crop_start = time.time()
        last_crop_report_t = t_crop_start
        last_crop_report_f = 0
        last_render_pct = -1

        while True:
            ret, frame = cap.read()
            if not ret:
                break

            t = f_count / fps

            # 0.25s Impact Zoom Punch (1.0x -> 1.12x -> 1.0x) at audio spike timestamps
            punch = 0.0
            if impact_spikes:
                for sp_t in impact_spikes:
                    if sp_t <= t < sp_t + 0.25:
                        tau = (t - sp_t) / 0.25
                        punch = max(punch, float(0.12 * math.sin(math.pi * tau)))
            zoom_scale = 1.0 + punch

            if is_gaming:
                if has_facecam:
                    # Inverted 9:16 Gaming Split-Screen:
                    # Top 60% (1080x1152) Central Gameplay + Bottom 40% (1080x768) MediaPipe FaceMesh Tracked Facecam
                    
                    # Track facecam with MediaPipe FaceMesh every 2nd frame
                    if mp_corner_mesh and (f_count % 2 == 0):
                        corner_roi = frame[roi_y1:roi_y2, roi_x1:roi_x2]
                        if corner_roi.size > 0:
                            rgb_roi = cv2.cvtColor(corner_roi, cv2.COLOR_BGR2RGB)
                            results = mp_corner_mesh.process(rgb_roi)
                            if results.multi_face_landmarks:
                                lms = results.multi_face_landmarks[0].landmark
                                lm_xs = [lm.x for lm in lms]
                                lm_ys = [lm.y for lm in lms]
                                fc_target_x = roi_x1 + float(np.mean(lm_xs)) * (roi_x2 - roi_x1)
                                fc_target_y = roi_y1 + float(np.mean(lm_ys)) * (roi_y2 - roi_y1)

                    # Smooth facecam position with damped spring physics
                    disp_x = fc_target_x - fc_curr_x
                    disp_y = fc_target_y - fc_curr_y
                    fc_vel_x = (fc_vel_x + disp_x * 0.08) * 0.75
                    fc_vel_y = (fc_vel_y + disp_y * 0.08) * 0.75
                    fc_vel_x = max(-12.0, min(12.0, fc_vel_x))
                    fc_vel_y = max(-12.0, min(12.0, fc_vel_y))
                    fc_curr_x += fc_vel_x
                    fc_curr_y += fc_vel_y

                    # Bottom 40% (1080x768) Facecam crop
                    cw = crop_face_w
                    ch = crop_face_h
                    if zoom_scale > 1.001:
                        cw = max(20, int(cw / zoom_scale))
                        ch = max(20, int(ch / zoom_scale))

                    cx_int = int(fc_curr_x)
                    cy_int = int(fc_curr_y)
                    fx1_cur = max(0, min(orig_w - cw, cx_int - cw // 2))
                    fy1_cur = max(0, min(orig_h - ch, cy_int - ch // 2))
                    face_crop = frame[fy1_cur : fy1_cur + ch, fx1_cur : fx1_cur + cw]
                    bottom_facecam = cv2.resize(face_crop, (1080, 768), interpolation=cv2.INTER_LINEAR)

                    # Top 60% (1080x1152) Gameplay crop (aspect ratio 1080/1152 = 0.9375)
                    base_gw = int(orig_h * (1080.0 / 1152.0))
                    base_gh = orig_h
                    if zoom_scale > 1.001:
                        gw_z = max(20, int(base_gw / zoom_scale))
                        gh_z = max(20, int(base_gh / zoom_scale))
                        zgx1 = max(0, min(orig_w - gw_z, (orig_w // 2) - gw_z // 2))
                        zgy1 = max(0, min(orig_h - gh_z, (orig_h // 2) - gh_z // 2))
                        game_crop = frame[zgy1 : zgy1 + gh_z, zgx1 : zgx1 + gw_z]
                    else:
                        gx1 = max(0, (orig_w - base_gw) // 2)
                        game_crop = frame[0:orig_h, gx1 : gx1 + base_gw]
                    top_gameplay = cv2.resize(game_crop, (1080, 1152), interpolation=cv2.INTER_LINEAR)

                    # Inverted 9:16: Top 60% gameplay, Bottom 40% facecam separated by a crisp 2px white divider line
                    composed = np.vstack([top_gameplay, bottom_facecam])
                    composed[1151:1153, :] = (255, 255, 255)

                else:
                    # Faceless Gameplay Layout: Darkened Gaussian-blurred vertical bg + sharp uncropped 16:9 gameplay (1080x608)
                    bg_small = cv2.resize(frame, (108, 192), interpolation=cv2.INTER_NEAREST)
                    bg_blurred = cv2.GaussianBlur(bg_small, (25, 25), 0)
                    bg_full = cv2.resize(bg_blurred, (1080, 1920), interpolation=cv2.INTER_LINEAR)
                    bg_dark = (bg_full.astype(np.float32) * 0.45).astype(np.uint8)

                    if zoom_scale > 1.001:
                        w_z = max(20, int(orig_w / zoom_scale))
                        h_z = max(20, int(orig_h / zoom_scale))
                        zx1 = max(0, (orig_w - w_z) // 2)
                        zy1 = max(0, (orig_h - h_z) // 2)
                        sharp_crop = frame[zy1 : zy1 + h_z, zx1 : zx1 + w_z]
                    else:
                        sharp_crop = frame
                    sharp_gameplay = cv2.resize(sharp_crop, (1080, 608), interpolation=cv2.INTER_LINEAR)

                    y0 = 656  # (1920 - 608) // 2
                    y1 = 1264
                    composed = bg_dark
                    composed[y0:y1, 0:1080] = sharp_gameplay
                    composed[y0 - 2 : y0, :] = (255, 255, 255)
                    composed[y1 : y1 + 2, :] = (255, 255, 255)

            else:
                # Podcast / Interview Mode: 0.4s focus pull + 4.5s pattern interrupts + FaceMesh speaker tracking
                if t <= 0.4:
                    u = t / 0.4
                    zoom = 1.12 - 0.12 * (u * (2.0 - u))
                else:
                    cycle = int((t - 0.4) // 4.5)
                    zoom = 1.08 if (cycle % 2 == 1) else 1.0

                if zoom_scale > 1.001:
                    zoom = zoom * zoom_scale

                center_x = camera_positions[f_count] if f_count < len(camera_positions) else 0.5
                speaker_cropped = crop_and_resize(frame, speaker_w, speaker_h, center_x_norm=center_x, zoom=zoom)

                if use_split_mode and gameplay_cap is not None:
                    g_ret, g_frame = gameplay_cap.read()
                    if not g_ret:
                        gameplay_cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        g_ret, g_frame = gameplay_cap.read()

                    if g_ret:
                        gameplay_cropped = crop_and_resize(g_frame, gameplay_w, gameplay_h, center_x_norm=0.5, zoom=1.0)
                    else:
                        gameplay_cropped = np.zeros((gameplay_h, gameplay_w, 3), dtype=np.uint8)

                    composed = np.vstack([speaker_cropped, gameplay_cropped])
                else:
                    composed = speaker_cropped

            # Optional Keyword B-Roll / Reaction Overlays (centered in upper-middle frame, 820px wide)
            if active_brolls:
                for ov in active_brolls:
                    if ov["start_t"] <= t < ov["end_t"]:
                        b_ret, b_frame = ov["cap"].read()
                        if not b_ret:
                            ov["cap"].set(cv2.CAP_PROP_POS_FRAMES, 0)
                            b_ret, b_frame = ov["cap"].read()
                        if b_ret and b_frame is not None:
                            bh, bw = b_frame.shape[:2]
                            target_w = 820
                            target_h = int(bh * (target_w / bw))
                            target_h = min(target_h, 540)  # Safe bounds above center captions
                            b_resized = cv2.resize(b_frame, (target_w, target_h), interpolation=cv2.INTER_LINEAR)

                            # Clean 2px white outline border with dark backing
                            cv2.rectangle(b_resized, (0, 0), (target_w - 1, target_h - 1), (0, 0, 0), 4)
                            cv2.rectangle(b_resized, (1, 1), (target_w - 2, target_h - 2), (255, 255, 255), 2)

                            x_start = (final_w - target_w) // 2
                            y_start = 280
                            composed[y_start : y_start + target_h, x_start : x_start + target_w] = b_resized

            # Minimal 5px-tall bright accent progress bar across the very top edge (y=0)
            progress = min(1.0, max(0.0, f_count / max(1, total_frames)))
            bar_w = int(progress * final_w)
            if bar_w > 0:
                composed[0:5, 0:bar_w] = (0, 220, 255)  # Neon amber/gold accent
            if bar_w < final_w:
                composed[0:5, bar_w:final_w] = (25, 25, 25)  # Subtle dark track

            try:
                proc.stdin.write(composed.tobytes())
            except BrokenPipeError:
                break
            f_count += 1

            if f_count % 60 == 0 or (total_frames > 0 and f_count == total_frames):
                now = time.time()
                dt = now - last_crop_report_t
                df = f_count - last_crop_report_f
                fps_live = (df / dt) if dt > 0.001 else 0.0
                pct = int(min(100.0, (f_count / max(1, total_frames)) * 100))
                print(f"[CROP] {pct}% ({f_count}/{total_frames} @ {fps_live:.1f} fps)", flush=True)
                last_crop_report_t = now
                last_crop_report_f = f_count

                if clip_idx is not None and total_clips is not None:
                    step_pct = (pct // 20) * 20
                    if step_pct > last_render_pct:
                        last_render_pct = step_pct
                        print(f"[RENDER] Clip {clip_idx}/{total_clips}: {step_pct}%", flush=True)

        cap.release()
        if gameplay_cap:
            gameplay_cap.release()
        if is_gaming and has_facecam and mp_corner_mesh:
            try:
                mp_corner_mesh.close()
            except Exception:
                pass
        for ov in active_brolls:
            try:
                ov["cap"].release()
            except Exception:
                pass
        if proc.stdin:
            proc.stdin.close()
        proc.wait()

    if proc.returncode != 0:
        err_msg = ""
        if log_path.exists():
            err_msg = log_path.read_text(encoding="utf-8", errors="ignore")[-600:]
        raise RuntimeError(f"FFmpeg render failed with exit code {proc.returncode}: {err_msg}")

    # Remove temporary log on success
    if log_path.exists():
        try:
            log_path.unlink()
        except Exception:
            pass

    duration_sec = round(f_count / fps, 2)

    # Export peak-expression cover thumbnail (_cover.jpg)
    try:
        cover_path = output_path.parent / f"{output_path.stem}_cover.jpg"
        spike_ts = impact_spikes[0] if (impact_spikes and len(impact_spikes) > 0) else None
        export_peak_expression_cover(output_path, cover_path, timestamp_sec=spike_ts)
    except Exception:
        pass

    return duration_sec


def export_peak_expression_cover(video_path: Path | str, output_cover_path: Path | str, timestamp_sec: float = None) -> bool:
    """
    Extract a clean 1080x1920 high-quality JPEG cover frame from video_path.
    If timestamp_sec is provided, extracts around that timestamp (e.g. impact spike);
    otherwise samples the first third of the clip for maximum expression clarity.
    """
    video_path = Path(video_path)
    output_cover_path = Path(output_cover_path)
    if not video_path.exists():
        return False
    output_cover_path.parent.mkdir(parents=True, exist_ok=True)
    t = max(0.5, float(timestamp_sec)) if timestamp_sec is not None else 1.0
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{t:.2f}",
        "-i", str(video_path),
        "-vframes", "1",
        "-q:v", "2",
        str(output_cover_path)
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=8)
        return res.returncode == 0 and output_cover_path.exists()
    except Exception:
        return False


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: python smart_crop.py <input_video> <output_video> [ass_path] [--mode gaming|podcast]")
        sys.exit(1)

    in_vid = sys.argv[1]
    out_vid = sys.argv[2]
    ass_file = sys.argv[3] if len(sys.argv) > 3 and not sys.argv[3].startswith("--") else ""

    cli_args = " ".join(sys.argv).lower()
    cli_mode = "gaming" if "--mode gaming" in cli_args or "gaming" in [a.lower() for a in sys.argv] else "podcast"

    print(f"[*] Testing smart_crop (mode={cli_mode}) on {in_vid} -> {out_vid}")
    dur = render_smart_vertical_crop(in_vid, out_vid, ass_file, mode=cli_mode)
    print(f"[+] Render completed: {dur}s")
