"""Qt6 GUI application bootstrap for Shutter."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from shutter.core.ipc import load_config_with_notice
from shutter.gui.main_window import MainWindow
from shutter.gui.theme import apply_neo_win98_theme


def _load_app_icon() -> QIcon:
    local_svg = Path(__file__).resolve().parents[3] / "assets" / "shutter.svg"
    if local_svg.is_file():
        icon = QIcon(str(local_svg))
        if not icon.isNull():
            return icon
    return QIcon.fromTheme("shutter")


def run_gui(argv: list[str] | None = None, *, theme_mode: str | None = None) -> int:
    app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])
    app.setApplicationName("Shutter")
    app.setOrganizationName("NeoWin98")
    app.setDesktopFileName("shutter")
    icon = _load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    config, notice = load_config_with_notice()
    effective_theme = theme_mode if theme_mode is not None else config.theme_mode
    apply_neo_win98_theme(app, mode=effective_theme)

    window = MainWindow(config, startup_notice=notice)
    window.show()
    return app.exec()
