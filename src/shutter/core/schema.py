"""Versioned configuration schema for Shutter and org.nixos.neowin98.wallpaper."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

TRANSITION_TYPES: tuple[tuple[str, str], ...] = (
    ("none", "Ninguna (corte instantáneo)"),
    ("crossfade", "Crossfade (fundido cruzado)"),
    ("fade_black", "Fade a negro"),
    ("fade_white", "Flash / Fade a blanco"),
    ("slide_left", "Slide izquierda"),
    ("slide_right", "Slide derecha"),
    ("slide_up", "Slide arriba"),
    ("slide_down", "Slide abajo"),
    ("cover_left", "Cubrir desde la derecha"),
    ("cover_up", "Cubrir desde abajo"),
    ("wipe_right", "Cortina horizontal (izq → der)"),
    ("wipe_left", "Cortina horizontal (der → izq)"),
    ("wipe_down", "Cortina vertical (arriba → abajo)"),
    ("wipe_up", "Cortina vertical (abajo → arriba)"),
    ("split_horizontal", "Telón horizontal (desde el centro)"),
    ("split_vertical", "Telón vertical (desde el centro)"),
    ("zoom_fade", "Zoom In suave + fundido"),
    ("zoom_out_fade", "Zoom Out suave + fundido"),
    ("spin_fade", "Giro sutil + Zoom + fundido"),
)

# Backwards-compatible aliases from v0.1.0
TRANSITION_ALIASES: dict[str, str] = {
    "wipe": "wipe_right",
}

VALID_TRANSITIONS = {k for k, _ in TRANSITION_TYPES}
ANIMATED_TRANSITIONS: tuple[str, ...] = tuple(k for k, _ in TRANSITION_TYPES if k != "none")

TRANSITION_MODES: tuple[tuple[str, str], ...] = (
    ("single", "Transición fija (una sola)"),
    ("random_all", "Todas aleatorias (18 animaciones)"),
    ("random_pool", "Aleatorias entre seleccionadas"),
    ("cycle_pool", "Ciclar en orden entre seleccionadas"),
)

VALID_TRANSITION_MODES = {k for k, _ in TRANSITION_MODES}

EASING_TYPES: tuple[tuple[str, str], ...] = (
    ("in_out_cubic", "Suave (InOutCubic)"),
    ("out_cubic", "Desaceleración (OutCubic)"),
    ("in_out_quad", "Clásica (InOutQuad)"),
    ("linear", "Lineal"),
)

VALID_EASINGS = {k for k, _ in EASING_TYPES}

FILL_MODES: tuple[tuple[str, str], ...] = (
    ("crop", "Rellenar pantalla (recorte)"),
    ("fit", "Ajustar completo (con barras)"),
    ("stretch", "Estirar"),
)

VALID_FILL_MODES = {k for k, _ in FILL_MODES}

MEDIA_KIND_FILTERS: tuple[tuple[str, str], ...] = (
    ("all", "Todos (imágenes, GIF y videos)"),
    ("images", "Solo imágenes estáticas"),
    ("animated", "Solo GIF y videos"),
)

VALID_MEDIA_KINDS = {k for k, _ in MEDIA_KIND_FILTERS}


def default_wallpaper_dir() -> str:
    return str(Path.home() / "Pictures" / "Wallpapers")


def default_fallback_image() -> str:
    return str(Path.home() / ".local" / "share" / "wallpapers" / "win98-wallpaper.jpg")


def normalize_transition_key(key: str) -> str:
    mapped = TRANSITION_ALIASES.get(key, key)
    return mapped if mapped in VALID_TRANSITIONS else "crossfade"


def _str_or(value: Any, fallback: str = "") -> str:
    return value if isinstance(value, str) else fallback


def _clamp_int(value: Any, low: int, high: int, fallback: int) -> int:
    if isinstance(value, bool):
        return fallback
    try:
        v = int(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return max(low, min(high, v))


@dataclass
class TransitionConfig:
    type: str = "crossfade"
    duration_ms: int = 650
    easing: str = "in_out_cubic"
    mode: str = "single"  # "single" | "random_all" | "random_pool" | "cycle_pool"
    pool: list[str] = field(
        default_factory=lambda: ["crossfade", "wipe_right", "slide_left", "zoom_fade"]
    )

    def normalized(self) -> TransitionConfig:
        t = normalize_transition_key(self.type)
        e = self.easing if self.easing in VALID_EASINGS else "in_out_cubic"
        d = _clamp_int(self.duration_ms, 0, 5000, 650)
        m = self.mode if self.mode in VALID_TRANSITION_MODES else "single"
        clean_pool: list[str] = []
        raw_pool = self.pool if isinstance(self.pool, list) else ()
        for item in raw_pool:
            nk = normalize_transition_key(str(item))
            if nk != "none" and nk not in clean_pool:
                clean_pool.append(nk)
        return TransitionConfig(type=t, duration_ms=d, easing=e, mode=m, pool=clean_pool)

    def to_dict(self) -> dict[str, Any]:
        n = self.normalized()
        return {
            "type": n.type,
            "duration_ms": n.duration_ms,
            "easing": n.easing,
            "mode": n.mode,
            "pool": list(n.pool),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> TransitionConfig:
        if not isinstance(data, dict):
            return cls()
        raw_pool = data.get("pool")
        pool = (
            [str(x) for x in raw_pool]
            if isinstance(raw_pool, list)
            else ["crossfade", "wipe_right", "slide_left", "zoom_fade"]
        )
        return cls(
            type=_str_or(data.get("type"), "crossfade"),
            duration_ms=_clamp_int(data.get("duration_ms", 650), 0, 5000, 650),
            easing=_str_or(data.get("easing"), "in_out_cubic"),
            mode=_str_or(data.get("mode"), "single"),
            pool=pool,
        ).normalized()


@dataclass
class Playlist:
    name: str
    folder_path: str = ""
    media_kind: str = "all"  # "all" | "images" | "animated"
    include_pattern: str = ""  # comma-separated substrings/globs
    files: list[str] = field(default_factory=list)  # explicit basenames or paths

    def to_dict(self) -> dict[str, Any]:
        kind = self.media_kind if self.media_kind in VALID_MEDIA_KINDS else "all"
        return {
            "name": self.name.strip() or "Sin nombre",
            "folder_path": self.folder_path.strip(),
            "media_kind": kind,
            "include_pattern": self.include_pattern.strip(),
            "files": [str(f).strip() for f in self.files if str(f).strip()],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Playlist:
        raw_files = data.get("files", [])
        files = (
            [str(f).strip() for f in raw_files if isinstance(f, str) and f.strip()]
            if isinstance(raw_files, list)
            else []
        )
        kind = _str_or(data.get("media_kind"), "all")
        return cls(
            name=_str_or(data.get("name"), "Sin nombre").strip() or "Sin nombre",
            folder_path=_str_or(data.get("folder_path"), "").strip(),
            media_kind=kind if kind in VALID_MEDIA_KINDS else "all",
            include_pattern=_str_or(data.get("include_pattern"), "").strip(),
            files=files,
        )


@dataclass
class ScheduleRule:
    name: str
    enabled: bool = True
    start_time: str = "07:00"  # HH:MM
    end_time: str = "19:00"  # HH:MM
    playlist_name: str = ""
    folder_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name.strip() or "Regla",
            "enabled": bool(self.enabled),
            "start_time": _sanitize_hhmm(self.start_time, "07:00"),
            "end_time": _sanitize_hhmm(self.end_time, "19:00"),
            "playlist_name": self.playlist_name.strip(),
            "folder_path": self.folder_path.strip(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ScheduleRule:
        return cls(
            name=_str_or(data.get("name"), "Regla").strip() or "Regla",
            enabled=bool(data.get("enabled", True)),
            start_time=_sanitize_hhmm(_str_or(data.get("start_time"), "07:00"), "07:00"),
            end_time=_sanitize_hhmm(_str_or(data.get("end_time"), "19:00"), "19:00"),
            playlist_name=_str_or(data.get("playlist_name"), "").strip(),
            folder_path=_str_or(data.get("folder_path"), "").strip(),
        )


def _sanitize_hhmm(value: str, fallback: str) -> str:
    parts = value.strip().split(":")
    if len(parts) != 2:
        return fallback
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return fallback
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return fallback
    return f"{h:02d}:{m:02d}"


@dataclass
class MonitorOverride:
    monitor_key: str  # e.g. "1920x1200" or connector name like "DP-1"
    enabled: bool = False
    folder_path: str = ""
    interval_minutes: int | None = None
    random_order: bool | None = None
    playlist_name: str = ""
    transition: TransitionConfig | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "monitor_key": self.monitor_key.strip(),
            "enabled": bool(self.enabled),
            "folder_path": self.folder_path.strip(),
            "playlist_name": self.playlist_name.strip(),
        }
        if self.interval_minutes is not None:
            out["interval_minutes"] = _clamp_int(self.interval_minutes, 1, 1440, 15)
        if self.random_order is not None:
            out["random_order"] = bool(self.random_order)
        if self.transition is not None:
            out["transition"] = self.transition.to_dict()
        return out

    @classmethod
    def from_dict(cls, key: str, data: dict[str, Any]) -> MonitorOverride:
        interval = data.get("interval_minutes")
        rand = data.get("random_order")
        trans = data.get("transition")
        return cls(
            monitor_key=_str_or(data.get("monitor_key"), key).strip() or key,
            enabled=bool(data.get("enabled", False)),
            folder_path=_str_or(data.get("folder_path"), "").strip(),
            interval_minutes=_clamp_int(interval, 1, 1440, 15) if interval is not None else None,
            random_order=bool(rand) if rand is not None else None,
            playlist_name=_str_or(data.get("playlist_name"), "").strip(),
            transition=TransitionConfig.from_dict(trans) if isinstance(trans, dict) else None,
        )


@dataclass
class ShutterConfig:
    version: int = SCHEMA_VERSION
    theme_mode: str = "auto"  # "auto" | "light" | "dark"
    folder_path: str = field(default_factory=default_wallpaper_dir)
    fallback_image: str = field(default_factory=default_fallback_image)
    interval_minutes: int = 15
    random_order: bool = True
    pause_on_maximized: bool = True
    mute_video: bool = True
    paused: bool = False
    fill_mode: str = "crop"
    active_playlist: str = ""
    transition: TransitionConfig = field(default_factory=TransitionConfig)
    monitors: dict[str, MonitorOverride] = field(default_factory=dict)
    playlists: list[Playlist] = field(default_factory=list)
    schedules: list[ScheduleRule] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        fill = self.fill_mode if self.fill_mode in VALID_FILL_MODES else "crop"
        theme = self.theme_mode if self.theme_mode in {"auto", "light", "dark"} else "auto"
        return {
            "version": SCHEMA_VERSION,
            "theme_mode": theme,
            "folder_path": self.folder_path.strip() or default_wallpaper_dir(),
            "fallback_image": self.fallback_image.strip(),
            "interval_minutes": _clamp_int(self.interval_minutes, 1, 1440, 15),
            "random_order": bool(self.random_order),
            "pause_on_maximized": bool(self.pause_on_maximized),
            "mute_video": bool(self.mute_video),
            "paused": bool(self.paused),
            "fill_mode": fill,
            "active_playlist": self.active_playlist.strip(),
            "transition": self.transition.to_dict(),
            "monitors": {k: v.to_dict() for k, v in self.monitors.items()},
            "playlists": [p.to_dict() for p in self.playlists],
            "schedules": [s.to_dict() for s in self.schedules],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ShutterConfig:
        if not isinstance(data, dict):
            return cls()
        raw_monitors = data.get("monitors", {})
        monitors: dict[str, MonitorOverride] = {}
        if isinstance(raw_monitors, dict):
            for key, val in raw_monitors.items():
                if isinstance(val, dict):
                    monitors[str(key)] = MonitorOverride.from_dict(str(key), val)
        raw_playlists = data.get("playlists", [])
        playlists = (
            [Playlist.from_dict(p) for p in raw_playlists if isinstance(p, dict)]
            if isinstance(raw_playlists, list)
            else []
        )
        raw_schedules = data.get("schedules", [])
        schedules = (
            [ScheduleRule.from_dict(s) for s in raw_schedules if isinstance(s, dict)]
            if isinstance(raw_schedules, list)
            else []
        )
        theme = _str_or(data.get("theme_mode"), "auto")
        fill = _str_or(data.get("fill_mode"), "crop")

        return cls(
            version=SCHEMA_VERSION,
            theme_mode=theme if theme in {"auto", "light", "dark"} else "auto",
            folder_path=_str_or(data.get("folder_path"), default_wallpaper_dir()).strip()
            or default_wallpaper_dir(),
            fallback_image=_str_or(data.get("fallback_image"), default_fallback_image()),
            interval_minutes=_clamp_int(data.get("interval_minutes", 15), 1, 1440, 15),
            random_order=bool(data.get("random_order", True)),
            pause_on_maximized=bool(data.get("pause_on_maximized", True)),
            mute_video=bool(data.get("mute_video", True)),
            paused=bool(data.get("paused", False)),
            fill_mode=fill if fill in VALID_FILL_MODES else "crop",
            active_playlist=_str_or(data.get("active_playlist"), "").strip(),
            transition=TransitionConfig.from_dict(data.get("transition")),
            monitors=monitors,
            playlists=playlists,
            schedules=schedules,
        )
