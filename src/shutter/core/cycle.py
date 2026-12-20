"""Headless slideshow for Tsui sessions (Plasma uses its own QML plugin timer)."""

from __future__ import annotations

import signal
import sys
import threading
from pathlib import Path

from shutter.core.ipc import (
    load_config,
    pick_next,
    tsui_candidates,
    tsui_set_wallpaper,
    tsui_socket_path,
)


class Cycler:
    def __init__(self) -> None:
        self.last: Path | None = None
        self.index = 0

    def tick(self) -> bool:
        """Push the next image if Tsui is up and not paused. Returns True if pushed."""
        if tsui_socket_path() is None:
            return False
        cfg = load_config()
        if cfg.paused:
            return False
        # shortcut: always targets `all`; per-monitor overrides are ignored, revisit if Tsui needs them
        files = tsui_candidates(cfg)
        choice, self.index = pick_next(
            files, random_order=cfg.random_order, last=self.last, index=self.index
        )
        if choice is None:
            return False
        ok, msg = tsui_set_wallpaper("all", choice)
        if not ok:
            print(f"shutter cycle: tsui: {msg}", file=sys.stderr)
            return False
        self.last = choice
        return True


def run_cycle() -> int:
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    cycler = Cycler()
    while True:
        try:
            cycler.tick()
            minutes = max(1, load_config().interval_minutes)
        except Exception as exc:  # never die on transient errors
            print(f"shutter cycle: {exc}", file=sys.stderr)
            minutes = 1
        if stop.wait(minutes * 60):
            return 0
