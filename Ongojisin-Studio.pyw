"""Windowless 1-click desktop launcher for Ongojisin Studio on Windows (`pythonw`)."""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import AppConfig
from src.gui import launch_gui


if __name__ == "__main__":
    cfg = AppConfig.load(base_dir=ROOT)
    raise SystemExit(launch_gui(config=cfg))
