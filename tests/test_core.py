"""Unit, CLI fast-path, and offscreen GUI regression tests for Shutter v0.2.0 Skibidi."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from shutter.core.ipc import (
    load_config,
    load_config_with_notice,
    save_config,
    send_command,
)
from shutter.core.media import (
    detect_media_kind,
    filter_for_playlist,
    list_media_files,
    resolve_active_schedule,
)
from shutter.core.schema import (
    MonitorOverride,
    Playlist,
    ScheduleRule,
    ShutterConfig,
    TransitionConfig,
)

SHUTTER_SH = Path(__file__).resolve().parents[1] / "shutter.sh"


def test_config_roundtrip_and_clamping(tmp_path: Path) -> None:
    cfg = ShutterConfig(
        folder_path=str(tmp_path),
        interval_minutes=99999,
        transition=TransitionConfig(type="invalid", duration_ms=-50, easing="bogus"),
        monitors={
            "DP-1": MonitorOverride(
                monitor_key="DP-1",
                enabled=True,
                interval_minutes=5,
                transition=TransitionConfig(type="wipe", duration_ms=800, easing="linear"),
            )
        },
        playlists=[Playlist(name="Night", media_kind="images", include_pattern="night, dark*")],
        schedules=[
            ScheduleRule(name="Noche", start_time="19:00", end_time="07:00", playlist_name="Night")
        ],
    )
    target = tmp_path / "config.json"
    save_config(cfg, target)
    loaded = load_config(target)

    assert loaded.interval_minutes == 1440
    assert loaded.transition.type == "crossfade"
    assert loaded.transition.duration_ms == 0
    assert loaded.transition.easing == "in_out_cubic"
    assert loaded.monitors["DP-1"].enabled is True
    assert loaded.monitors["DP-1"].transition is not None
    assert loaded.monitors["DP-1"].transition.type == "wipe_right"
    assert loaded.playlists[0].name == "Night"
    assert loaded.schedules[0].start_time == "19:00"


def test_corrupt_config_creates_backup_and_notice(tmp_path: Path) -> None:
    target = tmp_path / "config.json"
    target.write_text("{broken json!!!", encoding="utf-8")

    loaded, notice = load_config_with_notice(target)
    assert loaded.interval_minutes == 15
    assert notice is not None and "corrupt" in notice
    backups = list(tmp_path.glob("config.json.corrupt.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{broken json!!!"


def test_transition_modes_and_pool_normalization() -> None:
    tr = TransitionConfig(
        type="wipe",
        mode="cycle_pool",
        pool=["wipe", "spin_fade", "none", "spin_fade", "split_horizontal"],
    ).normalized()
    assert tr.type == "wipe_right"
    assert tr.mode == "cycle_pool"
    assert tr.pool == ["wipe_right", "spin_fade", "split_horizontal"]


def test_send_command_monotonic_js_safe_us_and_validation(tmp_path: Path) -> None:
    cmd_file = tmp_path / "command.json"
    p1 = send_command("next", monitor="DP-1", path=cmd_file)
    p2 = send_command("pause", monitor="all", path=cmd_file)
    assert p1["action"] == "next"
    assert p1["monitor"] == "DP-1"
    assert p2["id"] > p1["id"]
    # Strictly below JS Number.MAX_SAFE_INTEGER (2^53 - 1)
    assert 1_000_000_000_000_000 < p2["id"] < (2**53 - 1)
    assert cmd_file.is_file()

    with pytest.raises(ValueError):
        send_command("apply", path=cmd_file)


def test_shutter_sh_fast_path_and_monitor_validation(tmp_path: Path) -> None:
    env = {**os.environ, "XDG_CONFIG_HOME": str(tmp_path)}
    res = subprocess.run(
        [str(SHUTTER_SH), "--command", "next", "--monitor", "DP-1"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.returncode == 0
    cmd_path = tmp_path / "shutter" / "command.json"
    data = json.loads(cmd_path.read_text(encoding="utf-8"))
    assert data["action"] == "next"
    assert data["monitor"] == "DP-1"
    assert data["id"] < (2**53 - 1)
    assert len(list((tmp_path / "shutter").glob("seq-*.tick"))) == 1

    bad = subprocess.run(
        [str(SHUTTER_SH), "--command", "next", "--monitor", 'DP-1","evil":1'],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 2


def test_media_listing_and_playlist_filtering_with_files_and_wildcards(tmp_path: Path) -> None:
    (tmp_path / "night_1.png").write_bytes(b"png")
    (tmp_path / "night_22.png").write_bytes(b"png")
    (tmp_path / "day_sky.jpg").write_bytes(b"jpg")
    (tmp_path / "loop.mp4").write_bytes(b"mp4")
    (tmp_path / "anim.gif").write_bytes(b"gif")
    (tmp_path / ".hidden.png").write_bytes(b"png")
    (tmp_path / "notes.txt").write_text("ignore")

    assert detect_media_kind(tmp_path / "loop.mp4") == "video"
    assert detect_media_kind(tmp_path / "anim.gif") == "gif"
    assert detect_media_kind(tmp_path / "day_sky.jpg") == "image"

    all_files = list_media_files(tmp_path)
    assert [p.name for p in all_files] == [
        "anim.gif",
        "day_sky.jpg",
        "loop.mp4",
        "night_1.png",
        "night_22.png",
    ]

    pl_q = Playlist(name="SingleDigit", media_kind="images", include_pattern="night_?.png")
    assert [p.name for p in filter_for_playlist(str(tmp_path), pl_q)] == ["night_1.png"]

    pl_files = Playlist(name="Exact", media_kind="all", files=["day_sky.jpg", "loop.mp4"])
    assert [p.name for p in filter_for_playlist(str(tmp_path), pl_files)] == [
        "day_sky.jpg",
        "loop.mp4",
    ]


def test_schedule_overnight_resolution() -> None:
    rules = [
        ScheduleRule(
            name="Día", enabled=True, start_time="07:00", end_time="19:00", playlist_name="Day"
        ),
        ScheduleRule(
            name="Noche", enabled=True, start_time="19:00", end_time="07:00", playlist_name="Night"
        ),
    ]
    assert resolve_active_schedule(rules, now=datetime(2026, 12, 12, 12, 0)).name == "Día"
    assert resolve_active_schedule(rules, now=datetime(2026, 12, 12, 23, 30)).name == "Noche"
    assert resolve_active_schedule(rules, now=datetime(2026, 12, 12, 3, 15)).name == "Noche"


def test_gui_rules_rename_delete_and_close_event_flushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    from PySide6.QtWidgets import QApplication

    from shutter.gui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    assert app is not None

    cfg = ShutterConfig(
        folder_path=str(tmp_path),
        active_playlist="OldPl",
        playlists=[Playlist(name="OldPl", include_pattern="night")],
        schedules=[
            ScheduleRule(
                name="Noche", enabled=True, start_time="19:00", end_time="07:00", playlist_name="OldPl"
            )
        ],
    )
    win = MainWindow(cfg, startup_notice="respaldo de prueba")
    assert "respaldo de prueba" in win.statusBar().currentMessage()

    # Rename playlist -> must propagate to schedules, active_playlist, and combo_sc_playlist
    win.tab_rules.edit_pl_name.setText("NewPl")
    assert cfg.playlists[0].name == "NewPl"
    assert cfg.active_playlist == "NewPl"
    assert cfg.schedules[0].playlist_name == "NewPl"
    assert win.tab_rules.combo_sc_playlist.findData("NewPl") >= 0

    # Delete last playlist -> fields cleared & disabled, references cleared
    win.tab_rules._delete_playlist()
    assert len(cfg.playlists) == 0
    assert cfg.active_playlist == ""
    assert cfg.schedules[0].playlist_name == ""
    assert win.tab_rules.edit_pl_name.text() == ""
    assert not win.tab_rules.edit_pl_name.isEnabled()

    # Unsaved dirty change must flush synchronously on close()
    win._dirty = True
    win.close()
    saved = load_config(tmp_path / "shutter" / "config.json")
    assert saved.active_playlist == ""
    assert len(saved.playlists) == 0
