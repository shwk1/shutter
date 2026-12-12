"""Atomic XDG config persistence and file-based IPC with org.nixos.neowin98.wallpaper."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from shutter.core.schema import ShutterConfig

VALID_ACTIONS = {"next", "pause", "resume", "apply", "reload"}


def config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "shutter"


def cache_dir() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "shutter"


def config_file_path() -> Path:
    return config_dir() / "config.json"


def command_file_path() -> Path:
    return config_dir() / "command.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _touch_notify_tick(directory: Path) -> None:
    """Rotate a tiny .tick file so QML FolderListModel wakes up instantly via inotify."""
    tick_name = f"seq-{time.time_ns()}.tick"
    new_tick = directory / tick_name
    new_tick.write_bytes(b"")
    for old in directory.glob("seq-*.tick"):
        if old.name != tick_name:
            try:
                old.unlink()
            except OSError:
                pass


def load_config(path: Path | None = None) -> ShutterConfig:
    """Load config.json; if corrupted, back it up instead of silently discarding user data."""
    target = path or config_file_path()
    if not target.is_file():
        return ShutterConfig()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return ShutterConfig.from_dict(raw)
    except json.JSONDecodeError:
        backup = target.with_name(f"{target.name}.corrupt.{int(time.time())}")
        try:
            shutil.copy2(target, backup)
        except OSError:
            pass
        return ShutterConfig()
    except OSError:
        return ShutterConfig()


def save_config(cfg: ShutterConfig, path: Path | None = None) -> Path:
    target = path or config_file_path()
    _atomic_write_json(target, cfg.to_dict())
    _touch_notify_tick(target.parent)
    return target


def send_command(
    action: str,
    *,
    monitor: str = "all",
    url: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    """Write an atomic command JSON picked up live by the Plasma wallpaper plugin."""
    if action not in VALID_ACTIONS:
        raise ValueError(f"Unsupported command action: {action}")
    payload: dict[str, Any] = {
        "id": time.time_ns(),
        "action": action,
        "monitor": monitor or "all",
    }
    if url:
        payload["url"] = url
    target = path or command_file_path()
    _atomic_write_json(target, payload)
    _touch_notify_tick(target.parent)
    return payload
