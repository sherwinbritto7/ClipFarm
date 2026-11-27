"""
Captions Module: Advanced SubStation Alpha (.ass) subtitle generator.
Builds bold word-by-word pop-in subtitles in the lower-middle safe zone (MarginV=560)
for gaming, karaoke multi-word blocks for standard, and kinetic number callouts.
"""

import re
from pathlib import Path
from typing import List, Dict, Any, Tuple

from core.transcriber import transliterate_devanagari


def format_ass_time(seconds: float) -> str:
    """Format seconds into ASS timestamp H:MM:SS.cs"""
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    cs = int(round((seconds - int(seconds)) * 100))
    if cs == 100:
        s += 1
        cs = 0
    return f"{h:d}:{m:02d}:{s:02d}.{cs:02d}"


def snap_clip_boundaries(start_sec: float, end_sec: float, transcript_data: list) -> Tuple[float, float]:
    """
    Snaps rough start_sec and end_sec to exact word boundaries from transcript:
    - start_sec snaps to word.start - 0.08
    - end_sec snaps to word.end + 0.12
    Guarantees zero word clipping at boundaries.
    """
    all_words = []
    for seg in transcript_data:
        if "words" in seg and seg["words"]:
            for w in seg["words"]:
                all_words.append(w)
        elif "start" in seg and "end" in seg:
            all_words.append({"start": seg["start"], "end": seg["end"], "word": seg.get("text", "")})

    if not all_words:
        return start_sec, end_sec

    best_start = min(all_words, key=lambda w: abs(w["start"] - start_sec))
    for w in all_words:
        if w["start"] <= start_sec <= w["end"]:
            best_start = w
            break

    best_end = min(all_words, key=lambda w: abs(w["end"] - end_sec))
    for w in all_words:
        if w["start"] <= end_sec <= w["end"]:
            best_end = w
            break

    snapped_start = max(0.0, round(best_start["start"] - 0.08, 3))
    snapped_end = round(best_end["end"] + 0.12, 3)

    if snapped_end <= snapped_start:
        snapped_end = snapped_start + max(1.0, end_sec - start_sec)

    return snapped_start, snapped_end


def is_numeric_token(token: str) -> bool:
    """Detect if token represents numbers, currency, or percentages."""
    clean = token.strip(".,!?:;\"'()[]{}")
    has_digit = bool(re.search(r'\d', clean))
    has_symbol = bool(re.search(r'[\$€£¥₹%]', clean))
    return has_digit or has_symbol


def build_ass_subtitles(words: list, output_ass_path: Path, y_pos: int = 1050, watermark_handle: str = "", mode: str = "standard") -> Path:
    """
    Generate Advanced SubStation Alpha (.ass) file with:
    - Gaming Mode (mode == 'gaming'):
        * Lower-middle word-by-word pop-in captions (1 word per event)
        * Bold Impact font (Fontsize=84, Outline=6)
        * Alternating white/yellow/green highlights
        * 90% -> 108% -> 100% pop-in scale transform
        * Positioned at Alignment=2, MarginV=560 (lower-middle safe zone)
    - Standard Mode:
        * Center safe zone placement (pos(540, y_pos), an5)
        * 2-3 word blocks with pause splitting (>0.45s)
        * Active spoken word pop-in scale animation (112% -> 100%)
        * Kinetic number / stat pop-ups (\\fs76) in upper-middle frame
    """
    watermark_style = ""
    watermark_event = ""
    if watermark_handle:
        watermark_style = "Style: Watermark,Arial,34,&HC7FFFFFF,&HC7FFFFFF,&HC7000000,&H00000000,0,0,0,0,100,100,1,0,1,1,0,8,40,40,240,1\n"
        watermark_event = f"Dialogue: 0,0:00:00.00,9:59:59.00,Watermark,,0,0,0,,{{\\an8\\pos(540,240)\\alpha&HC7&}}{watermark_handle}\n"

    is_gaming = (mode.lower() == "gaming")

    if is_gaming:
        style_line = "Style: Gaming,Impact,84,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,6,2,2,40,40,560,1\n"
    else:
        style_line = "Style: Karaoke,Arial,68,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,4,2,5,40,40,0,1\n"

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style_line}{watermark_style}[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
{watermark_event}"""
    events = []

    if words:
        clean_words = []
        prev_end = 0.0
        for w in words:
            raw_text = str(w.get("word", "")).strip()
            if not raw_text:
                continue
            text = transliterate_devanagari(raw_text)
            if not text:
                continue
            start = max(prev_end, float(w.get("start", 0.0)))
            end = max(start + 0.15, float(w.get("end", start + 0.25)))
            prev_end = end
            clean_words.append({"word": text, "start": start, "end": end})

        if is_gaming:
            colors = ["&H00FFFFFF&", "&H0000FFFF&", "&H0000FF00&"]
            for idx, w_obj in enumerate(clean_words):
                w_start = w_obj["start"]
                w_end = clean_words[idx + 1]["start"] if (idx + 1 < len(clean_words)) else w_obj["end"]
                if w_end <= w_start:
                    w_end = w_start + 0.15

                w_text = w_obj["word"].strip().upper()
                is_num = is_numeric_token(w_text)
                color = "&H0000FF00&" if is_num else colors[idx % len(colors)]

                start_str = format_ass_time(w_start)
                end_str = format_ass_time(w_end)
                pop_tag = "{\\fscx90\\fscy90\\t(0,60,\\fscx108\\fscy108)\\t(60,120,\\fscx100\\fscy100)}"
                events.append(f"Dialogue: 0,{start_str},{end_str},Gaming,,0,0,560,,{pop_tag}{{\\c{color}}}{w_text}")
        else:
            chunks = []
            current_chunk = []
            for w in clean_words:
                if current_chunk:
                    pause = w["start"] - current_chunk[-1]["end"]
                    if len(current_chunk) >= 3 or pause > 0.45:
                        chunks.append(current_chunk)
                        current_chunk = []
                current_chunk.append(w)
            if current_chunk:
                chunks.append(current_chunk)

            for chunk in chunks:
                chunk_end = chunk[-1]["end"]
                for curr_idx, curr_w in enumerate(chunk):
                    w_start = curr_w["start"]
                    w_end = chunk[curr_idx + 1]["start"] if (curr_idx + 1 < len(chunk)) else chunk_end
                    if w_end <= w_start:
                        w_end = w_start + 0.15

                    line_parts = []
                    for w_i, w_obj in enumerate(chunk):
                        w_text = w_obj["word"].strip().upper()
                        is_num = is_numeric_token(w_text)

                        if w_i == curr_idx:
                            color = "&H0000FF00&" if is_num else "&H0000FFFF&"
                            pop = "{\\t(0,70,\\fscx112\\fscy112)\\t(70,140,\\fscx100\\fscy100)}"
                            line_parts.append(f"{pop}{{\\c{color}}}{w_text}{{\\rKaraoke}}")
                        else:
                            color = "&H0000FF00&" if is_num else "&H00FFFFFF&"
                            line_parts.append(f"{{\\c{color}}}{w_text}")

                    full_line = " ".join(line_parts)
                    start_str = format_ass_time(w_start)
                    end_str = format_ass_time(w_end)
                    pos_tag = f"{{\\an5\\pos(540,{y_pos})}}"
                    events.append(f"Dialogue: 0,{start_str},{end_str},Karaoke,,0,0,0,,{pos_tag}{full_line}")

            # Kinetic Number Pop-Ups
            callout_y = 720 if y_pos > 1200 else 660
            last_callout_end = -1.0
            for w_obj in clean_words:
                w_raw = w_obj["word"].strip()
                if is_numeric_token(w_raw):
                    c_start = float(w_obj["start"])
                    if c_start < last_callout_end:
                        continue
                    c_end = c_start + 1.0
                    last_callout_end = c_end

                    start_str = format_ass_time(c_start)
                    end_str = format_ass_time(c_end)
                    clean_stat = w_raw.strip(".,!?:;\"'()[]{}").upper()
                    events.append(
                        f"Dialogue: 1,{start_str},{end_str},Karaoke,,0,0,0,,{{\\an5\\pos(540,{callout_y})\\fs76\\c&H0000FF00&\\b1\\fscx90\\fscy90\\t(0,70,\\fscx112\\fscy112)\\t(70,140,\\fscx100\\fscy100)}}{clean_stat}"
                    )

    output_ass_path = Path(output_ass_path)
    output_ass_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_ass_path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events) + "\n")

    return output_ass_path
