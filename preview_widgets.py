"""Reusable dark-theme PySide6 preview, interactive crop, timeline, and progress widgets.

Provides real video frame extraction (via OpenCV when available or single-frame
FFmpeg PNG pipe fallback), an interactive drag/resize crop box bridged to
ManualCropRect, a clamped timeline scrubber + trim control, and a real
CancellationToken-wired render progress panel.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from app_config import PerformanceProfile, PerformanceTier, get_performance_profile
from ffmpeg_core import (
    CancellationToken,
    FFmpegCoreError,
    FFmpegProgress,
    require_ffmpeg,
)
from movie_cut_feature import ManualCropRect

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    _OPENCV_AVAILABLE = True
except ImportError:
    cv2 = None  # type: ignore
    np = None  # type: ignore
    _OPENCV_AVAILABLE = False

try:
    from PySide6 import QtCore, QtGui, QtWidgets  # type: ignore

    PYSIDE6_AVAILABLE = True
except ImportError:
    QtCore = None  # type: ignore
    QtGui = None  # type: ignore
    QtWidgets = None  # type: ignore
    PYSIDE6_AVAILABLE = False


DARK_THEME_STYLESHEET = """
QWidget {
    background-color: #0B0F17;
    color: #E5E7EB;
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
}
QFrame#PanelCard, QGroupBox {
    background-color: #111827;
    border: 1px solid #1F2937;
    border-radius: 10px;
}
QGroupBox {
    margin-top: 12px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
    color: #93C5FD;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
}
QPushButton {
    background-color: #1F2937;
    color: #F3F4F6;
    border: 1px solid #374151;
    border-radius: 7px;
    padding: 7px 14px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #293548;
    border-color: #06B6D4;
}
QPushButton:pressed {
    background-color: #0E7490;
}
QPushButton:disabled {
    background-color: #111827;
    color: #6B7280;
    border-color: #1F2937;
}
QPushButton#PrimaryButton {
    background-color: #0891B2;
    border-color: #06B6D4;
    color: #FFFFFF;
}
QPushButton#PrimaryButton:hover {
    background-color: #06B6D4;
}
QPushButton#DangerButton {
    background-color: #991B1B;
    border-color: #DC2626;
    color: #FFFFFF;
}
QPushButton#DangerButton:hover {
    background-color: #B91C1C;
}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit {
    background-color: #0F172A;
    color: #F9FAFB;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 5px 8px;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    border-color: #06B6D4;
}
QSlider::groove:horizontal {
    height: 6px;
    background: #1E293B;
    border-radius: 3px;
}
QSlider::handle:horizontal {
    background: #06B6D4;
    border: 2px solid #ECFEFF;
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 8px;
}
QProgressBar {
    background-color: #0F172A;
    border: 1px solid #334155;
    border-radius: 6px;
    text-align: center;
    color: #F9FAFB;
    font-weight: 600;
    min-height: 20px;
}
QProgressBar::chunk {
    background-color: #06B6D4;
    border-radius: 5px;
}
QTabWidget::pane {
    border: 1px solid #1F2937;
    border-radius: 8px;
    background-color: #0B0F17;
}
QTabBar::tab {
    background-color: #111827;
    color: #9CA3AF;
    border: 1px solid #1F2937;
    padding: 9px 18px;
    margin-right: 4px;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
    font-weight: 600;
}
QTabBar::tab:selected {
    background-color: #1E293B;
    color: #22D3EE;
    border-bottom-color: #1E293B;
}
"""


@dataclass(frozen=True)
class ExtractedFrame:
    """Real video frame bytes extracted for preview rendering."""

    success: bool
    width: int
    height: int
    timestamp_sec: float
    backend: str
    png_bytes: Optional[bytes] = None
    rgb_bytes: Optional[bytes] = None
    error_message: Optional[str] = None


def format_timecode(seconds: float) -> str:
    """Format seconds cleanly as MM:SS.d or HH:MM:SS.d."""
    sec = max(0.0, float(seconds))
    total_tenths = int(round(sec * 10.0))
    tenths = total_tenths % 10
    total_whole = total_tenths // 10
    hrs = total_whole // 3600
    mins = (total_whole % 3600) // 60
    secs = total_whole % 60
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}.{tenths}"
    return f"{mins:02d}:{secs:02d}.{tenths}"


def clamp_trim_range(
    start_sec: float,
    end_sec: float,
    duration_sec: float,
    min_gap_sec: float = 0.2,
) -> Tuple[float, float]:
    """Clamp [start_sec, end_sec] safely inside [0.0, duration_sec] with start < end."""
    dur = max(0.0, float(duration_sec))
    if dur <= 0.0:
        return 0.0, 0.0
    gap = min(min_gap_sec, dur)
    s = max(0.0, min(dur - gap, float(start_sec)))
    e = max(s + gap, min(dur, float(end_sec)))
    return round(s, 2), round(e, 2)


def _windows_no_window_flags() -> int:
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return int(subprocess.CREATE_NO_WINDOW)
    return 0


def extract_video_frame(
    video_path: str | Path,
    position_sec: float = 0.0,
    *,
    profile: Optional[PerformanceProfile] = None,
) -> ExtractedFrame:
    """Extract a real single video frame at position_sec via OpenCV or FFmpeg pipe."""
    target = Path(video_path)
    if not target.is_file():
        return ExtractedFrame(
            success=False,
            width=0,
            height=0,
            timestamp_sec=max(0.0, position_sec),
            backend="none",
            error_message=f"Video file not found: {target.name}",
        )

    active_profile = profile or get_performance_profile(PerformanceTier.MEDIUM)
    max_w = max(240, active_profile.preview_max_width)
    pos = max(0.0, float(position_sec))

    if _OPENCV_AVAILABLE:
        cap = cv2.VideoCapture(str(target))
        if cap.isOpened():
            try:
                cap.set(cv2.CAP_PROP_POS_MSEC, pos * 1000.0)
                ok, frame = cap.read()
                if (not ok or frame is None) and pos > 0.0:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    ok, frame = cap.read()
                if ok and frame is not None:
                    h, w = frame.shape[:2]
                    if w > max_w:
                        scale = max_w / float(w)
                        new_w = max(2, int(round(w * scale)))
                        new_h = max(2, int(round(h * scale)))
                        frame = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)
                        h, w = frame.shape[:2]
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    rgb_contiguous = np.ascontiguousarray(rgb)
                    return ExtractedFrame(
                        success=True,
                        width=int(w),
                        height=int(h),
                        timestamp_sec=pos,
                        backend="opencv",
                        rgb_bytes=rgb_contiguous.tobytes(),
                    )
            finally:
                cap.release()

    # Fallback: single-frame PNG extraction via FFmpeg stdout pipe
    try:
        ffmpeg_bin = require_ffmpeg()
    except FFmpegCoreError as exc:
        return ExtractedFrame(
            success=False,
            width=0,
            height=0,
            timestamp_sec=pos,
            backend="none",
            error_message=str(exc),
        )

    cmd = [
        str(ffmpeg_bin),
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{pos:.3f}",
        "-i",
        str(target),
        "-frames:v",
        "1",
        "-vf",
        f"scale='min({max_w},iw)':-2",
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=15.0,
            creationflags=_windows_no_window_flags(),
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return ExtractedFrame(
            success=False,
            width=0,
            height=0,
            timestamp_sec=pos,
            backend="ffmpeg_pipe",
            error_message=f"Frame extraction failed: {exc}",
        )

    if proc.returncode != 0 or not proc.stdout:
        err_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        return ExtractedFrame(
            success=False,
            width=0,
            height=0,
            timestamp_sec=pos,
            backend="ffmpeg_pipe",
            error_message=err_text or "FFmpeg returned no frame image data.",
        )

    return ExtractedFrame(
        success=True,
        width=0,
        height=0,
        timestamp_sec=pos,
        backend="ffmpeg_pipe",
        png_bytes=proc.stdout,
    )


def _require_pyside6() -> None:
    if not PYSIDE6_AVAILABLE:
        raise RuntimeError(
            "PySide6 is required to instantiate desktop preview widgets. "
            "Install PySide6 to run the Windows desktop interface."
        )


if PYSIDE6_AVAILABLE:
    class CropOverlayWidget(QtWidgets.QWidget):
        """Interactive drag-and-resize crop box overlaid on the displayed video frame."""

        cropChanged = QtCore.Signal(object)

        _HANDLE_NONE = 0
        _HANDLE_MOVE = 1
        _HANDLE_TL = 2
        _HANDLE_TR = 3
        _HANDLE_BL = 4
        _HANDLE_BR = 5

        def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
            super().__init__(parent)
            self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setMouseTracking(True)
            self._image_rect = QtCore.QRectF()
            self._crop_rect = ManualCropRect()
            self._manual_enabled = False
            self._drag_mode = self._HANDLE_NONE
            self._drag_start_pos = QtCore.QPointF()
            self._drag_start_crop = ManualCropRect()

        def set_image_rect(self, rect: QtCore.QRectF) -> None:
            self._image_rect = QtCore.QRectF(rect)
            self.update()

        def set_crop_mode(self, mode: str) -> None:
            self._manual_enabled = mode.strip().upper() == "MANUAL"
            self.setVisible(not self._image_rect.isEmpty())
            self.update()

        def set_manual_crop(self, rect: ManualCropRect) -> None:
            xr = max(0.0, min(0.95, float(rect.x_ratio)))
            yr = max(0.0, min(0.95, float(rect.y_ratio)))
            wr = max(0.05, min(1.0 - xr, float(rect.width_ratio)))
            hr = max(0.05, min(1.0 - yr, float(rect.height_ratio)))
            self._crop_rect = ManualCropRect(xr, yr, wr, hr)
            self.update()

        def get_manual_crop(self) -> ManualCropRect:
            return self._crop_rect

        def _pixel_crop_rect(self) -> QtCore.QRectF:
            if self._image_rect.isEmpty():
                return QtCore.QRectF()
            x = self._image_rect.left() + self._crop_rect.x_ratio * self._image_rect.width()
            y = self._image_rect.top() + self._crop_rect.y_ratio * self._image_rect.height()
            w = self._crop_rect.width_ratio * self._image_rect.width()
            h = self._crop_rect.height_ratio * self._image_rect.height()
            return QtCore.QRectF(x, y, w, h)

        def _hit_test(self, pos: QtCore.QPointF) -> int:
            if not self._manual_enabled or self._image_rect.isEmpty():
                return self._HANDLE_NONE
            box = self._pixel_crop_rect()
            tol = 12.0
            if (pos - box.topLeft()).manhattanLength() <= tol:
                return self._HANDLE_TL
            if (pos - box.topRight()).manhattanLength() <= tol:
                return self._HANDLE_TR
            if (pos - box.bottomLeft()).manhattanLength() <= tol:
                return self._HANDLE_BL
            if (pos - box.bottomRight()).manhattanLength() <= tol:
                return self._HANDLE_BR
            if box.contains(pos):
                return self._HANDLE_MOVE
            return self._HANDLE_NONE

        def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
            if event.button() == QtCore.Qt.MouseButton.LeftButton and self._manual_enabled:
                pos = event.position()
                mode = self._hit_test(pos)
                if mode != self._HANDLE_NONE:
                    self._drag_mode = mode
                    self._drag_start_pos = pos
                    self._drag_start_crop = self._crop_rect
                    event.accept()
                    return
            super().mousePressEvent(event)

        def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
            pos = event.position()
            if self._drag_mode == self._HANDLE_NONE:
                hit = self._hit_test(pos)
                if hit in (self._HANDLE_TL, self._HANDLE_BR):
                    self.setCursor(QtCore.Qt.CursorShape.SizeFDiagCursor)
                elif hit in (self._HANDLE_TR, self._HANDLE_BL):
                    self.setCursor(QtCore.Qt.CursorShape.SizeBDiagCursor)
                elif hit == self._HANDLE_MOVE:
                    self.setCursor(QtCore.Qt.CursorShape.SizeAllCursor)
                else:
                    self.setCursor(QtCore.Qt.CursorShape.ArrowCursor)
                super().mouseMoveEvent(event)
                return

            if self._image_rect.width() <= 1.0 or self._image_rect.height() <= 1.0:
                return

            dx = (pos.x() - self._drag_start_pos.x()) / self._image_rect.width()
            dy = (pos.y() - self._drag_start_pos.y()) / self._image_rect.height()
            s = self._drag_start_crop
            min_dim = 0.08

            x, y, w, h = s.x_ratio, s.y_ratio, s.width_ratio, s.height_ratio
            if self._drag_mode == self._HANDLE_MOVE:
                x = max(0.0, min(1.0 - w, x + dx))
                y = max(0.0, min(1.0 - h, y + dy))
            elif self._drag_mode == self._HANDLE_BR:
                w = max(min_dim, min(1.0 - x, w + dx))
                h = max(min_dim, min(1.0 - y, h + dy))
            elif self._drag_mode == self._HANDLE_TL:
                new_x = max(0.0, min(x + w - min_dim, x + dx))
                new_y = max(0.0, min(y + h - min_dim, y + dy))
                w = (x + w) - new_x
                h = (y + h) - new_y
                x, y = new_x, new_y
            elif self._drag_mode == self._HANDLE_TR:
                new_y = max(0.0, min(y + h - min_dim, y + dy))
                w = max(min_dim, min(1.0 - x, w + dx))
                h = (y + h) - new_y
                y = new_y
            elif self._drag_mode == self._HANDLE_BL:
                new_x = max(0.0, min(x + w - min_dim, x + dx))
                w = (x + w) - new_x
                h = max(min_dim, min(1.0 - y, h + dy))
                x = new_x

            self._crop_rect = ManualCropRect(
                round(x, 4),
                round(y, 4),
                round(w, 4),
                round(h, 4),
            )
            self.update()
            self.cropChanged.emit(self._crop_rect)
            event.accept()

        def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
            if self._drag_mode != self._HANDLE_NONE:
                self._drag_mode = self._HANDLE_NONE
                event.accept()
                return
            super().mouseReleaseEvent(event)

        def paintEvent(self, event: QtGui.QPaintEvent) -> None:
            if self._image_rect.isEmpty():
                return

            painter = QtGui.QPainter(self)
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)

            if not self._manual_enabled:
                pen = QtGui.QPen(QtGui.QColor("#38BDF8"), 1.5, QtCore.Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawRect(self._image_rect.adjusted(2, 2, -2, -2))
                return

            box = self._pixel_crop_rect()
            # Dim region outside manual crop rectangle
            outer = QtGui.QPainterPath()
            outer.addRect(self._image_rect)
            inner = QtGui.QPainterPath()
            inner.addRect(box)
            painter.fillPath(outer.subtracted(inner), QtGui.QColor(0, 0, 0, 130))

            # Crisp cyan border + rule-of-thirds guides
            painter.setPen(QtGui.QPen(QtGui.QColor("#22D3EE"), 2.0))
            painter.drawRect(box)

            guide_pen = QtGui.QPen(QtGui.QColor(255, 255, 255, 70), 1.0, QtCore.Qt.PenStyle.DotLine)
            painter.setPen(guide_pen)
            painter.drawLine(
                QtCore.QPointF(box.left() + box.width() / 3.0, box.top()),
                QtCore.QPointF(box.left() + box.width() / 3.0, box.bottom()),
            )
            painter.drawLine(
                QtCore.QPointF(box.left() + 2.0 * box.width() / 3.0, box.top()),
                QtCore.QPointF(box.left() + 2.0 * box.width() / 3.0, box.bottom()),
            )

            # Corner handles
            painter.setBrush(QtGui.QColor("#22D3EE"))
            painter.setPen(QtGui.QPen(QtGui.QColor("#0B0F17"), 1.5))
            for pt in (box.topLeft(), box.topRight(), box.bottomLeft(), box.bottomRight()):
                painter.drawEllipse(pt, 5.5, 5.5)


    class VideoPreviewWidget(QtWidgets.QFrame):
        """Real video frame preview canvas with mirror preview, fit modes, and crop box."""

        cropChanged = QtCore.Signal(object)

        def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
            super().__init__(parent)
            self.setObjectName("PanelCard")
            self.setMinimumSize(320, 220)
            self.setSizePolicy(
                QtWidgets.QSizePolicy.Policy.Expanding,
                QtWidgets.QSizePolicy.Policy.Expanding,
            )

            self._video_path: Optional[Path] = None
            self._position_sec: float = 0.0
            self._profile: PerformanceProfile = get_performance_profile(PerformanceTier.MEDIUM)
            self._fit_mode: str = "Fit - no stretch"
            self._mirror_preview: bool = False
            self._source_pixmap: Optional[QtGui.QPixmap] = None
            self._status_text: str = "Select a video file to inspect real frames."
            self._badge_text: str = ""
            self._image_rect = QtCore.QRectF()

            self._crop_overlay = CropOverlayWidget(self)
            self._crop_overlay.cropChanged.connect(self.cropChanged.emit)

            self._seek_timer = QtCore.QTimer(self)
            self._seek_timer.setSingleShot(True)
            self._seek_timer.setInterval(75)
            self._seek_timer.timeout.connect(self._load_current_frame)

        def set_performance_profile(self, profile: PerformanceProfile) -> None:
            self._profile = profile

        def set_fit_mode(self, fit_mode: str) -> None:
            self._fit_mode = fit_mode
            self._recompute_image_rect()
            self.update()

        def set_mirror_preview(self, enabled: bool) -> None:
            self._mirror_preview = bool(enabled)
            self.update()

        def set_crop_mode(self, mode: str) -> None:
            self._crop_overlay.set_crop_mode(mode)

        def set_manual_crop(self, rect: ManualCropRect) -> None:
            self._crop_overlay.set_manual_crop(rect)

        def get_manual_crop(self) -> ManualCropRect:
            return self._crop_overlay.get_manual_crop()

        def clear_preview(self, message: str = "Select a video file to inspect real frames.") -> None:
            self._video_path = None
            self._source_pixmap = None
            self._badge_text = ""
            self._status_text = message
            self._image_rect = QtCore.QRectF()
            self._crop_overlay.set_image_rect(self._image_rect)
            self.update()

        def load_video_frame(self, video_path: str | Path, position_sec: float = 0.0) -> None:
            self._video_path = Path(video_path)
            self._position_sec = max(0.0, float(position_sec))
            self._load_current_frame()

        def seek_to(self, position_sec: float) -> None:
            self._position_sec = max(0.0, float(position_sec))
            if self._video_path is not None:
                self._seek_timer.start()

        def _load_current_frame(self) -> None:
            if self._video_path is None:
                return
            frame = extract_video_frame(
                self._video_path,
                self._position_sec,
                profile=self._profile,
            )
            if not frame.success:
                self._source_pixmap = None
                self._badge_text = ""
                self._status_text = frame.error_message or "Unable to decode video frame."
                self._image_rect = QtCore.QRectF()
                self._crop_overlay.set_image_rect(self._image_rect)
                self.update()
                return

            pixmap = QtGui.QPixmap()
            if frame.rgb_bytes is not None and frame.width > 0 and frame.height > 0:
                qimg = QtGui.QImage(
                    frame.rgb_bytes,
                    frame.width,
                    frame.height,
                    frame.width * 3,
                    QtGui.QImage.Format.Format_RGB888,
                ).copy()
                pixmap = QtGui.QPixmap.fromImage(qimg)
            elif frame.png_bytes is not None:
                pixmap.loadFromData(frame.png_bytes, "PNG")

            if pixmap.isNull():
                self._source_pixmap = None
                self._status_text = "Decoded frame could not be rendered as image."
                self._image_rect = QtCore.QRectF()
                self._crop_overlay.set_image_rect(self._image_rect)
                self.update()
                return

            self._source_pixmap = pixmap
            self._badge_text = (
                f"{format_timecode(frame.timestamp_sec)} | "
                f"{pixmap.width()}x{pixmap.height()} | {frame.backend}"
            )
            self._status_text = ""
            self._recompute_image_rect()
            self.update()

        def _recompute_image_rect(self) -> None:
            if self._source_pixmap is None or self._source_pixmap.isNull():
                self._image_rect = QtCore.QRectF()
                self._crop_overlay.set_image_rect(self._image_rect)
                return

            avail = QtCore.QRectF(self.rect()).adjusted(12, 12, -12, -12)
            if avail.width() <= 4 or avail.height() <= 4:
                return

            if self._fit_mode.strip().lower() == "fit":
                self._image_rect = avail
            else:
                pw = float(self._source_pixmap.width())
                ph = float(self._source_pixmap.height())
                scale = min(avail.width() / pw, avail.height() / ph)
                dw = pw * scale
                dh = ph * scale
                dx = avail.left() + (avail.width() - dw) / 2.0
                dy = avail.top() + (avail.height() - dh) / 2.0
                self._image_rect = QtCore.QRectF(dx, dy, dw, dh)

            self._crop_overlay.setGeometry(self.rect())
            self._crop_overlay.set_image_rect(self._image_rect)

        def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
            super().resizeEvent(event)
            self._crop_overlay.setGeometry(self.rect())
            self._recompute_image_rect()

        def paintEvent(self, event: QtGui.QPaintEvent) -> None:
            super().paintEvent(event)
            painter = QtGui.QPainter(self)
            painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)

            if self._source_pixmap is None or self._image_rect.isEmpty():
                painter.setPen(QtGui.QColor("#9CA3AF"))
                painter.drawText(
                    self.rect().adjusted(20, 20, -20, -20),
                    QtCore.Qt.AlignmentFlag.AlignCenter | QtCore.Qt.TextFlag.TextWordWrap,
                    self._status_text,
                )
                return

            pix = self._source_pixmap
            if self._mirror_preview:
                pix = pix.transformed(QtGui.QTransform().scale(-1.0, 1.0))

            painter.drawPixmap(self._image_rect.toRect(), pix)

            if self._badge_text:
                badge_rect = QtCore.QRectF(
                    self._image_rect.left() + 8,
                    self._image_rect.top() + 8,
                    min(self._image_rect.width() - 16, 280),
                    24,
                )
                painter.fillRect(badge_rect, QtGui.QColor(11, 15, 23, 190))
                painter.setPen(QtGui.QColor("#E5E7EB"))
                painter.drawText(
                    badge_rect.adjusted(8, 0, -8, 0),
                    QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
                    self._badge_text,
                )


    class TimelineTrimWidget(QtWidgets.QFrame):
        """Timeline scrubber with clamped start/end trim spinboxes and Set In/Out buttons."""

        positionChanged = QtCore.Signal(float)
        trimRangeChanged = QtCore.Signal(float, float)

        def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
            super().__init__(parent)
            self.setObjectName("PanelCard")
            self._duration_sec: float = 0.0
            self._updating = False

            layout = QtWidgets.QVBoxLayout(self)
            layout.setContentsMargins(12, 10, 12, 10)
            layout.setSpacing(8)

            top_row = QtWidgets.QHBoxLayout()
            self._scrubber = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
            self._scrubber.setRange(0, 1000)
            self._scrubber.setEnabled(False)
            self._scrubber.setAccessibleName("Timeline scrubber")
            self._time_label = QtWidgets.QLabel("00:00.0 / 00:00.0")
            self._time_label.setMinimumWidth(130)
            self._time_label.setAlignment(
                QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter
            )
            top_row.addWidget(self._scrubber, 1)
            top_row.addWidget(self._time_label)
            layout.addLayout(top_row)

            trim_row = QtWidgets.QHBoxLayout()
            trim_row.addWidget(QtWidgets.QLabel("Start (s):"))
            self._start_spin = QtWidgets.QDoubleSpinBox()
            self._start_spin.setDecimals(2)
            self._start_spin.setSingleStep(0.5)
            self._start_spin.setRange(0.0, 0.0)
            trim_row.addWidget(self._start_spin)

            self._set_in_btn = QtWidgets.QPushButton("Set In")
            self._set_in_btn.setMinimumHeight(34)
            trim_row.addWidget(self._set_in_btn)

            trim_row.addSpacing(10)
            trim_row.addWidget(QtWidgets.QLabel("End (s):"))
            self._end_spin = QtWidgets.QDoubleSpinBox()
            self._end_spin.setDecimals(2)
            self._end_spin.setSingleStep(0.5)
            self._end_spin.setRange(0.0, 0.0)
            trim_row.addWidget(self._end_spin)

            self._set_out_btn = QtWidgets.QPushButton("Set Out")
            self._set_out_btn.setMinimumHeight(34)
            trim_row.addWidget(self._set_out_btn)

            self._reset_trim_btn = QtWidgets.QPushButton("Reset Trim")
            self._reset_trim_btn.setMinimumHeight(34)
            trim_row.addWidget(self._reset_trim_btn)
            trim_row.addStretch(1)
            layout.addLayout(trim_row)

            self._scrubber.valueChanged.connect(self._on_slider_moved)
            self._start_spin.valueChanged.connect(self._on_spin_changed)
            self._end_spin.valueChanged.connect(self._on_spin_changed)
            self._set_in_btn.clicked.connect(self._on_set_in)
            self._set_out_btn.clicked.connect(self._on_set_out)
            self._reset_trim_btn.clicked.connect(self.reset_trim)

        def set_duration(self, duration_sec: float) -> None:
            self._duration_sec = max(0.0, float(duration_sec))
            self._updating = True
            try:
                enabled = self._duration_sec > 0.0
                self._scrubber.setEnabled(enabled)
                self._start_spin.setEnabled(enabled)
                self._end_spin.setEnabled(enabled)
                self._set_in_btn.setEnabled(enabled)
                self._set_out_btn.setEnabled(enabled)
                self._reset_trim_btn.setEnabled(enabled)

                self._scrubber.setValue(0)
                self._start_spin.setRange(0.0, self._duration_sec)
                self._end_spin.setRange(0.0, self._duration_sec)
                self._start_spin.setValue(0.0)
                self._end_spin.setValue(self._duration_sec)
                self._update_time_label(0.0)
            finally:
                self._updating = False

        def current_position(self) -> float:
            if self._duration_sec <= 0.0:
                return 0.0
            return round((self._scrubber.value() / 1000.0) * self._duration_sec, 2)

        def trim_range(self) -> Tuple[float, float]:
            return clamp_trim_range(
                self._start_spin.value(),
                self._end_spin.value(),
                self._duration_sec,
            )

        def set_trim_range(self, start_sec: float, end_sec: float) -> None:
            if self._duration_sec <= 0.0:
                return
            s, e = clamp_trim_range(start_sec, end_sec, self._duration_sec)
            self._updating = True
            try:
                self._start_spin.setValue(s)
                self._end_spin.setValue(e)
            finally:
                self._updating = False

        def reset_trim(self) -> None:
            if self._duration_sec <= 0.0:
                return
            self._updating = True
            try:
                self._start_spin.setValue(0.0)
                self._end_spin.setValue(self._duration_sec)
            finally:
                self._updating = False
            self.trimRangeChanged.emit(0.0, self._duration_sec)

        def _update_time_label(self, pos_sec: float) -> None:
            self._time_label.setText(
                f"{format_timecode(pos_sec)} / {format_timecode(self._duration_sec)}"
            )

        def _on_slider_moved(self, value: int) -> None:
            if self._updating or self._duration_sec <= 0.0:
                return
            pos = round((value / 1000.0) * self._duration_sec, 2)
            self._update_time_label(pos)
            self.positionChanged.emit(pos)

        def _on_spin_changed(self) -> None:
            if self._updating or self._duration_sec <= 0.0:
                return
            s, e = clamp_trim_range(
                self._start_spin.value(),
                self._end_spin.value(),
                self._duration_sec,
            )
            self._updating = True
            try:
                self._start_spin.setValue(s)
                self._end_spin.setValue(e)
            finally:
                self._updating = False
            self.trimRangeChanged.emit(s, e)

        def _on_set_in(self) -> None:
            pos = self.current_position()
            _, end_v = self.trim_range()
            s, e = clamp_trim_range(pos, max(pos + 0.2, end_v), self._duration_sec)
            self._updating = True
            try:
                self._start_spin.setValue(s)
                self._end_spin.setValue(e)
            finally:
                self._updating = False
            self.trimRangeChanged.emit(s, e)

        def _on_set_out(self) -> None:
            pos = self.current_position()
            start_v, _ = self.trim_range()
            s, e = clamp_trim_range(min(start_v, max(0.0, pos - 0.2)), pos, self._duration_sec)
            self._updating = True
            try:
                self._start_spin.setValue(s)
                self._end_spin.setValue(e)
            finally:
                self._updating = False
            self.trimRangeChanged.emit(s, e)


    class RenderProgressPanel(QtWidgets.QFrame):
        """Real render progress bar, telemetry metrics, license banner, and Cancel button."""

        cancelRequested = QtCore.Signal()

        def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
            super().__init__(parent)
            self.setObjectName("PanelCard")
            self._cancel_token: Optional[CancellationToken] = None

            layout = QtWidgets.QVBoxLayout(self)
            layout.setContentsMargins(12, 10, 12, 10)
            layout.setSpacing(6)

            header_row = QtWidgets.QHBoxLayout()
            self._status_label = QtWidgets.QLabel("Ready")
            self._status_label.setStyleSheet("font-weight: 600; color: #E5E7EB;")
            self._metrics_label = QtWidgets.QLabel("")
            self._metrics_label.setStyleSheet("color: #9CA3AF;")
            self._metrics_label.setAlignment(
                QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter
            )
            header_row.addWidget(self._status_label, 1)
            header_row.addWidget(self._metrics_label)
            layout.addLayout(header_row)

            bar_row = QtWidgets.QHBoxLayout()
            self._progress_bar = QtWidgets.QProgressBar()
            self._progress_bar.setRange(0, 1000)
            self._progress_bar.setValue(0)
            self._progress_bar.setFormat("0.0%")
            self._cancel_btn = QtWidgets.QPushButton("Cancel")
            self._cancel_btn.setObjectName("DangerButton")
            self._cancel_btn.setMinimumHeight(34)
            self._cancel_btn.setEnabled(False)
            bar_row.addWidget(self._progress_bar, 1)
            bar_row.addWidget(self._cancel_btn)
            layout.addLayout(bar_row)

            self._banner_label = QtWidgets.QLabel("")
            self._banner_label.setWordWrap(True)
            self._banner_label.setStyleSheet("color: #93C5FD; font-size: 12px;")
            layout.addWidget(self._banner_label)

            self._cancel_btn.clicked.connect(self._on_cancel_clicked)

        def set_cancellation_token(self, token: Optional[CancellationToken]) -> None:
            self._cancel_token = token

        def set_license_banner(self, text: str, *, is_warning: bool = False) -> None:
            color = "#FBBF24" if is_warning else "#34D399"
            self._banner_label.setStyleSheet(f"color: {color}; font-size: 12px;")
            self._banner_label.setText(text)

        def start_job(self, label: str, token: Optional[CancellationToken] = None) -> None:
            if token is not None:
                self._cancel_token = token
            self._progress_bar.setValue(0)
            self._progress_bar.setFormat("0.0%")
            self._status_label.setStyleSheet("font-weight: 600; color: #22D3EE;")
            self._status_label.setText(label)
            self._metrics_label.setText("Starting FFmpeg...")
            self._cancel_btn.setEnabled(self._cancel_token is not None)

        def update_progress(self, progress: FFmpegProgress) -> None:
            pct = max(0.0, min(100.0, float(progress.percent)))
            self._progress_bar.setValue(int(round(pct * 10.0)))
            self._progress_bar.setFormat(f"{pct:.1f}%")
            parts = [
                f"{format_timecode(progress.elapsed_media_sec)} / "
                f"{format_timecode(progress.total_duration_sec)}"
            ]
            if progress.fps is not None:
                parts.append(f"{progress.fps:.1f} fps")
            if progress.speed is not None:
                parts.append(f"{progress.speed:.2f}x")
            self._metrics_label.setText(" | ".join(parts))

        def finish_success(self, message: str) -> None:
            self._progress_bar.setValue(1000)
            self._progress_bar.setFormat("100.0%")
            self._status_label.setStyleSheet("font-weight: 600; color: #34D399;")
            self._status_label.setText(message)
            self._cancel_btn.setEnabled(False)

        def finish_error(self, message: str) -> None:
            self._status_label.setStyleSheet("font-weight: 600; color: #F87171;")
            self._status_label.setText(message)
            self._cancel_btn.setEnabled(False)

        def finish_cancelled(self, message: str = "Render cancelled.") -> None:
            self._progress_bar.setValue(0)
            self._progress_bar.setFormat("Cancelled")
            self._status_label.setStyleSheet("font-weight: 600; color: #FBBF24;")
            self._status_label.setText(message)
            self._cancel_btn.setEnabled(False)

        def _on_cancel_clicked(self) -> None:
            if self._cancel_token is not None:
                self._cancel_token.cancel()
            self._cancel_btn.setEnabled(False)
            self._status_label.setStyleSheet("font-weight: 600; color: #FBBF24;")
            self._status_label.setText("Cancelling render...")
            self.cancelRequested.emit()

else:
    class CropOverlayWidget:  # type: ignore[no-redef]
        def __init__(self, *args, **kwargs) -> None:
            _require_pyside6()

    class VideoPreviewWidget:  # type: ignore[no-redef]
        def __init__(self, *args, **kwargs) -> None:
            _require_pyside6()

    class TimelineTrimWidget:  # type: ignore[no-redef]
        def __init__(self, *args, **kwargs) -> None:
            _require_pyside6()

    class RenderProgressPanel:  # type: ignore[no-redef]
        def __init__(self, *args, **kwargs) -> None:
            _require_pyside6()
