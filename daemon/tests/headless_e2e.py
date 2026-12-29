#!/usr/bin/env python3
"""End-to-end verification and resource benchmark of shutterd on a 2-output headless Wayland compositor.

Tests:
- Per-monitor connector & resolution overrides, disabled connector masking, socket 0600, hostile IPC
- Idle memory/CPU/wakeups at 1920x1200 + 2560x1440
- Real-size image benchmarks (2560x1440, 3840x2160 4K, 7700x6900): peak RSS, socket reply latency,
  deduplicated decode, and synchronized crossfade start (no freeze on monitor 1)
- cycle_pool fallback warning logged once even when "crossfade" is first in pool
- Live folder/playlist change & explicit reload advancing immediately
- Per-monitor pause preserved across unrelated config.json saves
- SIGSTOP on compositor during crossfade does not spin CPU at 100%
- Output disable/unplug mid-crossfade + re-enable
- Odd-size scale change mid-crossfade after image folder disappears (no Wayland protocol crash)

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
    after_comm = stat_text.rsplit(")", 1)[1].split()
    metrics["utime_ticks"] = int(after_comm[11])
    metrics["stime_ticks"] = int(after_comm[12])
    return metrics


def make_wallpaper(path: Path, size: tuple[int, int], bg: tuple[int, int, int], label: str) -> None:
    im = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(im)
    w, h = size
    accent = (min(255, bg[0] + 40), min(255, bg[1] + 40), min(255, bg[2] + 40))
    draw.rectangle((12, 12, w - 13, h - 13), outline=accent, width=6)
    draw.text((32, 32), label, fill=(255, 255, 255))
    fmt = "JPEG" if path.suffix.lower() in (".jpg", ".jpeg") else "PNG"
    im.save(path, format=fmt, **({"quality": 95} if fmt == "JPEG" else {}))


def make_large_textured_png(path: Path, size: tuple[int, int], rgb: tuple[int, int, int]) -> None:
    """Create a large RGB PNG quickly with non-trivial horizontal band variation and exact center color."""
    w, h = size
    # Build one base row + one slightly varied band row (fast in C via bytes multiplication).
    base_px = bytes(rgb)
    band_px = bytes((max(0, rgb[0] - 12), min(255, rgb[1] + 12), rgb[2]))
    row_base = base_px * w
    row_band = (band_px * 16 + base_px * 16) * (w // 32) + base_px * (w % 32)
    rows = []
    center_lo, center_hi = h // 2 - 32, h // 2 + 32
    for y in range(h):
        if center_lo <= y <= center_hi or (y // 16) % 2 == 0:
            rows.append(row_base)
        else:
            rows.append(row_band)
    im = Image.frombytes("RGB", (w, h), b"".join(rows))
    im.save(path, format="PNG", compress_level=1)


def atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def run_cli(shutterd: Path, sock: Path, *args: str, timeout: float = 5.0) -> tuple[str, float]:
    t0 = time.monotonic()
    res = subprocess.run(
        [str(shutterd), "--socket", str(sock), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    if res.returncode != 0:
        raise RuntimeError(f"shutterd {args} failed ({res.returncode}): {res.stderr.strip()}")
    return res.stdout.strip(), elapsed_ms


def assert_rgb_near(got: tuple[int, int, int], want: tuple[int, int, int], tol: int, msg: str) -> None:
    if any(abs(a - b) > tol for a, b in zip(got, want, strict=True)):
        raise AssertionError(f"{msg}: got {got}, expected ~{want} (tol={tol})")


def benchmark_large_set(
    shutterd: Path,
    sock_path: Path,
    daemon_pid: int,
    img_path: Path,
    expected_rgb: tuple[int, int, int],
    env: dict[str, str],
) -> dict[str, float | bool | list[int]]:
    """Measure socket latency, peak RSS, and whether monitor 1 crossfade progresses smoothly."""
    clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
    m0 = read_proc_metrics(daemon_pid)
    peak_rss = m0["VmRSS"]

    # Capture current starting color so we can verify genuine intermediate blended samples.
    shot_tmp = Path(f"/tmp/shd-mid-{daemon_pid}.png")
    subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_tmp)], env=env, check=True)
    im_start = Image.open(shot_tmp).convert("RGB")
    start_rgb = im_start.getpixel((im_start.width // 2, im_start.height // 2))

    t0 = time.monotonic()
    cli = subprocess.Popen(
        [str(shutterd), "--socket", str(sock_path), "set", str(img_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    while cli.poll() is None:
        peak_rss = max(peak_rss, read_proc_metrics(daemon_pid)["VmRSS"])
        time.sleep(0.01)
    reply_ms = (time.monotonic() - t0) * 1000.0
    _, err = cli.communicate(timeout=5)
    if cli.returncode != 0:
        raise RuntimeError(f"shutterd set {img_path.name} failed: {err.strip()}")

    # Poll frames across the 800ms crossfade window so heavy host load cannot miss a single fixed timestamp.
    mid_t0 = time.monotonic()
    blended_samples: list[tuple[int, int, int]] = []
    while time.monotonic() - mid_t0 < 1.1:
        peak_rss = max(peak_rss, read_proc_metrics(daemon_pid)["VmRSS"])
        if time.monotonic() - mid_t0 < 0.78:
            subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_tmp)], env=env, check=True)
            im = Image.open(shot_tmp).convert("RGB")
            px = im.getpixel((im.width // 2, im.height // 2))
            near_start = all(abs(a - b) <= 6 for a, b in zip(px, start_rgb, strict=True))
            near_end = all(abs(a - b) <= 6 for a, b in zip(px, expected_rgb, strict=True))
            if not near_start and not near_end and (not blended_samples or px != blended_samples[-1]):
                blended_samples.append(px)
        time.sleep(0.04)

    m1 = read_proc_metrics(daemon_pid)
    subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_tmp)], env=env, check=True)
    im_final = Image.open(shot_tmp).convert("RGB")
    final_px = im_final.getpixel((im_final.width // 2, im_final.height // 2))
    shot_tmp.unlink(missing_ok=True)
    assert_rgb_near(final_px, expected_rgb, 3, f"final pixel for {img_path.name}")

    time.sleep(0.35)
    m_post = read_proc_metrics(daemon_pid)
    cpu_sec = (
        (m1["utime_ticks"] - m0["utime_ticks"]) + (m1["stime_ticks"] - m0["stime_ticks"])
    ) / clk_tck
    progressed = len(blended_samples) >= 2
    return {
        "socket_reply_ms": round(reply_ms, 1),
        "peak_rss_mib": round(peak_rss / 1024.0, 2),
        "post_rss_mib": round(m_post["VmRSS"] / 1024.0, 2),
        "cpu_sec": round(cpu_sec, 3),
        "distinct_blended_frames": len(blended_samples),
        "mid_sample_first": list(blended_samples[0]) if blended_samples else [],
        "mid_sample_last": list(blended_samples[-1]) if blended_samples else [],
        "crossfade_progressed_smoothly": progressed,
    }


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: headless_e2e.py <path-to-shutterd> [screenshot-out-dir]", file=sys.stderr)
        return 2

    shutterd = Path(sys.argv[1]).resolve()
    shot_dir = Path(sys.argv[2]).resolve() if len(sys.argv) >= 3 else Path(tempfile.mkdtemp(prefix="shd-shots-"))
    shot_dir.mkdir(parents=True, exist_ok=True)

    tmp = Path(tempfile.mkdtemp(prefix="shd-e2e-", dir="/tmp"))
    rt = tmp / "rt"
    rt.mkdir(mode=0o700)
    cfg_dir = tmp / "cfg"
    cfg_dir.mkdir()
    w_global = tmp / "w_global"
    w_h1 = tmp / "w_h1"
    w_h2 = tmp / "w_h2"
    w_alt = tmp / "w_alt"
    w_big = tmp / "w_big"
    w_odd = tmp / "w_odd"
    for d in (w_global, w_h1, w_h2, w_alt, w_big, w_odd):
        d.mkdir()

    # Standard fixtures + corrupt file + cycle_pool test.
    (w_h1 / "00_corrupt.png").write_bytes(b"corrupt png payload")
    make_wallpaper(w_h1 / "01_teal.png", (640, 400), (20, 180, 150), "HEADLESS-1 1920x1200 Teal")
    make_wallpaper(w_h1 / "02_amber.png", (640, 400), (240, 168, 32), "HEADLESS-1 1920x1200 Amber")

    make_wallpaper(w_h2 / "01_purple.png", (640, 360), (140, 50, 200), "HEADLESS-2 2560x1440 Purple")
    make_wallpaper(w_h2 / "02_green.jpg", (640, 360), (40, 180, 70), "HEADLESS-2 2560x1440 Green")

    make_wallpaper(w_global / "01_crimson.png", (400, 100), (220, 40, 60), "Wide Crimson Fit Test")
    make_wallpaper(w_alt / "01_navy.png", (640, 400), (25, 45, 160), "Live Reload Navy")
    make_wallpaper(w_odd / "01_slate.png", (640, 400), (90, 110, 130), "Odd Scale A")
    make_wallpaper(w_odd / "02_coral.png", (640, 400), (230, 90, 80), "Odd Scale B")

    # Generated real-size images for Finding 6 benchmarks (never uses owner's files).
    img_2k = w_big / "bench_2560x1440.png"
    img_4k = w_big / "bench_3840x2160.png"
    img_huge = w_big / "bench_7700x6900.png"
    make_large_textured_png(img_2k, (2560, 1440), (30, 130, 220))
    make_large_textured_png(img_4k, (3840, 2160), (220, 110, 30))
    make_large_textured_png(img_huge, (7700, 6900), (45, 190, 95))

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
            "type": "crossfade",
            "duration_ms": 800,
            "easing": "linear",
            "mode": "cycle_pool",
            "pool": ["crossfade", "wipe_right", "slide_left"],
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
        "playlists": [
            {
                "name": "AltPlaylist",
                "folder_path": str(w_alt),
                "media_kind": "images",
                "include_pattern": "",
                "files": [],
            }
        ],
        "schedules": [],
    }
    atomic_write_json(cfg_path, config)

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
            for s in sorted(rt.glob("wayland-*")):
                if not s.name.endswith(".lock") and s.is_socket():
                    wl_display = s.name
                    break
            if wl_display:
                break
            time.sleep(0.05)
        if not wl_display:
            raise RuntimeError("labwc did not create a Wayland socket")
        env["WAYLAND_DISPLAY"] = wl_display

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
        assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600

        status = {}
        for _ in range(60):
            raw_status, _ = run_cli(shutterd, sock_path, "status")
            status = json.loads(raw_status)
            if len(status["monitors"]) == 2 and all(m["configured"] and m["current"] for m in status["monitors"]):
                break
            time.sleep(0.05)
        time.sleep(0.2)

        # 1. Verify initial per-monitor rules + screenshots.
        shot_h1 = shot_dir / "headless-01-initial-1920x1200.png"
        shot_h2 = shot_dir / "headless-02-initial-2560x1440.png"
        subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_h1)], env=env, check=True)
        subprocess.run(["grim", "-o", "HEADLESS-2", str(shot_h2)], env=env, check=True)
        assert_rgb_near(Image.open(shot_h1).convert("RGB").getpixel((960, 600)), (20, 180, 150), 2, "HEADLESS-1 teal")
        assert_rgb_near(Image.open(shot_h2).convert("RGB").getpixel((1280, 720)), (140, 50, 200), 2, "HEADLESS-2 purple")

        # 2. Idle benchmark (5s at rest at 1920x1200 + 2560x1440).
        clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        time.sleep(0.4)
        m_idle0 = read_proc_metrics(daemon.pid)
        t0 = time.monotonic()
        time.sleep(5.0)
        t1 = time.monotonic()
        m_idle1 = read_proc_metrics(daemon.pid)
        idle_cpu = (
            (m_idle1["utime_ticks"] - m_idle0["utime_ticks"])
            + (m_idle1["stime_ticks"] - m_idle0["stime_ticks"])
        ) / clk_tck
        idle_vol = m_idle1["voluntary_ctxt_switches"] - m_idle0["voluntary_ctxt_switches"]
        assert idle_vol == 0, f"Expected 0 voluntary wakeups at rest, got {idle_vol}"
        assert idle_cpu == 0.0, f"Expected 0.0s CPU at rest, got {idle_cpu}"

        # 3. Simultaneous crossfade (800ms) + cycle_pool single-warning check (Finding 12).
        # Poll until an intermediate blended frame is observed so load jitter never flakes while
        # still failing immediately if crossfade is broken/cut/frozen.
        m_xf0 = read_proc_metrics(daemon.pid)
        xf_t0 = time.monotonic()
        run_cli(shutterd, sock_path, "next")
        peak_xf = m_xf0["VmRSS"]
        mid_shot = shot_dir / "headless-03-crossfade-mid-1920x1200.png"
        mid_px: tuple[int, int, int] | None = None
        while time.monotonic() - xf_t0 < 1.15:
            peak_xf = max(peak_xf, read_proc_metrics(daemon.pid)["VmRSS"])
            if mid_px is None and time.monotonic() - xf_t0 >= 0.08:
                subprocess.run(["grim", "-o", "HEADLESS-1", str(mid_shot)], env=env, check=True)
                cand = Image.open(mid_shot).convert("RGB").getpixel((960, 600))
                if 35 < cand[0] < 225 and 45 < cand[2] < 138:
                    mid_px = cand
            time.sleep(0.03)
        m_xf1 = read_proc_metrics(daemon.pid)
        xf_cpu = ((m_xf1["utime_ticks"] - m_xf0["utime_ticks"]) + (m_xf1["stime_ticks"] - m_xf0["stime_ticks"])) / clk_tck
        assert mid_px is not None, "Never observed an intermediate crossfade frame between teal and amber"

        shot_h1_after = shot_dir / "headless-04-after-next-1920x1200.png"
        shot_h2_after = shot_dir / "headless-05-after-next-2560x1440.png"
        subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_h1_after)], env=env, check=True)
        subprocess.run(["grim", "-o", "HEADLESS-2", str(shot_h2_after)], env=env, check=True)
        assert_rgb_near(Image.open(shot_h1_after).convert("RGB").getpixel((960, 600)), (240, 168, 32), 2, "HEADLESS-1 amber")
        assert_rgb_near(Image.open(shot_h2_after).convert("RGB").getpixel((1280, 720)), (40, 180, 70), 8, "HEADLESS-2 green jpg")

        # 4. Finding 6 benchmarks with real generated sizes (2560x1440, 4K, 7700x6900).
        bench_2k = benchmark_large_set(shutterd, sock_path, daemon.pid, img_2k, (30, 130, 220), env)
        bench_4k = benchmark_large_set(shutterd, sock_path, daemon.pid, img_4k, (220, 110, 30), env)
        bench_huge = benchmark_large_set(shutterd, sock_path, daemon.pid, img_huge, (45, 190, 95), env)
        assert bench_2k["crossfade_progressed_smoothly"], bench_2k
        assert bench_4k["crossfade_progressed_smoothly"], bench_4k
        assert bench_huge["crossfade_progressed_smoothly"], bench_huge

        # 5. Finding 5: per-monitor pause survives unrelated config.json saves.
        run_cli(shutterd, sock_path, "pause", "--monitor", "HEADLESS-1")
        config["transition"]["duration_ms"] = 500
        atomic_write_json(cfg_path, config)
        time.sleep(0.25)
        st_p = json.loads(run_cli(shutterd, sock_path, "status")[0])
        assert {m["connector"]: m["paused"] for m in st_p["monitors"]} == {
            "HEADLESS-1": True,
            "HEADLESS-2": False,
        }, f"Per-monitor pause lost on unrelated save: {st_p}"
        run_cli(shutterd, sock_path, "resume", "--monitor", "HEADLESS-1")

        # 6. Finding 2: changing playlist via config.json advances immediately, and explicit reload advances!
        config["monitors"]["HEADLESS-1"]["folder_path"] = ""
        config["monitors"]["HEADLESS-1"]["playlist_name"] = "AltPlaylist"
        config["transition"]["duration_ms"] = 0
        atomic_write_json(cfg_path, config)
        time.sleep(0.35)
        shot_pl = tmp / "pl.png"
        subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_pl)], env=env, check=True)
        assert_rgb_near(Image.open(shot_pl).convert("RGB").getpixel((960, 600)), (25, 45, 160), 2, "playlist change navy")

        # Finding B: saving a new folder to config.json AND immediately sending `next` must advance ONCE (to 01_first, not 02_second).
        w_coal = tmp / "w_coal"
        w_coal.mkdir()
        make_wallpaper(w_coal / "01_first.png", (640, 400), (15, 160, 175), "Coalesce First")
        make_wallpaper(w_coal / "02_second.png", (640, 400), (190, 60, 150), "Coalesce Second")
        config["monitors"]["HEADLESS-1"]["playlist_name"] = ""
        config["monitors"]["HEADLESS-1"]["folder_path"] = str(w_coal)
        atomic_write_json(cfg_path, config)
        run_cli(shutterd, sock_path, "next", "--monitor", "HEADLESS-1")
        time.sleep(0.15)
        st_coal = json.loads(run_cli(shutterd, sock_path, "status")[0])
        h1_coal = next(m["current"] for m in st_coal["monitors"] if m["connector"] == "HEADLESS-1")
        assert h1_coal.endswith("01_first.png"), f"Save+next double-advanced: got {h1_coal}"

        # Restore folder with 2 images on HEADLESS-1 and verify explicit `reload` advances!
        config["monitors"]["HEADLESS-1"]["playlist_name"] = ""
        config["monitors"]["HEADLESS-1"]["folder_path"] = str(w_h1)
        atomic_write_json(cfg_path, config)
        time.sleep(0.3)
        before_reload = json.loads(run_cli(shutterd, sock_path, "status")[0])
        h1_before = next(m["current"] for m in before_reload["monitors"] if m["connector"] == "HEADLESS-1")
        run_cli(shutterd, sock_path, "reload")
        time.sleep(0.25)
        after_reload = json.loads(run_cli(shutterd, sock_path, "status")[0])
        h1_after = next(m["current"] for m in after_reload["monitors"] if m["connector"] == "HEADLESS-1")
        assert h1_before != h1_after, f"Explicit reload did not advance: {h1_before} == {h1_after}"

        # 7. Finding 3: SIGSTOP compositor during crossfade must NOT spin CPU at 100%.
        config["transition"]["duration_ms"] = 800
        atomic_write_json(cfg_path, config)
        time.sleep(0.2)
        run_cli(shutterd, sock_path, "next")
        time.sleep(0.1)
        os.kill(labwc.pid, signal.SIGSTOP)
        try:
            m_stop0 = read_proc_metrics(daemon.pid)
            time.sleep(1.2)
            m_stop1 = read_proc_metrics(daemon.pid)
        finally:
            os.kill(labwc.pid, signal.SIGCONT)
        stop_cpu = (
            (m_stop1["utime_ticks"] - m_stop0["utime_ticks"])
            + (m_stop1["stime_ticks"] - m_stop0["stime_ticks"])
        ) / clk_tck
        assert stop_cpu < 0.25, f"Expected low CPU during SIGSTOP compositor, got {stop_cpu:.2f}s in 1.2s"
        time.sleep(0.9)

        # 8. Unplug/disable HEADLESS-2 DURING an active crossfade, then re-enable it.
        run_cli(shutterd, sock_path, "next")
        time.sleep(0.15)
        subprocess.run(["wlr-randr", "--output", "HEADLESS-2", "--off"], env=env, check=True)
        time.sleep(0.3)
        st_unplug = json.loads(run_cli(shutterd, sock_path, "status")[0])
        assert [m["connector"] for m in st_unplug["monitors"]] == ["HEADLESS-1"], st_unplug
        subprocess.run(
            ["wlr-randr", "--output", "HEADLESS-2", "--on", "--custom-mode", "2560x1440", "--pos", "1920,0"],
            env=env,
            check=True,
        )
        time.sleep(0.4)
        st_replug = json.loads(run_cli(shutterd, sock_path, "status")[0])
        assert len(st_replug["monitors"]) == 2 and all(m["current"] for m in st_replug["monitors"]), st_replug

        # 9. Finding 4: odd size 1921x1201 + delete folder mid-crossfade + scale 2 -> must NOT crash!
        config["monitors"]["HEADLESS-1"]["folder_path"] = str(w_odd)
        config["transition"]["duration_ms"] = 800
        atomic_write_json(cfg_path, config)
        subprocess.run(
            ["wlr-randr", "--output", "HEADLESS-1", "--custom-mode", "1921x1201", "--scale", "1"],
            env=env,
            check=True,
        )
        time.sleep(0.3)
        run_cli(shutterd, sock_path, "next", "--monitor", "HEADLESS-1")
        time.sleep(0.1)
        shutil.rmtree(w_odd)
        subprocess.run(["wlr-randr", "--output", "HEADLESS-1", "--scale", "2"], env=env, check=True)
        time.sleep(0.4)
        st_alive = json.loads(run_cli(shutterd, sock_path, "status")[0])
        assert any(m["connector"] == "HEADLESS-1" and m["scale"] == 2 for m in st_alive["monitors"]), st_alive

        # 10. Fit mode check + hostile binary socket input.
        config["fill_mode"] = "fit"
        config["transition"]["duration_ms"] = 0
        atomic_write_json(cfg_path, config)
        subprocess.run(
            ["wlr-randr", "--output", "HEADLESS-1", "--scale", "1", "--custom-mode", "1920x1200"],
            env=env,
            check=True,
        )
        time.sleep(0.25)
        run_cli(shutterd, sock_path, "set", str(w_global / "01_crimson.png"), "--monitor", "HEADLESS-1")
        time.sleep(0.2)
        shot_fit = shot_dir / "headless-06-fit-1920x1200.png"
        subprocess.run(["grim", "-o", "HEADLESS-1", str(shot_fit)], env=env, check=True)
        im_fit = Image.open(shot_fit).convert("RGB")
        assert_rgb_near(im_fit.getpixel((960, 20)), (0, 0, 0), 1, "fit mode top bar black")
        assert_rgb_near(im_fit.getpixel((960, 600)), (220, 40, 60), 2, "fit mode center crimson")

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(str(sock_path))
            s.sendall(b"\xff\xfe\x00bad\n")
            assert s.recv(256).decode("utf-8", "replace").startswith("ERR ")

        # 11. Postponed reload must not undo immediate set / pause / resume commands.
        config["monitors"]["HEADLESS-1"]["folder_path"] = str(w_h2)
        atomic_write_json(cfg_path, config)
        run_cli(shutterd, sock_path, "set", str(w_global / "01_crimson.png"), "--monitor", "HEADLESS-1")
        time.sleep(0.15)
        st_set = json.loads(run_cli(shutterd, sock_path, "status")[0])
        h1_set = next(m["current"] for m in st_set["monitors"] if m["connector"] == "HEADLESS-1")
        assert h1_set and h1_set.endswith("01_crimson.png"), f"Postponed reload overwrote set: {h1_set}"

        config["paused"] = True
        atomic_write_json(cfg_path, config)
        run_cli(shutterd, sock_path, "resume", "--monitor", "HEADLESS-1")
        time.sleep(0.15)
        st_res = {m["connector"]: m["paused"] for m in json.loads(run_cli(shutterd, sock_path, "status")[0])["monitors"]}
        assert st_res == {"HEADLESS-1": False, "HEADLESS-2": True}, f"Postponed reload undid resume: {st_res}"

        config["paused"] = False
        atomic_write_json(cfg_path, config)
        run_cli(shutterd, sock_path, "pause", "--monitor", "HEADLESS-1")
        time.sleep(0.15)
        st_pau = {m["connector"]: m["paused"] for m in json.loads(run_cli(shutterd, sock_path, "status")[0])["monitors"]}
        assert st_pau == {"HEADLESS-1": True, "HEADLESS-2": False}, f"Postponed reload undid pause: {st_pau}"
        run_cli(shutterd, sock_path, "resume", "--monitor", "HEADLESS-1")

        # 12. Real wall-clock schedule test (fails with either 747eeda or ab68e66 call-site fault)
        #     plus editing name/end_time of the active rule must keep the wallpaper unchanged.
        w_sched = tmp / "w_sched"
        w_sched.mkdir()
        make_wallpaper(w_sched / "01_sched_a.png", (640, 400), (60, 90, 210), "Schedule A")
        make_wallpaper(w_sched / "02_sched_b.png", (640, 400), (210, 80, 140), "Schedule B")
        config["monitors"]["HEADLESS-1"]["folder_path"] = ""
        config["monitors"]["HEADLESS-1"]["playlist_name"] = ""
        config["folder_path"] = str(w_global)
        config["random_order"] = False
        config["paused"] = False
        config["schedules"] = []
        atomic_write_json(cfg_path, config)
        time.sleep(0.15)
        run_cli(shutterd, sock_path, "next", "--monitor", "HEADLESS-1")
        time.sleep(0.1)

        now_tm = time.localtime()
        if now_tm.tm_sec >= 55:
            time.sleep(60 - now_tm.tm_sec + 0.5)
            now_tm = time.localtime()
        start_min = (now_tm.tm_hour * 60 + now_tm.tm_min + 1) % 1440
        end_min = (start_min + 120) % 1440
        start_hhmm = f"{start_min // 60:02d}:{start_min % 60:02d}"
        end_hhmm = f"{end_min // 60:02d}:{end_min % 60:02d}"
        config["schedules"] = [
            {
                "name": "Night",
                "enabled": True,
                "start_time": start_hhmm,
                "end_time": end_hhmm,
                "playlist_name": "",
                "folder_path": str(w_sched),
            }
        ]
        config["paused"] = True
        atomic_write_json(cfg_path, config)
        time.sleep(0.15)

        while True:
            cur_tm = time.localtime()
            cur_min = cur_tm.tm_hour * 60 + cur_tm.tm_min
            if cur_min == start_min and cur_tm.tm_sec >= 1:
                break
            time.sleep(0.25)

        st_still_paused = json.loads(run_cli(shutterd, sock_path, "status")[0])
        h1_paused = next(m["current"] for m in st_still_paused["monitors"] if m["connector"] == "HEADLESS-1")
        assert h1_paused and h1_paused.endswith("01_crimson.png"), (
            f"Schedule fired while paused: {h1_paused}"
        )

        # GUI resume via config.json (no immediate IPC resume): must advance to 01_sched_a.png.
        config["paused"] = False
        atomic_write_json(cfg_path, config)
        time.sleep(0.25)
        st_sched = json.loads(run_cli(shutterd, sock_path, "status")[0])
        h1_sched = next(m["current"] for m in st_sched["monitors"] if m["connector"] == "HEADLESS-1")
        assert h1_sched and h1_sched.endswith("01_sched_a.png"), (
            f"Schedule did not fire on resume from pause: {h1_sched}"
        )

        # Editing name or end_time while the same rule remains active must NOT change the wallpaper.
        config["schedules"][0]["name"] = "Night edited"
        atomic_write_json(cfg_path, config)
        time.sleep(0.15)
        end_min_edit = (end_min - 1) % 1440
        config["schedules"][0]["end_time"] = f"{end_min_edit // 60:02d}:{end_min_edit % 60:02d}"
        atomic_write_json(cfg_path, config)
        time.sleep(0.15)
        st_after_edit = json.loads(run_cli(shutterd, sock_path, "status")[0])
        h1_after_edit = next(m["current"] for m in st_after_edit["monitors"] if m["connector"] == "HEADLESS-1")
        assert h1_after_edit == h1_sched, (
            f"Editing active schedule name/time changed wallpaper: {h1_sched} -> {h1_after_edit}"
        )

        daemon.send_signal(signal.SIGTERM)
        daemon.wait(timeout=5)
        assert not sock_path.exists(), "shutter.sock was not cleaned up on SIGTERM"

        daemon_log.flush()
        log_text = daemon_log_path.read_text(encoding="utf-8", errors="replace")
        pool_warn_count = log_text.count("transition mode 'cycle_pool' includes unimplemented transitions")
        assert pool_warn_count == 1, f"Expected cycle_pool warning once, got {pool_warn_count}:\n{log_text}"

        report = {
            "outputs": ["HEADLESS-1 1920x1200", "HEADLESS-2 2560x1440"],
            "idle_window_sec": round(t1 - t0, 2),
            "idle_rss_mib": round(m_idle1["VmRSS"] / 1024.0, 2),
            "idle_rss_anon_mib": round(m_idle1["RssAnon"] / 1024.0, 2),
            "idle_rss_shmem_mib": round(m_idle1["RssShmem"] / 1024.0, 2),
            "idle_cpu_sec": idle_cpu,
            "idle_voluntary_wakeups": idle_vol,
            "crossfade_small_peak_rss_mib": round(peak_xf / 1024.0, 2),
            "crossfade_small_cpu_sec": round(xf_cpu, 3),
            "sigstop_compositor_1_2s_cpu_sec": round(stop_cpu, 3),
            "large_image_benchmarks": {
                "2560x1440_png": bench_2k,
                "3840x2160_4k_png": bench_4k,
                "7700x6900_53mp_png": bench_huge,
            },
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
            try:
                os.kill(labwc.pid, signal.SIGCONT)
            except OSError:
                pass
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
