"""
Thin root forwarder for core.smart_crop.
"""
from core.smart_crop import *

if __name__ == "__main__":
    import sys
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
