"""Qt6 GUI application bootstrap for Shutter."""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from shutter.core.ipc import load_config_with_notice
from shutter.gui.main_window import MainWindow
from shutter.gui.theme import apply_neo_win98_theme


def run_gui(argv: list[str] | None = None, *, theme_mode: str | None = None) -> int:
    app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])
    app.setApplicationName("Shutter")
    app.setOrganizationName("NeoWin98")
    app.setDesktopFileName("shutter")

    config, notice = load_config_with_notice()
    effective_theme = theme_mode if theme_mode is not None else config.theme_mode
    apply_neo_win98_theme(app, mode=effective_theme)

    window = MainWindow(config, startup_notice=notice)
    window.show()
    return app.exec()
