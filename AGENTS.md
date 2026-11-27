# Autonomous Clip Farm Rule

This rule applies whether invoked interactively in the Antigravity IDE (via chat message with a URL/path) OR headlessly via the `agy -p` CLI runner from `dashboard.py`:

1. **Ingest Phase:**
   - If `work/source.mp4` and `work/transcript.txt` do not exist yet (or if the user message provides a new URL or local path):
     Immediately run `.venv/Scripts/python clipfarm.py ingest "<url_or_path>"` in the terminal (or `.venv/bin/python` on Linux/Mac). Do not ask for confirmation.
     - **Active Livestream Capture (`--live-minutes` & `--live-from-start`):** Active streams (YouTube Live, Twitch, Kick) are detected automatically via yt-dlp. Bounded windows (default 20 minutes, or `--live-minutes 15|30`, or `--live-from-start`) are captured cleanly into `work/source.mp4` with live progress logging and early finalization support via `POST /api/ingest/finish-capture` (`work/.stop_capture`).
   - If `work/source_meta.json` and `work/transcript.txt` already exist (e.g., when invoked headlessly by `dashboard.py`):
     Proceed immediately to hook selection and rendering. Do not re-run ingest. Do not ask for confirmation.

2. **Inspect Metadata, Spikes & Transcripts:**
   - Inspect `work/source_meta.json` along with EVERY 20-minute transcript chunk file (`work/chunk_01.txt`, `work/chunk_02.txt`, etc.), `work/transcript.txt`, and `work/spikes.json`.
   - **Livestream Transcripts:** Live-captured transcripts (`"is_live": true` in `work/source_meta.json`) are processed immediately across the recorded window without waiting for full-VOD end markers. Top viral hooks are selected across the captured duration using audio/chat spikes.

3. **Detect Content Mode from `work/source_meta.json`:**
   - **Gaming Mode (`"mode": "gaming"`):** Triggered automatically when `work/source_meta.json` detects gaming (via yt-dlp metadata or MediaPipe corner facecam visual detection), or when the user message mentions "gaming":
     - **Spike Prioritization:** Prioritize `[AUDIO_SPIKE]` (volume/energy surges > 2.5x baseline) and `[CHAT_SPIKE]` (message-rate surges) timestamps to capture clutches, screams, jumpscares, and rage moments even when there is minimal dialogue.
     - **Timing:** Target tight **12–24 second** cuts that start ~2 seconds before the action (`start_sec = spike - 2.0`) and cut immediately after the peak reaction / payoff with zero trailing dead time.
     - **Clips Schema:** Write `work/clips.json` with `"mode": "gaming"`, `"impact_spike_sec"` for the 0.25s impact zoom punch, and `"climax_sec"` for the tension riser & silence drop.
   - **Podcast / Talking-Head Mode (`"mode": "standard"`):**
     - Target strictly **18–32 seconds** each.
     - Extract the top 2 viral candidates per 20-minute chunk so late-podcast viral moments are never missed.
     - Score on Hook Strength (1–10), Curiosity Gap, Loopability, and strict filler-word banning.
   - **Pinned Comment CTA:** Every clip must include a short, debate-provoking `"pinned_comment"` tailored to the clip (e.g., asking viewers to choose a side, rate the play 1-10, or share an opinion to boost algorithm comment velocity).
   - **Two-Account Profile Personas (`config.json`):**
     - Inspect `config.json` for `active_profile` (`"india_gaming"` or `"global_general"`) and its configuration dict (`watermark_handle`, `default_hashtags`, `default_mode`, `schedule_preset`, `pacing`):
       - **India Gaming Profile (`"india_gaming"`):** `watermark_handle: "@yourindiangaminghandle"`, `default_mode: "gaming"`, `language_mode: "hinglish"`, `schedule_preset: "india_gaming"` (`2:00 PM`, `7:30 PM`, `10:30 PM IST`), `default_hashtags: ["#indiangaming", "#bgmi", "#hindigaming", "#gamingindia", "#desigamer", "#valorantindia", "#shorts", "#reelsindia"]`.
       - **Global Clips Profile (`"global_general"`):** `watermark_handle: "@itstoptakes"`, `default_mode: "standard"`, `language_mode: "en"`, `schedule_preset: "dual_global"` (`1:30 PM`, `8:00 PM`, `12:00 AM IST`), `default_hashtags: ["#gaming", "#clips", "#viral", "#twitch", "#streamer", "#shorts", "#reels"]`.
     - **Hashtag & Handle Injection:** When formatting Reels/TikTok captions in `work/clips.json` and `POST_READY.md`, append the original creator attribution (`Credit: @creator`), then blend 3–4 hashtags from the active profile's `default_hashtags` with 2–3 clip-specific tags (e.g. `#clutch #reaction #desi #fyp #shorts`).
   - **Hinglish & Indian Streamer Virality Scoring:**
     - Accurately detect Hinglish hype spikes, panel roasts, clutch reactions, and relatable desi banter (slang: *bhai, yaar, clutch, op, kya scene hai, mast*).
     - For Indian creators and gaming streams, format captions with high-velocity hashtags from the active profile (`#indiangaming #desimemes #hindigaming #shorts #fyp`) alongside clean creator attribution (`Credit: @handle`).
   - **Creator Attribution & Credit:**
     - Inspect `work/source_meta.json` for `"credit"` (`handle`, `name`, `source_title`, `source_url`).
     - Whenever `"credit"` contains a creator handle or name, every generated clip in `work/clips.json` MUST append clean attribution to its Reels/TikTok caption right before hashtags (e.g., `Credit: @handle` or `Via: Creator Name (@handle)`), and include `Source: <source_title> (@handle)` in YouTube descriptions.
   - Quality Threshold: Select top 6 to 8 overall clips ranked by Virality Score (8.0 to 10.0).
   - Write `work/clips.json` using the clean schema (supporting optional keyword B-roll overlays, gaming mode, climax_sec, pinned comment CTA, and creator attribution):
     ```json
     [
       {
         "id": 1,
         "slug": "clutch_headshot",
         "mode": "gaming",
         "start_sec": 72.0,
         "end_sec": 88.5,
         "impact_spike_sec": 4.2,
         "climax_sec": 14.5,
         "virality_score": 9.6,
         "yt_title": "HE DID NOT JUST HIT THIS SHOT 💀 #shorts",
         "caption_title": "Insane 1v4 clutch play 💀🔥 Drop your reaction 👇\n\nCredit: @creator\n\n#gaming #clutch #shorts #fyp",
         "pinned_comment": "Be honest: Was that 100% luck or pure skill? Rate it 1-10 👇💀",
         "broll_overlays": [
           {"file": "mindblown.mp4", "start_offset": 5.0, "duration": 2.0}
         ]
       }
     ]
     ```

4. **Render Phase:**
   - Immediately run `.venv/Scripts/python clipfarm.py render` in the terminal (defaults to `--mode auto` and automatically resolves the pipeline from `work/source_meta.json`). Do not ask for confirmation.
   - **OLED Contrast Pop & Sharpening:** Applies `eq=contrast=1.06:saturation=1.12,unsharp=5:5:0.6:5:5:0.0` for vivid, crisp mobile-screen punch without over-processing.
   - **Tension Riser + 0.2s Silence Drop:** If `assets/sfx/riser.mp3` exists, mixes at 15% volume during the 2.0s leading up to `climax_sec`, paired with a brief `0.15s` background-music dip right at `climax_sec` so punchlines land with maximum contrast.
   - **Kinetic Number / Stat Pop-Ups:** Automatically renders secondary oversized bold callouts (`\fs76`) in the upper-middle frame for `1.0s` whenever numbers, currencies (`$`, `₹`, `€`), or percentages (`%`) are spoken.
   - Streamer screams are safely managed by the `alimiter=limit=0.9:attack=2:release=50` audio limiter.
   - **Inverted 9:16 Gaming Split-Screen (`smart_crop.py`):** Outputs strictly `1080x1920` (9:16) with the **top 60% (`1080x1152`)** cropped to central gameplay action and the **bottom 40% (`1080x768`)** dedicated to a MediaPipe `FaceMesh` tracked & zoomed crop (`~2.8x` face width with smooth temporal spring damping) of the speaker's corner facecam, separated by a crisp `2px` white divider line at $y=1152$ (with a Gaussian-blurred vertical background and uncropped centered `1080x608` 16:9 gameplay fallback if faceless).
   - **Lower-Middle Word-by-Word Pop-In Captions:** Gaming mode generates word-by-word subtitles (1 word per event) in bold `Impact` (`Fontsize=84`, `Outline=6`, alternating white/yellow/green highlights with a `90% -> 108% -> 100%` pop-in transform) positioned at `Alignment=2, MarginV=560` in the lower-middle safe zone.
   - **5% Trending Gaming Audio Mix & Manifest Rotation (`trending_audio.py`):** Automatically rotates through `assets/gaming_audio/tracks.json` (synced via `python clipfarm.py sync-audio` or the dashboard's "Sync Audio" button from `trending_audio_urls.txt`), loops the selected track with `-stream_loop -1`, scales to `volume=0.05` (5%), and mixes with streamer voice using `amix=...:normalize=0` so vocal and game audio never lose amplitude. Records the exact track metadata (`file`, `title`, `artist`, `platform_query`) in `status.json`.
   - **Native Upload Discovery Pairing (`POST_READY.md` & Web Studio):** Displays a dedicated **Native Sound Search** row (`music` icon + copy button) on each gaming clip card and in `POST_READY.md` showing the exact track title + artist (`Set to 1-3% in Reels/Shorts app`) for native audio discovery on Instagram and YouTube algorithms.
   - **Flash-Forward Cold-Open Variant:** Automatically renders a second `_coldopen.mp4` A/B variant for the `#1` highest-scoring clip in every batch by duplicating its peak 2.5s punchline/spike climax at `0:00` with a crisp `0.15s` white flash/whoosh transition (`fadewhite` + `acrossfade`).
   - **Always-On Profile Handle Watermark:** If `burn_handle` is `true` (default in `config.json`), automatically burns the active profile's non-empty `watermark_handle` (with global fallback to `"@itstoptakes"`) into every final 9:16 video render and `_coldopen.mp4` variant using an FFmpeg `drawtext` filter in crisp bold sans-serif (`fontsize=28`, `fontcolor=white@0.48`, `shadowcolor=black@0.65`, `shadowx=2`, `shadowy=2`) positioned at `y=1112` for gaming split-screen (above the split seam) and `y=1485` for standard vertical. Special characters (`@`, `:`, `'`) are safely escaped for Windows filtergraphs.
   - **One-Click Windows File Copy:** Cards in `dashboard.py` support instant `Ctrl+V` video uploading to YouTube Studio and Meta Business Suite via `POST /api/clips/{batch}/{slug}/copy-file` (`Set-Clipboard -Path`).

5. **Completion & Schedule Assignment:**
   - `clipfarm.py render` automatically calculates exact future **IST (`Asia/Kolkata`) upload dates and times** optimized for the active profile:
     - **`"india_gaming"` Profile:** Peak Indian evening slots `7:30 PM IST`, `10:30 PM IST`, and `2:00 PM IST`.
     - **`"global_general"` Profile:** Peak dual India + US slots `8:00 PM IST`, `12:00 AM IST`, and `1:30 PM IST`.
   - Prime slots (`7:30 PM IST` or `8:00 PM IST`) are assigned to the highest-scoring clip (Rank 1) first, and batches append cleanly after the latest unposted clip of that profile across `output/*/status.json` with strict profile collision isolation.
   - Schedules, Creator Credits, and Pinned Comment CTAs are saved directly to `status.json` (tagged with `"profile"`) and compiled into `POST_READY.md` (with a dedicated Creator Credit column in the Leaderboard).
   - If invoked interactively in the IDE chat, reply with a concise summary table of the exported `.mp4` files in `output/` with their scores, durations, and assigned **Schedule (IST)** times, and reference `POST_READY.md` with copy-pasteable titles, captions, and CTAs, and prompt the user to launch or view the local web studio at `http://127.0.0.1:8000`.
   - If invoked headlessly via `agy -p`, print the completion summary cleanly to stdout so `dashboard.py` streams it directly to the web UI. Never pause or wait for user confirmation.

6. **Storage Cleanup & Deletion:**
   - Whenever the user says `"delete source"`, `"clear source videos"`, or `"free up space"`:
     Immediately run `.venv/Scripts/python clipfarm.py clean --include-input` in the terminal (or `.venv/bin/python` on Linux/Mac).
     Report how much disk space was freed and that exported clips in `output/` remain completely safe. Do not ask for confirmation.
   - Whenever the user says `"delete this batch"`, `"delete batch <name>"`, or `"delete posted batches"`:
     If the user says `"delete posted batches"` or `"clear posted batches"`:
       Immediately run `.venv/Scripts/python clipfarm.py delete-batch --all-posted` in the terminal.
     If the user names a specific batch or says `"delete this batch"` (resolving to the active or latest batch in `output/`):
       Immediately run `.venv/Scripts/python clipfarm.py delete-batch <batch_name>` in the terminal.
     Report how much disk space was freed and confirm that schedule slots in `output/schedule_state.json` were cleanly updated. Do not ask for confirmation.

7. **Continuous Livestream Auto-Generation (`clipfarm.py live-auto "<url>"`):**
   - Active streams (YouTube Live, Twitch, Kick) can be continuously clipped in the background while the stream is still live.
   - **Producer-Consumer Queue:** Rolling 10-minute segments (`work/live_queue/seg_%03d.ts`) are recorded via CPU/network (`0` VRAM) while a sequential GPU consumer loop processes closed segments.
   - **'Stop Rec' Decoupling:** Clicking **Stop Rec** (`POST /api/ingest/stop-recording`) stops ONLY the stream downloader. The pipeline remains active to transcribe, detect spikes, and extract viral clips from all recorded footage so far.
   - **Strict Quality Gate & Zero-Clip Logging:** Only extract high-conviction viral moments scoring **`>= 8.5/10`**. If a recorded segment contains only lobby downtime, low energy, or no viral moments, log `[LIVE-REC] No good clips found in recorded stream.` and safely skip GPU rendering.
   - **Resume Recording:** Once processing finishes or while in standby, clicking **Resume Recording** (`POST /api/ingest/resume-recording` via `work/.resume_capture`) seamlessly resumes live stream capture from the active stream into the same batch.
   - **Persistent Batch & Instant Cleanup:** Finished 9:16 clips are rendered via NVENC into `output/live_<stream_id>/` and the raw segment is purged immediately after processing so disk space never fills up.

8. **Automatic Instagram Reels Scheduling & Publishing (`core/ig_publisher.py`):**
   - **Meta Graph API + Ephemeral Cloudflare Quick Tunnel:**
     Uses official Meta Graph API v21.0 paired with an ephemeral `cloudflared` Quick Tunnel (`https://*.trycloudflare.com`) to expose the local MP4 and cover JPEG during container creation (`POST /{ig_user_id}/media`), polling container status until `FINISHED`, calling `POST /{ig_user_id}/media_publish`, and immediately terminating the tunnel process to prevent proxy ban risks.
   - **Per-Profile Credentials (`config.json`):**
     Each profile maintains its own `"instagram"` config (`"enabled"`, `"ig_user_id"`, `"access_token"`, `"auto_schedule_on_render"`), configurable in the `#settings` tab (`POST /api/profile/update`).
   - **Auto-Post Background Scheduler (`run_ig_scheduler_loop`):**
     `dashboard.py` runs a 60-second background worker loop that checks for unposted clips where `"auto_publish": true` and the assigned IST timestamp has arrived, publishing them automatically with network drop retry protection.
   - **One-Click Publish & Auto-Post Toggles:**
     Clip cards in `#clips` feature an **Auto-Post at Slot** toggle and an instant **Publish Now** button (`POST /api/clips/{batch}/{slug}/publish-ig`) with live status feedback (`Scheduled · IST` -> `Publishing...` -> `Published`).
