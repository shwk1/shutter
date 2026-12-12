"""Media scanning, playlist filtering, and schedule evaluation."""

from __future__ import annotations

import fnmatch
from datetime import datetime
from pathlib import Path

from shutter.core.schema import Playlist, ScheduleRule

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
GIF_EXTS = {".gif"}
VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".mov", ".avi"}
ALL_MEDIA_EXTS = IMAGE_EXTS | GIF_EXTS | VIDEO_EXTS


def detect_media_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in GIF_EXTS:
        return "gif"
    return "image"


def list_media_files(folder: str | Path, *, media_kind: str = "all") -> list[Path]:
    """Return sorted media files inside a flat folder (non-recursive, matching FolderListModel)."""
    root = Path(folder).expanduser()
    if not root.is_dir():
        return []
    out: list[Path] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_file():
            continue
        ext = entry.suffix.lower()
        if ext not in ALL_MEDIA_EXTS:
            continue
        if media_kind == "images" and ext not in IMAGE_EXTS:
            continue
        if media_kind == "animated" and ext not in (GIF_EXTS | VIDEO_EXTS):
            continue
        out.append(entry)
    return out


def filter_for_playlist(default_folder: str, playlist: Playlist) -> list[Path]:
    folder = playlist.folder_path or default_folder
    candidates = list_media_files(folder, media_kind=playlist.media_kind)

    if playlist.files:
        wanted = {f.lower() for f in playlist.files}
        candidates = [
            p for p in candidates if p.name.lower() in wanted or str(p).lower() in wanted
        ]

    if playlist.include_pattern:
        tokens = [t.strip().lower() for t in playlist.include_pattern.split(",") if t.strip()]
        if tokens:
            filtered: list[Path] = []
            for p in candidates:
                name_l = p.name.lower()
                if any(
                    fnmatch.fnmatch(name_l, tok) if ("*" in tok or "?" in tok) else tok in name_l
                    for tok in tokens
                ):
                    filtered.append(p)
            candidates = filtered

    return candidates


def _hhmm_to_minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def resolve_active_schedule(
    rules: list[ScheduleRule],
    *,
    now: datetime | None = None,
) -> ScheduleRule | None:
    """Return the first enabled rule matching `now` (supports overnight ranges like 19:00-07:00)."""
    current = now or datetime.now()
    cur_min = current.hour * 60 + current.minute

    for rule in rules:
        if not rule.enabled:
            continue
        try:
            start = _hhmm_to_minutes(rule.start_time)
            end = _hhmm_to_minutes(rule.end_time)
        except (ValueError, AttributeError):
            continue
        if start == end:
            return rule
        if start < end:
            if start <= cur_min < end:
                return rule
        else:
            # Overnight wrap (e.g. 19:00 -> 07:00)
            if cur_min >= start or cur_min < end:
                return rule
    return None
