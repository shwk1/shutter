"""Atomic XDG config persistence and file-based IPC with org.nixos.neowin98.wallpaper."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from shutter.core.media import filter_for_playlist, list_media_files
from shutter.core.schema import ShutterConfig

VALID_ACTIONS = {"next", "pause", "resume", "reload"}
WALLPAPER_PLUGIN_ID = "org.nixos.neowin98.wallpaper"
_DESKTOP_CONTAINMENT_RE = re.compile(r"^\[Containments\]\[(\d+)\]$")
_DESKTOP_PLUGINS = {"org.kde.plasma.folder", "org.kde.desktopcontainment"}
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
    """Rotate a .tick marker file to notify QML FolderListModel via inotify."""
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
    """Load config.json, backing up and resetting corrupt files with a notice."""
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


def save_config_keep_external_paused(cfg: ShutterConfig, seen_paused: bool) -> Path:
    """Save cfg, but adopt `paused` from disk if an external tool (Kabe98) changed it and the GUI did not."""
    if cfg.paused == seen_paused:
        cfg.paused = load_config().paused
    return save_config(cfg)


def shutterd_socket_path() -> Path | None:
    """Return the native shutterd IPC socket path if it exists, else None."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    sock = Path(runtime) / "shutter.sock"
    return sock if sock.exists() else None


def shutterd_send_command(
    action: str,
    *,
    monitor: str = "all",
    sock_path: Path | None = None,
) -> tuple[bool, str]:
    """Send a live command to shutterd (`shutter.sock`); reply is `OK...` or `ERR...`."""
    if action not in VALID_ACTIONS:
        return False, f"unsupported action: {action}"
    target = sock_path or shutterd_socket_path()
    if target is None:
        return False, "shutter.sock not found"
    out = (monitor or "all").strip()
    if not out or any(c.isspace() for c in out):
        return False, "invalid monitor key"
    wire = "reload\n" if action == "reload" else f"{action} {out}\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(str(target))
            s.sendall(wire.encode("utf-8"))
            reply = s.makefile("rb").readline(4096).decode("utf-8", "replace").strip()
    except OSError as exc:
        return False, str(exc)
    if reply == "OK" or reply.startswith("OK "):
        return True, reply
    return False, reply or "empty reply from shutterd"


def tsui_socket_path() -> Path | None:
    """Return the Tsui IPC socket path if it exists, else None (=> Plasma code path)."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    sock = Path(runtime) / "tsui.sock"
    return sock if sock.exists() else None


def tsui_set_wallpaper(
    output: str, path: Path | str, sock_path: Path | None = None
) -> tuple[bool, str]:
    """Send `wallpaper <output> <abs path>` to Tsui; reply is one line `OK` or `ERR ...`."""
    target = sock_path or tsui_socket_path()
    if target is None:
        return False, "tsui.sock not found"
    out = (output or "all").strip()
    abs_path = str(Path(path).expanduser().resolve())
    if any(c.isspace() for c in out) or "\n" in abs_path or "\r" in abs_path:
        return False, "invalid output name or path"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(str(target))
            s.sendall(f"wallpaper {out} {abs_path}\n".encode())
            reply = s.makefile("rb").readline(4096).decode("utf-8", "replace").strip()
    except OSError as exc:  # includes socket.timeout
        return False, str(exc)
    return (True, reply) if reply == "OK" else (False, reply or "empty reply from tsui")


TSUI_EXTS = {".jpg", ".jpeg", ".png"}  # tsui builds the `image` crate with png+jpeg only


def tsui_candidates(cfg: ShutterConfig, monitor: str = "all") -> list[Path]:
    """Still images Tsui can decode, honoring the monitor folder override and active playlist."""
    override = cfg.monitors.get(monitor) if monitor != "all" else None
    folder = (override.folder_path if override and override.enabled else "") or cfg.folder_path
    playlist = next((p for p in cfg.playlists if p.name == cfg.active_playlist), None)
    files = (
        filter_for_playlist(folder, playlist)
        if playlist and cfg.active_playlist
        else list_media_files(folder)
    )
    return [f for f in files if f.suffix.lower() in TSUI_EXTS]


def pick_next(
    files: list[Path], *, random_order: bool, last: Path | None = None, index: int = 0
) -> tuple[Path | None, int]:
    """Return (choice, next_index). Random avoids repeating `last`; sequential wraps at `index`."""
    if not files:
        return None, index
    if random_order:
        pool = [f for f in files if f != last] or files
        return random.choice(pool), index
    return files[index % len(files)], (index % len(files)) + 1


def _tsui_next(monitor: str, cfg: ShutterConfig) -> None:
    """Tsui has no slideshow plugin: pick a random still image and push it."""
    files = tsui_candidates(cfg, monitor)
    if not files:
        raise RuntimeError("no images (Tsui supports jpg/png only) in the configured folder")
    ok, msg = tsui_set_wallpaper(monitor, random.choice(files))
    if not ok:
        raise RuntimeError(f"tsui: {msg}")


def send_command(
    action: str,
    *,
    monitor: str = "all",
    path: Path | None = None,
) -> dict[str, Any]:
    """Route live commands to shutterd (if running), else Tsui (`next`), else Plasma JSON IPC."""
    if action not in VALID_ACTIONS:
        raise ValueError(f"Unsupported command action: {action}")
    mon = monitor or "all"
    if path is None and shutterd_socket_path() is not None:
        ok, msg = shutterd_send_command(action, monitor=mon)
        if ok:
            return {"id": _next_command_id_us(), "action": action, "monitor": mon}
        if msg.startswith("ERR"):
            raise RuntimeError(f"shutterd: {msg}")
    if action == "next" and path is None and tsui_socket_path() is not None:
        _tsui_next(mon, load_config())
        return {"id": _next_command_id_us(), "action": action, "monitor": mon}
    payload: dict[str, Any] = {
        "id": _next_command_id_us(),
        "action": action,
        "monitor": mon,
    }
    target = path or command_file_path()
    _atomic_write_json(target, payload)
    _touch_notify_tick(target.parent)
    return payload


def plasma_appletsrc_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "plasma-org.kde.plasma.desktop-appletsrc"


def find_inactive_plasma_desktops(
    appletsrc_path: Path | None = None,
    *,
    expected_plugin: str = WALLPAPER_PLUGIN_ID,
) -> list[str]:
    """Return active Plasma desktop wallpaper plugins that differ from expected_plugin."""
    target = appletsrc_path or plasma_appletsrc_path()
    if not target.is_file():
        return []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    desktops: dict[str, dict[str, str]] = {}
    current_id: str | None = None
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            match = _DESKTOP_CONTAINMENT_RE.match(line)
            current_id = match.group(1) if match else None
            if current_id is not None:
                desktops.setdefault(current_id, {})
            continue
        if current_id is not None and "=" in line:
            key, val = line.split("=", 1)
            desktops[current_id][key.strip()] = val.strip()

    inactive: list[str] = []
    for entry in desktops.values():
        if entry.get("plugin") not in _DESKTOP_PLUGINS:
            continue
        if entry.get("lastScreen") == "-1":
            continue
        wp_plugin = entry.get("wallpaperplugin", "org.kde.image")
        if wp_plugin != expected_plugin:
            inactive.append(wp_plugin)
    return inactive


def activate_plasma_wallpaper_plugin(
    plugin_id: str = WALLPAPER_PLUGIN_ID,
) -> tuple[bool, str]:
    """Switch all Plasma desktops to plugin_id via org.kde.PlasmaShell.evaluateScript."""
    qdbus_bin = shutil.which("qdbus6") or shutil.which("qdbus")
    if not qdbus_bin:
        return False, "no se encontró qdbus ni qdbus6 en PATH"

    quoted_id = json.dumps(plugin_id)
    script = (
        "for (const d of desktops()) { "
        f"if (d.wallpaperPlugin !== {quoted_id}) {{ d.wallpaperPlugin = {quoted_id}; }} "
        "}"
    )
    try:
        res = subprocess.run(
            [
                qdbus_bin,
                "org.kde.plasmashell",
                "/PlasmaShell",
                "org.kde.PlasmaShell.evaluateScript",
                script,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)

    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip() or f"código de salida {res.returncode}"
        return False, err
    return True, f"Plugin {plugin_id} activado en Plasma"
