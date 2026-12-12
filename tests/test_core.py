"""Unit and hardening tests for Shutter v0.2.0 Skibidi."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from shutter.core.ipc import load_config, save_config, send_command
from shutter.core.media import (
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


def test_config_roundtrip_and_clamping(tmp_path: Path) -> None:
    cfg = ShutterConfig(
        folder_path=str(tmp_path),
        interval_minutes=99999,
        transition=TransitionConfig(type="invalid", duration_ms=-50, easing="bogus"),
        monitors={
            "1920x1200": MonitorOverride(
                monitor_key="1920x1200",
                enabled=True,
                interval_minutes=5,
                transition=TransitionConfig(type="wipe", duration_ms=800, easing="linear"),
            )
        },
        playlists=[Playlist(name="Night", media_kind="images", include_pattern="night, dark*")],
        schedules=[ScheduleRule(name="Noche", start_time="19:00", end_time="07:00", playlist_name="Night")],
    )
    target = tmp_path / "config.json"
    save_config(cfg, target)
    loaded = load_config(target)

    assert loaded.interval_minutes == 1440
    assert loaded.transition.type == "crossfade"
    assert loaded.transition.duration_ms == 0
    assert loaded.transition.easing == "in_out_cubic"
    assert loaded.monitors["1920x1200"].enabled is True
    assert loaded.monitors["1920x1200"].transition is not None
    assert loaded.monitors["1920x1200"].transition.type == "wipe_right"
    assert loaded.playlists[0].name == "Night"
    assert loaded.schedules[0].start_time == "19:00"


def test_corrupt_config_creates_backup_instead_of_losing_data(tmp_path: Path) -> None:
    target = tmp_path / "config.json"
    target.write_text("{broken json!!!", encoding="utf-8")

    loaded = load_config(target)
    assert loaded.interval_minutes == 15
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


def test_send_command_monotonic_ns_and_validation(tmp_path: Path) -> None:
    cmd_file = tmp_path / "command.json"
    p1 = send_command("next", monitor="1920x1200", path=cmd_file)
    p2 = send_command("pause", monitor="all", path=cmd_file)
    assert p1["action"] == "next"
    assert p1["monitor"] == "1920x1200"
    assert p2["id"] > p1["id"]
    assert p2["id"] > 1_000_000_000_000_000  # nanoseconds
    assert cmd_file.is_file()

    with pytest.raises(ValueError):
        send_command("rm_rf", path=cmd_file)


def test_media_listing_and_playlist_filtering(tmp_path: Path) -> None:
    (tmp_path / "night_city.png").write_bytes(b"png")
    (tmp_path / "day_sky.jpg").write_bytes(b"jpg")
    (tmp_path / "loop.mp4").write_bytes(b"mp4")
    (tmp_path / ".hidden.png").write_bytes(b"png")
    (tmp_path / "notes.txt").write_text("ignore")

    all_files = list_media_files(tmp_path)
    assert [p.name for p in all_files] == ["day_sky.jpg", "loop.mp4", "night_city.png"]

    pl = Playlist(name="NightStatic", media_kind="images", include_pattern="night*")
    filtered = filter_for_playlist(str(tmp_path), pl)
    assert [p.name for p in filtered] == ["night_city.png"]


def test_schedule_overnight_resolution() -> None:
    rules = [
        ScheduleRule(name="Día", enabled=True, start_time="07:00", end_time="19:00", playlist_name="Day"),
        ScheduleRule(name="Noche", enabled=True, start_time="19:00", end_time="07:00", playlist_name="Night"),
    ]
    assert resolve_active_schedule(rules, now=datetime(2026, 12, 12, 12, 0)).name == "Día"
    assert resolve_active_schedule(rules, now=datetime(2026, 12, 12, 23, 30)).name == "Noche"
    assert resolve_active_schedule(rules, now=datetime(2026, 12, 12, 3, 15)).name == "Noche"
