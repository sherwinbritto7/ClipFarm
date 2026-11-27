# ClipFarm — Autonomous Local GPU Short-Form Studio

ClipFarm is a local, GPU-accelerated creator studio (`http://127.0.0.1:8000`) that turns long-form videos, livestreams, and public Reels/Shorts into vertical `1080x1920` (9:16) clips with burned captions, smart face/gameplay framing, creator attribution, IST upload scheduling, and automated publishing to **Instagram Reels** and **YouTube Shorts**.

---

## 1. Key Features

### Ingestion & Transcription
- **VOD & Local File Ingest:** Accepts YouTube, Twitch, Kick, X, or local `.mp4` files via `yt-dlp` and FFmpeg.
- **Bounded & Continuous Livestream Capture:**
  - Bounded capture (`--live-minutes 15|20|30` or `--live-from-start`) with early finish support.
  - **Live-Auto Mode (`live-auto`):** Records rolling 10-minute segments while a stream is live, extracts high-conviction clips (`>= 8.5/10`), renders them on GPU, and deletes processed raw segments automatically. Supports **Stop Rec** and **Resume Recording**.
- **Whisper Transcription + Spike Detection:** Transcribes audio with `faster-whisper` (English & Hinglish support) and detects `[AUDIO_SPIKE]` and `[CHAT_SPIKE]` surges.
- **Checkpoint Resume (`resume`):** Resumes interrupted ingest jobs from `work/pipeline_state.json`.

### Smart Vertical Rendering (`1080x1920` NVENC)
- **NVIDIA GPU Encoding:** Uses `h264_nvenc` (with hardware auto-profiling and VRAM management) for fast local rendering at zero per-minute cloud cost.
- **Gaming Mode (60/40 Split-Screen):** Top 60% (`1080x1152`) central gameplay + bottom 40% (`1080x768`) MediaPipe `FaceMesh` tracked & zoomed facecam separated by a `2px` white divider (with centered 16:9 + Gaussian-blurred background fallback for faceless gameplay).
- **Podcast / Talking-Head Mode:** Active-speaker lip-motion tracking (Mouth Aspect Ratio variance) with smooth spring-damped panning and dead-zone stabilization.
- **Retention Polish:**
  - Word-by-word lower-middle pop-in `.ass` captions + oversized kinetic pop-ups for spoken numbers, currencies, and percentages.
  - OLED contrast/sharpening (`eq` + `unsharp`), `alimiter` scream protection, and broadcast loudness normalization (`loudnorm`).
  - Optional tension riser SFX + brief music dip at `climax_sec`.
  - **5% Trending Audio Mix:** Rotates tracks from `assets/gaming_audio/tracks.json` (synced from `trending_audio_urls.txt`) and displays **Native Sound Search** metadata for IG/YT discovery.
  - **Cold-Open A/B Variant:** Renders a `_coldopen.mp4` duplicate for the `#1` clip in each batch starting with its peak 2.5s climax.
  - **Watermark & Metadata Strip:** Burns your profile handle (`burn_handle`) and strips source metadata (`-map_metadata -1`).

### Reposts Studio (Instagram Reels & YouTube Shorts)
- **URL Staging:** Paste any public Instagram Reel or YouTube Shorts URL, download via `yt-dlp`, strip metadata, normalize loudness, and burn your handle at `bottom_safe`, `top_left`, or `top_right` with non-pinging creator credit.
- **Platform-Specific Metadata + Auto-Generation:**
  - Dedicated **Instagram Caption** field and separate **YouTube Title** + **YouTube Description** fields.
  - **IG → YT:** Pasting an Instagram Reel automatically generates a clean YouTube Title (`<=100` chars + `#shorts`) and Description.
  - **YT → IG:** Pasting a YouTube Short automatically generates an Instagram Caption.
- **Custom Cover Thumbnail:** Auto-extracts a peak-expression `1080x1920` frame or lets you upload a custom cover image.

### Scheduling, Profiles & Auto-Publishing
- **Two-Profile System (`config.json`):**
  - `india_gaming` (`7:30 PM`, `10:30 PM`, `2:00 PM IST`, Hinglish, Gaming mode).
  - `global_general` (`8:00 PM`, `12:00 AM`, `1:30 PM IST`, English, Standard mode).
- **Separate Platform Sections:** Every Clip and Repost card has dedicated **Instagram Reels** and **YouTube Shorts** boxes with independent **Schedule** and **Post Now** buttons.
- **Instagram Reels Auto-Publishing:** Uses Meta Graph API v21.0 + an ephemeral `cloudflared` Quick Tunnel (started only during upload and closed immediately after), with optional Playwright browser login fallback (`login_instagram.bat`) and configurable daily caps/cooldowns.
- **YouTube Shorts Auto-Publishing:** Built-in OAuth2 + Resumable Upload API integration for YouTube Shorts.
- **One-Click File Copy:** `Copy Video File (Ctrl+V)` puts the rendered `.mp4` directly onto the Windows clipboard for instant drag/paste into YouTube Studio or Meta Business Suite.

### Watchlist & Storage Management
- **Creator Watchlist (`watchlist.txt`):** Tracks YouTube channels and checks for new uploads (manual or 6-hour auto-poll) with one-click Ingest.
- **Storage Manager:** Clean raw `work/source.*` files, browser caches, or posted batches while updating `output/schedule_state.json`.

---

## 2. Requirements & Installation

### System Prerequisites
- **OS:** Windows 10 / 11 (64-bit)
- **GPU:** NVIDIA GPU with CUDA & NVENC support (4GB+ VRAM recommended, e.g., GTX 1650 or newer)
- **Python:** Python 3.10 – 3.12
- **Binaries:**
  - `ffmpeg.exe` and `ffprobe.exe` installed on system `PATH` (or placed in `bin/`)
  - `cloudflared.exe` on `PATH` or placed in `bin/` (install via `winget install Cloudflare.cloudflared`, used for Instagram Graph API ephemeral media URLs)

### Step-by-Step Installation
1. **Open a terminal in the project folder** (`c:\Users\sherw\Downloads\clipping`).
2. **Create and activate the virtual environment (`.venv`):**
   ```bat
   python -m venv .venv
   .venv\Scripts\activate
   ```
3. **Install Python dependencies from `requirements.txt`:**
   ```bat
   pip install -r requirements.txt
   ```
   *(This automatically pulls PyTorch with CUDA 12.1 support alongside FastAPI, Whisper, MediaPipe, OpenCV, Playwright, and `yt-dlp`.)*
4. **Install Playwright's Chromium browser** (used for optional Instagram web login/scheduling):
   ```bat
   .venv\Scripts\playwright install chromium
   ```
5. **Verify your installation:**
   ```bat
   .venv\Scripts\python test_pipeline.py
   ```

---

## 3. How to Use ClipFarm

### Launch the Web Studio
Double-click **`start_farm.bat`** (or run `.venv\Scripts\python dashboard.py`), then open:
- **`http://127.0.0.1:8000`**

### First-Time Setup (`Settings` Tab)
1. **Choose Active Profile:** Switch between **India Gaming** and **Global Clips** in the top header or Settings tab.
2. **Set Watermark & Language:** Enter your `@handle`, toggle **Burn: On**, choose **Hinglish / Auto** or **English Only**, and pick your IST pacing (`2 clips/day` or `3 clips/day`).
3. **Connect Instagram Reels (Recommended — Graph API):**
   - Enable **Instagram Reels Publishing**, paste your **IG Business / Creator User ID** and **Meta Graph Long-Lived Access Token**, and click **Save Profile Settings**.
   - *(Optional Fallback)* If you don't use the Graph API, run **`login_instagram.bat`** to sign into `instagram.com` in a persistent browser session.
4. **Connect YouTube Shorts:**
   - Upload/paste your Google OAuth `client_secrets.json` in Settings and authorize your channel.
5. **Sync Trending Audio (Optional):**
   - Add audio URLs to `trending_audio_urls.txt` and click **Sync Audio** in Settings (or run `.venv\Scripts\python clipfarm.py sync-audio`).

### Workflow A: Clip Long Videos & Livestreams
1. Open the **Ingest** tab.
2. Paste a YouTube / Twitch / Kick / X URL or local `.mp4` path.
3. Choose **Content Mode** (`Auto-Detect`, `Gaming`, or `Standard`) and **Capture Window** (`VOD (Full)` or a live window).
4. Click **Start Pipeline** and monitor progress in the Live Terminal.
5. Once rendered, switch to the **Clips** tab:
   - Preview clips, toggle **Safe Zones**, inspect **Creator Credit** & **Native Sound Search**, or copy files with **Copy Video File (Ctrl+V)**.
   - Use the **Instagram Reels** and **YouTube Shorts** panels on each clip card to **Schedule** or **Post Now**.

### Workflow B: Stage & Cross-Post Reels / Shorts
1. Open the **Reposts** tab.
2. Paste an Instagram Reel or YouTube Shorts link and click **Fetch Video**.
3. Review the auto-generated cross-platform metadata:
   - Edit **Instagram Caption** in the pink **Instagram Reels** panel.
   - Edit **YouTube Title** (`<=100` chars) and **YouTube Description** in the red **YouTube Shorts** panel.
4. Optionally upload a custom cover thumbnail, then click **Schedule** or **Post Now** per platform (or **Copy Video File (Ctrl+V)** for manual upload).

### Workflow C: Monitor Creators (`Watchlist` Tab)
1. Open the **Watchlist** tab, paste a YouTube channel URL (e.g., `https://www.youtube.com/@channel`), and click **Add Channel**.
2. Click **Check Channels** to scan for recent uploads and click **Ingest** on any upload to send it straight to the pipeline.

### Freeing Disk Space (`Settings` → `Storage Manager`)
- Click **Delete Source** in Settings (or run `.venv\Scripts\python clipfarm.py clean --include-input`) to remove raw downloaded source files while keeping all exported clips in `output/` safe.

---

## 4. CLI Reference (`clipfarm.py`)

You can also run all pipeline operations directly from the terminal:

```bat
:: Ingest a VOD or local file
.venv\Scripts\python clipfarm.py ingest "<url_or_path>" --mode auto

:: Bounded livestream capture (e.g., 20 minutes)
.venv\Scripts\python clipfarm.py ingest "<live_url>" --live-minutes 20

:: Continuous livestream auto-clipping
.venv\Scripts\python clipfarm.py live-auto "<live_url>" --mode gaming

:: Resume an interrupted job
.venv\Scripts\python clipfarm.py resume

:: Render clips from work/clips.json
.venv\Scripts\python clipfarm.py render --mode auto

:: Sync trending gaming background audio
.venv\Scripts\python clipfarm.py sync-audio

:: Open optional Instagram browser login
.venv\Scripts\python clipfarm.py login-ig

:: Delete raw source files / delete a batch
.venv\Scripts\python clipfarm.py clean --include-input
.venv\Scripts\python clipfarm.py delete-batch <batch_name>
.venv\Scripts\python clipfarm.py delete-batch --all-posted
```
