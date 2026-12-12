"""Unit, CLI fast-path, and offscreen GUI regression tests for Shutter v1.1.0 Hikari."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from shutter import __codename__, __version__
from shutter.core.ipc import (
    WALLPAPER_PLUGIN_ID,
    activate_plasma_wallpaper_plugin,
    find_inactive_plasma_desktops,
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


def test_invalid_field_types_and_non_object_config_json(tmp_path: Path) -> None:
    # Valid JSON with hostile/null field types & Infinity must not crash
    weird = tmp_path / "weird.json"
    weird.write_text(
        '{"playlists": null, "schedules": 123, "interval_minutes": Infinity, '
        '"folder_path": null, "theme_mode": 42, "fill_mode": null, '
        '"monitors": {"DP-1": {"enabled": true, "interval_minutes": Infinity}}}',
        encoding="utf-8",
    )
    loaded, notice = load_config_with_notice(weird)
    assert notice is None
    assert loaded.playlists == []
    assert loaded.schedules == []
    assert loaded.interval_minutes == 15
    assert loaded.theme_mode == "auto"
    assert loaded.fill_mode == "crop"
    assert loaded.folder_path != "None"
    assert loaded.monitors["DP-1"].interval_minutes == 15

    # Playlist with non-list files recovers cleanly; mixed list drops non-str/blank entries
    pl_weird = tmp_path / "pl_weird.json"
    pl_weird.write_text(
        '{"playlists": ['
        '{"name": null, "files": null, "media_kind": 99},'
        '{"name": "Imgs", "files": ["a.png", "", "  ", 123, null], "media_kind": "images"}'
        '], "theme_mode": "dark", "fill_mode": "fit", "folder_path": "   "}',
        encoding="utf-8",
    )
    loaded_pl, notice_pl = load_config_with_notice(pl_weird)
    assert notice_pl is None
    assert loaded_pl.theme_mode == "dark"
    assert loaded_pl.fill_mode == "fit"
    assert loaded_pl.folder_path.endswith("/Pictures/Wallpapers")
    assert loaded_pl.playlists[0].name == "Sin nombre"
    assert loaded_pl.playlists[0].files == []
    assert loaded_pl.playlists[0].media_kind == "all"
    assert loaded_pl.playlists[1].files == ["a.png"]
    assert loaded_pl.playlists[1].media_kind == "images"

    # Non-dict JSON root (e.g. list or null) triggers corrupt recovery + backup
    list_root = tmp_path / "list_root.json"
    list_root.write_text("[1, 2, 3]", encoding="utf-8")
    loaded_root, notice_root = load_config_with_notice(list_root)
    assert loaded_root.interval_minutes == 15
    assert notice_root is not None and "corrupt" in notice_root
    assert len(list(tmp_path.glob("list_root.json.corrupt.*"))) == 1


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
    env.pop("USER", None)  # Must work under `set -u` even without $USER (e.g. systemd)

    res = subprocess.run(
        [str(SHUTTER_SH), "--monitor", "DP-1", "--command", "next"],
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
    assert stat.S_IMODE(cmd_path.stat().st_mode) == 0o600
    assert len(list((tmp_path / "shutter").glob("seq-*.tick"))) == 1

    # Global pause/resume persists config.json; per-monitor pause must NOT clobber global paused
    subprocess.run([str(SHUTTER_SH), "--command=pause"], env=env, check=True)
    assert load_config(tmp_path / "shutter" / "config.json").paused is True

    subprocess.run([str(SHUTTER_SH), "--command", "resume"], env=env, check=True)
    assert load_config(tmp_path / "shutter" / "config.json").paused is False

    subprocess.run(
        [str(SHUTTER_SH), "--command", "pause", "--monitor=HDMI-A-1"],
        env=env,
        check=True,
    )
    assert load_config(tmp_path / "shutter" / "config.json").paused is False
    cmd_mon = json.loads(cmd_path.read_text(encoding="utf-8"))
    assert cmd_mon["action"] == "pause" and cmd_mon["monitor"] == "HDMI-A-1"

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


def test_plasma_desktop_detection_and_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    appletsrc = tmp_path / "plasma-org.kde.plasma.desktop-appletsrc"
    appletsrc.write_text(
        "\n".join(
            [
                "[Containments][1]",
                "lastScreen=0",
                "plugin=org.kde.plasma.folder",
                "wallpaperplugin=org.kde.image",
                "",
                "[Containments][2]",
                "lastScreen=1",
                "plugin=org.kde.plasma.folder",
                f"wallpaperplugin={WALLPAPER_PLUGIN_ID}",
                "",
                "[Containments][3]",
                "lastScreen=-1",
                "plugin=org.kde.desktopcontainment",
                "wallpaperplugin=org.kde.image",
                "",
                "[Containments][174]",
                "lastScreen=0",
                "plugin=org.kde.panel",
                "wallpaperplugin=org.kde.image",
                "",
                "[Containments][174][Applets][177]",
                "plugin=org.kde.plasma.systemtray",
                "wallpaperplugin=org.kde.image",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert find_inactive_plasma_desktops(appletsrc) == ["org.kde.image"]
    assert find_inactive_plasma_desktops(tmp_path / "missing") == []

    # Missing qdbus returns (False, ...)
    import shutil

    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    ok_missing, msg_missing = activate_plasma_wallpaper_plugin()
    assert not ok_missing and "qdbus" in msg_missing

    # Mocked qdbus invocation passes evaluateScript with expected plugin id
    seen_cmd: list[str] = []

    def fake_run(cmd: list[str], **_kwargs):  # type: ignore[no-untyped-def]
        seen_cmd.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/qdbus" if cmd == "qdbus" else None)
    monkeypatch.setattr(subprocess, "run", fake_run)
    ok, _msg = activate_plasma_wallpaper_plugin()
    assert ok is True
    assert seen_cmd[:4] == [
        "/usr/bin/qdbus",
        "org.kde.plasmashell",
        "/PlasmaShell",
        "org.kde.PlasmaShell.evaluateScript",
    ]
    assert WALLPAPER_PLUGIN_ID in seen_cmd[4]


def test_gui_rules_rename_delete_and_close_event_flushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    from PySide6.QtWidgets import QApplication

    from shutter.gui.app import _load_app_icon
    from shutter.gui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    assert app is not None
    assert not _load_app_icon().isNull()

    # Inactive Plasma plugin in appletsrc must surface warning banner on startup
    (tmp_path / "plasma-org.kde.plasma.desktop-appletsrc").write_text(
        "[Containments][1]\nlastScreen=0\nplugin=org.kde.plasma.folder\nwallpaperplugin=org.kde.image\n",
        encoding="utf-8",
    )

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
    assert __version__ == "1.1.0" and __codename__ == "Hikari"
    assert "Hikari" in win.windowTitle()
    assert "respaldo de prueba" in win.statusBar().currentMessage()
    assert not win.tab_general.plugin_banner.isHidden()
    assert "org.kde.image" in win.tab_general.lbl_plugin_warn.text()

    # Clicking "Activar plugin en Plasma" hides the banner and sends reload
    import shutter.gui.main_window as mw_mod

    monkeypatch.setattr(mw_mod, "activate_plasma_wallpaper_plugin", lambda: (True, "ok"))
    win.tab_general.btn_activate_plugin.click()
    assert win.tab_general.plugin_banner.isHidden()
    cmd_after = json.loads((tmp_path / "shutter" / "command.json").read_text(encoding="utf-8"))
    assert cmd_after["action"] == "reload"

    # Clearing edit_pl_name mid-edit must NOT synthesize a bogus name or break schedule links
    win.tab_rules.edit_pl_name.setText("")
    assert cfg.playlists[0].name == "OldPl"
    assert cfg.active_playlist == "OldPl"
    assert cfg.schedules[0].playlist_name == "OldPl"

    # Committing an empty name restores the previous name cleanly
    win.tab_rules.edit_pl_name.editingFinished.emit()
    assert cfg.playlists[0].name == "OldPl"
    assert win.tab_rules.edit_pl_name.text() == "OldPl"

    # Rename playlist -> must propagate on editingFinished to schedules, active_playlist, combo
    win.tab_rules.edit_pl_name.setText("NewPl")
    win.tab_rules.edit_pl_name.editingFinished.emit()
    assert cfg.playlists[0].name == "NewPl"
    assert cfg.active_playlist == "NewPl"
    assert cfg.schedules[0].playlist_name == "NewPl"
    assert win.tab_rules.combo_sc_playlist.findData("NewPl") >= 0

    # Adding a second playlist and trying to duplicate "NewPl" deduplicates automatically
    win.tab_rules._add_playlist()
    win.tab_rules.edit_pl_name.setText("NewPl")
    win.tab_rules.edit_pl_name.editingFinished.emit()
    assert cfg.playlists[1].name == "NewPl (2)"
    assert cfg.schedules[0].playlist_name == "NewPl"

    # Delete second playlist, then delete first -> fields cleared & disabled, references cleared
    win.tab_rules._delete_playlist()
    win.tab_rules._delete_playlist()
    assert len(cfg.playlists) == 0
    assert cfg.active_playlist == ""
    assert cfg.schedules[0].playlist_name == ""
    assert win.tab_rules.edit_pl_name.text() == ""
    assert not win.tab_rules.edit_pl_name.isEnabled()

    # MonitorsTab: spin_trans_ms disabled while inheriting global transition, enabled when overridden
    win.tab_monitors.chk_override.setChecked(True)
    win.tab_monitors.combo_trans.setCurrentIndex(0)  # "(Heredar transición global)"
    assert not win.tab_monitors.spin_trans_ms.isEnabled()
    crossfade_idx = win.tab_monitors.combo_trans.findData("crossfade")
    win.tab_monitors.combo_trans.setCurrentIndex(crossfade_idx)
    assert win.tab_monitors.spin_trans_ms.isEnabled()

    # Pending playlist rename without editingFinished must still flush on close()
    win.tab_rules._add_playlist()
    win._dirty = False
    win.tab_rules.edit_pl_name.setText("FlushedOnClose")
    win.close()
    saved = load_config(tmp_path / "shutter" / "config.json")
    assert saved.active_playlist == ""
    assert [p.name for p in saved.playlists] == ["FlushedOnClose"]
