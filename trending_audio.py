"""
Thin root forwarder for core.trending_audio.
"""
from core.trending_audio import *

if __name__ == "__main__":
    import sys
    cmd = sys.argv[1].lower() if len(sys.argv) > 1 else "sync"
    if cmd in ("sync", "sync-audio"):
        t_url = sys.argv[2] if len(sys.argv) > 2 else None
        sync_trending_audio(target_url=t_url)
    elif cmd in ("list", "manifest"):
        manifest = load_tracks_manifest()
        print(f"[*] Found {len(manifest)} tracks in gaming audio manifest:")
        for t in manifest:
            print(f"  - '{t['title']}' by {t['artist']} ({t['duration']}s) [{t['file']}]")
    else:
        print("Usage: python trending_audio.py [sync|list]")
