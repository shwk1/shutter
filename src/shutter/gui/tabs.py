"""Four main tabs of Shutter: Control, Transitions, Monitors, and Playlists and Schedules."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTime, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSlider,
    QSpinBox,
    QSplitter,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from shutter.core.media import (
    detect_media_kind,
    filter_for_playlist,
    list_media_files,
    resolve_active_schedule,
)
from shutter.core.schema import (
    ANIMATED_TRANSITIONS,
    EASING_TYPES,
    FILL_MODES,
    MEDIA_KIND_FILTERS,
    TRANSITION_MODES,
    TRANSITION_TYPES,
    MonitorOverride,
    Playlist,
    ScheduleRule,
    ShutterConfig,
    TransitionConfig,
)
from shutter.gui.preview import TransitionPreviewWidget


def _set_combo_by_data(combo: QComboBox, value: str) -> None:
    idx = combo.findData(value)
    if idx >= 0:
        combo.setCurrentIndex(idx)


class GeneralTab(QWidget):
    """Tab 1: Live slideshow controls, folder selection, timer, and playback settings."""

    changed = Signal()
    folder_changed = Signal()
    command_requested = Signal(str)  # "next" | "pause" | "resume" | "reload"
    activate_plugin_requested = Signal()

    def __init__(self, config: ShutterConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._loading = False
        self._last_folder = config.folder_path
        self._scan_timer = QTimer(self)
        self._scan_timer.setSingleShot(True)
        self._scan_timer.setInterval(250)
        self._scan_timer.timeout.connect(self._on_folder_debounced)
        self._build_ui()
        self.load_from_config()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        live_box = QGroupBox("Control en vivo (org.nixos.neowin98.wallpaper)")
        live_lay = QHBoxLayout(live_box)

        self.btn_next = QPushButton("Siguiente fondo")
        self.btn_next.setProperty("primary", True)
        self.btn_next.clicked.connect(lambda: self.command_requested.emit("next"))

        self.btn_pause_toggle = QPushButton("Pausar rotación")
        self.btn_pause_toggle.clicked.connect(self._toggle_pause)

        self.btn_reload = QPushButton("Recargar plugin")
        self.btn_reload.clicked.connect(self._on_reload_clicked)

        self.lbl_status = QLabel("Estado: Activo")
        self.lbl_status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        live_lay.addWidget(self.btn_next)
        live_lay.addWidget(self.btn_pause_toggle)
        live_lay.addWidget(self.btn_reload)
        live_lay.addStretch(1)
        live_lay.addWidget(self.lbl_status)
        root.addWidget(live_box)

        self.plugin_banner = QGroupBox("Plugin inactivo en Plasma")
        banner_lay = QHBoxLayout(self.plugin_banner)
        self.lbl_plugin_warn = QLabel("")
        self.lbl_plugin_warn.setWordWrap(True)
        self.btn_activate_plugin = QPushButton("Activar plugin en Plasma")
        self.btn_activate_plugin.setProperty("primary", True)
        self.btn_activate_plugin.clicked.connect(self.activate_plugin_requested.emit)
        banner_lay.addWidget(self.lbl_plugin_warn, 1)
        banner_lay.addWidget(self.btn_activate_plugin)
        self.plugin_banner.setVisible(False)
        root.addWidget(self.plugin_banner)

        form_box = QGroupBox("Carpeta y rotación automática")
        form = QFormLayout(form_box)
        form.setSpacing(8)

        folder_row = QHBoxLayout()
        self.edit_folder = QLineEdit()
        self.edit_folder.textChanged.connect(self._on_edited)
        btn_browse_folder = QPushButton("Examinar...")
        btn_browse_folder.clicked.connect(self._pick_folder)
        folder_row.addWidget(self.edit_folder, 1)
        folder_row.addWidget(btn_browse_folder)
        form.addRow("Carpeta de fondos:", folder_row)

        self.lbl_media_count = QLabel("")
        form.addRow("Contenido detectado:", self.lbl_media_count)

        fb_row = QHBoxLayout()
        self.edit_fallback = QLineEdit()
        self.edit_fallback.textChanged.connect(self._on_edited)
        btn_browse_fb = QPushButton("Examinar...")
        btn_browse_fb.clicked.connect(self._pick_fallback)
        fb_row.addWidget(self.edit_fallback, 1)
        fb_row.addWidget(btn_browse_fb)
        form.addRow("Imagen de respaldo:", fb_row)

        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(1, 1440)
        self.spin_interval.setSuffix(" min")
        self.spin_interval.valueChanged.connect(self._on_edited)
        form.addRow("Cambiar cada:", self.spin_interval)

        self.combo_fill = QComboBox()
        for key, label in FILL_MODES:
            self.combo_fill.addItem(label, key)
        self.combo_fill.currentIndexChanged.connect(self._on_edited)
        form.addRow("Modo de ajuste:", self.combo_fill)

        self.combo_playlist = QComboBox()
        self.combo_playlist.currentIndexChanged.connect(self._on_edited)
        form.addRow("Playlist activa:", self.combo_playlist)

        self.chk_random = QCheckBox("Orden aleatorio (evita repetir el fondo actual)")
        self.chk_random.toggled.connect(self._on_edited)
        form.addRow("Orden:", self.chk_random)

        self.chk_pause_max = QCheckBox(
            "Pausar GIF y video con ventanas maximizadas o en pantalla completa"
        )
        self.chk_pause_max.toggled.connect(self._on_edited)
        form.addRow("Rendimiento:", self.chk_pause_max)

        self.chk_mute = QCheckBox("Silenciar audio de fondos de video")
        self.chk_mute.toggled.connect(self._on_edited)
        form.addRow("Audio:", self.chk_mute)

        root.addWidget(form_box)
        root.addStretch(1)

    def refresh_playlists(self) -> None:
        self._loading = True
        current = self._config.active_playlist
        self.combo_playlist.clear()
        self.combo_playlist.addItem("(Ninguna — usar toda la carpeta)", "")
        for pl in self._config.playlists:
            self.combo_playlist.addItem(pl.name, pl.name)
        _set_combo_by_data(self.combo_playlist, current)
        self._loading = False

    def load_from_config(self) -> None:
        self._loading = True
        self.edit_folder.setText(self._config.folder_path)
        self.edit_fallback.setText(self._config.fallback_image)
        self.spin_interval.setValue(self._config.interval_minutes)
        _set_combo_by_data(self.combo_fill, self._config.fill_mode)
        self.chk_random.setChecked(self._config.random_order)
        self.chk_pause_max.setChecked(self._config.pause_on_maximized)
        self.chk_mute.setChecked(self._config.mute_video)
        self._loading = False
        self.refresh_playlists()
        self._update_pause_ui()
        self._update_media_summary()

    def _update_pause_ui(self) -> None:
        if self._config.paused:
            self.btn_pause_toggle.setText("Reanudar rotación")
            self.lbl_status.setText("Estado: Pausado")
        else:
            self.btn_pause_toggle.setText("Pausar rotación")
            rule = resolve_active_schedule(self._config.schedules)
            extra = f" | Regla activa: {rule.name}" if rule else ""
            self.lbl_status.setText(f"Estado: Activo{extra}")

    def _on_folder_debounced(self) -> None:
        self._update_media_summary()
        cur = self._config.folder_path
        if cur != self._last_folder:
            self._last_folder = cur
            self.folder_changed.emit()

    def _update_media_summary(self) -> None:
        files = list_media_files(self.edit_folder.text().strip())
        imgs = sum(1 for p in files if detect_media_kind(p) == "image")
        gifs = sum(1 for p in files if detect_media_kind(p) == "gif")
        vids = len(files) - imgs - gifs
        self.lbl_media_count.setText(
            f"{len(files)} archivos ({imgs} imágenes, {gifs} GIF, {vids} videos)"
        )

    def _on_reload_clicked(self) -> None:
        self._update_media_summary()
        self._update_pause_ui()
        self.command_requested.emit("reload")

    def set_plasma_plugin_warning(self, inactive_plugins: list[str]) -> None:
        if not inactive_plugins:
            self.plugin_banner.setVisible(False)
            return
        names = ", ".join(sorted(set(inactive_plugins)))
        count = len(inactive_plugins)
        subject = "1 monitor usa" if count == 1 else f"{count} monitores usan"
        self.lbl_plugin_warn.setText(
            f"{subject} {names} en vez de org.nixos.neowin98.wallpaper. "
            "Los cambios no se verán hasta reactivarlo."
        )
        self.plugin_banner.setVisible(True)

    def _toggle_pause(self) -> None:
        self._config.paused = not self._config.paused
        self._update_pause_ui()
        self.changed.emit()
        self.command_requested.emit("pause" if self._config.paused else "resume")

    def _pick_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Elegir carpeta de fondos", self.edit_folder.text()
        )
        if chosen:
            self.edit_folder.setText(chosen)

    def _pick_fallback(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Elegir imagen de respaldo",
            self.edit_fallback.text(),
            "Imágenes (*.png *.jpg *.jpeg *.webp *.bmp)",
        )
        if chosen:
            self.edit_fallback.setText(chosen)

    def _on_edited(self) -> None:
        if self._loading:
            return
        self._config.folder_path = self.edit_folder.text().strip()
        self._config.fallback_image = self.edit_fallback.text().strip()
        self._config.interval_minutes = self.spin_interval.value()
        self._config.fill_mode = str(self.combo_fill.currentData() or "crop")
        self._config.active_playlist = str(self.combo_playlist.currentData() or "")
        self._config.random_order = self.chk_random.isChecked()
        self._config.pause_on_maximized = self.chk_pause_max.isChecked()
        self._config.mute_video = self.chk_mute.isChecked()
        self._scan_timer.start()
        self.changed.emit()


class TransitionsTab(QWidget):
    """Tab 2: Transition mode (single / random all / pool), pool picker, and live preview."""

    changed = Signal()

    def __init__(self, config: ShutterConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._loading = False
        self._build_ui()
        self.load_from_config()

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(8)

        ctrl_box = QGroupBox("Ajustes de transición")
        form = QFormLayout(ctrl_box)

        self.combo_mode = QComboBox()
        for key, label in TRANSITION_MODES:
            self.combo_mode.addItem(label, key)
        self.combo_mode.currentIndexChanged.connect(self._on_mode_changed)
        form.addRow("Modo:", self.combo_mode)

        self.combo_type = QComboBox()
        for key, label in TRANSITION_TYPES:
            self.combo_type.addItem(label, key)
        self.combo_type.currentIndexChanged.connect(lambda: self._on_edited(trigger=True))
        form.addRow("Animación fija:", self.combo_type)

        dur_row = QHBoxLayout()
        self.slider_duration = QSlider(Qt.Orientation.Horizontal)
        self.slider_duration.setRange(0, 3000)
        self.slider_duration.setSingleStep(50)
        self.slider_duration.setPageStep(150)

        self.spin_duration = QSpinBox()
        self.spin_duration.setRange(0, 5000)
        self.spin_duration.setSingleStep(50)
        self.spin_duration.setSuffix(" ms")

        self.slider_duration.valueChanged.connect(self._sync_from_slider)
        self.slider_duration.sliderReleased.connect(lambda: self._on_edited(trigger=True))
        self.spin_duration.valueChanged.connect(self._sync_from_spin)

        dur_row.addWidget(self.slider_duration, 1)
        dur_row.addWidget(self.spin_duration)
        form.addRow("Duración:", dur_row)

        self.combo_easing = QComboBox()
        for key, label in EASING_TYPES:
            self.combo_easing.addItem(label, key)
        self.combo_easing.currentIndexChanged.connect(lambda: self._on_edited(trigger=True))
        form.addRow("Curva:", self.combo_easing)

        lbl_note = QLabel(
            "Las animaciones solo aplican a imágenes estáticas; GIF y video cambian sin animación."
        )
        lbl_note.setWordWrap(True)
        form.addRow("", lbl_note)

        left_lay.addWidget(ctrl_box)

        self.pool_box = QGroupBox("Pool de transiciones (doble clic para previsualizar)")
        pool_lay = QVBoxLayout(self.pool_box)

        self.list_pool = QListWidget()
        for key, label in TRANSITION_TYPES:
            if key == "none":
                continue
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.list_pool.addItem(item)
        self.list_pool.itemChanged.connect(self._on_pool_changed)
        self.list_pool.itemDoubleClicked.connect(self._preview_specific_item)
        pool_lay.addWidget(self.list_pool, 1)

        pool_btns = QHBoxLayout()
        btn_all = QPushButton("Todas")
        btn_all.clicked.connect(lambda: self._set_pool_preset(list(ANIMATED_TRANSITIONS)))
        btn_classic = QPushButton("Clásicas")
        btn_classic.clicked.connect(
            lambda: self._set_pool_preset(["crossfade", "wipe_right", "slide_left", "zoom_fade"])
        )
        btn_none = QPushButton("Ninguna")
        btn_none.clicked.connect(lambda: self._set_pool_preset([]))
        self.lbl_pool_count = QLabel("0 elegidas")
        pool_btns.addWidget(btn_all)
        pool_btns.addWidget(btn_classic)
        pool_btns.addWidget(btn_none)
        pool_btns.addStretch(1)
        pool_btns.addWidget(self.lbl_pool_count)
        pool_lay.addLayout(pool_btns)

        left_lay.addWidget(self.pool_box, 1)

        prev_box = QGroupBox("Vista previa en vivo")
        prev_lay = QVBoxLayout(prev_box)

        self.preview = TransitionPreviewWidget()
        prev_lay.addWidget(self.preview, 1)

        btn_row = QHBoxLayout()
        self.btn_test = QPushButton("Probar transición")
        self.btn_test.setProperty("primary", True)
        self.btn_test.clicked.connect(self.trigger_preview)

        self.btn_cycle = QPushButton("Cambiar muestra")
        self.btn_cycle.clicked.connect(self.preview.cycle_samples)

        self.btn_reload_samples = QPushButton("Recargar carpeta")
        self.btn_reload_samples.clicked.connect(self.reload_samples)

        btn_row.addWidget(self.btn_test)
        btn_row.addWidget(self.btn_cycle)
        btn_row.addWidget(self.btn_reload_samples)
        btn_row.addStretch(1)
        prev_lay.addLayout(btn_row)

        splitter.addWidget(left)
        splitter.addWidget(prev_box)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter)

    def load_from_config(self) -> None:
        self._loading = True
        tr = self._config.transition.normalized()
        _set_combo_by_data(self.combo_mode, tr.mode)
        _set_combo_by_data(self.combo_type, tr.type)
        self.spin_duration.setValue(tr.duration_ms)
        self.slider_duration.setValue(min(3000, tr.duration_ms))
        _set_combo_by_data(self.combo_easing, tr.easing)
        pool_set = set(tr.pool)
        for i in range(self.list_pool.count()):
            item = self.list_pool.item(i)
            key = str(item.data(Qt.ItemDataRole.UserRole) or "")
            item.setCheckState(
                Qt.CheckState.Checked if key in pool_set else Qt.CheckState.Unchecked
            )
        self._loading = False
        self._update_mode_widgets()
        self._update_pool_count()
        self.preview.sync_config(tr)
        self.reload_samples()

    def _update_mode_widgets(self) -> None:
        mode = str(self.combo_mode.currentData() or "single")
        self.combo_type.setEnabled(mode == "single")
        self.pool_box.setEnabled(mode in {"random_pool", "cycle_pool"})

    def _selected_pool(self) -> list[str]:
        chosen: list[str] = []
        for i in range(self.list_pool.count()):
            item = self.list_pool.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                chosen.append(str(item.data(Qt.ItemDataRole.UserRole) or ""))
        return chosen

    def _update_pool_count(self) -> None:
        self.lbl_pool_count.setText(f"{len(self._selected_pool())} elegidas")

    def _set_pool_preset(self, keys: list[str]) -> None:
        self._loading = True
        target = set(keys)
        for i in range(self.list_pool.count()):
            item = self.list_pool.item(i)
            key = str(item.data(Qt.ItemDataRole.UserRole) or "")
            item.setCheckState(
                Qt.CheckState.Checked if key in target else Qt.CheckState.Unchecked
            )
        self._loading = False
        self._on_pool_changed()

    def _preview_specific_item(self, item: QListWidgetItem) -> None:
        key = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if key:
            self.preview.play_transition(self._config.transition, force_kind=key)

    def reload_samples(self) -> None:
        self.preview.load_folder_samples(self._config.folder_path)

    def trigger_preview(self) -> None:
        self.preview.play_transition(self._config.transition)

    def _sync_from_slider(self, val: int) -> None:
        if self.spin_duration.value() != val:
            self.spin_duration.setValue(val)

    def _sync_from_spin(self, val: int) -> None:
        if val <= 3000 and self.slider_duration.value() != val:
            self.slider_duration.setValue(val)
        self._on_edited(trigger=not self.slider_duration.isSliderDown())

    def _on_mode_changed(self) -> None:
        self._update_mode_widgets()
        self._on_edited(trigger=True)

    def _on_pool_changed(self) -> None:
        if self._loading:
            return
        self._update_pool_count()
        self._on_edited(trigger=False)

    def _on_edited(self, *, trigger: bool = True) -> None:
        if self._loading:
            return
        self._config.transition = TransitionConfig(
            type=str(self.combo_type.currentData() or "crossfade"),
            duration_ms=self.spin_duration.value(),
            easing=str(self.combo_easing.currentData() or "in_out_cubic"),
            mode=str(self.combo_mode.currentData() or "single"),
            pool=self._selected_pool(),
        ).normalized()
        self.changed.emit()
        if trigger:
            self.trigger_preview()


class MonitorsTab(QWidget):
    """Tab 3: Per-monitor overrides detected from QGuiApplication.screens()."""

    changed = Signal()
    command_requested = Signal(str, str)  # (action, monitor_key)

    def __init__(self, config: ShutterConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._loading = False
        self._active_key: str = ""
        self._build_ui()
        self.refresh_monitors()

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Horizontal)

        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.addWidget(QLabel("Monitores:"))
        self.list_monitors = QListWidget()
        self.list_monitors.currentItemChanged.connect(self._on_monitor_selected)
        left_lay.addWidget(self.list_monitors, 1)

        btn_rescan = QPushButton("Re-detectar pantallas")
        btn_rescan.clicked.connect(self.refresh_monitors)
        left_lay.addWidget(btn_rescan)

        right = QGroupBox("Ajustes del monitor seleccionado")
        form = QFormLayout(right)

        self.lbl_mon_key = QLabel("—")
        form.addRow("Identificador:", self.lbl_mon_key)

        self.chk_override = QCheckBox("Usar ajustes propios en este monitor")
        self.chk_override.toggled.connect(self._on_edited)
        form.addRow("Personalizar:", self.chk_override)

        f_row = QHBoxLayout()
        self.edit_folder = QLineEdit()
        self.edit_folder.setPlaceholderText("(Heredar carpeta global)")
        self.edit_folder.textChanged.connect(self._on_edited)
        self.btn_folder = QPushButton("...")
        self.btn_folder.clicked.connect(self._pick_folder)
        f_row.addWidget(self.edit_folder, 1)
        f_row.addWidget(self.btn_folder)
        form.addRow("Carpeta:", f_row)

        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(0, 1440)
        self.spin_interval.setSpecialValueText("Heredar global")
        self.spin_interval.setSuffix(" min")
        self.spin_interval.valueChanged.connect(self._on_edited)
        form.addRow("Intervalo:", self.spin_interval)

        self.combo_playlist = QComboBox()
        self.combo_playlist.currentIndexChanged.connect(self._on_edited)
        form.addRow("Playlist:", self.combo_playlist)

        self.combo_trans = QComboBox()
        self.combo_trans.addItem("(Heredar transición global)", "")
        for key, label in TRANSITION_TYPES:
            self.combo_trans.addItem(label, key)
        self.combo_trans.currentIndexChanged.connect(self._on_edited)
        form.addRow("Transición:", self.combo_trans)

        self.spin_trans_ms = QSpinBox()
        self.spin_trans_ms.setRange(0, 5000)
        self.spin_trans_ms.setSingleStep(50)
        self.spin_trans_ms.setSuffix(" ms")
        self.spin_trans_ms.valueChanged.connect(self._on_edited)
        form.addRow("Duración transición:", self.spin_trans_ms)

        self.btn_next_mon = QPushButton("Siguiente fondo solo en este monitor")
        self.btn_next_mon.clicked.connect(
            lambda: self.command_requested.emit("next", self._active_key)
            if self._active_key
            else None
        )
        form.addRow("", self.btn_next_mon)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter)

    def refresh_playlists(self) -> None:
        self._loading = True
        prev = str(self.combo_playlist.currentData() or "")
        self.combo_playlist.clear()
        self.combo_playlist.addItem("(Heredar global)", "")
        for pl in self._config.playlists:
            self.combo_playlist.addItem(pl.name, pl.name)
        _set_combo_by_data(self.combo_playlist, prev)
        self._loading = False

    def refresh_monitors(self) -> None:
        self.refresh_playlists()
        self.list_monitors.clear()

        seen: list[tuple[str, str]] = []
        for scr in QGuiApplication.screens():
            geo = scr.geometry()
            res_key = f"{geo.width()}x{geo.height()}"
            mon_key = scr.name().strip() or res_key
            label = f"{mon_key} ({res_key})" if mon_key != res_key else res_key
            seen.append((mon_key, label))

        for saved_key in self._config.monitors:
            if not any(k == saved_key for k, _ in seen):
                seen.append((saved_key, f"{saved_key} (guardado)"))

        if not seen:
            seen.append(("1920x1080", "Monitor principal (1920x1080)"))

        for key, label in seen:
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, key)
            self.list_monitors.addItem(item)

        if self.list_monitors.count() > 0:
            self.list_monitors.setCurrentRow(0)

    def _on_monitor_selected(self, current: QListWidgetItem | None) -> None:
        if current is None:
            return
        key = str(current.data(Qt.ItemDataRole.UserRole) or "")
        self._active_key = key
        self.lbl_mon_key.setText(current.text())

        ov = self._config.monitors.get(key) or MonitorOverride(monitor_key=key)
        self._loading = True
        self.chk_override.setChecked(ov.enabled)
        self.edit_folder.setText(ov.folder_path)
        self.spin_interval.setValue(ov.interval_minutes or 0)
        _set_combo_by_data(self.combo_playlist, ov.playlist_name)
        if ov.transition is not None:
            _set_combo_by_data(self.combo_trans, ov.transition.type)
            self.spin_trans_ms.setValue(ov.transition.duration_ms)
        else:
            self.combo_trans.setCurrentIndex(0)
            self.spin_trans_ms.setValue(self._config.transition.duration_ms)
        self._set_fields_enabled(ov.enabled)
        self._loading = False

    def _set_fields_enabled(self, enabled: bool) -> None:
        for w in (
            self.edit_folder,
            self.btn_folder,
            self.spin_interval,
            self.combo_playlist,
            self.combo_trans,
        ):
            w.setEnabled(enabled)
        has_custom_trans = bool(self.combo_trans.currentData())
        self.spin_trans_ms.setEnabled(enabled and has_custom_trans)

    def _pick_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Carpeta para este monitor", self.edit_folder.text()
        )
        if chosen:
            self.edit_folder.setText(chosen)

    def _on_edited(self) -> None:
        if self._loading or not self._active_key:
            return
        enabled = self.chk_override.isChecked()
        self._set_fields_enabled(enabled)

        prev = self._config.monitors.get(self._active_key)
        prev_tr = prev.transition if prev else None
        tr_key = str(self.combo_trans.currentData() or "")
        tr = (
            TransitionConfig(
                type=tr_key,
                duration_ms=self.spin_trans_ms.value(),
                easing=prev_tr.easing if prev_tr else self._config.transition.easing,
                mode=prev_tr.mode if prev_tr else "single",
                pool=list(prev_tr.pool) if prev_tr else list(self._config.transition.pool),
            ).normalized()
            if tr_key
            else None
        )
        interval = self.spin_interval.value()
        self._config.monitors[self._active_key] = MonitorOverride(
            monitor_key=self._active_key,
            enabled=enabled,
            folder_path=self.edit_folder.text().strip(),
            interval_minutes=interval if interval > 0 else None,
            random_order=prev.random_order if prev else None,
            playlist_name=str(self.combo_playlist.currentData() or ""),
            transition=tr,
        )
        self.changed.emit()


class RulesTab(QWidget):
    """Tab 4: Playlists and day/night schedule rules."""

    changed = Signal()
    playlists_updated = Signal()

    def __init__(self, config: ShutterConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._loading = False
        self._current_pl_row: int = -1
        self._match_timer = QTimer(self)
        self._match_timer.setSingleShot(True)
        self._match_timer.setInterval(250)
        self._match_timer.timeout.connect(self._update_playlist_matches)
        self._build_ui()
        self.load_from_config()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        split = QSplitter(Qt.Orientation.Horizontal)

        pl_box = QGroupBox("Playlists y filtros")
        pl_lay = QVBoxLayout(pl_box)
        self.list_playlists = QListWidget()
        self.list_playlists.currentRowChanged.connect(self._on_playlist_selected)
        pl_lay.addWidget(self.list_playlists)

        pl_form = QFormLayout()
        self.edit_pl_name = QLineEdit()
        self.edit_pl_name.editingFinished.connect(self._save_current_playlist)
        self.combo_pl_kind = QComboBox()
        for k, label in MEDIA_KIND_FILTERS:
            self.combo_pl_kind.addItem(label, k)
        self.combo_pl_kind.currentIndexChanged.connect(self._save_current_playlist)
        self.edit_pl_pattern = QLineEdit()
        self.edit_pl_pattern.setPlaceholderText("ej: night, cyber*, anime (separado por comas)")
        self.edit_pl_pattern.textChanged.connect(self._save_current_playlist)
        self.lbl_pl_matches = QLabel("0 coincidencias")

        pl_form.addRow("Nombre:", self.edit_pl_name)
        pl_form.addRow("Tipo:", self.combo_pl_kind)
        pl_form.addRow("Filtro:", self.edit_pl_pattern)
        pl_form.addRow("Resultado:", self.lbl_pl_matches)
        pl_lay.addLayout(pl_form)

        pl_btns = QHBoxLayout()
        btn_add_pl = QPushButton("+ Nueva playlist")
        btn_add_pl.clicked.connect(self._add_playlist)
        btn_del_pl = QPushButton("Eliminar")
        btn_del_pl.clicked.connect(self._delete_playlist)
        pl_btns.addWidget(btn_add_pl)
        pl_btns.addWidget(btn_del_pl)
        pl_lay.addLayout(pl_btns)

        sc_box = QGroupBox("Horarios")
        sc_lay = QVBoxLayout(sc_box)
        self.list_schedules = QListWidget()
        self.list_schedules.currentRowChanged.connect(self._on_schedule_selected)
        sc_lay.addWidget(self.list_schedules)

        sc_form = QFormLayout()
        self.chk_sc_enabled = QCheckBox("Regla habilitada")
        self.chk_sc_enabled.toggled.connect(self._save_current_schedule)
        self.edit_sc_name = QLineEdit()
        self.edit_sc_name.textChanged.connect(self._save_current_schedule)
        self.time_start = QTimeEdit()
        self.time_start.setDisplayFormat("HH:mm")
        self.time_start.timeChanged.connect(self._save_current_schedule)
        self.time_end = QTimeEdit()
        self.time_end.setDisplayFormat("HH:mm")
        self.time_end.timeChanged.connect(self._save_current_schedule)
        self.combo_sc_playlist = QComboBox()
        self.combo_sc_playlist.currentIndexChanged.connect(self._save_current_schedule)

        sc_form.addRow("", self.chk_sc_enabled)
        sc_form.addRow("Nombre:", self.edit_sc_name)
        sc_form.addRow("Desde:", self.time_start)
        sc_form.addRow("Hasta:", self.time_end)
        sc_form.addRow("Playlist:", self.combo_sc_playlist)
        sc_lay.addLayout(sc_form)

        sc_btns = QHBoxLayout()
        btn_add_sc = QPushButton("+ Nueva regla")
        btn_add_sc.clicked.connect(self._add_schedule)
        btn_del_sc = QPushButton("Eliminar")
        btn_del_sc.clicked.connect(self._delete_schedule)
        sc_btns.addWidget(btn_add_sc)
        sc_btns.addWidget(btn_del_sc)
        sc_lay.addLayout(sc_btns)

        split.addWidget(pl_box)
        split.addWidget(sc_box)
        root.addWidget(split, 1)

    def load_from_config(self) -> None:
        self._rebuild_playlist_list()
        self._rebuild_schedule_list()

    def refresh_matches(self) -> None:
        self._update_playlist_matches()

    def _set_playlist_form_enabled(self, enabled: bool) -> None:
        for w in (self.edit_pl_name, self.combo_pl_kind, self.edit_pl_pattern):
            w.setEnabled(enabled)
        if not enabled:
            self._loading = True
            self.edit_pl_name.clear()
            self.combo_pl_kind.setCurrentIndex(0)
            self.edit_pl_pattern.clear()
            self.lbl_pl_matches.setText("0 coincidencias")
            self._loading = False

    def _set_schedule_form_enabled(self, enabled: bool) -> None:
        for w in (
            self.chk_sc_enabled,
            self.edit_sc_name,
            self.time_start,
            self.time_end,
            self.combo_sc_playlist,
        ):
            w.setEnabled(enabled)
        if not enabled:
            self._loading = True
            self.chk_sc_enabled.setChecked(False)
            self.edit_sc_name.clear()
            self.combo_sc_playlist.setCurrentIndex(0)
            self._loading = False

    def _refresh_schedule_playlist_combo(self) -> None:
        row = self.list_schedules.currentRow()
        selected_pl = (
            self._config.schedules[row].playlist_name
            if 0 <= row < len(self._config.schedules)
            else str(self.combo_sc_playlist.currentData() or "")
        )
        self._loading = True
        self.combo_sc_playlist.clear()
        self.combo_sc_playlist.addItem("(Ninguna)", "")
        for pl in self._config.playlists:
            self.combo_sc_playlist.addItem(pl.name, pl.name)
        _set_combo_by_data(self.combo_sc_playlist, selected_pl)
        self._loading = False

    def _propagate_playlist_rename(self, old_name: str, new_name: str) -> None:
        if not old_name or old_name == new_name:
            return
        if self._config.active_playlist == old_name:
            self._config.active_playlist = new_name
        for ov in self._config.monitors.values():
            if ov.playlist_name == old_name:
                ov.playlist_name = new_name
        for sc in self._config.schedules:
            if sc.playlist_name == old_name:
                sc.playlist_name = new_name

    def _unique_playlist_name(self, candidate: str, *, exclude_row: int = -1) -> str:
        base = candidate.strip() or "Playlist"
        existing = {
            pl.name.lower()
            for i, pl in enumerate(self._config.playlists)
            if i != exclude_row
        }
        if base.lower() not in existing:
            return base
        suffix = 2
        while f"{base} ({suffix})".lower() in existing:
            suffix += 1
        return f"{base} ({suffix})"

    def _rebuild_playlist_list(self) -> None:
        self._loading = True
        self._current_pl_row = -1
        self.list_playlists.clear()
        for pl in self._config.playlists:
            self.list_playlists.addItem(pl.name)
        self._loading = False
        self._refresh_schedule_playlist_combo()
        if self.list_playlists.count() > 0:
            self._set_playlist_form_enabled(True)
            self.list_playlists.setCurrentRow(0)
        else:
            self._set_playlist_form_enabled(False)

    def _rebuild_schedule_list(self) -> None:
        self._loading = True
        self.list_schedules.clear()
        for sc in self._config.schedules:
            mark = "✓" if sc.enabled else "×"
            self.list_schedules.addItem(f"[{mark}] {sc.name} ({sc.start_time}–{sc.end_time})")
        self._loading = False
        if self.list_schedules.count() > 0:
            self._set_schedule_form_enabled(True)
            self.list_schedules.setCurrentRow(0)
        else:
            self._set_schedule_form_enabled(False)

    def _update_playlist_matches(self) -> None:
        row = self.list_playlists.currentRow()
        if not (0 <= row < len(self._config.playlists)):
            self.lbl_pl_matches.setText("0 coincidencias")
            return
        matches = filter_for_playlist(self._config.folder_path, self._config.playlists[row])
        self.lbl_pl_matches.setText(f"{len(matches)} coincidencias en carpeta actual")

    def _add_playlist(self) -> None:
        self.flush_pending_edits()
        idx = len(self._config.playlists) + 1
        name = self._unique_playlist_name(f"Playlist {idx}")
        self._config.playlists.append(Playlist(name=name))
        self._rebuild_playlist_list()
        self.list_playlists.setCurrentRow(len(self._config.playlists) - 1)
        self.playlists_updated.emit()
        self.changed.emit()

    def _delete_playlist(self) -> None:
        row = self.list_playlists.currentRow()
        if 0 <= row < len(self._config.playlists):
            self._current_pl_row = -1
            removed = self._config.playlists.pop(row)
            self._propagate_playlist_rename(removed.name, "")
            self._rebuild_playlist_list()
            self.playlists_updated.emit()
            self.changed.emit()

    def _on_playlist_selected(self, row: int) -> None:
        if (
            not self._loading
            and 0 <= self._current_pl_row < len(self._config.playlists)
            and self._current_pl_row != row
        ):
            self._commit_playlist_row(self._current_pl_row)
        if not (0 <= row < len(self._config.playlists)):
            self._current_pl_row = -1
            self._set_playlist_form_enabled(False)
            return
        self._current_pl_row = row
        self._set_playlist_form_enabled(True)
        pl = self._config.playlists[row]
        self._loading = True
        self.edit_pl_name.setText(pl.name)
        _set_combo_by_data(self.combo_pl_kind, pl.media_kind)
        self.edit_pl_pattern.setText(pl.include_pattern)
        self._loading = False
        self._update_playlist_matches()

    def flush_pending_edits(self) -> None:
        if self._loading:
            return
        row = self.list_playlists.currentRow()
        if 0 <= row < len(self._config.playlists):
            self._commit_playlist_row(row)

    def _commit_playlist_row(self, row: int) -> None:
        if not (0 <= row < len(self._config.playlists)):
            return
        pl = self._config.playlists[row]
        old_name = pl.name
        raw_name = self.edit_pl_name.text().strip()
        if not raw_name:
            new_name = old_name
            self._loading = True
            self.edit_pl_name.setText(old_name)
            self._loading = False
        else:
            new_name = self._unique_playlist_name(raw_name, exclude_row=row)
            if new_name != raw_name:
                self._loading = True
                self.edit_pl_name.setText(new_name)
                self._loading = False

        new_kind = str(self.combo_pl_kind.currentData() or "all")
        new_pattern = self.edit_pl_pattern.text().strip()
        if (
            new_name == old_name
            and new_kind == pl.media_kind
            and new_pattern == pl.include_pattern
        ):
            return

        pl.name = new_name
        pl.media_kind = new_kind
        pl.include_pattern = new_pattern
        if new_name != old_name:
            self._propagate_playlist_rename(old_name, new_name)
            self._refresh_schedule_playlist_combo()
        item = self.list_playlists.item(row)
        if item:
            item.setText(pl.name)
        self._match_timer.start()
        self.playlists_updated.emit()
        self.changed.emit()

    def _save_current_playlist(self) -> None:
        if self._loading:
            return
        self._commit_playlist_row(self.list_playlists.currentRow())

    def _add_schedule(self) -> None:
        idx = len(self._config.schedules) + 1
        default_pl = self._config.playlists[0].name if self._config.playlists else ""
        self._config.schedules.append(
            ScheduleRule(
                name=f"Horario {idx}",
                start_time="19:00",
                end_time="07:00",
                playlist_name=default_pl,
            )
        )
        self._rebuild_schedule_list()
        self.list_schedules.setCurrentRow(len(self._config.schedules) - 1)
        self.changed.emit()

    def _delete_schedule(self) -> None:
        row = self.list_schedules.currentRow()
        if 0 <= row < len(self._config.schedules):
            self._config.schedules.pop(row)
            self._rebuild_schedule_list()
            self.changed.emit()

    def _on_schedule_selected(self, row: int) -> None:
        if not (0 <= row < len(self._config.schedules)):
            self._set_schedule_form_enabled(False)
            return
        self._set_schedule_form_enabled(True)
        sc = self._config.schedules[row]
        self._loading = True
        self.chk_sc_enabled.setChecked(sc.enabled)
        self.edit_sc_name.setText(sc.name)
        self.time_start.setTime(QTime.fromString(sc.start_time, "HH:mm"))
        self.time_end.setTime(QTime.fromString(sc.end_time, "HH:mm"))
        _set_combo_by_data(self.combo_sc_playlist, sc.playlist_name)
        self._loading = False

    def _save_current_schedule(self) -> None:
        if self._loading:
            return
        row = self.list_schedules.currentRow()
        if not (0 <= row < len(self._config.schedules)):
            return
        sc = self._config.schedules[row]
        sc.enabled = self.chk_sc_enabled.isChecked()
        sc.name = self.edit_sc_name.text().strip() or f"Horario {row + 1}"
        sc.start_time = self.time_start.time().toString("HH:mm")
        sc.end_time = self.time_end.time().toString("HH:mm")
        sc.playlist_name = str(self.combo_sc_playlist.currentData() or "")
        item = self.list_schedules.item(row)
        if item:
            mark = "✓" if sc.enabled else "×"
            item.setText(f"[{mark}] {sc.name} ({sc.start_time}–{sc.end_time})")
        self.changed.emit()
