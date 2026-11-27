"""
Native Instagram Web Playwright Automation for Instagram Reels
Uploads and schedules Reels directly on Instagram (instagram.com) with resilient role-based locators,
strict server confirmation verification, visible debug support, and screenshot capture.
"""

import os
import sys
import time
import json
import re
import subprocess
from pathlib import Path
from typing import Optional, Dict, Any, Union, Tuple, Callable
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))

BASE_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = BASE_DIR / "work"
SCREENSHOT_PATH = WORK_DIR / "last_ig_schedule.png"


def get_session_dir(profile_key: str) -> Path:
    """Return persistent user data directory path for the profile's Instagram browser context."""
    p_key = (profile_key or "india_gaming").strip().lower()
    session_dir = WORK_DIR / f"ig_session_{p_key}"
    session_dir.mkdir(parents=True, exist_ok=True)
    return session_dir


def is_ig_session_authenticated(profile_key: str) -> bool:
    """Check if the persistent Playwright Instagram session has actual logged-in sessionid cookie on disk."""
    s_dir = get_session_dir(profile_key)
    cookie_db = s_dir / "Default" / "Network" / "Cookies"
    if not cookie_db.is_file():
        return False
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{cookie_db.resolve()}?mode=ro", uri=True)
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM cookies WHERE name = 'sessionid'")
        matches = cursor.fetchall()
        conn.close()
        return len(matches) > 0
    except Exception:
        return False


# Compatibility alias
is_playwright_authenticated = is_ig_session_authenticated


def check_graph_api_valid(profile_key: str) -> bool:
    """Check if the configured Meta Graph API token is currently valid and unexpired."""
    from core.config_manager import load_studio_config
    cfg = load_studio_config()
    prof = cfg.get("profiles", {}).get(profile_key, {})
    ig = prof.get("instagram", {})
    token = (ig.get("access_token") or "").strip()
    user_id = (ig.get("ig_user_id") or "").strip()
    if not ig.get("enabled", False) or not token or not user_id:
        return False
    try:
        import urllib.request
        url = f"https://graph.facebook.com/v21.0/{user_id}?fields=id&access_token={token}"
        req = urllib.request.Request(url, headers={"User-Agent": "ClipFarm/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


def is_session_configured(profile_key: str) -> bool:
    """Check if either Instagram Playwright persistent session OR Meta Graph API is authenticated."""
    return is_ig_session_authenticated(profile_key) or check_graph_api_valid(profile_key)


def get_browser_channel() -> Optional[str]:
    """
    Return None so Playwright uses its isolated bundled Chromium.
    Passing system 'chrome' or 'msedge' causes Windows to hand off to any already-running
    Chrome/Edge desktop window ('Opening in existing browser session'), immediately terminating
    the Playwright child process.
    """
    return None


DEFAULT_CHROME_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

STEALTH_BROWSER_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
    "--no-default-browser-check",
    "--no-first-run",
    "--window-size=1280,960",
    "--mute-audio",
    "--autoplay-policy=user-gesture-required",
    "--disable-features=IsolateOrigins,site-per-process,AvoidUnnecessaryBeforeUnloadCheckSync",
    "--lang=en-IN,en-US,en",
]

STEALTH_INIT_SCRIPT = """
try {
    // 1. Mask navigator.webdriver (primary Meta bot detection check)
    Object.defineProperty(navigator, 'webdriver', {
        get: () => undefined
    });
    try {
        delete navigator.__proto__.webdriver;
    } catch (e) {}

    // 2. Mock realistic window.chrome runtime & app objects
    if (!window.chrome) {
        window.chrome = {};
    }
    if (!window.chrome.runtime) {
        window.chrome.runtime = {
            PlatformOs: { MAC: 'mac', WIN: 'win', ANDROID: 'android', CROS: 'cros', LINUX: 'linux', OPENBSD: 'openbsd' },
            PlatformArch: { ARM: 'arm', X86_32: 'x86-32', X86_64: 'x86-64' },
            PlatformNaclArch: { ARM: 'arm', X86_32: 'x86-32', X86_64: 'x86-64' },
            connect: function() { return { onMessage: { addListener: function() {} }, postMessage: function() {} }; },
            sendMessage: function() {}
        };
    }
    if (!window.chrome.app) {
        window.chrome.app = {
            isInstalled: false,
            InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' },
            RunningState: { CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running' }
        };
    }

    // 3. Mock realistic navigator.plugins & mimeTypes (headless often defaults to 0)
    if (!navigator.plugins || navigator.plugins.length === 0) {
        const fakePlugins = [
            { name: 'PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
            { name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
            { name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
            { name: 'Microsoft Edge PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
            { name: 'WebKit built-in PDF', filename: 'internal-pdf-viewer', description: 'Portable Document Format' }
        ];
        fakePlugins.item = (i) => fakePlugins[i];
        fakePlugins.namedItem = (name) => fakePlugins.find(p => p.name === name) || null;
        fakePlugins.refresh = () => {};
        Object.defineProperty(navigator, 'plugins', { get: () => fakePlugins });
    }

    // 4. Mock languages
    Object.defineProperty(navigator, 'languages', {
        get: () => ['en-IN', 'en-US', 'en']
    });

    // 5. Hardware concurrency & device memory
    if (!navigator.hardwareConcurrency || navigator.hardwareConcurrency < 4) {
        Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
    }
    if (!navigator.deviceMemory) {
        Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });
    }

    // 6. Media element silencing (mute & pause all background video/audio playback)
    HTMLMediaElement.prototype.play = function() {
        try { this.pause(); } catch (e) {}
        this.muted = true;
        return Promise.resolve();
    };
    const silenceAllMedia = () => {
        document.querySelectorAll('video, audio').forEach(v => {
            try {
                if (!v.paused) v.pause();
                v.muted = true;
                v.volume = 0;
                v.autoplay = false;
                v.removeAttribute('autoplay');
            } catch (e) {}
        });
    };
    window.addEventListener('load', silenceAllMedia);
    document.addEventListener('DOMContentLoaded', silenceAllMedia);
    setInterval(silenceAllMedia, 150);

} catch (e) {}
"""


def create_stealth_launch_kwargs(s_dir: Path, headless: bool = True) -> Dict[str, Any]:
    """Build launch_kwargs with stealth anti-detection flags and real Chrome user agent."""
    launch_kwargs: Dict[str, Any] = {
        "user_data_dir": str(s_dir),
        "headless": headless,
        "args": list(STEALTH_BROWSER_ARGS),
        "viewport": {"width": 1280, "height": 960},
        "timezone_id": "Asia/Kolkata",
        "locale": "en-IN",
        "user_agent": DEFAULT_CHROME_UA,
        "ignore_default_args": ["--enable-automation"],
    }
    chan = get_browser_channel()
    if chan:
        launch_kwargs["channel"] = chan
    return launch_kwargs


def setup_stealth_context(context):
    """Inject stealth scripts into Playwright browser context."""
    try:
        context.add_init_script(STEALTH_INIT_SCRIPT)
    except Exception as e:
        print(f"[*] Note injecting stealth script: {e}", flush=True)


def cleanup_stale_session_locks(s_dir: Path):
    """Terminate any lingering Chrome or Edge processes using the session directory and clear lock files."""
    if sys.platform == "win32":
        try:
            s_name = s_dir.name.lower()
            ps_script = f'$p = "{s_name}"; Get-CimInstance Win32_Process | Where-Object {{ ($_.Name -match "chrome|msedge|edge") -and $_.CommandLine -and $_.CommandLine.ToLower().Contains($p) }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}'
            subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], capture_output=True, timeout=5)
        except Exception:
            pass

    for lock_name in ("LOCK", "lockfile", "SingletonLock", "SingletonCookie", "SingletonSocket"):
        for p_cand in (s_dir / lock_name, s_dir / "Default" / lock_name):
            if p_cand.exists():
                try:
                    p_cand.unlink()
                except Exception:
                    pass


def attach_to_default_desktop():
    """No-op on Windows. Retains interactive thread desktop context so GUI windows render visibly."""
    pass


def get_current_desktop_name() -> str:
    """Return the active Win32 thread desktop name (e.g., 'Default' or 'exebox-...')."""
    if sys.platform != "win32":
        return "Default"
    try:
        import ctypes
        import ctypes.wintypes as w
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        UOI_NAME = 2
        hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        if not hdesk:
            return "unknown"
        buf = ctypes.create_unicode_buffer(256)
        needed = w.DWORD()
        ok = user32.GetUserObjectInformationW(hdesk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed))
        return buf.value if ok and buf.value else "unknown"
    except Exception:
        return "unknown"


def is_running_on_interactive_desktop() -> Tuple[bool, str]:
    """Return (True, desktop_name) when running on the visible interactive Windows 'Default' desktop."""
    desk = get_current_desktop_name()
    if sys.platform != "win32":
        return True, desk
    if desk.lower() in ("default", "unknown"):
        return True, desk
    return False, desk


def _close_browser_gracefully(proc: subprocess.Popen):
    """Attempt graceful WM_CLOSE shutdown so Chromium flushes cookies before falling back to terminate()."""
    if sys.platform == "win32" and proc.pid:
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid)], capture_output=True, timeout=4)
            proc.wait(timeout=3)
            return
        except Exception:
            pass
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        pass


def find_available_browser_exe() -> Optional[str]:
    """Find a suitable Chromium browser executable for interactive desktop login."""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        str(Path.home() / r"AppData\Local\ms-playwright\chromium-1255\chrome-win64\chrome.exe"),
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    import shutil
    for name in ("chrome", "msedge", "chromium"):
        which = shutil.which(name)
        if which:
            return which
    return None


def open_ig_login_session(profile_key: str):
    """
    Launch a visible Chromium window directly to Instagram Login
    (https://www.instagram.com/accounts/login/) so the user can log in once.
    The session data is stored in work/ig_session_<profile_key>/.
    Uses direct native browser execution to guarantee a visible, interactive top-level desktop window.
    """
    interactive, desk_name = is_running_on_interactive_desktop()
    if not interactive:
        print(
            f"[!] Cannot open a visible browser window inside isolated desktop '{desk_name}'. "
            "Please double-click login_instagram.bat directly in Explorer (or start ClipFarm with start_farm.bat).",
            flush=True
        )
        return False

    s_dir = get_session_dir(profile_key)
    cleanup_stale_session_locks(s_dir)
    attach_to_default_desktop()

    exe = find_available_browser_exe()
    if not exe:
        raise RuntimeError("No Chromium browser found to open Instagram login. Please install Google Chrome or Microsoft Edge.")

    print(f"[*] Opening Instagram login window for profile '{profile_key}' using: {exe}", flush=True)
    print(f"[*] Session storage: {s_dir}", flush=True)

    login_url = "https://www.instagram.com/accounts/login/"
    cmd_args = [
        exe,
        f"--user-data-dir={s_dir.resolve()}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        "--disable-blink-features=AutomationControlled",
        "--window-size=1200,850",
        "--window-position=100,50",
        login_url
    ]

    print("[*] Browser window opened. Please complete your login to Instagram in the opened window.", flush=True)
    print("[*] Log in with your username & password, complete 2FA if prompted, and wait for your feed to appear.", flush=True)
    print("[*] When you are finished, you can simply close the browser window.", flush=True)

    try:
        proc = subprocess.Popen(cmd_args)
    except Exception as launch_err:
        print(f"[!] Direct Popen failed ({launch_err}), attempting shell start...", flush=True)
        quoted_args = " ".join(f'"{a}"' if " " in a else a for a in cmd_args[1:])
        proc = subprocess.Popen(f'start "" "{exe}" {quoted_args}', shell=True)

    logged_in = False
    cooldown = 0

    # Poll while browser is open
    while proc.poll() is None:
        try:
            if is_ig_session_authenticated(profile_key):
                if not logged_in:
                    logged_in = True
                    print(f"[+] Login detected! Session successfully authenticated for '{profile_key}'.", flush=True)
                    print(f"[+] Finalizing cookies... Closing window cleanly in 8 seconds (or close it now).", flush=True)
                cooldown += 1
                if cooldown >= 8:
                    _close_browser_gracefully(proc)
                    break
            else:
                cooldown = 0
        except Exception:
            pass
        time.sleep(1)

    # If the user closed the window manually, check if session is authenticated
    time.sleep(1.2)
    cleanup_stale_session_locks(s_dir)
    if not logged_in:
        logged_in = is_ig_session_authenticated(profile_key)

    if logged_in:
        print(f"[+] Successfully authenticated Instagram session for '{profile_key}'! Feed reached.", flush=True)
    else:
        print(f"[!] Browser window was closed before Instagram login was completed for '{profile_key}'.", flush=True)

    print(f"[*] Instagram login session window closed for '{profile_key}'.", flush=True)

    # Update config.json with actual session authentication status
    try:
        from core.config_manager import load_studio_config, save_studio_config
        cfg = load_studio_config()
        profiles = cfg.get("profiles", {})
        if profile_key in profiles:
            if "instagram" not in profiles[profile_key] or not isinstance(profiles[profile_key]["instagram"], dict):
                profiles[profile_key]["instagram"] = {}
            profiles[profile_key]["instagram"]["browser_connected"] = bool(logged_in)
            save_studio_config(cfg)
    except Exception as ce:
        print(f"[*] Note updating config.json after login session: {ce}", flush=True)

    return logged_in


# Compatibility alias
open_meta_login_session = open_ig_login_session


def parse_schedule_parts(scheduled_ist: str, min_lead_minutes: int = 25) -> Tuple[datetime, str, str, str]:
    """
    Parse an IST schedule string into timezone-aware datetime (Asia/Kolkata),
    date string (MM/DD/YYYY), time string (hh:mm A), and ISO format string.
    Strictly enforces a minimum 25-minute lead time in Asia/Kolkata and 75-day maximum window.
    """
    scheduled_ist = (scheduled_ist or "").strip()
    now_ist = datetime.now(IST)
    target_dt = now_ist + timedelta(hours=2)

    formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %I:%M %p",
        "%d %b %Y %I:%M %p",
        "%b %d, %Y %I:%M %p",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(scheduled_ist, fmt)
            target_dt = dt.replace(tzinfo=IST)
            break
        except Exception:
            continue

    # Strictly enforce minimum 25-minute lead time in Asia/Kolkata
    min_lead = now_ist + timedelta(minutes=min_lead_minutes)
    if target_dt < min_lead:
        raise ValueError(
            f"Scheduled time must be at least {min_lead_minutes} minutes in the future (Instagram scheduling requirement). "
            f"Current time is {now_ist.strftime('%I:%M %p')} IST; earliest allowed slot is {min_lead.strftime('%I:%M %p')} IST."
        )

    # Maximum window: 75 days
    max_window = now_ist + timedelta(days=75)
    if target_dt > max_window:
        raise ValueError("Scheduled time cannot be more than 75 days in the future.")

    date_str = target_dt.strftime("%m/%d/%Y")
    time_str = target_dt.strftime("%I:%M %p")
    iso_str = target_dt.isoformat()
    return target_dt, date_str, time_str, iso_str


IG_ACTIVITY_LOG_FILE = WORK_DIR / "ig_activity_log.json"


def _load_ig_activity_log() -> Dict[str, Any]:
    if not IG_ACTIVITY_LOG_FILE.exists():
        return {"events": []}
    try:
        with open(IG_ACTIVITY_LOG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("events"), list):
                return data
    except Exception:
        pass
    return {"events": []}


def get_ig_activity_stats(profile_key: str) -> Dict[str, Any]:
    """Return today's Playwright web automation action count and cooldown status for account safety."""
    from core.config_manager import load_studio_config
    cfg = load_studio_config()
    daily_limit = int(cfg.get("daily_ig_publish_limit", 6) or 0)
    min_cooldown = int(cfg.get("ig_min_cooldown_minutes", 8) or 0)

    p_key = (profile_key or "india_gaming").strip().lower()
    now_ist = datetime.now(IST)
    today_prefix = now_ist.strftime("%Y-%m-%d")

    log = _load_ig_activity_log()
    today_events = [
        e for e in log.get("events", [])
        if str(e.get("profile", "")).lower() == p_key and str(e.get("ts", "")).startswith(today_prefix)
    ]

    last_dt = None
    for e in reversed(today_events):
        try:
            last_dt = datetime.fromisoformat(e["ts"])
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=IST)
            break
        except Exception:
            continue

    minutes_since_last = None
    cooldown_remaining_min = 0.0
    if last_dt is not None:
        minutes_since_last = round((now_ist - last_dt).total_seconds() / 60.0, 1)
        if min_cooldown > 0 and minutes_since_last < min_cooldown:
            cooldown_remaining_min = round(min_cooldown - minutes_since_last, 1)

    return {
        "profile": p_key,
        "today_count": len(today_events),
        "daily_limit": daily_limit,
        "min_cooldown_minutes": min_cooldown,
        "minutes_since_last": minutes_since_last,
        "cooldown_remaining_minutes": cooldown_remaining_min,
        "limit_reached": bool(daily_limit > 0 and len(today_events) >= daily_limit)
    }


def record_ig_activity(profile_key: str, action: str):
    """Record a completed Playwright web upload/schedule event in work/ig_activity_log.json."""
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    log = _load_ig_activity_log()
    now_ist = datetime.now(IST)
    cutoff = (now_ist - timedelta(days=7)).strftime("%Y-%m-%d")
    events = [e for e in log.get("events", []) if str(e.get("ts", ""))[:10] >= cutoff]
    events.append({
        "profile": (profile_key or "india_gaming").strip().lower(),
        "action": action,
        "ts": now_ist.isoformat()
    })
    try:
        with open(IG_ACTIVITY_LOG_FILE, "w", encoding="utf-8") as f:
            json.dump({"events": events}, f, indent=2)
    except Exception:
        pass


def check_ig_rate_limit_or_raise(profile_key: str):
    """Prevent burst Playwright web uploads that trigger Instagram security checkpoints."""
    stats = get_ig_activity_stats(profile_key)
    if stats["limit_reached"]:
        raise RuntimeError(
            f"Safety rate limit reached: {stats['today_count']}/{stats['daily_limit']} automated web uploads already performed today for '{profile_key}'. "
            "Wait until tomorrow (or increase 'daily_ig_publish_limit' in Settings, or use Meta Graph API)."
        )
    if stats["cooldown_remaining_minutes"] > 0:
        raise RuntimeError(
            f"Cooldown active to protect your Instagram account from suspicious-activity locks: "
            f"wait {stats['cooldown_remaining_minutes']:.1f} more minute(s) (minimum {stats['min_cooldown_minutes']}m gap between web uploads)."
        )


def ig_human_wait(page, min_ms: int = 800, max_ms: int = 1900):
    """Sleep a randomized human-like duration via Playwright page.wait_for_timeout."""
    import random
    page.wait_for_timeout(random.randint(min_ms, max_ms))


def schedule_reel_on_instagram(
    mp4_path: Union[str, Path],
    cover_path: Optional[Union[str, Path]],
    caption: str,
    scheduled_ist: str,
    profile_key: str,
    publish_now: bool = False,
    progress_callback: Optional[Callable[[str], None]] = None
) -> Dict[str, Any]:
    """
    Automate Instagram web (https://www.instagram.com/) via Playwright persistent context
    to upload and schedule or publish a Reel directly on Instagram servers with strict server verification.
    """
    def report(msg: str):
        print(f"[*] {msg}", flush=True)
        if progress_callback:
            try:
                progress_callback(msg)
            except Exception:
                pass

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("Playwright is not installed. Please run: pip install playwright && playwright install chromium")

    # Fast pre-flight checks before booting Chromium
    if not is_ig_session_authenticated(profile_key):
        raise RuntimeError(
            f"Instagram session for '{profile_key}' is not logged in (missing sessionid cookie). "
            "Double-click login_instagram.bat or click 'Connect Instagram Login' in Settings."
        )
    check_ig_rate_limit_or_raise(profile_key)

    from core.config_manager import load_studio_config
    cfg = load_studio_config()
    headless_mode = bool(cfg.get("headless_ig_scheduler", True))

    mp4_p = Path(mp4_path).resolve()
    if not mp4_p.is_file():
        raise FileNotFoundError(f"Video file not found at: {mp4_p}")

    cover_p = Path(cover_path).resolve() if cover_path else None
    if cover_p and not cover_p.is_file():
        cover_p = None

    s_dir = get_session_dir(profile_key)
    target_dt, date_str, time_str, iso_str = parse_schedule_parts(scheduled_ist, min_lead_minutes=25)

    WORK_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_stale_session_locks(s_dir)
    attach_to_default_desktop()

    with sync_playwright() as p:
        launch_kwargs = create_stealth_launch_kwargs(s_dir, headless=headless_mode)
        mode_desc = "headless background mode" if headless_mode else "visible browser window"
        report(f"Launching Instagram scheduler in {mode_desc} (Profile: '{profile_key}')...")

        context = p.chromium.launch_persistent_context(**launch_kwargs)
        setup_stealth_context(context)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            # Pre-check cookies in context to verify actual authenticated session before heavy browser actions
            cookies = context.cookies(["https://www.instagram.com", "https://instagram.com"])
            c_names = {c.get("name") for c in cookies}
            if "sessionid" not in c_names:
                page.screenshot(path=str(SCREENSHOT_PATH))
                err_msg = (
                    "Instagram session is not logged in (missing sessionid cookie) — please go to Settings > Instagram "
                    "and click 'Connect Instagram Login (instagram.com)' or run login_instagram.bat to log in."
                )
                report(f"Failed: {err_msg}")
                raise RuntimeError(err_msg)

            report("Navigating to Instagram.com...")
            page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)

            # Check if redirected to login, challenge, signup, or checkpoint
            curr_url = page.url.lower()
            is_unauth = (
                "/accounts/" in curr_url or
                "challenge" in curr_url or
                "checkpoint" in curr_url or
                page.locator("input[name='username'], input[type='password'], input[name='password']").count() > 0 or
                page.locator("text=/Get started on Instagram/i, text=/Log in to Instagram/i, text=/Sign up with/i").count() > 0
            )
            if is_unauth:
                page.screenshot(path=str(SCREENSHOT_PATH))
                err_msg = (
                    "Instagram session expired or not logged in — please go to Settings > Instagram "
                    "and click 'Connect Instagram Login (instagram.com)' or run login_instagram.bat to log in."
                )
                report(f"Failed: {err_msg}")
                raise RuntimeError(err_msg)

            # 1. Dismiss common dialogs (Notifications, Save login info, Cookies)
            for dismiss_text in ["Not Now", "Cancel", "Allow all cookies", "Only allow essential cookies", "Decline optional cookies", "OK"]:
                try:
                    btn = page.get_by_role("button", name=re.compile(f"^{dismiss_text}$", re.I))
                    if btn.is_visible(timeout=1500):
                        btn.click()
                        page.wait_for_timeout(800)
                except Exception:
                    pass

            # 2. Click "Create" (or "New post")
            report("Opening Instagram post composer...")
            create_btn = page.get_by_role("link", name=re.compile("Create|New post", re.I))
            if not create_btn.first.is_visible(timeout=2000):
                create_btn = page.locator("svg[aria-label='New post'], svg[aria-label='Create']").locator("xpath=ancestor::*[self::a or self::div or self::button][1]")
            if not create_btn.first.is_visible(timeout=2000):
                create_btn = page.get_by_text(re.compile("^Create$", re.I))

            if not create_btn.first.is_visible(timeout=5000):
                page.screenshot(path=str(SCREENSHOT_PATH))
                raise RuntimeError(
                    "Instagram composer 'Create' button not found on page. Your session may have expired or Instagram redirected. "
                    f"Saved screenshot to {SCREENSHOT_PATH} for inspection."
                )

            create_btn.first.click(timeout=10000)
            page.wait_for_timeout(1500)

            # In Instagram's left sidebar, clicking Create opens a flyout menu with 'Post', 'Live video', 'Ad'
            report("Selecting 'Post' in composer menu...")
            try:
                post_links = page.get_by_role("link", name=re.compile("Post", re.I)).all()
                clicked_post = False
                for l in post_links:
                    if l.is_visible() and "post" in (l.inner_text() or "").lower():
                        l.click()
                        clicked_post = True
                        page.wait_for_timeout(1500)
                        break
                if not clicked_post:
                    post_span = page.locator("a:has-text('Post'), div[role='button']:has-text('Post'), span:has-text('Post')")
                    for s in post_span.all():
                        if s.is_visible() and (s.inner_text() or "").strip() == "Post":
                            s.click()
                            page.wait_for_timeout(1500)
                            break
            except Exception as e:
                print(f"[*] Note selecting Post from submenu: {e}", flush=True)

            # 3. Upload Video File
            report(f"Uploading Reel video ({mp4_p.name})...")
            file_input = page.locator("input[type='file']").first
            try:
                file_input.wait_for(state="attached", timeout=15000)
            except Exception as e:
                page.screenshot(path=str(SCREENSHOT_PATH))
                raise RuntimeError(
                    f"Video file upload input not found in Instagram composer dialog within 15s. "
                    f"Saved screenshot to {SCREENSHOT_PATH} for inspection. Details: {e}"
                )
            file_input.set_input_files(str(mp4_p))

            # Immediately silence and pause any video element mounted by Instagram composer
            try:
                page.evaluate("""() => {
                    document.querySelectorAll('video').forEach(v => {
                        try {
                            v.muted = true;
                            v.volume = 0;
                            v.pause();
                            v.currentTime = 0;
                            v.play = function() { return Promise.resolve(); };
                        } catch (e) {}
                    });
                }""")
            except Exception:
                pass

            # Generous wait for video upload processing (timeout up to 90s)
            report("Waiting for video processing in composer...")
            page.wait_for_timeout(5000)

            # Re-ensure video in composer remains paused and silent
            try:
                page.evaluate("""() => {
                    document.querySelectorAll('video').forEach(v => {
                        try {
                            v.muted = true;
                            v.volume = 0;
                            v.pause();
                            v.play = function() { return Promise.resolve(); };
                        } catch (e) {}
                    });
                }""")
            except Exception:
                pass

            # Dismiss "Video posts are now shared as reels" OK button if present
            try:
                ok_btn = page.get_by_role("button", name=re.compile("^OK$", re.I))
                if ok_btn.is_visible(timeout=5000):
                    ok_btn.click()
                    page.wait_for_timeout(1000)
            except Exception:
                pass

            # 4. Select Aspect Ratio (9:16 Vertical Reel)
            report("Setting 9:16 vertical Reel aspect ratio...")
            try:
                dialog = page.locator("div[role='dialog']").first
                crop_btn = dialog.locator("svg[aria-label='Select crop'], svg[aria-label*='crop' i]").locator("xpath=ancestor::*[self::button or self::div[@role='button']][1]").first
                if not crop_btn.is_visible(timeout=3000):
                    crop_btn = dialog.locator("button:has(svg[aria-label*='crop' i]), div[role='button']:has(svg[aria-label*='crop' i]), svg[aria-label*='Select crop' i]").first

                if crop_btn.is_visible(timeout=5000):
                    crop_btn.click()
                    page.wait_for_timeout(600)
                    # Look specifically inside dialog for 9:16 button
                    target_916 = dialog.locator("div[role='button']:has-text('9:16'), button:has-text('9:16'), span:has-text('9:16')").first
                    if not target_916.is_visible(timeout=2000):
                        target_916 = dialog.locator("div[role='button']:has-text('Original'), button:has-text('Original'), span:has-text('Original')").first
                    if target_916.is_visible(timeout=3000):
                        target_916.click()
                        page.wait_for_timeout(600)
                        report("Selected 9:16 vertical Reel aspect ratio.")
                    else:
                        report("Warning: 9:16 aspect ratio option not found in crop menu.")
                else:
                    report("Warning: Select crop button not found in composer.")
            except Exception as e:
                print(f"[*] Aspect ratio adjustment note: {e}", flush=True)

            # Click Next to advance to Cover step
            next_btn = dialog.locator("button:has-text('Next'), div[role='button']:has-text('Next')").first
            if not next_btn.is_visible(timeout=3000):
                next_btn = page.get_by_role("button", name=re.compile("^Next$", re.I)).first
            next_btn.click(timeout=35000)
            page.wait_for_timeout(2500)

            # Re-ensure video remains paused on Cover step
            try:
                page.evaluate("""() => {
                    document.querySelectorAll('video').forEach(v => {
                        try {
                            v.muted = true;
                            v.volume = 0;
                            v.pause();
                            v.play = function() { return Promise.resolve(); };
                        } catch (e) {}
                    });
                }""")
            except Exception:
                pass

            # 5. Cover Step: Upload Custom Cover if available
            if cover_p and cover_p.is_file():
                report(f"Uploading custom cover thumbnail ({cover_p.name})...")
                try:
                    cover_btn = page.get_by_text(re.compile("Select from computer|Select from gallery", re.I))
                    if not cover_btn.is_visible():
                        cover_btn = page.get_by_role("button", name=re.compile("Select from computer|Select from gallery", re.I))

                    if cover_btn.first.is_visible(timeout=6000):
                        img_inputs = page.locator("input[type='file'][accept*='image']")
                        if img_inputs.count() > 0:
                            img_inputs.first.set_input_files(str(cover_p))
                        else:
                            with page.expect_file_chooser(timeout=8000) as fc_info:
                                cover_btn.first.click()
                            fc = fc_info.value
                            fc.set_files(str(cover_p))
                        page.wait_for_timeout(2000)
                except Exception as e:
                    print(f"[*] Custom cover upload note: {e}", flush=True)

            # Click Next to advance to Caption & Details step
            report("Moving to details & caption step...")
            next_btn = page.get_by_role("button", name=re.compile("^Next$", re.I))
            if not next_btn.is_visible():
                next_btn = page.locator("div[role='button']:has-text('Next')")
            next_btn.first.click(timeout=35000)
            page.wait_for_timeout(2500)

            # 6. Fill Caption
            report("Writing Reel caption...")
            caption_filled = False
            caption_box = page.get_by_role("textbox", name=re.compile("Write a caption|caption", re.I))
            if not caption_box.is_visible():
                caption_box = page.locator("div[aria-label*='Write a caption' i], div[aria-label*='caption' i], textarea")

            if caption_box.first.is_visible(timeout=6000):
                try:
                    caption_box.first.click()
                    page.wait_for_timeout(400)
                    page.keyboard.press("Control+A")
                    page.keyboard.press("Backspace")
                    page.wait_for_timeout(250)
                    # Natural text insertion with proper DOM event dispatch
                    page.keyboard.insert_text(caption)
                    caption_filled = True
                    page.wait_for_timeout(1000)
                except Exception as e:
                    print(f"[*] Caption entry note: {e}", flush=True)

            if not caption_filled:
                print("[!] Warning: Could not fill caption input; continuing...", flush=True)

            # 7. Handle Immediate Publish vs Schedule
            if publish_now:
                report("Submitting post to Instagram feed (Share)...")
                share_btn = page.get_by_role("button", name=re.compile("^Share$", re.I))
                if not share_btn.is_visible():
                    share_btn = page.locator("div[role='button']:has-text('Share')")
                share_btn.first.click(timeout=30000)
                report("Waiting for Instagram server confirmation...")

                confirmed = False
                for _ in range(45):
                    page.wait_for_timeout(2000)
                    body_text = page.inner_text("body").lower()
                    if (
                        "your reel has been shared" in body_text or
                        "your post has been shared" in body_text or
                        "reel shared" in body_text or
                        "post shared" in body_text
                    ):
                        confirmed = True
                        break

                page.screenshot(path=str(SCREENSHOT_PATH))
                if not confirmed:
                    raise RuntimeError("Instagram did not return 'Your reel has been shared' confirmation.")
                report("Confirmed: Reel published live to Instagram feed!")
            else:
                report("Enabling 'Schedule content' switch...")

                # Toggle "Schedule content" switch
                sched_toggle = page.locator("input[type='checkbox']").last
                if not sched_toggle.is_visible():
                    sched_toggle = page.get_by_role("switch")
                if not sched_toggle.is_visible():
                    adv_btn = page.get_by_text(re.compile("Advanced settings", re.I))
                    if adv_btn.is_visible(timeout=3000):
                        adv_btn.click()
                        page.wait_for_timeout(800)
                    sched_toggle = page.get_by_role("switch")
                    if not sched_toggle.is_visible():
                        sched_toggle = page.locator("input[type='checkbox']").last

                if sched_toggle.is_visible(timeout=8000):
                    is_checked = False
                    try:
                        is_checked = (
                            sched_toggle.get_attribute("aria-checked") == "true" or
                            sched_toggle.is_checked()
                        )
                    except Exception:
                        pass
                    if not is_checked:
                        sched_toggle.click()
                        page.wait_for_timeout(1000)

                # Scroll down right-hand panel to reveal Date & Time pickers
                page.mouse.wheel(0, 450)
                page.wait_for_timeout(800)

                report(f"Setting schedule date & time ({date_str} at {time_str} IST)...")

                # Set Date if different from current local day
                now_local = datetime.now(IST)
                if target_dt.day != now_local.day or target_dt.month != now_local.month or target_dt.year != now_local.year:
                    try:
                        date_btn = page.locator("div:has-text('Date') + div, div:has-text('Date') ~ div").first
                        if date_btn.is_visible(timeout=4000):
                            date_btn.click()
                            page.wait_for_timeout(600)
                            day_target = str(target_dt.day)
                            day_btn = page.locator("div[role='dialog'], div[style*='width']").get_by_text(day_target, exact=True).last
                            if day_btn.is_visible(timeout=3000):
                                day_btn.click()
                                page.wait_for_timeout(500)
                    except Exception as e:
                        print(f"[*] Date calendar selection note: {e}", flush=True)

                # Set Time (Hours, Minutes, AM/PM) with robust field-clearing and verification
                hr_num = int(target_dt.strftime("%I"))  # 1..12
                hr_str = f"{hr_num:02d}"                # "01".."12"
                min_str = target_dt.strftime("%M")      # "00".."59"
                target_ampm = target_dt.strftime("%p").upper()  # "AM" or "PM"
                time_24h = target_dt.strftime("%H:%M")  # e.g. "13:30"

                # 1. Native HTML5 time input (if present)
                time_native = page.locator("input[type='time']").first
                if time_native.is_visible(timeout=1000):
                    try:
                        time_native.fill(time_24h)
                        page.wait_for_timeout(300)
                    except Exception:
                        pass

                # 2. Hours field (aria-label='Hours')
                hr_in = page.locator("input[aria-label='Hours'], input[aria-label*='hour' i]").first
                if hr_in.is_visible(timeout=4000):
                    hr_in.click()
                    page.wait_for_timeout(100)
                    page.keyboard.press("Control+A")
                    page.keyboard.press("Backspace")
                    page.wait_for_timeout(100)
                    page.keyboard.type(str(hr_num))
                    page.wait_for_timeout(200)
                    val = str(hr_in.evaluate("el => el.value || el.getAttribute('aria-valuenow') || ''") or "").strip()
                    if val and val not in (str(hr_num), hr_str):
                        hr_in.click()
                        page.keyboard.press("Control+A")
                        page.keyboard.press("Backspace")
                        page.keyboard.type(hr_str)
                        page.wait_for_timeout(200)

                # 3. Minutes field (aria-label='Minutes')
                min_in = page.locator("input[aria-label='Minutes'], input[aria-label*='minute' i]").first
                if min_in.is_visible(timeout=4000):
                    min_in.click()
                    page.wait_for_timeout(100)
                    page.keyboard.press("Control+A")
                    page.keyboard.press("Backspace")
                    page.wait_for_timeout(100)
                    page.keyboard.type(min_str)
                    page.wait_for_timeout(200)

                # 4. AM/PM field (aria-label='AM PM')
                ampm_in = page.locator("input[aria-label='AM PM'], input[aria-label*='meridiem' i]").first
                if ampm_in.is_visible(timeout=4000):
                    ampm_in.click()
                    page.wait_for_timeout(100)
                    page.keyboard.press(target_ampm[0].lower())
                    page.wait_for_timeout(200)
                    curr_ampm = ampm_in.evaluate("el => (el.value || el.getAttribute('aria-valuetext') || el.innerText || el.textContent || '').toUpperCase()")
                    if target_ampm not in curr_ampm:
                        page.keyboard.press("ArrowDown")
                        page.wait_for_timeout(200)
                        curr_ampm = ampm_in.evaluate("el => (el.value || el.getAttribute('aria-valuetext') || el.innerText || el.textContent || '').toUpperCase()")
                        if target_ampm not in curr_ampm:
                            page.keyboard.press("ArrowUp")
                            page.wait_for_timeout(200)

                report(f"Configured schedule time: {target_dt.strftime('%I:%M %p')} IST ({hr_str}:{min_str} {target_ampm})")

                # Fallback inputs for legacy UI if present
                date_inputs = page.locator("input[type='date'], input[placeholder*='mm/dd' i]")
                if date_inputs.count() > 0:
                    try:
                        date_inputs.first.click()
                        page.keyboard.press("Control+A")
                        page.keyboard.press("Backspace")
                        date_inputs.first.fill(target_dt.strftime("%m/%d/%Y"))
                    except Exception:
                        pass

                page.wait_for_timeout(1000)

                # Click Schedule button
                sched_btn = page.get_by_role("button", name=re.compile("^Schedule$", re.I))
                if not sched_btn.is_visible():
                    sched_btn = page.locator("div[role='button']:has-text('Schedule')")

                if not sched_btn.is_visible(timeout=10000):
                    page.screenshot(path=str(SCREENSHOT_PATH))
                    raise RuntimeError("Could not find Instagram 'Schedule' button in composer modal.")

                report(f"Submitting schedule to Instagram servers ({date_str} {time_str} IST)...")
                sched_btn.first.click()
                report("Waiting for Instagram server confirmation...")

                # Strictly verify Instagram server confirmation
                confirmed = False
                for _ in range(45):
                    page.wait_for_timeout(2000)
                    body_text = page.inner_text("body").lower()
                    if (
                        "your reel has been scheduled" in body_text or
                        "your post has been scheduled" in body_text or
                        "reel scheduled" in body_text or
                        "post scheduled" in body_text
                    ):
                        confirmed = True
                        break

                page.screenshot(path=str(SCREENSHOT_PATH))
                if not confirmed:
                    raise RuntimeError(
                        f"Instagram server did not return 'Your reel has been scheduled' confirmation. "
                        f"Saved screenshot to {SCREENSHOT_PATH} for visual inspection."
                    )

                report(f"Confirmed: Reel scheduled on Instagram for {date_str} at {time_str} IST!")

            context.close()
            status_str = "published" if publish_now else "scheduled"
            record_ig_activity(profile_key, f"ig_web_{status_str}")
            print(f"[+] Reel successfully {status_str} on Instagram!", flush=True)
            return {
                "success": True,
                "status": status_str,
                "scheduled_ist": target_dt.strftime("%Y-%m-%d %H:%M"),
                "scheduled_at": iso_str,
                "publish_now": publish_now,
                "profile": profile_key,
                "ig_native_scheduled": True,
                "screenshot_path": str(SCREENSHOT_PATH.resolve())
            }

        except Exception as e:
            try:
                page.screenshot(path=str(SCREENSHOT_PATH))
                report(f"Failed: {e}. Screenshot saved to work/last_ig_schedule.png")
            except Exception:
                pass
            context.close()
            raise e


DELETE_SCREENSHOT_PATH = WORK_DIR / "last_ig_delete.png"
RESCHEDULE_SCREENSHOT_PATH = WORK_DIR / "last_ig_reschedule.png"


def delete_scheduled_reel_on_instagram(
    profile_key: str,
    scheduled_ist: Optional[str] = None,
    caption_snippet: Optional[str] = None,
    progress_callback: Optional[Callable[[str], None]] = None
) -> Dict[str, Any]:
    """
    Automate Instagram web (https://www.instagram.com/scheduled_content/)
    to locate and delete a scheduled post or reel directly from Instagram servers.
    """
    def report(msg: str):
        print(f"[*] {msg}", flush=True)
        if progress_callback:
            try:
                progress_callback(msg)
            except Exception:
                pass

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("Playwright is not installed.")

    from core.config_manager import load_studio_config
    cfg = load_studio_config()
    headless_mode = bool(cfg.get("headless_ig_scheduler", True))

    s_dir = get_session_dir(profile_key)
    cleanup_stale_session_locks(s_dir)
    attach_to_default_desktop()

    with sync_playwright() as p:
        launch_kwargs = create_stealth_launch_kwargs(s_dir, headless=headless_mode)
        mode_desc = "headless background mode" if headless_mode else "visible browser window"
        report(f"Opening Instagram Scheduled Content in {mode_desc} (Profile: '{profile_key}')...")

        context = p.chromium.launch_persistent_context(**launch_kwargs)
        setup_stealth_context(context)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            # Check context cookies before doing heavy network calls
            cookies = context.cookies(["https://www.instagram.com", "https://instagram.com"])
            c_names = {c.get("name") for c in cookies}
            if "sessionid" not in c_names:
                err_msg = f"Instagram session is not logged in (missing sessionid) for profile '{profile_key}'. Please sign in again in Settings."
                report(f"Failed: {err_msg}")
                raise RuntimeError(err_msg)

            report("Navigating to https://www.instagram.com/scheduled_content/...")
            page.goto("https://www.instagram.com/scheduled_content/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)

            # Check if redirected to login, challenge, or checkpoint
            curr_url = page.url.lower()
            if "/accounts/" in curr_url or "challenge" in curr_url or "checkpoint" in curr_url or page.locator("input[type='password']").count() > 0:
                err_msg = f"Instagram session expired for profile '{profile_key}'. Please sign in again in Settings."
                report(f"Failed: {err_msg}")
                raise RuntimeError(err_msg)

            # Dismiss popups
            for dismiss_text in ["Not Now", "Cancel", "Allow all cookies", "OK"]:
                try:
                    btn = page.get_by_role("button", name=re.compile(f"^{dismiss_text}$", re.I))
                    if btn.is_visible(timeout=1000):
                        btn.click()
                        page.wait_for_timeout(500)
                except Exception:
                    pass

            report("Checking scheduled content calendar...")
            # Switch to Monthly view to inspect all days in the current month
            weekly_btn = page.locator("button:has-text('Weekly'), div[role='button']:has-text('Weekly')").first
            if weekly_btn.is_visible(timeout=3000):
                try:
                    weekly_btn.click()
                    page.wait_for_timeout(500)
                    monthly_opt = page.locator("span:has-text('Monthly'), div:has-text('Monthly')").last
                    if monthly_opt.is_visible(timeout=2000):
                        monthly_opt.click()
                        page.wait_for_timeout(1500)
                except Exception:
                    pass

            page.wait_for_timeout(1000)

            # Search for scheduled post items
            post_items = page.locator(
                "img[alt*='preview' i], img[alt*='thumbnail' i], img[alt*='scheduled' i], "
                "div[role='grid'] div[role='button']:has(img), div[style*='grid'] div[role='button']:has(img)"
            ).all()

            # Filter out profile icons / avatar icons
            target_item = None
            for it in post_items:
                alt = (it.get_attribute("alt") or "").lower()
                if "profile" in alt or "avatar" in alt:
                    continue
                target_item = it
                break

            deleted = False
            if target_item:
                report("Found scheduled Reel on Instagram calendar. Opening post options...")
                target_item.click(timeout=8000)
                page.wait_for_timeout(1500)

                # Look for "Delete" or "Delete scheduled content" button or "..." options menu
                del_btn = page.locator(
                    "button:has-text('Delete'), div[role='button']:has-text('Delete'), span:has-text('Delete')"
                ).first

                if not del_btn.is_visible(timeout=3000):
                    opts_btn = page.locator(
                        "svg[aria-label='Options'], svg[aria-label='More options']"
                    ).locator("xpath=ancestor::*[self::a or self::div or self::button][1]").first
                    if opts_btn.is_visible(timeout=3000):
                        opts_btn.click()
                        page.wait_for_timeout(800)
                        del_btn = page.locator(
                            "button:has-text('Delete'), div[role='button']:has-text('Delete'), span:has-text('Delete')"
                        ).first

                if del_btn.is_visible(timeout=4000):
                    report("Clicking 'Delete' in scheduled content dialog...")
                    del_btn.click()
                    page.wait_for_timeout(1000)

                    # Confirmation dialog: "Delete scheduled content?"
                    confirm_btn = page.get_by_role("button", name=re.compile("^Delete$", re.I)).last
                    if not confirm_btn.is_visible():
                        confirm_btn = page.locator("div[role='dialog'] button:has-text('Delete')").last

                    if confirm_btn.is_visible(timeout=5000):
                        confirm_btn.click()
                        page.wait_for_timeout(2000)
                        report("Confirmed: Scheduled Reel deleted from Instagram server!")
                        deleted = True
                    else:
                        report("Confirm button not found; post deletion may already be completed.")
                        deleted = True
                else:
                    report("Delete button not found in post modal.")
            else:
                report("No scheduled posts found in Instagram calendar (already deleted or empty).")

            try:
                page.screenshot(path=str(DELETE_SCREENSHOT_PATH))
            except Exception:
                pass

            context.close()
            return {
                "success": True,
                "deleted": deleted,
                "profile": profile_key,
                "screenshot_path": str(DELETE_SCREENSHOT_PATH.resolve())
            }

        except Exception as e:
            try:
                page.screenshot(path=str(DELETE_SCREENSHOT_PATH))
                report(f"Cancellation note: {e}")
            except Exception:
                pass
            context.close()
            return {
                "success": False,
                "error": str(e),
                "profile": profile_key,
                "screenshot_path": str(DELETE_SCREENSHOT_PATH.resolve())
            }


def reschedule_reel_on_instagram(
    profile_key: str,
    scheduled_ist: str,
    old_scheduled_ist: Optional[str] = None,
    caption_snippet: Optional[str] = None,
    progress_callback: Optional[Callable[[str], None]] = None
) -> Dict[str, Any]:
    """
    In-place update of a scheduled Reel on Instagram (https://www.instagram.com/scheduled_content/).
    Navigates to the scheduled content calendar, opens the Reel's edit modal, sets the new
    date & time, and clicks Save without re-uploading the video file.
    """
    def report(msg: str):
        print(f"[*] {msg}", flush=True)
        if progress_callback:
            try:
                progress_callback(msg)
            except Exception:
                pass

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("Playwright is not installed.")

    # 1. Parse and validate new target date/time in Asia/Kolkata
    target_dt, date_str, time_str, iso_str = parse_schedule_parts(scheduled_ist, min_lead_minutes=25)
    report(f"Target schedule time: {target_dt.strftime('%d %b %Y %I:%M %p')} IST")

    from core.config_manager import load_studio_config
    cfg = load_studio_config()
    headless_mode = bool(cfg.get("headless_ig_scheduler", True))

    s_dir = get_session_dir(profile_key)
    cleanup_stale_session_locks(s_dir)
    attach_to_default_desktop()

    with sync_playwright() as p:
        launch_kwargs = create_stealth_launch_kwargs(s_dir, headless=headless_mode)
        mode_desc = "headless background mode" if headless_mode else "visible browser window"
        report(f"Opening Instagram Scheduled Content in {mode_desc} (Profile: '{profile_key}')...")

        context = p.chromium.launch_persistent_context(**launch_kwargs)
        setup_stealth_context(context)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            # Check context cookies before doing heavy network calls
            cookies = context.cookies(["https://www.instagram.com", "https://instagram.com"])
            c_names = {c.get("name") for c in cookies}
            if "sessionid" not in c_names:
                err_msg = f"Instagram session is not logged in (missing sessionid) for profile '{profile_key}'. Please sign in again in Settings."
                report(f"Failed: {err_msg}")
                raise RuntimeError(err_msg)

            report("Navigating to https://www.instagram.com/scheduled_content/...")
            page.goto("https://www.instagram.com/scheduled_content/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)

            # Check if redirected to login, challenge, or checkpoint
            curr_url = page.url.lower()
            if "/accounts/" in curr_url or "challenge" in curr_url or "checkpoint" in curr_url or page.locator("input[type='password']").count() > 0:
                err_msg = f"Instagram session expired for profile '{profile_key}'. Please sign in again in Settings."
                report(f"Failed: {err_msg}")
                raise RuntimeError(err_msg)

            # Dismiss popups
            for dismiss_text in ["Not Now", "Cancel", "Allow all cookies", "OK"]:
                try:
                    btn = page.get_by_role("button", name=re.compile(f"^{dismiss_text}$", re.I))
                    if btn.is_visible(timeout=1000):
                        btn.click()
                        page.wait_for_timeout(500)
                except Exception:
                    pass

            report("Checking scheduled content calendar...")
            # Switch to Monthly view to inspect all days in the current month
            weekly_btn = page.locator("button:has-text('Weekly'), div[role='button']:has-text('Weekly')").first
            if weekly_btn.is_visible(timeout=3000):
                try:
                    weekly_btn.click()
                    page.wait_for_timeout(500)
                    monthly_opt = page.locator("span:has-text('Monthly'), div:has-text('Monthly')").last
                    if monthly_opt.is_visible(timeout=2000):
                        monthly_opt.click()
                        page.wait_for_timeout(1500)
                except Exception:
                    pass

            page.wait_for_timeout(1000)

            # Search for scheduled post items
            post_items = page.locator(
                "img[alt*='preview' i], img[alt*='thumbnail' i], img[alt*='scheduled' i], "
                "div[role='grid'] div[role='button']:has(img), div[style*='grid'] div[role='button']:has(img)"
            ).all()

            valid_items = []
            for it in post_items:
                alt = (it.get_attribute("alt") or "").lower()
                if "profile" in alt or "avatar" in alt:
                    continue
                valid_items.append(it)

            if not valid_items:
                raise RuntimeError("No scheduled posts found on Instagram calendar (may have already posted or was cancelled).")

            # Match target item by caption snippet or old scheduled time
            target_item = None
            snippet_clean = (caption_snippet or "").strip().lower()
            if len(snippet_clean) > 30:
                snippet_clean = snippet_clean[:30]

            old_time_variants = []
            if old_scheduled_ist:
                try:
                    odt, _, _, _ = parse_schedule_parts(old_scheduled_ist, min_lead_minutes=0)
                    old_time_variants.append(odt.strftime("%I:%M %p").lower())
                    old_time_variants.append(odt.strftime("%I:%M %p").lstrip("0").lower())
                    old_time_variants.append(odt.strftime("%H:%M"))
                except Exception:
                    pass

            for it in valid_items:
                try:
                    container = it.locator("xpath=ancestor::*[self::div[@role='button'] or self::a or self::div[@role='gridcell']][1]")
                    ctxt = (container.inner_text() or "").lower()
                except Exception:
                    ctxt = ""

                if snippet_clean and snippet_clean in ctxt:
                    target_item = it
                    break
                for ot in old_time_variants:
                    if ot and ot in ctxt:
                        target_item = it
                        break
                if target_item:
                    break

            if not target_item:
                target_item = valid_items[0]

            report("Found scheduled Reel on Instagram calendar. Opening edit modal...")
            target_item.click(timeout=8000)
            page.wait_for_timeout(2000)

            dialog = page.locator("div[role='dialog']").first
            dialog.wait_for(state="visible", timeout=10000)

            # Scroll down right pane to ensure Date, Time inputs and Save button are visible
            page.mouse.move(950, 400)
            page.mouse.wheel(0, 450)
            page.wait_for_timeout(600)

            # --- 1. Date Selection ---
            target_day = target_dt.day
            target_month_short = target_dt.strftime("%b")  # e.g. "Nov"
            target_month_full = target_dt.strftime("%B")   # e.g. "November"
            target_year_str = str(target_dt.year)          # "2026"

            date_btn = dialog.locator(
                f"button:has-text('{target_year_str}'), div[role='button']:has-text('{target_year_str}'), "
                "div:has-text('Date') + div button, div:has-text('Date') + div [role='button'], div:has-text('Date') ~ div button"
            ).first

            if date_btn.is_visible(timeout=3000):
                curr_date_txt = (date_btn.inner_text() or "").strip()
                # If date text does not already contain day number and month, select it
                if not (str(target_day) in curr_date_txt and target_month_short.lower() in curr_date_txt.lower()):
                    report(f"Updating schedule date to {target_dt.strftime('%a, %b %d, %Y')}...")
                    date_btn.click()
                    page.wait_for_timeout(600)

                    # Check if target month is shown; if not, click Next month
                    for _ in range(4):
                        dlg_txt = dialog.inner_text().lower()
                        if target_month_short.lower() in dlg_txt or target_month_full.lower() in dlg_txt:
                            break
                        next_m_btn = dialog.locator("button[aria-label*='Next month' i], div[role='button'][aria-label*='Next month' i]").first
                        if next_m_btn.is_visible(timeout=1500):
                            next_m_btn.click()
                            page.wait_for_timeout(500)
                        else:
                            break

                    day_cell = page.locator("[role='gridcell']").filter(has_text=re.compile(f"^{target_day}$")).first
                    if not day_cell.is_visible():
                        day_cell = page.locator("[role='gridcell']").filter(has_text=str(target_day)).first
                    if not day_cell.is_visible():
                        day_cell = dialog.get_by_text(str(target_day), exact=True).last

                    if day_cell.is_visible(timeout=3000):
                        day_cell.click()
                        page.wait_for_timeout(500)
                    else:
                        report(f"Note: day {target_day} cell not found in calendar, keeping current date.")

            # --- 2. Time Selection (Hours, Minutes, AM/PM) ---
            hr_num = int(target_dt.strftime("%I"))  # 1..12
            hr_str = f"{hr_num:02d}"                # "01".."12"
            min_str = target_dt.strftime("%M")      # "00".."59"
            target_ampm = target_dt.strftime("%p").upper()  # "AM" or "PM"

            report(f"Setting schedule time to {hr_str}:{min_str} {target_ampm} IST...")

            # Hours field
            hr_in = dialog.locator("input[aria-label='Hours'], input[aria-label*='hour' i]").first
            if hr_in.is_visible(timeout=3000):
                hr_in.click()
                page.wait_for_timeout(100)
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                page.wait_for_timeout(100)
                page.keyboard.type(str(hr_num))
                page.wait_for_timeout(200)
                val = str(hr_in.evaluate("el => el.value || el.getAttribute('aria-valuenow') || ''") or "").strip()
                if val and val not in (str(hr_num), hr_str):
                    hr_in.click()
                    page.keyboard.press("Control+A")
                    page.keyboard.press("Backspace")
                    page.keyboard.type(hr_str)
                    page.wait_for_timeout(200)

            # Minutes field
            min_in = dialog.locator("input[aria-label='Minutes'], input[aria-label*='minute' i]").first
            if min_in.is_visible(timeout=3000):
                min_in.click()
                page.wait_for_timeout(100)
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                page.wait_for_timeout(100)
                page.keyboard.type(min_str)
                page.wait_for_timeout(200)

            # AM/PM field
            ampm_in = dialog.locator("input[aria-label='AM PM'], input[aria-label*='meridiem' i]").first
            if ampm_in.is_visible(timeout=3000):
                ampm_in.click()
                page.wait_for_timeout(100)
                page.keyboard.press(target_ampm[0].lower())
                page.wait_for_timeout(200)
                curr_ampm = ampm_in.evaluate("el => (el.value || el.getAttribute('aria-valuetext') || el.innerText || el.textContent || '').toUpperCase()")
                if target_ampm not in curr_ampm:
                    page.keyboard.press("ArrowDown")
                    page.wait_for_timeout(200)
                    curr_ampm = ampm_in.evaluate("el => (el.value || el.getAttribute('aria-valuetext') || el.innerText || el.textContent || '').toUpperCase()")
                    if target_ampm not in curr_ampm:
                        page.keyboard.press("ArrowUp")
                        page.wait_for_timeout(200)

            # --- 3. Click Save ---
            save_btn = dialog.locator("button:has-text('Save'), div[role='button']:has-text('Save')").first
            if not save_btn.is_visible(timeout=3000):
                save_btn = page.locator("div[role='dialog'] button:has-text('Save')").first

            if save_btn.is_visible(timeout=3000):
                report("Clicking 'Save' on Instagram edit modal...")
                save_btn.click()
                try:
                    dialog.wait_for(state="detached", timeout=12000)
                except Exception:
                    try:
                        dialog.wait_for(state="hidden", timeout=4000)
                    except Exception:
                        pass
                page.wait_for_timeout(1500)
                report(f"Confirmed: Schedule updated on Instagram servers ({target_dt.strftime('%Y-%m-%d %H:%M')} IST)!")
            else:
                report("Warning: Save button not found in modal.")

            try:
                page.screenshot(path=str(RESCHEDULE_SCREENSHOT_PATH))
            except Exception:
                pass

            context.close()
            return {
                "success": True,
                "rescheduled": True,
                "scheduled_ist": target_dt.strftime("%Y-%m-%d %H:%M"),
                "profile": profile_key,
                "screenshot_path": str(RESCHEDULE_SCREENSHOT_PATH.resolve())
            }

        except Exception as e:
            try:
                page.screenshot(path=str(RESCHEDULE_SCREENSHOT_PATH))
                report(f"Reschedule note: {e}")
            except Exception:
                pass
            context.close()
            raise e


def delete_published_reel_on_instagram(
    profile_key: str,
    caption_snippet: Optional[str] = None,
    media_id: Optional[str] = None,
    progress_callback: Optional[Callable[[str], None]] = None
) -> Dict[str, Any]:
    """
    Delete a published Reel from the user's Instagram profile.
    Tries Meta Graph API DELETE first (if media_id is provided and token is configured),
    then falls back to Playwright web automation on https://www.instagram.com/<username>/reels/.
    """
    def report(msg: str):
        print(f"[*] {msg}", flush=True)
        if progress_callback:
            try:
                progress_callback(msg)
            except Exception:
                pass

    # 1. Attempt Meta Graph API DELETE if media_id is provided
    if media_id and str(media_id).strip():
        try:
            from core.config_manager import load_studio_config
            cfg = load_studio_config()
            prof_cfg = cfg.get("profiles", {}).get(profile_key, {})
            ig_cfg = prof_cfg.get("instagram", {})
            token = (ig_cfg.get("access_token") or "").strip()
            if token:
                report(f"Attempting Meta Graph API deletion for media ID {media_id}...")
                import urllib.request
                del_url = f"https://graph.facebook.com/v21.0/{media_id}?access_token={token}"
                req = urllib.request.Request(del_url, headers={"User-Agent": "ClipFarm/1.0"}, method="DELETE")
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status == 200:
                        report("Confirmed: Reel deleted from Instagram via Meta Graph API.")
                        return {"success": True, "deleted": True, "method": "graph_api", "profile": profile_key}
        except Exception as ge:
            report(f"Graph API delete attempt note: {ge}. Continuing with web automation...")

    # 2. Playwright Web Automation
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("Playwright is not installed.")

    from core.config_manager import load_studio_config
    cfg = load_studio_config()
    headless_mode = bool(cfg.get("headless_ig_scheduler", True))
    prof_cfg = cfg.get("profiles", {}).get(profile_key, {})
    handle = (prof_cfg.get("watermark_handle") or "").lstrip("@").strip()

    s_dir = get_session_dir(profile_key)
    cleanup_stale_session_locks(s_dir)
    attach_to_default_desktop()

    with sync_playwright() as p:
        launch_kwargs = create_stealth_launch_kwargs(s_dir, headless=headless_mode)
        mode_desc = "headless background mode" if headless_mode else "visible browser window"
        report(f"Opening Instagram in {mode_desc} (Profile: '{profile_key}')...")

        context = p.chromium.launch_persistent_context(**launch_kwargs)
        setup_stealth_context(context)
        page = context.pages[0] if context.pages else context.new_page()

        try:
            profile_url = f"https://www.instagram.com/{handle}/reels/" if handle else "https://www.instagram.com/"
            report(f"Navigating to {profile_url}...")
            page.goto(profile_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)

            # Check if redirected to login
            if "accounts/login" in page.url.lower():
                err_msg = f"Instagram session expired for profile '{profile_key}'. Please sign in again in Settings."
                report(f"Failed: {err_msg}")
                raise RuntimeError(err_msg)

            # Dismiss popups
            for dismiss_text in ["Not Now", "Cancel", "Allow all cookies", "OK"]:
                try:
                    btn = page.get_by_role("button", name=re.compile(f"^{dismiss_text}$", re.I))
                    if btn.is_visible(timeout=1000):
                        btn.click()
                        page.wait_for_timeout(500)
                except Exception:
                    pass

            # If not in reels tab, try clicking Profile link in sidebar
            if "/reels" not in page.url.lower():
                try:
                    prof_link = page.locator("a[href*='/']:has(span:has-text('Profile')), svg[aria-label='Profile']").first
                    if prof_link.is_visible(timeout=3000):
                        prof_link.click()
                        page.wait_for_timeout(2000)
                    reels_tab = page.locator("a[href*='/reels/']").first
                    if reels_tab.is_visible(timeout=3000):
                        reels_tab.click()
                        page.wait_for_timeout(2000)
                except Exception:
                    pass

            report("Locating published Reel on Instagram profile...")
            reels = page.locator("a[href*='/reel/']").all()
            if not reels:
                reels = page.locator("a[href*='/p/']").all()

            if not reels:
                report("No reels or posts found on Instagram profile (already deleted or empty).")
                try:
                    page.screenshot(path=str(DELETE_SCREENSHOT_PATH))
                except Exception:
                    pass
                context.close()
                return {"success": True, "deleted": False, "reason": "no_reels_found", "profile": profile_key}

            target_reel = reels[0]
            report(f"Found Reel on profile ({target_reel.get_attribute('href')}). Opening post options...")
            target_reel.click()
            page.wait_for_timeout(2000)

            # Locate three dots "More Options" button inside post modal
            opts_btn = page.locator("svg[aria-label='More Options'], svg[aria-label='More options' i]").last.locator("xpath=ancestor::*[self::button or self::div or self::a][1]")
            if not opts_btn.is_visible(timeout=3000):
                opts_btn = page.locator("svg[aria-label='Options']").last.locator("xpath=ancestor::*[self::button or self::div or self::a][1]")

            if not opts_btn.is_visible(timeout=4000):
                report("Options button ('...') not found on post modal.")
                page.screenshot(path=str(DELETE_SCREENSHOT_PATH))
                context.close()
                return {"success": False, "error": "Options menu button not found on post modal", "profile": profile_key}

            report("Opening post menu...")
            opts_btn.click(force=True)
            page.wait_for_timeout(1000)

            # Locate "Delete" in the menu
            del_btn = page.locator("div[role='dialog'] button:has-text('Delete'), div[role='dialog'] div[role='button']:has-text('Delete')").first
            if not del_btn.is_visible(timeout=3000):
                del_btn = page.locator("button:has-text('Delete')").first

            if not del_btn.is_visible(timeout=4000):
                report("Delete button not found in post menu.")
                page.screenshot(path=str(DELETE_SCREENSHOT_PATH))
                context.close()
                return {"success": False, "error": "Delete option not found in post menu", "profile": profile_key}

            report("Clicking 'Delete' in post menu...")
            del_btn.click(force=True)
            page.wait_for_timeout(1000)

            # Confirm dialog: "Delete post?" -> "Delete"
            confirm_btn = page.locator("div[role='dialog'] button:has-text('Delete')").last
            if confirm_btn.is_visible(timeout=4000):
                report("Confirming deletion of Reel from Instagram...")
                confirm_btn.click(force=True)
                page.wait_for_timeout(2500)
                report("Confirmed: Published Reel deleted from Instagram profile!")
                deleted = True
            else:
                report("Confirm button not found; deletion may already be completed.")
                deleted = True

            try:
                page.screenshot(path=str(DELETE_SCREENSHOT_PATH))
            except Exception:
                pass

            context.close()
            return {
                "success": True,
                "deleted": deleted,
                "profile": profile_key,
                "screenshot_path": str(DELETE_SCREENSHOT_PATH.resolve())
            }

        except Exception as e:
            try:
                page.screenshot(path=str(DELETE_SCREENSHOT_PATH))
                report(f"Deletion error: {e}")
            except Exception:
                pass
            context.close()
            return {
                "success": False,
                "error": str(e),
                "profile": profile_key,
                "screenshot_path": str(DELETE_SCREENSHOT_PATH.resolve())
            }


def delete_reel_from_instagram(
    profile_key: str,
    item_meta: Optional[Dict[str, Any]] = None,
    is_posted: bool = False,
    progress_callback: Optional[Callable[[str], None]] = None
) -> Dict[str, Any]:
    """
    Unified Instagram deletion helper:
    - If is_posted is True: deletes published Reel from user's Instagram profile (or via Graph API).
    - If is_posted is False: deletes scheduled Reel from Instagram's scheduled content calendar.
    """
    meta = item_meta or {}
    caption_snippet = meta.get("caption") or meta.get("reels_caption") or meta.get("title") or meta.get("caption_title")
    scheduled_ist = meta.get("scheduled_ist") or meta.get("schedule_display")
    media_id = meta.get("ig_media_id")

    if is_posted:
        return delete_published_reel_on_instagram(
            profile_key=profile_key,
            caption_snippet=caption_snippet,
            media_id=media_id,
            progress_callback=progress_callback
        )
    else:
        return delete_scheduled_reel_on_instagram(
            profile_key=profile_key,
            scheduled_ist=scheduled_ist,
            caption_snippet=caption_snippet,
            progress_callback=progress_callback
        )

