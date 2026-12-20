"""CLI and GUI entry point for Shutter."""

from __future__ import annotations

import argparse
import sys

from shutter import __codename__, __version__
from shutter.core.ipc import load_config, save_config, send_command


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shutter",
        description=f'Shutter {__version__} "{__codename__}" — Neo-Win98 Wallpaper Controller',
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f'shutter {__version__} "{__codename__}"',
    )
    parser.add_argument(
        "--theme",
        choices=("auto", "light", "dark"),
        default=None,
        help="Override Neo-Win98 theme (auto follows KDE Plasma)",
    )
    parser.add_argument(
        "--command",
        choices=("next", "pause", "resume", "reload"),
        default=None,
        help="Send a live command to org.nixos.neowin98.wallpaper and exit",
    )
    parser.add_argument(
        "--monitor",
        default="all",
        help="Target monitor key for --command (default: all)",
    )
    sub = parser.add_subparsers(dest="subcmd")
    sub.add_parser("cycle", help="Headless slideshow daemon for Tsui sessions")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.subcmd == "cycle":
        from shutter.core.cycle import run_cycle

        return run_cycle()

    if args.command:
        monitor = args.monitor or "all"
        if args.command in {"pause", "resume"} and monitor == "all":
            cfg = load_config()
            cfg.paused = args.command == "pause"
            save_config(cfg)
        payload = send_command(args.command, monitor=monitor)
        print(f"Sent command '{payload['action']}' (monitor={payload['monitor']})")
        return 0

    from shutter.gui.app import run_gui

    return run_gui(theme_mode=args.theme)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
