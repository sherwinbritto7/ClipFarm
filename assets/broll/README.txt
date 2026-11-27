# Keyword B-Roll & Reaction Overlays

Drop short `.mp4`, `.gif`, or `.mov` reaction or context clips here named by keyword (e.g., `money.mp4`, `chart.mp4`, `mindblown.mp4`, `crying.mp4`, `shocked.mp4`).

### How to use in work/clips.json:
Add an optional `"broll_overlays"` array to any clip entry:

```json
[
  {
    "id": 1,
    "slug": "sample_clip",
    "start_sec": 12.4,
    "end_sec": 38.0,
    "virality_score": 9.2,
    "caption_title": "Viral title #shorts #reels",
    "broll_overlays": [
      {"file": "money.mp4", "start_offset": 8.2, "duration": 2.0}
    ]
  }
]
```

When rendering, if the file exists in `assets/broll/`, it will be cleanly scaled to 820px width and centered in the upper-middle frame during that exact time window.
