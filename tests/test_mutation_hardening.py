"""Boundary, state, and error-path tests for Shutter core modules."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from shutter.core import ipc
from shutter.core.media import (
    filter_for_playlist,
    list_media_files,
    resolve_active_schedule,
)
from shutter.core.schema import (
    ANIMATED_TRANSITIONS,
    SCHEMA_VERSION,
    MonitorOverride,
    Playlist,
    ScheduleRule,
    ShutterConfig,
    TransitionConfig,
    _clamp_int,
    _sanitize_hhmm,
    default_fallback_image,
    default_wallpaper_dir,
)
from shutter.main import build_parser, main

# =============================================================================
# schema.py boundary & normalization invariants
# =============================================================================


def test_schema_constants_and_defaults() -> None:
    assert SCHEMA_VERSION == 1
    assert "none" not in ANIMATED_TRANSITIONS
    assert len(ANIMATED_TRANSITIONS) == 18
    assert default_wallpaper_dir().endswith("/Pictures/Wallpapers")
    assert default_fallback_image().endswith("/win98-wallpaper.jpg")


def test_clamp_int_exact_boundaries_and_invalid() -> None:
    assert _clamp_int(0, 1, 1440, 15) == 1
    assert _clamp_int(1, 1, 1440, 15) == 1
    assert _clamp_int(1440, 1, 1440, 15) == 1440
    assert _clamp_int(1441, 1, 1440, 15) == 1440
    assert _clamp_int("not-a-number", 1, 1440, 15) == 15
    assert _clamp_int(None, 0, 5000, 650) == 650
    assert _clamp_int(float("inf"), 1, 1440, 15) == 15
    assert _clamp_int(float("-inf"), 1, 1440, 15) == 15
    assert _clamp_int(float("nan"), 1, 1440, 15) == 15
    assert _clamp_int(True, 1, 1440, 15) == 15
    assert _clamp_int(False, 0, 5000, 650) == 650


def test_transition_config_boundaries_and_non_dict() -> None:
    default_tr = TransitionConfig()
    assert default_tr.duration_ms == 650
    assert TransitionConfig.from_dict(None) == default_tr

    clamped_hi = TransitionConfig(duration_ms=5001).normalized()
    assert clamped_hi.duration_ms == 5000

    bad_dur = TransitionConfig(duration_ms="abc").normalized()  # type: ignore[arg-type]
    assert bad_dur.duration_ms == 650

    from_hi = TransitionConfig.from_dict({"duration_ms": 5001})
    assert from_hi.duration_ms == 5000
    from_missing = TransitionConfig.from_dict({})
    assert from_missing.duration_ms == 650
    from_bad = TransitionConfig.from_dict({"duration_ms": "xyz"})
    assert from_bad.duration_ms == 650


def test_playlist_and_schedule_sanitization_boundaries() -> None:
    pl = Playlist(name="   ", media_kind="bogus")
    d = pl.to_dict()
    assert d["name"] == "Sin nombre"
    assert d["media_kind"] == "all"

    pl_valid = Playlist(name="Fotos", media_kind="images")
    assert pl_valid.to_dict()["media_kind"] == "images"

    sc_default = ScheduleRule(name="   ")
    assert sc_default.enabled is True
    assert sc_default.to_dict()["name"] == "Regla"
    sc_from = ScheduleRule.from_dict({"name": "  "})
    assert sc_from.name == "Regla"
    assert sc_from.enabled is True

    # _sanitize_hhmm exact edges
    assert _sanitize_hhmm("00:00", "07:00") == "00:00"
    assert _sanitize_hhmm("23:59", "07:00") == "23:59"
    assert _sanitize_hhmm("24:00", "07:00") == "07:00"
    assert _sanitize_hhmm("-1:00", "07:00") == "07:00"
    assert _sanitize_hhmm("12:60", "07:00") == "07:00"
    assert _sanitize_hhmm("12:-1", "07:00") == "07:00"
    assert _sanitize_hhmm("12:xx", "07:00") == "07:00"
    assert _sanitize_hhmm("1200", "07:00") == "07:00"


def test_monitor_override_boundaries_separately() -> None:
    ov_default = MonitorOverride(monitor_key="DP-1")
    assert ov_default.enabled is False

    ov_lo = MonitorOverride(monitor_key="DP-1", interval_minutes=0).to_dict()
    assert ov_lo["interval_minutes"] == 1
    ov_hi = MonitorOverride(monitor_key="DP-1", interval_minutes=1441).to_dict()
    assert ov_hi["interval_minutes"] == 1440
    ov_bad = MonitorOverride(monitor_key="DP-1", interval_minutes="bad").to_dict()  # type: ignore[arg-type]
    assert ov_bad["interval_minutes"] == 15

    ov_from = MonitorOverride.from_dict(
        "DP-2", {"monitor_key": "   ", "interval_minutes": 0}
    )
    assert ov_from.monitor_key == "DP-2"
    assert ov_from.enabled is False
    assert ov_from.interval_minutes == 1

    assert MonitorOverride.from_dict("DP-2", {"interval_minutes": 1441}).interval_minutes == 1440
    assert MonitorOverride.from_dict("DP-2", {"interval_minutes": "bad"}).interval_minutes == 15


def test_shutter_config_defaults_to_dict_and_from_dict_separately() -> None:
    cfg = ShutterConfig()
    assert cfg.random_order is True
    assert cfg.pause_on_maximized is True
    assert cfg.mute_video is True
    assert cfg.paused is False
    assert cfg.interval_minutes == 15

    assert ShutterConfig.from_dict(None).interval_minutes == 15
    empty_loaded = ShutterConfig.from_dict({})
    assert empty_loaded.interval_minutes == 15
    assert empty_loaded.random_order is True
    assert empty_loaded.pause_on_maximized is True
    assert empty_loaded.mute_video is True
    assert empty_loaded.paused is False

    assert ShutterConfig.from_dict({"interval_minutes": 0}).interval_minutes == 1
    assert ShutterConfig.from_dict({"interval_minutes": 1441}).interval_minutes == 1440
    assert ShutterConfig.from_dict({"interval_minutes": "x"}).interval_minutes == 15

    # to_dict clamping & fallbacks independently of from_dict
    raw = ShutterConfig(
        folder_path="   ",
        fill_mode="invalid",
        theme_mode="invalid",
        interval_minutes=0,
    ).to_dict()
    assert raw["folder_path"] == default_wallpaper_dir()
    assert raw["fill_mode"] == "crop"
    assert raw["theme_mode"] == "auto"
    assert raw["interval_minutes"] == 1

    raw_valid = ShutterConfig(
        fill_mode="fit", theme_mode="dark", interval_minutes=1441
    ).to_dict()
    assert raw_valid["fill_mode"] == "fit"
    assert raw_valid["theme_mode"] == "dark"
    assert raw_valid["interval_minutes"] == 1440

    raw_bad = ShutterConfig(interval_minutes="oops").to_dict()  # type: ignore[arg-type]
    assert raw_bad["interval_minutes"] == 15


# =============================================================================
# ipc.py error paths, tick rotation, UTF-8/indent formatting, and monotonic clock
# =============================================================================


def test_ipc_paths_and_monotonic_same_microsecond(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert ipc.command_file_path() == tmp_path / "shutter" / "command.json"

    frozen_ns = 1_700_000_000_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: frozen_ns)
    monkeypatch.setattr(ipc, "_last_command_id", 0)

    first = ipc._next_command_id_us()
    second = ipc._next_command_id_us()
    assert first == 1_700_000_000_000_000
    assert second == first + 1


def test_ipc_atomic_write_format_cleanup_and_tick_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "config.json"
    cfg = ShutterConfig(playlists=[Playlist(name="Día")])
    returned = ipc.save_config(cfg, target)
    assert returned == target

    text = target.read_text(encoding="utf-8")
    assert '"Día"' in text  # ensure_ascii=False
    assert '\n  "version": 1,' in text  # indent=2

    # Second save must rotate tick leaving exactly 1 .tick file (kills != -> ==)
    ipc.save_config(cfg, target)
    ticks = list(tmp_path.glob("seq-*.tick"))
    assert len(ticks) == 1

    # Simulate os.replace failure: temp file must be unlinked and exception re-raised
    def boom(_src: str, _dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        ipc._atomic_write_json(target, {"a": 1})
    leftovers = list(tmp_path.glob(".config.json.*"))
    assert leftovers == []


def test_ipc_load_config_oserror_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "nope.json"
    cfg_missing, notice_missing = ipc.load_config_with_notice(missing)
    assert isinstance(cfg_missing, ShutterConfig)
    assert notice_missing is None

    # Corrupt JSON when shutil.copy2 fails still returns defaults + degraded notice
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{bad", encoding="utf-8")
    monkeypatch.setattr(shutil, "copy2", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("ro")))
    cfg_c, notice_c = ipc.load_config_with_notice(corrupt)
    assert isinstance(cfg_c, ShutterConfig)
    assert notice_c is not None and "respaldo:" not in notice_c

    # Unreadable file (OSError on read_text) returns defaults + None
    monkeypatch.setattr(
        Path, "read_text", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("eacces"))
    )
    cfg_err, notice_err = ipc.load_config_with_notice(corrupt)
    assert isinstance(cfg_err, ShutterConfig)
    assert notice_err is None


def test_ipc_plasma_detection_oserror_and_activation_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    appletsrc = tmp_path / "plasma-org.kde.plasma.desktop-appletsrc"
    appletsrc.write_text("[Containments][1]\nplugin=org.kde.plasma.folder\n", encoding="utf-8")

    # Unreadable appletsrc returns [] cleanly (kills except->pass and return->None)
    monkeypatch.setattr(
        Path, "read_text", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("eacces"))
    )
    assert ipc.find_inactive_plasma_desktops(appletsrc) == []

    # Verify subprocess.run safety kwargs (capture_output, text, timeout=5, check=False)
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/qdbus6" if cmd == "qdbus6" else None)
    seen_kwargs: dict[str, object] = {}

    def ok_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_kwargs.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", ok_run)
    ok, msg = ipc.activate_plasma_wallpaper_plugin()
    assert ok is True and ipc.WALLPAPER_PLUGIN_ID in msg
    assert seen_kwargs == {
        "capture_output": True,
        "text": True,
        "timeout": 5,
        "check": False,
    }

    # Timeout / SubprocessError returns (False, reason)
    def timeout_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(subprocess, "run", timeout_run)
    ok_to, msg_to = ipc.activate_plasma_wallpaper_plugin()
    assert ok_to is False and "timed out" in msg_to

    # Non-zero exit code: stderr priority, stdout fallback, exit-code fallback
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 2, stdout="out", stderr="dbus err\n"),
    )
    assert ipc.activate_plasma_wallpaper_plugin() == (False, "dbus err")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 3, stdout="out err\n", stderr=""),
    )
    assert ipc.activate_plasma_wallpaper_plugin() == (False, "out err")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 4, stdout="", stderr=""),
    )
    assert ipc.activate_plasma_wallpaper_plugin() == (False, "código de salida 4")


# =============================================================================
# media.py animated filter, substring pattern, OSError, and minute-exact schedules
# =============================================================================


def test_media_missing_dir_oserror_animated_and_substring_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert list_media_files(tmp_path / "does_not_exist") == []

    (tmp_path / "photo.png").write_bytes(b"p")
    (tmp_path / "clip.mp4").write_bytes(b"v")
    (tmp_path / "anim.gif").write_bytes(b"g")
    (tmp_path / "sunset_beach.jpg").write_bytes(b"j")

    animated = list_media_files(tmp_path, media_kind="animated")
    assert [p.name for p in animated] == ["anim.gif", "clip.mp4"]

    # Substring match (no * or ?) and wildcard * match
    pl_sub = Playlist(name="Sub", include_pattern="beach")
    assert [p.name for p in filter_for_playlist(str(tmp_path), pl_sub)] == ["sunset_beach.jpg"]

    pl_star = Playlist(name="Star", include_pattern="sun*")
    assert [p.name for p in filter_for_playlist(str(tmp_path), pl_star)] == ["sunset_beach.jpg"]

    monkeypatch.setattr(
        Path, "iterdir", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("perm"))
    )
    assert list_media_files(tmp_path) == []


def test_schedule_exact_minute_boundaries_and_edge_cases() -> None:
    # Equal start/end always matches; malformed rule is skipped cleanly
    rules_edge = [
        ScheduleRule(name="Bad", enabled=True, start_time="invalid", end_time="19:00"),
        ScheduleRule(name="AllDay", enabled=True, start_time="00:00", end_time="00:00"),
    ]
    matched_edge = resolve_active_schedule(rules_edge, now=datetime(2026, 12, 12, 14, 0))
    assert matched_edge is not None and matched_edge.name == "AllDay"

    # Daytime exact boundaries: 07:15 -> 08:10 (kills 60->61 and +->- arithmetic mutants!)
    day_rules = [
        ScheduleRule(name="Morning", enabled=True, start_time="07:15", end_time="08:10"),
    ]
    assert resolve_active_schedule(day_rules, now=datetime(2026, 12, 12, 7, 14)) is None
    assert resolve_active_schedule(day_rules, now=datetime(2026, 12, 12, 7, 15)) is not None
    assert resolve_active_schedule(day_rules, now=datetime(2026, 12, 12, 8, 9)) is not None
    assert resolve_active_schedule(day_rules, now=datetime(2026, 12, 12, 8, 10)) is None

    # Exact HH:59 -> (HH+1):00 rollover (kills 60->59 arithmetic mutant!)
    hour_rules = [
        ScheduleRule(name="EightToNine", enabled=True, start_time="08:00", end_time="09:00"),
    ]
    assert resolve_active_schedule(hour_rules, now=datetime(2026, 12, 12, 7, 59)) is None
    assert resolve_active_schedule(hour_rules, now=datetime(2026, 12, 12, 8, 0)) is not None
    assert resolve_active_schedule(hour_rules, now=datetime(2026, 12, 12, 8, 59)) is not None
    assert resolve_active_schedule(hour_rules, now=datetime(2026, 12, 12, 9, 0)) is None

    # Overnight exact boundaries: 22:30 -> 06:15 (kills >= -> > and < -> <=)
    night_rules = [
        ScheduleRule(name="Night", enabled=True, start_time="22:30", end_time="06:15"),
    ]
    assert resolve_active_schedule(night_rules, now=datetime(2026, 12, 12, 22, 29)) is None
    assert resolve_active_schedule(night_rules, now=datetime(2026, 12, 12, 22, 30)) is not None
    assert resolve_active_schedule(night_rules, now=datetime(2026, 12, 12, 6, 14)) is not None
    assert resolve_active_schedule(night_rules, now=datetime(2026, 12, 12, 6, 15)) is None


# =============================================================================
# main.py CLI paths
# =============================================================================


def test_main_cli_commands_and_gui_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    parser = build_parser()
    parsed = parser.parse_args(["--command", "pause", "--monitor", "DP-1"])
    assert parsed.command == "pause"
    assert parsed.monitor == "DP-1"

    # --command pause --monitor DP-1 must NOT clobber global paused flag in config.json
    assert main(["--command", "pause", "--monitor", "DP-1"]) == 0
    assert ipc.load_config().paused is False
    cmd = json.loads(ipc.command_file_path().read_text(encoding="utf-8"))
    assert cmd["action"] == "pause" and cmd["monitor"] == "DP-1"

    # Global --command pause persists paused=True; --command resume persists paused=False
    assert main(["--command", "pause"]) == 0
    assert ipc.load_config().paused is True
    assert main(["--command", "resume"]) == 0
    assert ipc.load_config().paused is False

    # --command next does not flip paused to True
    assert main(["--command", "next"]) == 0
    assert ipc.load_config().paused is False

    # GUI path delegates theme_mode and returns its exit code
    import shutter.gui.app as gui_app

    seen_theme: list[str | None] = []

    def fake_run_gui(*, theme_mode: str | None = None) -> int:
        seen_theme.append(theme_mode)
        return 42

    monkeypatch.setattr(gui_app, "run_gui", fake_run_gui)
    assert main(["--theme", "dark"]) == 42
    assert seen_theme == ["dark"]

    # Subprocess execution of module entrypoint (__main__ guard + sys.argv[1:])
    proc = subprocess.run(
        [sys.executable, "-m", "shutter.main", "--command", "next"],
        env={**os.environ, "XDG_CONFIG_HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Sent command 'next'" in proc.stdout
