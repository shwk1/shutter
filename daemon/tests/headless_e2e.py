#!/usr/bin/env python3
"""End-to-end verification and resource benchmark of shutterd on a 2-output headless Wayland compositor.

Requires: labwc, wlr-randr, grim, python3 + Pillow, and a compiled shutterd binary.
Does not touch any active Wayland session or user config files.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageDraw


def read_proc_metrics(pid: int) -> dict[str, int]:
    status_text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    metrics: dict[str, int] = {}
    for line in status_text.splitlines():
        for key in (
            "VmRSS",
            "RssAnon",
            "RssFile",
            "RssShmem",
            "voluntary_ctxt_switches",
            "nonvoluntary_ctxt_switches",
        ):
            if line.startswith(f"{key}:"):
                parts = line.split()
                metrics[key] = int(parts[1])
    # Fields after comm "(name)" in /proc/<pid>/stat: utime is index 11, stime is index 12.
    after_comm = stat_text.rsplit(")", 1)[1].split()
    metrics["utime_ticks"] = int(after_comm[11])
    metrics["stime_ticks"] = int(after_comm[12])
    return metrics


def make_wallpaper(path: Path, size: tuple[int, int], bg: tuple[int, int, int], label: str) -> None:
    im = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(im)
    w, h = size
    # Draw subtle frame border away from center so screenshots look clear while center stays exact.
    accent = (min(255, bg[0] + 40), min(255, bg[1] + 40), min(255, bg[2] + 40))
    draw.rectangle((12, 12, w - 13, h - 13), outline=accent, width=6)
    draw.text((32, 32), label, fill=(255, 255, 255))
    fmt = "JPEG" if path.suffix.lower() in (".jpg", ".jpeg") else "PNG"
    im.save(path, format=fmt, **({"quality": 95} if fmt == "JPEG" else {}))


def run_cli(shutterd: Path, sock: Path, *args: str) -> str:
    res = subprocess.run(
        [str(shutterd), "--socket", str(sock), *args],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"shutterd {args} failed ({res.returncode}): {res.stderr.strip()}")
    return res.stdout.strip()


def assert_rgb_near(got: tuple[int, int, int], want: tuple[int, int, int], tol: int, msg: str) -> None:
    if any(abs(a - b) > tol for a, b in zip(got, want, strict=True)):
        raise AssertionError(f"{msg}: got {got}, expected ~{want} (tol={tol})")


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: headless_e2e.py <path-to-shutterd> [screenshot-out-dir]", file=sys.stderr)
        return 2

    shutterd = Path(sys.argv[1]).resolve()
    shot_dir = Path(sys.argv[2]).resolve() if len(sys.argv) >= 3 else Path(tempfile.mkdtemp(prefix="shd-shots-"))
    shot_dir.mkdir(parents=True, exist_ok=True)

    # Short /tmp path to stay well under Linux's 108-byte AF_UNIX sun_path limit.
    tmp = Path(tempfile.mkdtemp(prefix="shd-e2e-", dir="/tmp"))
    rt = tmp / "rt"
    rt.mkdir(mode=0o700)
    cfg_dir = tmp / "cfg"
    cfg_dir.mkdir()
    w_global = tmp / "w_global"
    w_h1 = tmp / "w_h1"
    w_h2 = tmp / "w_h2"
    w_bad = tmp / "w_bad"
    for d in (w_global, w_h1, w_h2, w_bad):
        d.mkdir()

    # Fixtures: connector override (HEADLESS-1), resolution override (2560x1440), global + corrupt.
    (w_h1 / "00_corrupt.png").write_bytes(b"corrupt png payload")
    make_wallpaper(w_h1 / "01_teal.png", (640, 400), (20, 180, 150), "HEADLESS-1 1920x1200 Teal")
    make_wallpaper(w_h1 / "02_amber.png", (640, 400), (240, 168, 32), "HEADLESS-1 1920x1200 Amber")

    make_wallpaper(w_h2 / "01_purple.png", (640, 360), (140, 50, 200), "HEADLESS-2 2560x1440 Purple")
    make_wallpaper(w_h2 / "02_green.jpg", (640, 360), (40, 180, 70), "HEADLESS-2 2560x1440 Green")

    make_wallpaper(w_global / "01_crimson.png", (400, 100), (220, 40, 60), "Wide Crimson Fit Test")
    (w_bad / "only_broken.png").write_bytes(b"not an image")

    cfg_path = cfg_dir / "config.json"
    sock_path = rt / "shutter.sock"
    config = {
        "version": 1,
        "folder_path": str(w_global),
        "fallback_image": "",
        "interval_minutes": 60,
        "random_order": False,
        "paused": False,
        "fill_mode": "crop",
        "active_playlist": "",
        "transition": {
            "type": "spin_fade",
            "duration_ms": 600,
            "easing": "linear",
            "mode": "single",
            "pool": [],
        },
        "monitors": {
            "HEADLESS-1": {
                "monitor_key": "HEADLESS-1",
                "enabled": True,
                "folder_path": str(w_h1),
                "random_order": False,
            },
            "2560x1440": {
                "monitor_key": "2560x1440",
                "enabled": True,
                "folder_path": str(w_h2),
                "random_order": False,
            },
        },
        "playlists": [],
        "schedules": [],
    }
    cfg_path.write_text(json.dumps(config, indent=2), encoding="utf-8")

    env = dict(os.environ)
    env["XDG_RUNTIME_DIR"] = str(rt)
    env["XDG_CONFIG_HOME"] = str(cfg_dir)
    env["WLR_BACKENDS"] = "headless"
    env["WLR_HEADLESS_OUTPUTS"] = "2"
    env["WLR_LIBINPUT_NO_DEVICES"] = "1"
    env["WLR_RENDERER"] = "pixman"
    env.pop("WAYLAND_DISPLAY", None)
    env.pop("DISPLAY", None)

    labwc_log = open(tmp / "labwc.log", "wb")
    daemon_log_path = tmp / "shutterd.log"
    daemon_log = open(daemon_log_path, "wb")
    labwc = subprocess.Popen(["labwc"], env=env, stdout=labwc_log, stderr=subprocess.STDOUT)
    daemon: subprocess.Popen[bytes] | None = None

    try:
        wl_display = None
        for _ in range(80):
            socks = sorted(rt.glob("wayland-*"))
            for s in socks:
                if not s.name.endswith(".lock") and s.is_socket():
                    wl_display = s.name
                    break
            if wl_display:
                break
            time.sleep(0.05)
        if not wl_display:
            raise RuntimeError("labwc did not create a Wayland socket")
        env["WAYLAND_DISPLAY"] = wl_display

        # Configure the two outputs to exact benchmark sizes: 1920x1200 + 2560x1440.
        subprocess.run(
            [
                "wlr-randr",
                "--output", "HEADLESS-1", "--custom-mode", "1920x1200", "--pos", "0,0",
                "--output", "HEADLESS-2", "--custom-mode", "2560x1440", "--pos", "1920,0",
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        time.sleep(0.2)

        daemon = subprocess.Popen(
            [str(shutterd), "--config", str(cfg_path), "--socket", str(sock_path)],
            env=env,
            stdout=daemon_log,
            stderr=subprocess.STDOUT,
        )

        for _ in range(80):
            if sock_path.is_socket():
                break
            if daemon.poll() is not None:
                raise RuntimeError(f"shutterd exited early: {daemon_log_path.read_text()}")
            time.sleep(0.05)
        if not sock_path.is_socket():
            raise RuntimeError("shutter.sock was not created")

        # 1. Verify socket mode 0600.
        mode = stat.S_IMODE(sock_path.stat().st_mode)
        assert mode == 0o600, f"Expected socket mode 0600, got {oct(mode)}"

        # Wait until both outputs report configured & rendered.
        status = {}
        for _ in range(60):
            raw_status = run_cli(shutterd, sock_path, "status")
            status = json.loads(raw_status)
            mons = status["monitors"]
            if len(mons) == 2 and all(m["configured"] and m["current"] for m in mons):
                break
            time.sleep(0.05)
        assert len(status["monitors"]) == 2, f"Expected 2 monitors, got {status}"
        by_conn = {m["connector"]: m for m in status["monitors"]}
        assert by_conn["HEADLESS-1"]["physical"] == "1920x1200"
        assert by_conn["HEADLESS-2"]["physical"] == "2560x1440"
        time.sleep(0.2)

        # 2. Capture initial two-output screenshots and assert per-monitor rules.
        shot_h1 = shot_dir / "headless-01-initial-1920x1200.png"
        shot_h2 = shot_dir / "headless-02-initial-2560x1440.png"
        subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_h1)], env=env, check=True)
        subprocess.run(["grim", "-o", "HEADLESS-2", str(shot_h2)], env=env, check=True)
        im1 = Image.open(shot_h1).convert("RGB")
        im2 = Image.open(shot_h2).convert("RGB")
        assert im1.size == (1920, 1200)
        assert im2.size == (2560, 1440)
        assert_rgb_near(im1.getpixel((960, 600)), (20, 180, 150), 2, "HEADLESS-1 teal")
        assert_rgb_near(im2.getpixel((1280, 720)), (140, 50, 200), 2, "HEADLESS-2 purple")

        # 3. Idle measurement (5 seconds at rest at 1920x1200 + 2560x1440).
        clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        time.sleep(0.4)
        m_idle_start = read_proc_metrics(daemon.pid)
        t0 = time.monotonic()
        time.sleep(5.0)
        t1 = time.monotonic()
        m_idle_end = read_proc_metrics(daemon.pid)
        idle_cpu_sec = (
            (m_idle_end["utime_ticks"] - m_idle_start["utime_ticks"])
            + (m_idle_end["stime_ticks"] - m_idle_start["stime_ticks"])
        ) / clk_tck
        idle_vol_ctx = m_idle_end["voluntary_ctxt_switches"] - m_idle_start["voluntary_ctxt_switches"]
        idle_nonvol_ctx = m_idle_end["nonvoluntary_ctxt_switches"] - m_idle_start["nonvoluntary_ctxt_switches"]
        assert idle_vol_ctx == 0, f"Expected 0 voluntary wakeups at rest, got {idle_vol_ctx}"
        assert idle_cpu_sec == 0.0, f"Expected 0.0s CPU at rest, got {idle_cpu_sec}"

        # 4. Simultaneous crossfade measurement across BOTH 1920x1200 + 2560x1440!
        m_xf_start = read_proc_metrics(daemon.pid)
        xf_t0 = time.monotonic()
        run_cli(shutterd, sock_path, "next")
        peak_rss_kb = m_xf_start["VmRSS"]
        mid_shot = shot_dir / "headless-03-crossfade-mid-1920x1200.png"
        captured_mid = False
        while time.monotonic() - xf_t0 < 1.5:
            cur = read_proc_metrics(daemon.pid)
            peak_rss_kb = max(peak_rss_kb, cur["VmRSS"])
            elapsed = time.monotonic() - xf_t0
            if not captured_mid and elapsed >= 0.25:
                subprocess.run(["grim", "-o", "HEADLESS-1", str(mid_shot)], env=env, check=True)
                captured_mid = True
            if elapsed >= 0.85:
                break
            time.sleep(0.02)
        m_xf_end = read_proc_metrics(daemon.pid)
        xf_wall = time.monotonic() - xf_t0
        xf_cpu_sec = (
            (m_xf_end["utime_ticks"] - m_xf_start["utime_ticks"])
            + (m_xf_end["stime_ticks"] - m_xf_start["stime_ticks"])
        ) / clk_tck

        # Wait briefly for compositor buffer release and check settled post-crossfade RSS.
        time.sleep(0.4)
        m_post_xf = read_proc_metrics(daemon.pid)

        # Verify mid-crossfade frame is genuinely blended between teal (20,180,150) and amber (240,168,32).
        mid_px = Image.open(mid_shot).convert("RGB").getpixel((960, 600))
        assert 40 < mid_px[0] < 220 and 50 < mid_px[2] < 135, f"Expected mid-crossfade blend, got {mid_px}"

        # Verify final post-crossfade pixels on both outputs.
        shot_h1_after = shot_dir / "headless-04-after-next-1920x1200.png"
        shot_h2_after = shot_dir / "headless-05-after-next-2560x1440.png"
        subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_h1_after)], env=env, check=True)
        subprocess.run(["grim", "-o", "HEADLESS-2", str(shot_h2_after)], env=env, check=True)
        assert_rgb_near(Image.open(shot_h1_after).convert("RGB").getpixel((960, 600)), (240, 168, 32), 2, "HEADLESS-1 amber")
        assert_rgb_near(Image.open(shot_h2_after).convert("RGB").getpixel((1280, 720)), (40, 180, 70), 8, "HEADLESS-2 green jpg")

        # 5. Commands: pause, resume, set + fit reload, scale=2, resize, hostile socket input.
        run_cli(shutterd, sock_path, "pause", "--monitor", "HEADLESS-1")
        st_p = json.loads(run_cli(shutterd, sock_path, "status"))
        assert {m["connector"]: m["paused"] for m in st_p["monitors"]} == {"HEADLESS-1": True, "HEADLESS-2": False}
        run_cli(shutterd, sock_path, "resume", "--monitor", "HEADLESS-1")

        # Switch fill_mode to "fit" in config.json (inotify live reload!) + set wide crimson image.
        config["fill_mode"] = "fit"
        config["transition"]["type"] = "none"
        tmp_cfg = cfg_path.with_name(".config.json.tmp")
        tmp_cfg.write_text(json.dumps(config, indent=2), encoding="utf-8")
        os.replace(tmp_cfg, cfg_path)
        time.sleep(0.2)
        run_cli(shutterd, sock_path, "set", str(w_global / "01_crimson.png"), "--monitor", "HEADLESS-1")
        time.sleep(0.2)
        shot_fit = shot_dir / "headless-06-fit-1920x1200.png"
        subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_fit)], env=env, check=True)
        im_fit = Image.open(shot_fit).convert("RGB")
        assert_rgb_near(im_fit.getpixel((960, 20)), (0, 0, 0), 1, "fit mode top bar black")
        assert_rgb_near(im_fit.getpixel((960, 600)), (220, 40, 60), 2, "fit mode center crimson")

        # Scale change to 2x and resolution change via wlr-randr.
        subprocess.run(["wlr-randr", "--output", "HEADLESS-1", "--scale", "2"], env=env, check=True)
        time.sleep(0.3)
        st_scale = json.loads(run_cli(shutterd, sock_path, "status"))
        h1_sc = next(m for m in st_scale["monitors"] if m["connector"] == "HEADLESS-1")
        assert h1_sc["scale"] == 2, f"Expected scale 2, got {h1_sc}"
        subprocess.run(["wlr-randr", "--output", "HEADLESS-1", "--scale", "1", "--custom-mode", "1280x720"], env=env, check=True)
        time.sleep(0.3)
        st_res = json.loads(run_cli(shutterd, sock_path, "status"))
        h1_res = next(m for m in st_res["monitors"] if m["connector"] == "HEADLESS-1")
        assert h1_res["logical"] == "1280x720", f"Expected 1280x720, got {h1_res}"

        # Hostile socket input does not crash daemon.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(str(sock_path))
            s.sendall(b"\xff\xfe\x00bad\n")
            bad_reply = s.recv(256).decode("utf-8", "replace").strip()
            assert bad_reply.startswith("ERR "), f"Expected ERR on bad input, got {bad_reply!r}"

        # Trigger one more next to verify fallback warning for spin_fade was logged ONLY once.
        config["transition"]["type"] = "spin_fade"
        config["transition"]["duration_ms"] = 200
        tmp_cfg.write_text(json.dumps(config, indent=2), encoding="utf-8")
        os.replace(tmp_cfg, cfg_path)
        time.sleep(0.2)
        run_cli(shutterd, sock_path, "next", "--monitor", "HEADLESS-1")
        time.sleep(0.4)

        daemon.send_signal(signal.SIGTERM)
        daemon.wait(timeout=5)
        assert not sock_path.exists(), "shutter.sock was not cleaned up on SIGTERM"

        daemon_log.flush()
        log_text = daemon_log_path.read_text(encoding="utf-8", errors="replace")
        warn_count = log_text.count("transition 'spin_fade' is not implemented yet")
        assert warn_count == 1, f"Expected fallback warning once, got {warn_count}:\n{log_text}"

        report = {
            "outputs": ["HEADLESS-1 1920x1200", "HEADLESS-2 2560x1440"],
            "idle_window_sec": round(t1 - t0, 2),
            "idle_rss_mib": round(m_idle_end["VmRSS"] / 1024.0, 2),
            "idle_rss_anon_mib": round(m_idle_end["RssAnon"] / 1024.0, 2),
            "idle_rss_shmem_mib": round(m_idle_end["RssShmem"] / 1024.0, 2),
            "idle_cpu_sec": idle_cpu_sec,
            "idle_voluntary_wakeups": idle_vol_ctx,
            "idle_nonvoluntary_switches": idle_nonvol_ctx,
            "crossfade_window_sec": round(xf_wall, 2),
            "crossfade_peak_rss_mib": round(peak_rss_kb / 1024.0, 2),
            "crossfade_cpu_sec": round(xf_cpu_sec, 3),
            "crossfade_cpu_pct_of_1core": round((xf_cpu_sec / 0.6) * 100.0, 1),
            "post_crossfade_rss_mib": round(m_post_xf["VmRSS"] / 1024.0, 2),
            "mid_crossfade_pixel_h1": list(mid_px),
            "screenshots_dir": str(shot_dir),
            "screenshots": [p.name for p in sorted(shot_dir.glob("headless-*.png"))],
        }
        print("HEADLESS_E2E_OK")
        print(json.dumps(report, indent=2))
        return 0
    finally:
        if daemon is not None and daemon.poll() is None:
            daemon.kill()
            daemon.wait(timeout=5)
        if labwc.poll() is None:
            labwc.terminate()
            try:
                labwc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                labwc.kill()
        labwc_log.close()
        daemon_log.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
