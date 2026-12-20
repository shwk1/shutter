"""Main window for Shutter."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QMainWindow,
    QPushButton,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from shutter import __codename__, __version__
from shutter.core.ipc import (
    activate_plasma_wallpaper_plugin,
    config_file_path,
    find_inactive_plasma_desktops,
    save_config_keep_external_paused,
    send_command,
)
from shutter.core.schema import ShutterConfig
from shutter.gui.tabs import GeneralTab, MonitorsTab, RulesTab, TransitionsTab
from shutter.gui.theme import apply_neo_win98_theme


class MainWindow(QMainWindow):
    def __init__(
        self, config: ShutterConfig, *, startup_notice: str | None = None
    ) -> None:
        super().__init__()
        self._config = config
        self._dirty = False
        self._seen_paused = config.paused

        self.setWindowTitle(
            f'Shutter {__version__} "{__codename__}" — Neo-Win98 Wallpaper Controller'
        )
        self.resize(900, 620)

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(350)
        self._autosave_timer.timeout.connect(self._apply_live)

        self._build_menu()
        self._build_body()
        if startup_notice:
            self._set_status(f"Aviso: {startup_notice}")
        else:
            self._set_status(f"Listo — configuración en {config_file_path()}")
        self._check_plasma_plugin(update_status=not bool(startup_notice))

    def _build_menu(self) -> None:
        mb = self.menuBar()

        m_file = mb.addMenu("&Archivo")
        act_apply = QAction("&Guardar y aplicar ahora", self)
        act_apply.setShortcut(QKeySequence("Ctrl+S"))
        act_apply.triggered.connect(self._apply_live)
        m_file.addAction(act_apply)

        act_next = QAction("&Siguiente fondo", self)
        act_next.setShortcut(QKeySequence("Ctrl+Right"))
        act_next.triggered.connect(lambda: self._send_cmd("next"))
        m_file.addAction(act_next)

        m_file.addSeparator()
        act_quit = QAction("&Salir", self)
        act_quit.setShortcut(QKeySequence("Ctrl+Q"))
        act_quit.triggered.connect(self.close)
        m_file.addAction(act_quit)

        m_view = mb.addMenu("&Tema")
        for label, mode in (
            ("Automático (KDE Plasma)", "auto"),
            ("Win98 Classic (Claro)", "light"),
            ("Win98 Dark (Oscuro)", "dark"),
        ):
            act = QAction(label, self)
            act.triggered.connect(lambda _chk=False, m=mode: self._switch_theme(m))
            m_view.addAction(act)

    def _build_body(self) -> None:
        central = QWidget()
        lay = QVBoxLayout(central)
        lay.setContentsMargins(8, 8, 8, 6)

        self.tabs = QTabWidget()
        self.tab_general = GeneralTab(self._config)
        self.tab_transitions = TransitionsTab(self._config)
        self.tab_monitors = MonitorsTab(self._config)
        self.tab_rules = RulesTab(self._config)

        self.tabs.addTab(self.tab_general, "1. Control y rotación")
        self.tabs.addTab(self.tab_transitions, "2. Transiciones")
        self.tabs.addTab(self.tab_monitors, "3. Monitores")
        self.tabs.addTab(self.tab_rules, "4. Playlists y horarios")

        for idx in range(4):
            act = QAction(self)
            act.setShortcut(QKeySequence(f"Ctrl+{idx + 1}"))
            act.triggered.connect(lambda _c=False, i=idx: self.tabs.setCurrentIndex(i))
            self.addAction(act)

        self.tab_general.changed.connect(self._on_config_changed)
        self.tab_general.folder_changed.connect(self._on_folder_changed)
        self.tab_general.command_requested.connect(self._send_cmd)
        self.tab_general.activate_plugin_requested.connect(self._activate_plasma_plugin)
        self.tab_transitions.changed.connect(self._on_config_changed)
        self.tab_monitors.changed.connect(self._on_config_changed)
        self.tab_monitors.command_requested.connect(self._send_cmd)
        self.tab_rules.changed.connect(self._on_config_changed)
        self.tab_rules.playlists_updated.connect(self._sync_playlists)

        lay.addWidget(self.tabs, 1)

        footer = QHBoxLayout()
        self.btn_apply = QPushButton("Aplicar ahora (Ctrl+S)")
        self.btn_apply.setProperty("primary", True)
        self.btn_apply.clicked.connect(self._apply_live)

        self.btn_next = QPushButton("Siguiente fondo")
        self.btn_next.clicked.connect(lambda: self._send_cmd("next"))

        footer.addStretch(1)
        footer.addWidget(self.btn_next)
        footer.addWidget(self.btn_apply)
        lay.addLayout(footer)

        self.setCentralWidget(central)
        self.setStatusBar(QStatusBar())

    def _save(self) -> Path:
        path = save_config_keep_external_paused(self._config, self._seen_paused)
        self._seen_paused = self._config.paused
        self.tab_general._update_pause_ui()
        return path

    def _set_status(self, msg: str) -> None:
        self.statusBar().showMessage(msg)

    def _sync_playlists(self) -> None:
        self.tab_general.refresh_playlists()
        self.tab_monitors.refresh_playlists()

    def _on_folder_changed(self) -> None:
        self.tab_transitions.reload_samples()
        self.tab_rules.refresh_matches()

    def _on_config_changed(self) -> None:
        self._dirty = True
        self._autosave_timer.start()

    def _apply_live(self) -> None:
        self._autosave_timer.stop()
        self.tab_rules.flush_pending_edits()
        path = self._save()
        self._dirty = False
        self._set_status(f"Guardado y aplicado en vivo → {path}")

    def _check_plasma_plugin(self, *, update_status: bool = False) -> None:
        inactive = find_inactive_plasma_desktops()
        self.tab_general.set_plasma_plugin_warning(inactive)
        if inactive and update_status:
            self._set_status(
                "Aviso: org.nixos.neowin98.wallpaper no está activo en Plasma (usa el botón para reactivarlo)"
            )

    def _activate_plasma_plugin(self) -> None:
        ok, msg = activate_plasma_wallpaper_plugin()
        if not ok:
            self._set_status(f"No se pudo activar el plugin: {msg}")
            return
        self.tab_general.set_plasma_plugin_warning([])
        if self._dirty:
            self._autosave_timer.stop()
            self.tab_rules.flush_pending_edits()
            self._save()
            self._dirty = False
        send_command("reload", monitor="all")
        self._set_status("Plugin activado en Plasma y recargado")

    def _send_cmd(self, action: str, monitor: str = "all") -> None:
        self.tab_rules.flush_pending_edits()
        if self._dirty:
            self._autosave_timer.stop()
            self._save()
            self._dirty = False
        send_command(action, monitor=monitor)
        if action == "reload":
            self._check_plasma_plugin(update_status=False)
        self._set_status(f"Comando enviado al plugin: {action} (monitor: {monitor})")

    def _switch_theme(self, mode: str) -> None:
        self._config.theme_mode = mode
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_neo_win98_theme(app, mode=mode)
        self._on_config_changed()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        self.tab_rules.flush_pending_edits()
        if self._dirty:
            self._apply_live()
        super().closeEvent(event)
