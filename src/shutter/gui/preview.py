"""QPainter canvas that previews all 19 wallpaper transitions at 60 fps."""

from __future__ import annotations

import random
from pathlib import Path

from PySide6.QtCore import QEasingCurve, QRect, QRectF, QSize, Qt, QVariantAnimation
from PySide6.QtGui import (
    QColor,
    QFont,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from shutter.core.media import list_media_files
from shutter.core.schema import ANIMATED_TRANSITIONS, TransitionConfig

_EASING_MAP: dict[str, QEasingCurve.Type] = {
    "in_out_cubic": QEasingCurve.Type.InOutCubic,
    "out_cubic": QEasingCurve.Type.OutCubic,
    "in_out_quad": QEasingCurve.Type.InOutQuad,
    "linear": QEasingCurve.Type.Linear,
}


def _make_synthetic_pixmap(label: str, c1: str, c2: str) -> QPixmap:
    pm = QPixmap(640, 360)
    painter = QPainter(pm)
    grad = QLinearGradient(0, 0, 640, 360)
    grad.setColorAt(0.0, QColor(c1))
    grad.setColorAt(1.0, QColor(c2))
    painter.fillRect(0, 0, 640, 360, grad)
    painter.setPen(QColor("#ffffff"))
    painter.setFont(QFont("Iosevka Aile", 22, QFont.Weight.Bold))
    painter.drawText(QRect(0, 0, 640, 360), Qt.AlignmentFlag.AlignCenter, label)
    painter.end()
    return pm


class TransitionPreviewWidget(QWidget):
    """Renders A -> B wallpaper transitions at 60 fps independent of KDE global animations."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(420, 220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._samples: list[Path] = []
        self._sample_index: int = 0
        self._pixmap_a = _make_synthetic_pixmap("Fondo A — Win98 Teal", "#008080", "#003845")
        self._pixmap_b = _make_synthetic_pixmap("Fondo B — Navy Dusk", "#000080", "#3a1c71")
        self._label_a = "Muestra A"
        self._label_b = "Muestra B"

        self._transition = TransitionConfig()
        self._active_kind: str = "crossfade"
        self._cycle_idx: int = 0
        self._progress: float = 1.0  # 0.0 = fully A, 1.0 = fully B

        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.valueChanged.connect(self._on_anim_value)
        self._anim.finished.connect(self._on_anim_finished)

    def load_folder_samples(self, folder: str) -> None:
        self._samples = list_media_files(folder, media_kind="images")
        self._sample_index = 0
        self._load_pair()
        self.update()

    def _load_pixmap_or_fallback(self, idx: int, fallback: QPixmap) -> tuple[QPixmap, str]:
        if not self._samples:
            return fallback, "Muestra sintética"
        path = self._samples[idx % len(self._samples)]
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        orig = reader.size()
        if orig.isValid() and orig.width() > 0 and orig.height() > 0:
            scaled = orig.scaled(QSize(960, 540), Qt.AspectRatioMode.KeepAspectRatioByExpanding)
            if scaled.width() < orig.width() and scaled.height() < orig.height():
                reader.setScaledSize(scaled)
        img = reader.read()
        if img.isNull():
            return fallback, path.name
        return QPixmap.fromImage(img), path.name

    def _load_pair(self) -> None:
        if len(self._samples) >= 2:
            self._pixmap_a, self._label_a = self._load_pixmap_or_fallback(
                self._sample_index, self._pixmap_a
            )
            self._pixmap_b, self._label_b = self._load_pixmap_or_fallback(
                self._sample_index + 1, self._pixmap_b
            )
        elif len(self._samples) == 1:
            self._pixmap_a, self._label_a = self._load_pixmap_or_fallback(0, self._pixmap_a)
            self._pixmap_b = _make_synthetic_pixmap("Fondo B — Demo", "#000080", "#1084d0")
            self._label_b = "Demo B"
        else:
            self._pixmap_a = _make_synthetic_pixmap("Fondo A — Win98 Teal", "#008080", "#003845")
            self._pixmap_b = _make_synthetic_pixmap("Fondo B — Navy Dusk", "#000080", "#3a1c71")
            self._label_a = "Muestra A"
            self._label_b = "Muestra B"

    def cycle_samples(self) -> None:
        if len(self._samples) >= 2:
            self._sample_index = (self._sample_index + 1) % len(self._samples)
            # Reuse current B as outgoing A and decode only one new sample
            self._pixmap_a, self._label_a = self._pixmap_b, self._label_b
            self._pixmap_b, self._label_b = self._load_pixmap_or_fallback(
                self._sample_index + 1, self._pixmap_b
            )
        else:
            self._pixmap_a, self._pixmap_b = self._pixmap_b, self._pixmap_a
            self._label_a, self._label_b = self._label_b, self._label_a
        self._progress = 1.0
        self.update()

    def _resolve_next_kind(self, cfg: TransitionConfig, *, force_kind: str | None = None) -> str:
        if force_kind is not None:
            return force_kind
        if cfg.mode == "random_all":
            candidates = [k for k in ANIMATED_TRANSITIONS if k != self._active_kind]
            return random.choice(candidates or list(ANIMATED_TRANSITIONS))
        if cfg.mode == "random_pool":
            pool = cfg.pool or list(ANIMATED_TRANSITIONS)
            if len(pool) > 1:
                candidates = [k for k in pool if k != self._active_kind]
                return random.choice(candidates or pool)
            return pool[0]
        if cfg.mode == "cycle_pool":
            pool = cfg.pool or list(ANIMATED_TRANSITIONS)
            chosen = pool[self._cycle_idx % len(pool)]
            self._cycle_idx = (self._cycle_idx + 1) % len(pool)
            return chosen
        return cfg.type

    def sync_config(self, cfg: TransitionConfig) -> None:
        self._transition = cfg.normalized()
        self._active_kind = self._transition.type
        self.update()

    def play_transition(self, cfg: TransitionConfig, *, force_kind: str | None = None) -> str:
        self._transition = cfg.normalized()
        self._active_kind = self._resolve_next_kind(self._transition, force_kind=force_kind)

        self._pixmap_a, self._pixmap_b = self._pixmap_b, self._pixmap_a
        self._label_a, self._label_b = self._label_b, self._label_a

        self._anim.stop()
        if self._active_kind == "none" or self._transition.duration_ms <= 0:
            self._progress = 1.0
            self.update()
            return self._active_kind

        self._progress = 0.0
        self._anim.setDuration(self._transition.duration_ms)
        self._anim.setEasingCurve(
            _EASING_MAP.get(self._transition.easing, QEasingCurve.Type.InOutCubic)
        )
        self._anim.start()
        return self._active_kind

    def _on_anim_value(self, value: float) -> None:
        self._progress = float(value)
        self.update()

    def _on_anim_finished(self) -> None:
        self._progress = 1.0
        self.update()

    @staticmethod
    def _draw_cover(painter: QPainter, target: QRectF, pm: QPixmap) -> None:
        if pm.isNull() or target.width() <= 0 or target.height() <= 0:
            return
        scale = max(target.width() / pm.width(), target.height() / pm.height())
        sw = target.width() / scale
        sh = target.height() / scale
        sx = (pm.width() - sw) * 0.5
        sy = (pm.height() - sh) * 0.5
        painter.drawPixmap(target, pm, QRectF(sx, sy, sw, sh))

    def _draw_clipped_b(self, painter: QPainter, rect: QRectF, clip_rect: QRectF) -> None:
        painter.save()
        painter.setClipRect(clip_rect)
        self._draw_cover(painter, rect, self._pixmap_b)
        painter.restore()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRectF(self.rect().adjusted(2, 2, -2, -2))
        painter.fillRect(self.rect(), QColor("#008080"))
        painter.setClipRect(rect)

        t = self._progress
        kind = self._active_kind
        w, h = rect.width(), rect.height()

        if kind == "none" or t >= 1.0:
            self._draw_cover(painter, rect, self._pixmap_b)
        elif kind == "crossfade":
            self._draw_cover(painter, rect, self._pixmap_a)
            painter.setOpacity(t)
            self._draw_cover(painter, rect, self._pixmap_b)
            painter.setOpacity(1.0)
        elif kind == "fade_black":
            if t < 0.5:
                self._draw_cover(painter, rect, self._pixmap_a)
                painter.fillRect(rect, QColor(0, 0, 0, int(255 * (t * 2.0))))
            else:
                self._draw_cover(painter, rect, self._pixmap_b)
                painter.fillRect(rect, QColor(0, 0, 0, int(255 * ((1.0 - t) * 2.0))))
        elif kind == "fade_white":
            if t < 0.5:
                self._draw_cover(painter, rect, self._pixmap_a)
                painter.fillRect(rect, QColor(255, 255, 255, int(255 * (t * 2.0))))
            else:
                self._draw_cover(painter, rect, self._pixmap_b)
                painter.fillRect(rect, QColor(255, 255, 255, int(255 * ((1.0 - t) * 2.0))))
        elif kind == "slide_left":
            dx = w * t
            self._draw_cover(painter, rect.translated(-dx, 0), self._pixmap_a)
            self._draw_cover(painter, rect.translated(w - dx, 0), self._pixmap_b)
        elif kind == "slide_right":
            dx = w * t
            self._draw_cover(painter, rect.translated(dx, 0), self._pixmap_a)
            self._draw_cover(painter, rect.translated(-w + dx, 0), self._pixmap_b)
        elif kind == "slide_up":
            dy = h * t
            self._draw_cover(painter, rect.translated(0, -dy), self._pixmap_a)
            self._draw_cover(painter, rect.translated(0, h - dy), self._pixmap_b)
        elif kind == "slide_down":
            dy = h * t
            self._draw_cover(painter, rect.translated(0, dy), self._pixmap_a)
            self._draw_cover(painter, rect.translated(0, -h + dy), self._pixmap_b)
        elif kind == "cover_left":
            self._draw_cover(painter, rect, self._pixmap_a)
            self._draw_cover(painter, rect.translated(w * (1.0 - t), 0), self._pixmap_b)
        elif kind == "cover_up":
            self._draw_cover(painter, rect, self._pixmap_a)
            self._draw_cover(painter, rect.translated(0, h * (1.0 - t)), self._pixmap_b)
        elif kind == "wipe_right":
            self._draw_cover(painter, rect, self._pixmap_a)
            self._draw_clipped_b(painter, rect, QRectF(rect.x(), rect.y(), w * t, h))
        elif kind == "wipe_left":
            self._draw_cover(painter, rect, self._pixmap_a)
            cw = w * t
            self._draw_clipped_b(painter, rect, QRectF(rect.right() - cw, rect.y(), cw, h))
        elif kind == "wipe_down":
            self._draw_cover(painter, rect, self._pixmap_a)
            self._draw_clipped_b(painter, rect, QRectF(rect.x(), rect.y(), w, h * t))
        elif kind == "wipe_up":
            self._draw_cover(painter, rect, self._pixmap_a)
            ch = h * t
            self._draw_clipped_b(painter, rect, QRectF(rect.x(), rect.bottom() - ch, w, ch))
        elif kind == "split_horizontal":
            self._draw_cover(painter, rect, self._pixmap_a)
            cw = w * t
            self._draw_clipped_b(
                painter, rect, QRectF(rect.x() + (w - cw) * 0.5, rect.y(), cw, h)
            )
        elif kind == "split_vertical":
            self._draw_cover(painter, rect, self._pixmap_a)
            ch = h * t
            self._draw_clipped_b(
                painter, rect, QRectF(rect.x(), rect.y() + (h - ch) * 0.5, w, ch)
            )
        elif kind == "zoom_fade":
            self._draw_cover(painter, rect, self._pixmap_a)
            zoom = 1.12 - 0.12 * t
            zw, zh = w * zoom, h * zoom
            zrect = QRectF(rect.x() - (zw - w) * 0.5, rect.y() - (zh - h) * 0.5, zw, zh)
            painter.setOpacity(t)
            self._draw_cover(painter, zrect, self._pixmap_b)
            painter.setOpacity(1.0)
        elif kind == "zoom_out_fade":
            self._draw_cover(painter, rect, self._pixmap_a)
            zoom = 0.88 + 0.12 * t
            zw, zh = w * zoom, h * zoom
            zrect = QRectF(rect.x() - (zw - w) * 0.5, rect.y() - (zh - h) * 0.5, zw, zh)
            painter.setOpacity(t)
            self._draw_cover(painter, zrect, self._pixmap_b)
            painter.setOpacity(1.0)
        elif kind == "spin_fade":
            self._draw_cover(painter, rect, self._pixmap_a)
            painter.save()
            painter.setOpacity(t)
            painter.translate(rect.center())
            painter.rotate(-6.0 * (1.0 - t))
            scale = 1.10 - 0.10 * t
            painter.scale(scale, scale)
            painter.translate(-rect.center())
            self._draw_cover(painter, rect, self._pixmap_b)
            painter.restore()
        else:
            self._draw_cover(painter, rect, self._pixmap_b)

        hud_rect = QRect(int(rect.x()) + 8, int(rect.bottom()) - 26, int(rect.width()) - 16, 20)
        painter.fillRect(hud_rect, QColor(0, 0, 0, 160))
        painter.setPen(QColor("#ffffff"))
        painter.setFont(QFont("Iosevka Aile", 8))
        text_rect = hud_rect.adjusted(6, 0, -6, 0)
        fm = painter.fontMetrics()
        suffix = f"  |  {kind} ({self._transition.duration_ms} ms, {self._transition.mode})"
        avail_label_w = max(40, text_rect.width() - fm.horizontalAdvance(suffix))
        elided_label = fm.elidedText(self._label_b, Qt.TextElideMode.ElideMiddle, avail_label_w)
        hud_text = fm.elidedText(
            f"{elided_label}{suffix}", Qt.TextElideMode.ElideRight, text_rect.width()
        )
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            hud_text,
        )
        painter.end()
