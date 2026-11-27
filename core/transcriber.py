"""
Transcriber Module: Faster-Whisper with Silero VAD, Hinglish-to-Romanized-Latin
transliteration, audio/chat spike detection, and 20-minute transcript chunk splitting.
"""

import os
import sys
import json
import time
import math
import subprocess
from pathlib import Path
from typing import List, Dict, Any, Optional

import numpy as np
from scipy.io import wavfile
from scipy.ndimage import uniform_filter1d
import faster_whisper

from core.hardware import get_hardware_profile, release_vram

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"

DEFAULT_HINGLISH_PROMPT = "Indian gaming & IRL stream in Hinglish: bhai, yaar, kya scene hai, clutch, op, mast, bro, let's go."

DEVANAGARI_VOWELS = {
    'अ': 'a', 'आ': 'aa', 'इ': 'i', 'ई': 'ee', 'उ': 'u', 'ऊ': 'oo', 'ऋ': 'ri',
    'ए': 'e', 'ऐ': 'ai', 'ओ': 'o', 'औ': 'au'
}
DEVANAGARI_MATRAS = {
    'ा': 'aa', 'ि': 'i', 'ी': 'ee', 'ु': 'u', 'ू': 'oo', 'ृ': 'ri',
    'े': 'e', 'ै': 'ai', 'ो': 'o', 'ौ': 'au'
}
DEVANAGARI_CONSONANTS = {
    'क': 'k', 'ख': 'kh', 'ग': 'g', 'घ': 'gh', 'ङ': 'ng',
    'च': 'ch', 'छ': 'chh', 'ज': 'j', 'झ': 'jh', 'ञ': 'ny',
    'ट': 't', 'ठ': 'th', 'ड': 'd', 'ढ': 'dh', 'ण': 'n',
    'त': 't', 'थ': 'th', 'द': 'd', 'ध': 'dh', 'न': 'n',
    'प': 'p', 'फ': 'ph', 'ब': 'b', 'भ': 'bh', 'म': 'm',
    'य': 'y', 'र': 'r', 'ल': 'l', 'व': 'v',
    'श': 'sh', 'ष': 'sh', 'स': 's', 'ह': 'h',
    'ड़': 'r', 'ढ़': 'rh', 'फ़': 'f', 'ज़': 'z', 'क़': 'q', 'ख़': 'kh', 'ग़': 'gh'
}
DEVANAGARI_SPECIAL = {
    'ं': 'n', 'ँ': 'n', 'ः': 'h', 'ऽ': ''
}
DEVANAGARI_VIRAMA = '्'

DEVANAGARI_SLANG = {
    'भाई': 'bhai', 'यार': 'yaar', 'ओपी': 'OP', 'क्लाच': 'clutch', 'क्लच': 'clutch',
    'सीन': 'scene', 'मस्त': 'mast', 'लोल': 'LOL', 'ब्रो': 'bro', 'गेम': 'game',
    'क्या': 'kya', 'है': 'hai', 'तू': 'tu', 'हम': 'hum', 'अरे': 'arey', 'रुको': 'ruko'
}


def transliterate_devanagari(text: str) -> str:
    """Lightweight Devanagari to Latin (Romanized Hinglish) transliterator."""
    if not text:
        return ""
    if not any('\u0900' <= ch <= '\u097f' for ch in text):
        return text

    for k, v in DEVANAGARI_SLANG.items():
        text = text.replace(k, v)

    chars = list(text)
    out = []
    i = 0
    n = len(chars)
    while i < n:
        c = chars[i]
        if i + 1 < n and chars[i + 1] == '़':
            c_nukta = c + '़'
            if c_nukta in DEVANAGARI_CONSONANTS:
                c = c_nukta
                i += 1

        if c in DEVANAGARI_CONSONANTS:
            base = DEVANAGARI_CONSONANTS[c]
            if i + 1 < n:
                nxt = chars[i + 1]
                if nxt == DEVANAGARI_VIRAMA:
                    out.append(base)
                    i += 2
                    continue
                elif nxt in DEVANAGARI_MATRAS:
                    out.append(base + DEVANAGARI_MATRAS[nxt])
                    i += 2
                    continue
                elif nxt in DEVANAGARI_SPECIAL:
                    out.append(base + 'a' + DEVANAGARI_SPECIAL[nxt])
                    i += 2
                    continue
                elif nxt in DEVANAGARI_CONSONANTS or nxt in DEVANAGARI_VOWELS or nxt == ' ':
                    if i + 1 == n or chars[i + 1] == ' ' or chars[i + 1] in '.,!?-':
                        out.append(base)
                    else:
                        out.append(base + 'a')
                    i += 1
                    continue
            out.append(base)
            i += 1
        elif c in DEVANAGARI_VOWELS:
            out.append(DEVANAGARI_VOWELS[c])
            i += 1
        elif c in DEVANAGARI_MATRAS:
            out.append(DEVANAGARI_MATRAS[c])
            i += 1
        elif c in DEVANAGARI_SPECIAL:
            out.append(DEVANAGARI_SPECIAL[c])
            i += 1
        else:
            out.append(c)
            i += 1
    return ''.join(out)


def detect_audio_spikes(audio_or_video_path: Path | str, min_multiplier: float = 2.5, window_sec: int = 30) -> list[dict]:
    """Extract 16kHz mono audio and compute 1-second RMS volume energy spikes."""
    audio_or_video_path = Path(audio_or_video_path)
    if not audio_or_video_path.exists():
        return []

    temp_wav = WORK_DIR / f"temp_spike_{int(time.time() * 1000)}.wav"
    try:
        extract_cmd = [
            "ffmpeg", "-y",
            "-i", str(audio_or_video_path),
            "-vn",
            "-acodec", "pcm_s16le",
            "-ar", "16000",
            "-ac", "1",
            str(temp_wav)
        ]
        res = subprocess.run(extract_cmd, capture_output=True, text=True)
        if res.returncode != 0 or not temp_wav.exists() or temp_wav.stat().st_size == 0:
            return []

        sr, data = wavfile.read(str(temp_wav))
        if len(data) == 0:
            return []

        block_size = sr
        num_blocks = len(data) // block_size
        if num_blocks < 2:
            return []

        rms_list = []
        for i in range(num_blocks):
            block = data[i * block_size : (i + 1) * block_size].astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(block ** 2)))
            rms_list.append(rms)

        rms_arr = np.array(rms_list, dtype=np.float32)
        half_win = max(3, min(window_sec, len(rms_arr)))
        rolling_avg = uniform_filter1d(rms_arr, size=half_win, mode="nearest")

        eps = 1e-4
        multipliers = rms_arr / (rolling_avg + eps)

        raw_spikes = []
        for sec_idx, (r, m) in enumerate(zip(rms_arr, multipliers)):
            if m >= min_multiplier and r > 0.02:
                raw_spikes.append({
                    "timestamp": float(sec_idx),
                    "multiplier": round(float(m), 2),
                    "rms": round(float(r), 3)
                })

        clustered_spikes = []
        if raw_spikes:
            curr_cluster = [raw_spikes[0]]
            for sp in raw_spikes[1:]:
                if sp["timestamp"] - curr_cluster[-1]["timestamp"] <= 3.0:
                    curr_cluster.append(sp)
                else:
                    best = max(curr_cluster, key=lambda x: x["multiplier"])
                    clustered_spikes.append(best)
                    curr_cluster = [sp]
            if curr_cluster:
                best = max(curr_cluster, key=lambda x: x["multiplier"])
                clustered_spikes.append(best)

        print(f"[+] Audio Spike Detection: Found {len(clustered_spikes)} RMS volume energy spikes (> {min_multiplier}x baseline).")
        return clustered_spikes
    except Exception as e:
        print(f"[!] Warning: Audio spike detection error: {e}")
        return []
    finally:
        if temp_wav.exists():
            try:
                temp_wav.unlink()
            except Exception:
                pass


def detect_chat_spikes(url: str, work_dir: Path) -> list[dict]:
    """Download and analyze live chat replay JSON for message-rate surges."""
    if not url or ("youtube.com" not in url and "youtu.be" not in url):
        return []

    print("[*] Checking for YouTube live chat replay...")
    chat_prefix = work_dir / f"chat_{int(time.time())}"
    chat_cmd = [
        sys.executable, "-m", "yt_dlp",
        "--skip-download",
        "--write-subs",
        "--sub-langs", "live_chat",
        "-o", str(chat_prefix),
        url
    ]
    try:
        subprocess.run(chat_cmd, capture_output=True, text=True, timeout=30)
    except Exception:
        return []

    chat_files = list(work_dir.glob(f"{chat_prefix.name}*.live_chat.json"))
    if not chat_files:
        return []

    chat_json_path = chat_files[0]
    timestamps = []
    try:
        with open(chat_json_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    replay_action = data.get("replayChatItemAction", {})
                    offset_msec = replay_action.get("videoOffsetTimeMsec")
                    if offset_msec is not None:
                        timestamps.append(float(offset_msec) / 1000.0)
                except Exception:
                    continue
    except Exception:
        return []
    finally:
        for cf in chat_files:
            try:
                cf.unlink()
            except Exception:
                pass

    if not timestamps:
        return []

    timestamps.sort()
    bin_size = 5.0
    num_bins = int(math.ceil(timestamps[-1] / bin_size)) + 1
    counts = [0] * num_bins
    for t in timestamps:
        b_idx = int(t // bin_size)
        if 0 <= b_idx < num_bins:
            counts[b_idx] += 1

    counts_arr = np.array(counts, dtype=np.float32)
    rolling_avg = uniform_filter1d(counts_arr, size=12, mode="nearest")
    multipliers = counts_arr / (rolling_avg + 1e-4)

    chat_spikes = []
    for b_idx, (cnt, mult) in enumerate(zip(counts_arr, multipliers)):
        if mult >= 2.5 and cnt >= 5:
            chat_spikes.append({
                "timestamp": float(b_idx * bin_size),
                "count_5s": int(cnt),
                "multiplier": round(float(mult), 2)
            })

    clustered = []
    if chat_spikes:
        curr = [chat_spikes[0]]
        for cs in chat_spikes[1:]:
            if cs["timestamp"] - curr[-1]["timestamp"] <= 10.0:
                curr.append(cs)
            else:
                clustered.append(max(curr, key=lambda x: x["count_5s"]))
                curr = [cs]
        if curr:
            clustered.append(max(curr, key=lambda x: x["count_5s"]))

    print(f"[+] Detected {len(clustered)} high-velocity live chat spikes!")
    return clustered


def split_transcript_into_chunks(transcript_data: list, work_dir: Path, audio_spikes: list = None, chat_spikes: list = None, chunk_duration_sec: int = 1200) -> list[Path]:
    """Split transcript into ~20-minute chunks with embedded spike markers."""
    for old_chunk in work_dir.glob("chunk_*.txt"):
        try:
            old_chunk.unlink()
        except Exception:
            pass

    if not transcript_data:
        return []

    max_end = max(float(s.get("end", 0.0)) for s in transcript_data)
    num_chunks = max(1, math.ceil(max_end / chunk_duration_sec))
    chunk_files = []

    a_spikes = sorted(audio_spikes or [], key=lambda x: x.get("timestamp", 0.0))
    c_spikes = sorted(chat_spikes or [], key=lambda x: x.get("timestamp", 0.0))

    for c_idx in range(num_chunks):
        c_start = c_idx * chunk_duration_sec
        c_end = (c_idx + 1) * chunk_duration_sec
        chunk_lines = [
            f"=== 20-MINUTE TRANSCRIPT CHUNK {c_idx+1:02d} / {num_chunks:02d} ===",
            f"=== Window: {c_start//60:02.0f}:00 - {c_end//60:02.0f}:00 ({c_start:.1f}s - {c_end:.1f}s) ===",
            ""
        ]

        # Insert relevant audio and chat spikes
        relevant_a = [s for s in a_spikes if c_start <= s.get("timestamp", 0.0) < c_end]
        if relevant_a:
            chunk_lines.append("--- AUDIO ENERGY SPIKES IN THIS WINDOW (Volume surges > 2.5x baseline) ---")
            for sp in relevant_a:
                t = sp.get("timestamp", 0.0)
                m = sp.get("multiplier", 0.0)
                chunk_lines.append(f"[AUDIO_SPIKE] {t//60:02.0f}:{t%60:05.2f} ({t:.2f}s) -> {m:.1f}x baseline volume")
            chunk_lines.append("")

        relevant_c = [s for s in c_spikes if c_start <= s.get("timestamp", 0.0) < c_end]
        if relevant_c:
            chunk_lines.append("--- LIVE CHAT SPIKES IN THIS WINDOW ---")
            for sp in relevant_c:
                t = sp.get("timestamp", 0.0)
                cnt = sp.get("count_5s", 0)
                chunk_lines.append(f"[CHAT_SPIKE] {t//60:02.0f}:{t%60:05.2f} ({t:.2f}s) -> {cnt} msgs/5s")
            chunk_lines.append("")

        chunk_lines.append("--- DIALOGUE TIMESTAMPS ---")
        for seg in transcript_data:
            s_start = float(seg.get("start", 0.0))
            if c_start <= s_start < c_end:
                mins = int(s_start // 60)
                secs = s_start % 60
                text = str(seg.get("text", "")).strip()
                chunk_lines.append(f"[{mins:02d}:{secs:05.2f}] {text}")

        chunk_file = work_dir / f"chunk_{c_idx+1:02d}.txt"
        with open(chunk_file, "w", encoding="utf-8") as f:
            f.write("\n".join(chunk_lines))
        chunk_files.append(chunk_file)

    return chunk_files


def transcribe_video_source(source_path: Path, hw_profile: dict = None) -> tuple[list, list]:
    """
    Run faster-whisper on source_path with word timestamps, Silero VAD,
    and Hinglish/multilingual slang prompts.
    Returns: (transcription_segments_list, transcript_lines_list)
    """
    hw = hw_profile or get_hardware_profile()
    w_model = hw.get("whisper_model", "small")
    c_type = hw.get("compute_type", "int8_float16")
    w_dev = hw.get("device", "cuda")
    w_beam = hw.get("beam_size", 1)
    cpu_threads = hw.get("cpu_threads", 4)

    if w_dev == "cpu":
        model = faster_whisper.WhisperModel(
            w_model,
            device="cpu",
            compute_type=c_type,
            cpu_threads=cpu_threads
        )
    else:
        model = faster_whisper.WhisperModel(
            w_model,
            device="cuda",
            compute_type=c_type
        )

    init_prompt = DEFAULT_HINGLISH_PROMPT if hw.get("language_mode", "hinglish") in ("hinglish", "auto") else None
    segments, info = model.transcribe(
        str(source_path),
        word_timestamps=True,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
        beam_size=w_beam,
        initial_prompt=init_prompt
    )

    transcript_data = []
    txt_lines = []

    for seg in segments:
        words = []
        if seg.words:
            for w in seg.words:
                words.append({
                    "word": w.word.strip(),
                    "start": round(w.start, 3),
                    "end": round(w.end, 3),
                    "probability": round(w.probability, 3)
                })
        seg_item = {
            "id": seg.id,
            "start": round(seg.start, 3),
            "end": round(seg.end, 3),
            "text": seg.text.strip(),
            "words": words
        }
        transcript_data.append(seg_item)
        mins = int(seg.start // 60)
        secs = seg.start % 60
        txt_lines.append(f"[{mins:02d}:{secs:05.2f}] {seg.text.strip()}")

    del model
    release_vram()
    return transcript_data, txt_lines
