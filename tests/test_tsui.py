"""Tsui IPC (tsui.sock) routing, Plasma fallback, and Tsui palette parsing."""

from __future__ import annotations

import socket
import threading
from pathlib import Path

import pytest

from shutter.core import ipc
from shutter.core.schema import MonitorOverride, ShutterConfig
from shutter.gui import theme


class FakeTsui:
    """One-shot-per-connection Unix socket server that records request lines."""

    def __init__(self, path: Path, reply: bytes = b"OK\n") -> None:
        self.requests: list[str] = []
        self._reply = reply
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(path))
        self._srv.listen(4)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            with conn:
                self.requests.append(conn.makefile("rb").readline().decode().rstrip("\n"))
                conn.sendall(self._reply)

    def close(self) -> None:
        self._srv.close()


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    rt = tmp_path / "rt"
    rt.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    return rt


def test_tsui_absent_returns_none_and_next_uses_plasma_file(runtime: Path, tmp_path: Path) -> None:
    assert ipc.tsui_socket_path() is None
    assert ipc.tsui_set_wallpaper("DP-1", tmp_path / "a.png") == (False, "tsui.sock not found")
    target = tmp_path / "command.json"
    payload = ipc.send_command("next", monitor="DP-1", path=target)
    assert target.is_file() and payload["monitor"] == "DP-1"


def test_tsui_wallpaper_roundtrip_per_output(runtime: Path, tmp_path: Path) -> None:
    srv = FakeTsui(runtime / "tsui.sock")
    try:
        img = tmp_path / "a.png"
        assert ipc.tsui_set_wallpaper("DP-1", img) == (True, "OK")
        assert srv.requests == [f"wallpaper DP-1 {img.resolve()}"]
    finally:
        srv.close()


def test_tsui_err_reply_and_invalid_input(runtime: Path, tmp_path: Path) -> None:
    srv = FakeTsui(runtime / "tsui.sock", reply=b"ERR no such output\n")
    try:
        assert ipc.tsui_set_wallpaper("HDMI-9", tmp_path / "a.png") == (False, "ERR no such output")
        assert ipc.tsui_set_wallpaper("bad name", tmp_path / "a.png")[0] is False
        assert ipc.tsui_set_wallpaper("DP-1", "/tmp/x\ny")[0] is False
        assert len(srv.requests) == 1  # invalid input never reaches the socket
    finally:
        srv.close()


def test_tsui_connection_refused_is_reported(runtime: Path, tmp_path: Path) -> None:
    stale = runtime / "tsui.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.bind(str(stale))  # socket file remains after close, nobody listening
    ok, msg = ipc.tsui_set_wallpaper("all", tmp_path / "a.png")
    assert ok is False and msg


def test_send_next_routes_to_tsui_all_and_per_monitor(
    runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gen, mon = tmp_path / "gen", tmp_path / "mon"
    gen.mkdir()
    mon.mkdir()
    (gen / "g.png").write_bytes(b"x")
    (mon / "m.png").write_bytes(b"x")
    cfg = ShutterConfig(folder_path=str(gen))
    cfg.monitors["DP-1"] = MonitorOverride("DP-1", enabled=True, folder_path=str(mon))
    monkeypatch.setattr(ipc, "load_config", lambda *_a: cfg)
    srv = FakeTsui(runtime / "tsui.sock")
    try:
        ipc.send_command("next")
        ipc.send_command("next", monitor="DP-1")
        assert srv.requests == [
            f"wallpaper all {(gen / 'g.png').resolve()}",
            f"wallpaper DP-1 {(mon / 'm.png').resolve()}",
        ]
        assert not ipc.command_file_path().exists()  # Plasma file path untouched
    finally:
        srv.close()


def test_send_next_raises_on_tsui_err_and_empty_folder(
    runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "w"
    folder.mkdir()
    monkeypatch.setattr(ipc, "load_config", lambda *_a: ShutterConfig(folder_path=str(folder)))
    srv = FakeTsui(runtime / "tsui.sock", reply=b"ERR boom\n")
    try:
        with pytest.raises(RuntimeError, match="no images"):
            ipc.send_command("next")
        (folder / "a.png").write_bytes(b"x")
        with pytest.raises(RuntimeError, match="ERR boom"):
            ipc.send_command("next")
    finally:
        srv.close()


def test_non_next_actions_still_use_command_file_under_tsui(runtime: Path, tmp_path: Path) -> None:
    srv = FakeTsui(runtime / "tsui.sock")
    try:
        payload = ipc.send_command("reload")
        assert payload["action"] == "reload" and ipc.command_file_path().is_file()
        assert srv.requests == []
    finally:
        srv.close()


def test_tsui_palette_defaults_and_parsing(tmp_path: Path) -> None:
    t = theme.load_tsui_tokens(tmp_path / "missing.toml")
    assert (t.window, t.view, t.accent, t.text, t.muted_text) == (
        "#0F1115", "#161920", "#7AA2F7", "#E6E9EF", "#8B92A5",
    )  # fmt: skip
    assert (t.button, t.bevel_light, t.bevel_dark, t.mode) == (
        "#1E232D", "#3A4152", "#080A0D", "dark",
    )  # fmt: skip

    cfg = tmp_path / "config.toml"
    cfg.write_text('bg = "#000001"\naccent = "red"\n[colors]\ntext = "#ABCDEF"\n', encoding="utf-8")
    t2 = theme.load_tsui_tokens(cfg)
    assert t2.window == "#000001"  # top-level override
    assert t2.accent == "#7AA2F7"  # invalid value -> default
    assert t2.text == "#ABCDEF"  # [colors] table

    cfg.write_text("not = [valid", encoding="utf-8")
    assert theme.load_tsui_tokens(cfg).window == "#0F1115"


def test_tsui_active_rules(runtime: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    assert theme.tsui_active() is False  # no socket, no config
    conf = tmp_path / "cfg" / "tsui" / "config.toml"
    conf.parent.mkdir(parents=True)
    conf.write_text("", encoding="utf-8")
    assert theme.tsui_active() is False  # config but KDE active
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "labwc")
    assert theme.tsui_active() is True  # config and not KDE
    conf.unlink()
    assert theme.tsui_active() is False
    srv = FakeTsui(runtime / "tsui.sock")
    try:
        monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
        assert theme.tsui_active() is True  # socket wins
    finally:
        srv.close()
