"""Native Desktop Window Launcher for Ongojisin Studio Pro (CapCut-Style UI).

Starts the local `StudioServer` (HTTP API + SSE + Byte-Range video streaming)
and opens the Obsidian Dark Studio UI inside a clean native desktop application
window (no browser address bar or tabs):
  1. `pywebview` native WebView2 / Cocoa / GTK window (if installed).
  2. Microsoft Edge / Google Chrome standalone `--app=` window with an isolated
     profile so closing the window cleanly shuts down the backend & USB watcher.
  3. Default system browser fallback.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import List, Optional
import webbrowser

from src import __app_name__, __version__
from src.config import AppConfig
from src.logger import get_logger
from src.web_server import StudioServer

logger = get_logger(__name__)


def _find_chromium_app_binary() -> Optional[str]:
    """Locate Microsoft Edge or Google Chrome executable for native `--app=` desktop mode."""
    candidates: List[Path] = []
    if os.name == "nt":
        for env_key in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if not base:
                continue
            candidates.extend(
                [
                    Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                    Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe",
                    Path(base) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
                ]
            )
    elif sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            ]
        )
    else:
        for bin_name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
            found = shutil.which(bin_name)
            if found:
                return found

    for path in candidates:
        if path.exists() and path.is_file():
            return str(path)
    return None


def _launch_pywebview(url: str) -> bool:
    """Launch embedded native desktop window via `pywebview` if installed."""
    try:
        import webview  # type: ignore
    except ImportError:
        return False

    try:
        webview.create_window(
            title=f"{__app_name__} Pro v{__version__}",
            url=url,
            width=1420,
            height=880,
            min_size=(1120, 720),
            background_color="#0B0C10",
        )
        webview.start()
        return True
    except Exception as exc:
        logger.warning("pywebview launch failed (%s); falling back to Edge/Chrome app mode.", exc)
        return False


def _launch_chromium_app_window(url: str) -> bool:
    """Launch a standalone chromeless desktop window using Edge/Chrome `--app=` mode."""
    binary = _find_chromium_app_binary()
    if not binary:
        return False

    profile_dir = Path(tempfile.mkdtemp(prefix="ongojisin_studio_app_"))
    cmd = [
        binary,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--window-size=1420,880",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-sync",
        "--new-window",
    ]
    logger.info("Launching native desktop Studio window via %s", Path(binary).name)
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Wait until the user closes the desktop app window
        proc.wait()
        return True
    except KeyboardInterrupt:
        return True
    except Exception as exc:
        logger.warning("Desktop app window launch failed (%s).", exc)
        return False
    finally:
        shutil.rmtree(profile_dir, ignore_errors=True)


def launch_gui(config: Optional[AppConfig] = None) -> int:
    """Start the Studio backend server and open the Ongojisin Studio Desktop GUI."""
    cfg = config or AppConfig.load()
    server = StudioServer(cfg, host="127.0.0.1", port=0)
    url = server.start(enable_watcher=True, scan_existing=True)

    try:
        if _launch_pywebview(url):
            return 0
        if _launch_chromium_app_window(url):
            return 0

        # Final fallback: default web browser
        logger.info("Opening Ongojisin Studio Pro UI in default browser: %s", url)
        webbrowser.open(url)
        print(f"Ongojisin Studio Pro UI running at {url} — Press Ctrl+C to quit.")
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        server.stop()
