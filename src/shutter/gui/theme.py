"""Neo-Win98 Qt6 theme matching KDE Plasma Win98Classic and Win98Dark."""

from __future__ import annotations

import configparser
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPalette, QPen, QPolygon
from PySide6.QtWidgets import QApplication, QProxyStyle, QStyle, QStyleOption, QWidget

from shutter.core.ipc import tsui_socket_path


@dataclass(frozen=True)
class ThemeTokens:
    mode: str  # "light" | "dark"
    window: str
    view: str
    button: str
    text: str
    muted_text: str
    accent: str
    focus: str
    accent_text: str
    bevel_light: str
    bevel_dark: str
    bevel_deep: str
    tooltip_bg: str
    tooltip_fg: str
    teal: str


WIN98_LIGHT = ThemeTokens(
    mode="light",
    window="#c0c0c0",
    view="#ffffff",
    button="#c0c0c0",
    text="#000000",
    muted_text="#404040",
    accent="#000080",
    focus="#1084d0",
    accent_text="#ffffff",
    bevel_light="#ffffff",
    bevel_dark="#808080",
    bevel_deep="#404040",
    tooltip_bg="#ffffe1",
    tooltip_fg="#000000",
    teal="#008080",
)

WIN98_DARK = ThemeTokens(
    mode="dark",
    window="#2b2b2b",
    view="#1c1c1c",
    button="#383838",
    text="#e6e6e6",
    muted_text="#888888",
    accent="#000080",
    focus="#1084d0",
    accent_text="#ffffff",
    bevel_light="#585858",
    bevel_dark="#161616",
    bevel_deep="#0d0d0d",
    tooltip_bg="#303026",
    tooltip_fg="#ffffe1",
    teal="#008080",
)


TSUI_DEFAULTS = {
    "bg": "#0F1115",
    "surface": "#161920",
    "surface_active": "#1E232D",
    "accent": "#7AA2F7",
    "text": "#E6E9EF",
    "text_dim": "#8B92A5",
    "highlight": "#3A4152",
    "shadow": "#080A0D",
}
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def tsui_config_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "tsui" / "config.toml"


def tsui_active() -> bool:
    """Tsui session: socket present, or its config exists while KDE is not the running desktop."""
    if tsui_socket_path() is not None:
        return True
    kde = "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper()
    return tsui_config_path().is_file() and not kde


def load_tsui_tokens(path: Path | None = None) -> ThemeTokens:
    """Map Tsui palette keys (top level or [colors]) onto ThemeTokens; bad/missing keys use defaults."""
    pal = dict(TSUI_DEFAULTS)
    try:
        raw = tomllib.loads((path or tsui_config_path()).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        raw = {}
    for src in (raw, raw.get("palette"), raw.get("colors")):
        if not isinstance(src, dict):
            continue
        for key in pal:
            val = src.get(key)
            if isinstance(val, str) and _HEX_RE.match(val):
                pal[key] = val
    return ThemeTokens(
        mode="dark",
        window=pal["bg"],
        view=pal["surface"],
        button=pal["surface_active"],
        text=pal["text"],
        muted_text=pal["text_dim"],
        accent=pal["accent"],
        focus=pal["accent"],
        accent_text=pal["bg"],
        bevel_light=pal["highlight"],
        bevel_dark=pal["shadow"],
        bevel_deep=pal["shadow"],
        tooltip_bg=pal["surface_active"],
        tooltip_fg=pal["text"],
        teal=pal["accent"],
    )


def detect_plasma_mode() -> str:
    kdeglobals = Path.home() / ".config" / "kdeglobals"
    if not kdeglobals.is_file():
        return "light"
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(kdeglobals, encoding="utf-8")
        scheme = parser.get("General", "ColorScheme", fallback="").lower()
        if "dark" in scheme:
            return "dark"
        if "classic" in scheme or "light" in scheme:
            return "light"
        bg = parser.get("Colors:Window", "BackgroundNormal", fallback="")
        parts = [int(x.strip()) for x in bg.split(",") if x.strip().isdigit()]
        if len(parts) >= 3:
            luma = 0.299 * parts[0] + 0.587 * parts[1] + 0.114 * parts[2]
            return "dark" if luma < 128 else "light"
    except Exception:
        pass
    return "light"


class _NeoWin98ProxyStyle(QProxyStyle):
    """Crisp Win98 checkmarks and spin arrows with high contrast in light and dark modes."""

    def __init__(self, tokens: ThemeTokens) -> None:
        super().__init__("Fusion")
        self._t = tokens

    def drawPrimitive(  # noqa: N802
        self,
        element: QStyle.PrimitiveElement,
        option: QStyleOption,
        painter: QPainter,
        widget: QWidget | None = None,
    ) -> None:
        if element in (
            QStyle.PrimitiveElement.PE_IndicatorCheckBox,
            QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck,
        ):
            r = option.rect.adjusted(1, 1, -1, -1)
            side = min(r.width(), r.height())
            x = r.x() + (r.width() - side) // 2
            y = r.y() + (r.height() - side) // 2
            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
            checked = bool(option.state & QStyle.StateFlag.State_On)
            painter.save()
            painter.fillRect(x, y, side, side, QColor(self._t.view if enabled else self._t.window))
            top_border = QColor(
                self._t.bevel_dark if self._t.mode == "light" else self._t.muted_text
            )
            bot_border = QColor(self._t.bevel_light)
            painter.setPen(top_border)
            painter.drawLine(x, y, x + side - 1, y)
            painter.drawLine(x, y, x, y + side - 1)
            painter.setPen(bot_border)
            painter.drawLine(x + side - 1, y, x + side - 1, y + side - 1)
            painter.drawLine(x, y + side - 1, x + side - 1, y + side - 1)
            if checked:
                pen = QPen(QColor(self._t.text if enabled else self._t.muted_text), 1.8)
                pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
                painter.setPen(pen)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                p1 = QPoint(x + int(side * 0.22), y + int(side * 0.52))
                p2 = QPoint(x + int(side * 0.44), y + int(side * 0.74))
                p3 = QPoint(x + int(side * 0.80), y + int(side * 0.28))
                painter.drawPolyline(QPolygon([p1, p2, p3]))
            painter.restore()
            return

        if element in (
            QStyle.PrimitiveElement.PE_IndicatorSpinUp,
            QStyle.PrimitiveElement.PE_IndicatorSpinDown,
        ):
            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
            cx = option.rect.center().x()
            cy = option.rect.center().y()
            if element == QStyle.PrimitiveElement.PE_IndicatorSpinUp:
                poly = QPolygon([QPoint(cx, cy - 2), QPoint(cx - 3, cy + 2), QPoint(cx + 3, cy + 2)])
            else:
                poly = QPolygon([QPoint(cx, cy + 2), QPoint(cx - 3, cy - 2), QPoint(cx + 3, cy - 2)])
            painter.save()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(self._t.text if enabled else self._t.muted_text))
            painter.drawPolygon(poly)
            painter.restore()
            return

        super().drawPrimitive(element, option, painter, widget)


def build_palette(t: ThemeTokens) -> QPalette:
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(t.window))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(t.text))
    pal.setColor(QPalette.ColorRole.Base, QColor(t.view))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(t.window))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(t.tooltip_bg))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(t.tooltip_fg))
    pal.setColor(QPalette.ColorRole.Text, QColor(t.text))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(t.muted_text))
    pal.setColor(QPalette.ColorRole.Button, QColor(t.button))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(t.text))
    pal.setColor(QPalette.ColorRole.BrightText, QColor(t.accent_text))
    pal.setColor(QPalette.ColorRole.Light, QColor(t.bevel_light))
    pal.setColor(QPalette.ColorRole.Midlight, QColor(t.button))
    pal.setColor(QPalette.ColorRole.Mid, QColor(t.muted_text))
    pal.setColor(QPalette.ColorRole.Dark, QColor(t.bevel_dark))
    pal.setColor(QPalette.ColorRole.Shadow, QColor(t.bevel_deep))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(t.accent))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(t.accent_text))
    pal.setColor(QPalette.ColorRole.Link, QColor(t.focus))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, QColor(t.muted_text))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(t.muted_text))
    pal.setColor(
        QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(t.muted_text)
    )
    return pal


def build_stylesheet(t: ThemeTokens) -> str:
    return f"""
    * {{
        border-radius: 0px;
    }}
    QMainWindow, QDialog, QWidget {{
        background-color: {t.window};
        color: {t.text};
    }}
    QMenuBar {{
        background-color: {t.window};
        border-bottom: 1px solid {t.bevel_dark};
    }}
    QMenuBar::item:selected, QMenu::item:selected {{
        background-color: {t.accent};
        color: {t.accent_text};
    }}
    QMenu {{
        background-color: {t.window};
        border-top: 2px solid {t.bevel_light};
        border-left: 2px solid {t.bevel_light};
        border-right: 2px solid {t.bevel_deep};
        border-bottom: 2px solid {t.bevel_deep};
    }}
    QPushButton {{
        background-color: {t.button};
        color: {t.text};
        padding: 4px 10px;
        border-top: 2px solid {t.bevel_light};
        border-left: 2px solid {t.bevel_light};
        border-right: 2px solid {t.bevel_deep};
        border-bottom: 2px solid {t.bevel_deep};
    }}
    QPushButton:hover {{
        border-color: {t.focus};
    }}
    QPushButton:pressed {{
        border-top: 2px solid {t.bevel_deep};
        border-left: 2px solid {t.bevel_deep};
        border-right: 2px solid {t.bevel_light};
        border-bottom: 2px solid {t.bevel_light};
        padding: 5px 9px 3px 11px;
    }}
    QPushButton:disabled {{
        color: {t.muted_text};
    }}
    QPushButton[primary="true"] {{
        background-color: {t.accent};
        color: {t.accent_text};
        font-weight: bold;
    }}
    QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QComboBox, QListWidget, QTableWidget, QTimeEdit {{
        background-color: {t.view};
        color: {t.text};
        border-top: 2px solid {t.bevel_dark};
        border-left: 2px solid {t.bevel_dark};
        border-right: 2px solid {t.bevel_light};
        border-bottom: 2px solid {t.bevel_light};
        selection-background-color: {t.accent};
        selection-color: {t.accent_text};
    }}
    QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled, QTimeEdit:disabled, QListWidget:disabled {{
        background-color: {t.window};
        color: {t.muted_text};
    }}
    QGroupBox:disabled {{
        color: {t.muted_text};
    }}
    QComboBox {{
        padding: 2px 6px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {t.view};
        color: {t.text};
        border: 1px solid {t.bevel_deep if t.mode == "light" else t.bevel_light};
        selection-background-color: {t.accent};
        selection-color: {t.accent_text};
        outline: 0px;
    }}
    QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QTimeEdit:focus {{
        border: 2px solid {t.focus};
    }}
    QGroupBox {{
        border-top: 1px solid {t.bevel_dark};
        border-left: 1px solid {t.bevel_dark};
        border-right: 1px solid {t.bevel_light};
        border-bottom: 1px solid {t.bevel_light};
        margin-top: 10px;
        padding-top: 8px;
        font-weight: bold;
    }}
    QGroupBox::title {{
        subcontrol-origin: margin;
        subcontrol-position: top left;
        left: 8px;
        padding: 0 4px;
    }}
    QTabWidget::pane {{
        border-top: 2px solid {t.bevel_light};
        border-left: 2px solid {t.bevel_light};
        border-right: 2px solid {t.bevel_deep};
        border-bottom: 2px solid {t.bevel_deep};
        top: -1px;
    }}
    QTabBar::tab {{
        background-color: {t.button};
        color: {t.text};
        padding: 5px 12px;
        margin-right: 2px;
        border-top: 2px solid {t.bevel_light};
        border-left: 2px solid {t.bevel_light};
        border-right: 2px solid {t.bevel_deep};
        border-bottom: 1px solid {t.bevel_dark};
    }}
    QTabBar::tab:selected {{
        background-color: {t.accent};
        color: {t.accent_text};
        font-weight: bold;
    }}
    QStatusBar {{
        background-color: {t.window};
        border-top: 1px solid {t.bevel_dark};
    }}
    """


def apply_neo_win98_theme(app: QApplication, mode: str = "auto") -> ThemeTokens:
    if mode == "auto" and tsui_active():
        tokens = load_tsui_tokens()
    else:
        resolved = detect_plasma_mode() if mode == "auto" else mode
        tokens = WIN98_DARK if resolved == "dark" else WIN98_LIGHT
    app.setStyle(_NeoWin98ProxyStyle(tokens))
    app.setFont(QFont("Iosevka Aile", 10))
    app.setPalette(build_palette(tokens))
    app.setStyleSheet(build_stylesheet(tokens))
    return tokens
