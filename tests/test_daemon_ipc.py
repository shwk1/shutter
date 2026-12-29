"""Native shutterd socket routing (shutter.sock) while keeping Plasma fallback intact."""

from __future__ import annotations

import shutil
import socket
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from shutter.core import ipc

SHUTTER_SH = Path(__file__).resolve().parents[1] / "shutter.sh"


class FakeShutterd:
    """Minimal Unix socket server capturing commands sent to shutter.sock."""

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
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    # Keep Unix socket path below Linux's 108-byte sun_path limit even under nested TMPDIRs.
    rt = Path(tempfile.mkdtemp(prefix="shd-", dir="/tmp"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    try:
        yield rt
    finally:
        shutil.rmtree(rt, ignore_errors=True)


def test_send_command_routes_all_actions_to_shutterd(runtime: Path) -> None:
    srv = FakeShutterd(runtime / "shutter.sock")
    try:
        ipc.send_command("next")
        ipc.send_command("pause", monitor="DP-1")
        ipc.send_command("resume", monitor="DP-1")
        ipc.send_command("reload")
        assert srv.requests == ["next all", "pause DP-1", "resume DP-1", "reload"]
        assert not ipc.command_file_path().exists()
    finally:
        srv.close()


def test_send_command_raises_on_shutterd_err_and_falls_back_on_stale_socket(
    runtime: Path,
) -> None:
    srv = FakeShutterd(runtime / "shutter.sock", reply=b"ERR no matching monitor\n")
    try:
        with pytest.raises(RuntimeError, match="shutterd: ERR no matching monitor"):
            ipc.send_command("next", monitor="HDMI-9")
    finally:
        srv.close()

    # Stale socket file without listener falls back cleanly to Plasma command.json.
    stale = runtime / "shutter.sock"
    stale.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.bind(str(stale))
    payload = ipc.send_command("reload")
    assert payload["action"] == "reload"
    assert ipc.command_file_path().is_file()


def test_shutter_sh_fast_path_reaches_shutterd(runtime: Path, tmp_path: Path) -> None:
    srv = FakeShutterd(runtime / "shutter.sock")
    try:
        env = {
            "PATH": "/run/current-system/sw/bin:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "XDG_RUNTIME_DIR": str(runtime),
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        }
        res = subprocess.run(
            [str(SHUTTER_SH), "--command", "next", "--monitor", "DP-1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert srv.requests == ["next DP-1"]
        assert not (tmp_path / "cfg" / "shutter" / "command.json").exists()
    finally:
        srv.close()


def test_shutter_sh_via_symlink_without_shutterd_in_path_reaches_daemon(
    runtime: Path, tmp_path: Path
) -> None:
    srv = FakeShutterd(runtime / "shutter.sock")
    link = tmp_path / "shutter-link"
    link.symlink_to(SHUTTER_SH)
    try:
        env = {
            "PATH": "/run/current-system/sw/bin:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "XDG_RUNTIME_DIR": str(runtime),
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        }
        res = subprocess.run(
            [str(link), "--command", "next", "--monitor", "DP-1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert srv.requests == ["next DP-1"]
        assert not (tmp_path / "cfg" / "shutter" / "command.json").exists()
    finally:
        srv.close()
