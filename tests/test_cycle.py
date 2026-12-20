"""Tsui cycle: selection helper and tick skipping."""

from __future__ import annotations

from pathlib import Path

from shutter.core import cycle, ipc
from shutter.core.schema import ShutterConfig


def _cfg(tmp_path: Path, **kw) -> ShutterConfig:
    for n in ("b.png", "a.jpg", "c.JPEG", "d.gif", "e.mp4", "f.webp"):
        (tmp_path / n).write_bytes(b"x")
    return ShutterConfig(folder_path=str(tmp_path), **kw)


def test_candidates_filter(tmp_path):
    names = [p.name for p in ipc.tsui_candidates(_cfg(tmp_path))]
    assert names == ["a.jpg", "b.png", "c.JPEG"]


def test_sequential_wraps():
    fs = [Path("a"), Path("b")]
    seen, i = [], 0
    for _ in range(3):
        c, i = ipc.pick_next(fs, random_order=False, index=i)
        seen.append(c.name)
    assert seen == ["a", "b", "a"]


def test_random_no_immediate_repeat():
    fs = [Path("a"), Path("b")]
    assert all(ipc.pick_next(fs, random_order=True, last=fs[0])[0] == fs[1] for _ in range(30))


def test_empty():
    assert ipc.pick_next([], random_order=True) == (None, 0)


def _patch(monkeypatch, cfg, sock):
    sent = []
    monkeypatch.setattr(cycle, "tsui_socket_path", lambda: sock)
    monkeypatch.setattr(cycle, "load_config", lambda: cfg)
    monkeypatch.setattr(cycle, "tsui_set_wallpaper", lambda o, p: (sent.append((o, p)), (True, "OK"))[1])
    return sent


def test_tick_skips_when_socket_missing_or_paused(monkeypatch, tmp_path):
    sent = _patch(monkeypatch, _cfg(tmp_path), None)
    assert cycle.Cycler().tick() is False and sent == []
    sent = _patch(monkeypatch, ShutterConfig(folder_path=str(tmp_path), paused=True), Path("/x"))
    assert cycle.Cycler().tick() is False and sent == []


def test_tick_pushes_all(monkeypatch, tmp_path):
    sent = _patch(monkeypatch, _cfg(tmp_path, random_order=False), Path("/x"))
    assert cycle.Cycler().tick() and sent[0][0] == "all" and sent[0][1].name == "a.jpg"


def test_autosave_keeps_external_pause(tmp_path):
    f = tmp_path / "config.json"
    ipc.save_config(ShutterConfig(paused=True), f)  # external writer (Kabe98)
    stale = ShutterConfig(paused=False)  # GUI memory, untouched pause
    # emulate default-path save via monkeypatch-free call: load/save use explicit path
    import shutter.core.ipc as m
    orig = m.config_file_path
    m.config_file_path = lambda: f
    try:
        m.save_config_keep_external_paused(stale, seen_paused=False)
        assert m.load_config(f).paused is True
        user = ShutterConfig(paused=False)  # user toggled GUI resume (seen was True)
        m.save_config_keep_external_paused(user, seen_paused=True)
        assert m.load_config(f).paused is False
    finally:
        m.config_file_path = orig
