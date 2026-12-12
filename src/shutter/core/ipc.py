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

VALID_ACTIONS = {"next", "pause", "resume", "reload"}
_last_command_id: int = 0


def config_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "shutter"


def config_file_path() -> Path:
    return config_dir() / "config.json"


def command_file_path() -> Path:
    return config_dir() / "command.json"


def _next_command_id_us() -> int:
    """Strictly monotonic microsecond ID (< 2^53, exact in JS/QML IEEE-754 double)."""
    global _last_command_id
    now_us = time.time_ns() // 1000
    if now_us <= _last_command_id:
        now_us = _last_command_id + 1
    _last_command_id = now_us
    return now_us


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


def load_config_with_notice(path: Path | None = None) -> tuple[ShutterConfig, str | None]:
    """Load config.json and return an optional user-facing warning if recovered from corruption."""
    target = path or config_file_path()
    if not target.is_file():
        return ShutterConfig(), None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("config.json root must be a JSON object")
        return ShutterConfig.from_dict(raw), None
    except (json.JSONDecodeError, TypeError, ValueError, OverflowError):
        backup = target.with_name(f"{target.name}.corrupt.{int(time.time())}")
        try:
            shutil.copy2(target, backup)
            notice = f"config.json estaba dañado; se restauraron valores por defecto (respaldo: {backup.name})"
        except OSError:
            notice = "config.json estaba dañado; se restauraron valores por defecto"
        return ShutterConfig(), notice
    except OSError:
        return ShutterConfig(), None


def load_config(path: Path | None = None) -> ShutterConfig:
    cfg, _ = load_config_with_notice(path)
    return cfg


def save_config(cfg: ShutterConfig, path: Path | None = None) -> Path:
    target = path or config_file_path()
    _atomic_write_json(target, cfg.to_dict())
    _touch_notify_tick(target.parent)
    return target


def send_command(
    action: str,
    *,
    monitor: str = "all",
    path: Path | None = None,
) -> dict[str, Any]:
    """Write an atomic command JSON picked up live by the Plasma wallpaper plugin."""
    if action not in VALID_ACTIONS:
        raise ValueError(f"Unsupported command action: {action}")
    payload: dict[str, Any] = {
        "id": _next_command_id_us(),
        "action": action,
        "monitor": monitor or "all",
    }
    target = path or command_file_path()
    _atomic_write_json(target, payload)
    _touch_notify_tick(target.parent)
    return payload
