"""Qt graphics items and image view controls."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import threading
import zlib
from pathlib import Path
from typing import Any

try:
    from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSize, Qt, QRunnable, QThreadPool, QTimer, Signal
    from PySide6.QtGui import QAction, QColor, QBrush, QFont, QIcon, QImage, QKeySequence, QPainter, QPainterPath, QPalette, QPen, QPixmap, QRegion
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QColorDialog,
        QDoubleSpinBox,
        QFileDialog,
        QGraphicsItem,
        QGraphicsLineItem,
        QGraphicsPixmapItem,
        QGraphicsRectItem,
        QGraphicsScene,
        QGraphicsView,
        QGridLayout,
        QHBoxLayout,
        QInputDialog,
        QLabel,
        QLineEdit,
        QListWidget,
        QListWidgetItem,
        QMenu,
        QMainWindow,
        QMessageBox,
        QPushButton,
        QProgressDialog,
        QSlider,
        QSplitter,
        QVBoxLayout,
        QWidget,
        QWidgetAction,
    )
    from PIL import Image, ImageDraw, ImageEnhance, ImageFont
except ImportError as error:
    raise SystemExit("Install the GUI dependencies with: python -m pip install PySide6 Pillow") from error

class HandleItem(QGraphicsItem):
    """Corner resize handle drawn in screen pixels; the drawn circle is exactly the clickable area."""

    def __init__(self, box: "BoxItem", corner: str):
        super().__init__(box)
        self.box = box
        self.corner = corner
        self.radius = BoxItem.HANDLE_MAX_PX
        self._hovered = False
        # Child of the box, but sized in screen pixels whatever the zoom.
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.SizeFDiagCursor if corner in ("nw", "se") else Qt.CursorShape.SizeBDiagCursor)
        self.setZValue(1)
        self.hide()

    def set_radius(self, radius: float) -> None:
        if radius != self.radius:
            self.prepareGeometryChange()
            self.radius = radius

    def boundingRect(self) -> QRectF:  # noqa: N802
        extent = self.radius + 1.5
        return QRectF(-extent, -extent, extent * 2, extent * 2)

    def shape(self) -> QPainterPath:
        path = QPainterPath()
        path.addEllipse(QPointF(0, 0), self.radius, self.radius)
        return path

    def paint(self, painter: QPainter, option, widget=None) -> None:
        fill = QColor(self.box.color())
        fill.setAlpha(255 if self._hovered else 150)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(255, 255, 255) if self._hovered else QColor(0, 0, 0), 1.5))
        painter.setBrush(QBrush(fill))
        painter.drawEllipse(QPointF(0, 0), self.radius, self.radius)

    def hoverEnterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()

    def hoverLeaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.box.begin_resize()
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self.box.resize_corner(self.corner, event.scenePos())
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self.box.end_resize()
        event.accept()


class BoxItem(QGraphicsRectItem):
    """Selectable, movable, and corner-resizable annotation box."""

    HANDLE_MAX_PX = 6.0  # handle radius in screen pixels for a box that is large on screen
    HANDLE_MIN_PX = 3.0  # never smaller than this, so it stays visible and grabbable
    HANDLE_BOX_FRACTION = 0.2  # on small boxes, radius follows the box's on-screen size
    OUTLINE_PX = 3.0
    MIN_SIZE = 2.0
    selection_color = QColor(255, 255, 0)
    class_colors: dict[Any, QColor] = {}

    def __init__(self, annotation: dict[str, Any], category_name: str, changed, before_change=None):
        x, y, width, height = annotation["bbox"]
        super().__init__(QRectF(float(x), float(y), float(width), float(height)))
        self.annotation = annotation
        self.category_name = category_name
        self.changed = changed
        self.before_change = before_change
        self._undo_started = False
        self._geometry_changed = False
        self._pad = self.OUTLINE_PX
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.handles = {corner: HandleItem(self, corner) for corner in ("nw", "ne", "sw", "se")}
        self.update_handles()

    def color(self) -> QColor:
        category_id = self.annotation["category_id"]
        return self.class_colors.get(category_id) or self.default_color(category_id)

    @staticmethod
    def default_color(category_id: Any) -> QColor:
        """A category's colour unless one was picked: spread around the hue circle by its id (numbers in order,
        other ids, e.g. text from a COCO file made elsewhere, by a fixed checksum of the text)."""
        try:
            number = int(category_id)
        except (TypeError, ValueError):
            number = zlib.crc32(str(category_id).encode("utf-8"))
        return QColor.fromHsv((number * 137) % 360, 210, 235)

    def _view_scale(self) -> float:
        scene = self.scene()
        views = scene.views() if scene is not None else []
        return abs(views[0].transform().m11()) if views else 1.0

    def update_handles(self) -> None:
        """Place and size handles for the current zoom; called on zoom, resize and selection."""
        # Stacking: the selected box on top (its handles and body can always be grabbed, even under a larger
        # box); otherwise smaller boxes above larger ones, so a box inside another can still be clicked.
        rect = self.rect()
        self.setZValue(10.0 if self.isSelected() else 5.0 + 1.0 / (1.0 + max(rect.width() * rect.height(), 0.0)))
        scale = max(self._view_scale(), 1e-9)
        on_screen = min(rect.width(), rect.height()) * scale
        radius = min(self.HANDLE_MAX_PX,
                     max(self.HANDLE_MIN_PX, on_screen * self.HANDLE_BOX_FRACTION))
        corners = {"nw": rect.topLeft(), "ne": rect.topRight(), "sw": rect.bottomLeft(), "se": rect.bottomRight()}
        for name, handle in self.handles.items():
            handle.set_radius(radius)
            handle.setPos(corners[name])
            handle.setVisible(self.isSelected())
        # Keep the cosmetic outline inside the bounding rect at any zoom.
        pad = self.OUTLINE_PX / scale
        if pad != self._pad:
            self.prepareGeometryChange()
            self._pad = pad

    def boundingRect(self) -> QRectF:  # noqa: N802
        return self.rect().adjusted(-self._pad, -self._pad, self._pad, self._pad)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        outline = QPen(self.selection_color if self.isSelected() else self.color(), self.OUTLINE_PX)
        if self.isSelected():
            outline.setStyle(Qt.PenStyle.DashLine)
        outline.setCosmetic(True)
        painter.setPen(outline)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(self.rect())

    def begin_resize(self) -> None:
        self._undo_started = False
        self._geometry_changed = False

    def resize_corner(self, corner: str, scene_pos: QPointF) -> None:
        if not self._undo_started:
            if self.before_change:
                self.before_change()
            self._undo_started = True
        bounds = self._image_bounds()
        if bounds is not None:
            scene_pos = QPointF(
                min(max(scene_pos.x(), bounds.left()), bounds.right()),
                min(max(scene_pos.y(), bounds.top()), bounds.bottom()),
            )
        point = self.mapFromScene(scene_pos)
        rect = QRectF(self.rect())
        if "w" in corner:
            rect.setLeft(min(point.x(), rect.right() - self.MIN_SIZE))
        else:
            rect.setRight(max(point.x(), rect.left() + self.MIN_SIZE))
        if "n" in corner:
            rect.setTop(min(point.y(), rect.bottom() - self.MIN_SIZE))
        else:
            rect.setBottom(max(point.y(), rect.top() + self.MIN_SIZE))
        if rect != self.rect():
            self.setRect(rect)
            self.update_handles()
            self._geometry_changed = True

    def end_resize(self) -> None:
        self._undo_started = False
        if self._geometry_changed:
            self.changed(self.annotation)
        self._geometry_changed = False

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._undo_started = False
            self._geometry_changed = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if event.buttons() & Qt.MouseButton.LeftButton and not self._undo_started:
            if self.before_change:
                self.before_change()
            self._undo_started = True
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._undo_started = False
        super().mouseReleaseEvent(event)
        if self._geometry_changed:
            self.changed(self.annotation)
        self._geometry_changed = False

    def _image_bounds(self) -> QRectF | None:
        """The image area; boxes are kept inside it while moving and resizing."""
        scene = self.scene()
        if scene is None or scene.sceneRect().isEmpty():
            return None
        return scene.sceneRect()

    def itemChange(self, change, value):  # noqa: N802
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange:
            bounds = self._image_bounds()
            if bounds is not None:
                rect = self.rect()
                # Position offsets rect; clamp the offset so the whole box stays on the image.
                x = min(max(value.x(), bounds.left() - rect.left()), bounds.right() - rect.right())
                y = min(max(value.y(), bounds.top() - rect.top()), bounds.bottom() - rect.bottom())
                value = QPointF(x, y)
        result = super().itemChange(change, value)
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self._geometry_changed = True
        elif change in (
            QGraphicsItem.GraphicsItemChange.ItemSelectedHasChanged,
            QGraphicsItem.GraphicsItemChange.ItemSceneHasChanged,
        ):
            self.update_handles()
        return result

    def scene_bbox(self) -> list[float]:
        rect = self.mapRectToScene(self.rect()).normalized()
        return [rect.left(), rect.top(), rect.width(), rect.height()]


class ClippedRubberBandItem(QGraphicsRectItem):
    """Draw the in-progress box without painting beyond the image scene rect."""

    def paint(self, painter, option, widget=None) -> None:  # noqa: N802
        painter.save()
        scene = self.scene()
        if scene is not None:
            painter.setClipRect(scene.sceneRect(), Qt.ClipOperation.IntersectClip)
        super().paint(painter, option, widget)
        painter.restore()


class ScaleBarItem(QGraphicsItem):
    """Draw a scale bar over the image in source-pixel coordinates."""

    def __init__(self, width: int, height: int, parent=None):
        super().__init__(parent)
        self.width = width
        self.height = height
        self.visible = True
        self.pixel_resolution = 0.0  # not calibrated: no bar
        self.length_mm = 10.0
        self.setZValue(2)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)

    def boundingRect(self) -> QRectF:  # noqa: N802
        return QRectF(0, 0, self.width, self.height)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        margin = max(16, self.width / 80)
        available_width = self.width - 2 * margin
        if not self.visible or self.pixel_resolution <= 0 or available_width <= 0:
            return
        length_mm = self.length_mm
        bar_width = length_mm * 1000 / self.pixel_resolution
        if bar_width > available_width:
            length_mm = next((length for length in scale_bar_lengths_mm()
                              if length <= self.length_mm
                              and length * 1000 / self.pixel_resolution <= available_width), 0)
            if not length_mm:
                return
            bar_width = length_mm * 1000 / self.pixel_resolution
        bar_height = max(5, self.width / 450)
        left = self.width - margin - bar_width
        top = self.height - margin - bar_height
        label = format_length(length_mm)
        font = QFont()
        font.setPixelSize(max(12, min(40, round(self.width / 50))))
        painter.save()
        painter.setFont(font)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(Qt.GlobalColor.black))
        painter.drawRect(QRectF(left, top, bar_width, bar_height))
        metrics = painter.fontMetrics()
        label_rect = metrics.boundingRect(label).adjusted(-3, -2, 3, 2)
        label_rect.moveBottomLeft(QPoint(round(left), round(top - 3)))
        painter.setPen(QPen(Qt.GlobalColor.black, 1))
        painter.drawText(label_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
        painter.restore()


class ImageRuler(QWidget):
    """Fixed display ruler whose tick spacing follows zoom and pixel resolution; with no resolution
    (not calibrated) it counts image pixels."""

    def __init__(self, view: "AnnotationView", orientation: Qt.Orientation,
                 resolution: float, parent=None):
        super().__init__(parent)
        self.view = view
        self.orientation = orientation
        self.resolution = resolution
        self.setMinimumSize(1, 1)

    def sizeHint(self):
        return QSize(1, 22) if self.orientation == Qt.Orientation.Horizontal else QSize(36, 1)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        palette = self.palette()
        background = palette.color(QPalette.ColorRole.Window)
        foreground = palette.color(QPalette.ColorRole.WindowText)
        background = background.darker(112)
        painter.fillRect(self.rect(), background)
        painter.setPen(QPen(foreground, 1))
        scene_rect = self.view.scene().sceneRect()
        if scene_rect.isEmpty():
            return
        viewport_origin = self.view.viewport().mapTo(self.parentWidget(), QPoint(0, 0))
        ruler_origin = self.mapFrom(self.parentWidget(), viewport_origin)
        if self.orientation == Qt.Orientation.Horizontal:
            edge = self.height() - 1
            painter.drawLine(0, edge, self.width(), edge)
            origin = ruler_origin.x()
            available = self.width() - origin
            zoom = abs(self.view.transform().m11())
        else:
            edge = self.width() - 1
            painter.drawLine(edge, 0, edge, self.height())
            origin = ruler_origin.y()
            available = self.height() - origin
            zoom = abs(self.view.transform().m22())
        if available <= 0 or zoom <= 0:
            return
        calibrated = self.resolution > 0
        # One unit per image, whatever the zoom: chosen from the image's size (µm, mm, cm or m when calibrated,
        # image pixels otherwise). Zooming changes only the tick spacing.
        if calibrated:
            image_mm = max(scene_rect.width(), scene_rect.height()) * self.resolution / 1000.0
            unit, unit_mm = (("m", 1000.0) if image_mm >= 1000 else ("cm", 10.0) if image_mm >= 10
                             else ("mm", 1.0) if image_mm >= 1 else ("µm", 0.001))
            screen_per_unit = unit_mm * 1000.0 / self.resolution * abs(zoom)
        else:
            unit, screen_per_unit = "px", abs(zoom)
        nice_intervals = (
            interval * (10 ** exponent)
            for exponent in range(-6, 10)
            for interval in (1, 2, 5)
        )
        interval_units = next(interval for interval in nice_intervals if interval * screen_per_unit >= 80)
        major_spacing = interval_units * screen_per_unit
        last_major = math.floor(available / major_spacing)
        subdivisions = 10 if major_spacing >= 120 else 5 if major_spacing >= 60 else 2
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)
        total_ticks = last_major * subdivisions
        tick_spacing = major_spacing / subdivisions
        for tick in range(total_ticks + 1):
            major = tick % subdivisions == 0
            position = round(origin + tick * tick_spacing)
            tick_length = 9 if major else 4
            if self.orientation == Qt.Orientation.Horizontal:
                painter.drawLine(position, edge, position, edge - tick_length)
            else:
                painter.drawLine(edge, position, edge - tick_length, position)
            if major:
                label = f"{round(tick // subdivisions * interval_units, 9):g}"  # in the image's unit
                if self.orientation == Qt.Orientation.Horizontal:
                    painter.drawText(position + 2, 11, label)
                else:
                    painter.drawText(2, position - 2, label)

        if self.orientation == Qt.Orientation.Horizontal:
            painter.drawText(self.width() - 22, 11, unit)
        else:
            painter.drawText(2, self.height() - 2, unit)


def format_length(length_mm: float) -> str:
    """Format scale lengths using cm, mm, µm, or nm as appropriate."""
    if length_mm >= 10:
        return f"{length_mm / 10:g} cm"
    if length_mm < 0.001:
        return f"{length_mm * 1_000_000:g} nm"
    if length_mm < 1:
        return f"{length_mm * 1000:g} µm"
    return f"{length_mm:g} mm"


def scale_bar_lengths_mm() -> tuple[float, ...]:
    """Return descending 1-2-5 scale-bar lengths, expressed in millimetres."""
    return tuple(sorted(
        (factor * 10 ** exponent for exponent in range(-9, 7) for factor in (1, 2, 5)),
        reverse=True,
    ))


class AnnotationView(QGraphicsView):
    """Image view with rectangle editing, panning, and cursor-centered zoom."""

    rectangleCreated = Signal(QRectF)
    calibrationLineCreated = Signal(float)
    middleClicked = Signal()  # a middle-button click without dragging (a drag pans)
    calibrationModeChanged = Signal(bool)
    contextMenuRequested = Signal(QPoint, QPoint)  # viewport position, global position
    boxClicked = Signal(object)  # a left click (not a drag) on a box
    magnifierZoomChanged = Signal(float)  # Shift + wheel while the magnifier is on

    def __init__(self, scene: QGraphicsScene, parent=None):
        super().__init__(scene, parent)
        self.draw_mode = False
        self.reference_lines = False  # cursor-following horizontal and vertical lines, also in the magnifier
        self.reference_width = 1.0  # their width, in screen pixels
        self.reference_color = QColor(0, 0, 0)
        self.calibration_mode = False
        self._space_pressed = False
        self._pan_last: QPoint | None = None
        self._middle_press: QPoint | None = None  # where a middle-button press started, until it is a drag
        self._draw_start: QPointF | None = None
        self._rubber_band: QGraphicsRectItem | None = None
        self._calibration_start: QPointF | None = None
        self._calibration_line: QGraphicsLineItem | None = None
        self._crosshair_pos: QPointF | None = None
        self.draw_color = QColor(255, 255, 0)
        self._manual_zoom = False
        self._click_press: QPoint | None = None  # where a left press started, to tell a click from a drag
        self.grid_on = False  # section grid lines over the image, to keep track of the parts already checked
        self.grid_labels = False  # a code (A1, A2, B1, …: column letter, row number) in the middle of each cell
        self.grid_color = QColor(255, 255, 255)
        self.grid_width = 1.0  # screen pixels
        self.grid_label_size = 16  # screen pixels
        self.grid_cols = 3
        self.grid_rows = 3
        self.zoom_fill = 0.33  # share of the view a box fills when zoomed to
        self.zoom_max = 32.0  # most screen pixels per image pixel zooming to a box gives
        self._scroll_rect = QRectF()  # the area the view scrolls over: empty = the image only
        self.magnifier_source = None  # (scene rect) -> (QImage, left, top) of the original pixels, or None
        self.magnifier_on = False
        self.magnifier_size = 300  # window side, in screen pixels
        self.magnifier_zoom = 2.0
        self.magnifier_round = True
        self.magnifier_position = "bottom-right"  # the quadrant of the cursor it keeps; top-right, bottom-left, top-left
        self._magnifier = QLabel(self.viewport())
        self._magnifier.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._magnifier.hide()
        self.set_magnifier_options(self.magnifier_size, self.magnifier_zoom, self.magnifier_round)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)  # panned by dragging
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setBackgroundBrush(QBrush(QColor(36, 36, 36)))
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)

    viewChanged = Signal()
    def zoom_to_rect(self, rect: QRectF) -> None:
        """Fit a box with context around it: it fills zoom_fill of the view (tiny boxes get at least 40 px of
        margin), without magnifying beyond zoom_max."""
        scene_rect = self.scene().sceneRect()
        if scene_rect.isEmpty():
            return
        pad = max(max(rect.width(), rect.height()) * (1 / self.zoom_fill - 1) / 2, 40.0)
        self.fitInView(rect.adjusted(-pad, -pad, pad, pad).intersected(scene_rect),
                       Qt.AspectRatioMode.KeepAspectRatio)
        if abs(self.transform().m11()) > self.zoom_max:
            self.resetTransform()
            self.scale(self.zoom_max, self.zoom_max)
            self.centerOn(rect.center())
        self._manual_zoom = True
        self._zoom_changed()
        self.viewChanged.emit()

    def zoom_out(self) -> None:
        """Back to the whole image."""
        self._manual_zoom = False
        self.resetTransform()
        self.fit_image()
        self.viewChanged.emit()

    def set_magnifier(self, enabled: bool) -> None:
        self.magnifier_on = enabled
        if not enabled:
            self._magnifier.hide()
        self._update_scroll_margin()

    def _update_scroll_margin(self) -> None:
        """Let the view pan past the image: a whole view of room right and below, so any part of it can be dragged to
        the view's top-left corner (the ruler's zero) to measure from there. The scene (image) rect itself is
        unchanged."""
        image = self.scene().sceneRect()
        if not image.isEmpty():
            scale = max(abs(self.transform().m11()), 1e-12)
            wanted = image.adjusted(0, 0, self.viewport().width() / scale, self.viewport().height() / scale)
        else:
            wanted = QRectF()
        if wanted == self._scroll_rect:
            return
        center = self.mapToScene(self.viewport().rect().center())
        self._scroll_rect = wanted
        self.setSceneRect(wanted)
        self.centerOn(center)

    def set_magnifier_options(self, size: int, zoom: float, round_shape: bool, position: str = "bottom-right") -> None:
        self.magnifier_size, self.magnifier_zoom, self.magnifier_round = size, zoom, round_shape
        self.magnifier_position = position
        self._magnifier.setFixedSize(size, size)
        self._update_scroll_margin()
        if round_shape:
            self._magnifier.setMask(QRegion(0, 0, size, size, QRegion.RegionType.Ellipse))
        else:
            self._magnifier.clearMask()

    def _update_magnifier(self, view_pos: QPoint) -> None:
        """Show the part of the scene around the cursor, magnified, in a small window beside it."""
        if self.scene().sceneRect().isEmpty():
            return
        size = self.magnifier_size
        center = self.mapToScene(view_pos)
        half = size / 2 / self.magnifier_zoom / max(abs(self.transform().m11()), 1e-12)
        pixmap = QPixmap(size, size)
        pixmap.fill(QColor(36, 36, 36))
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        source = QRectF(center.x() - half, center.y() - half, 2 * half, 2 * half)
        target = QRectF(0, 0, size, size)
        patch = self.magnifier_source(source) if self.magnifier_source is not None else None
        if patch is None:
            self.scene().render(painter, target, source)
        else:
            # The original pixels (the displayed image is a smaller preview of large images), then the boxes on top.
            image, left, top = patch
            scale = size / source.width()
            painter.drawImage(QRectF((left - source.left()) * scale, (top - source.top()) * scale,
                                     image.width() * scale, image.height() * scale), image)
            pictures = [(item, item.isVisible()) for item in self.scene().items(source)
                        if isinstance(item, QGraphicsPixmapItem)]
            for item, _was_visible in pictures:
                item.hide()
            self.scene().render(painter, target, source)
            for item, was_visible in pictures:
                item.setVisible(was_visible)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.reference_lines:  # the cursor's lines through the center: where it points
            line_pen = QPen(self.reference_color, self.reference_width)
            painter.setPen(line_pen)
            painter.drawLine(QPointF(0, size / 2), QPointF(size, size / 2))
            painter.drawLine(QPointF(size / 2, 0), QPointF(size / 2, size))
        painter.setPen(QPen(QColor(255, 255, 255), 3))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        outline = QRectF(1.5, 1.5, size - 3, size - 3)
        painter.drawEllipse(outline) if self.magnifier_round else painter.drawRect(outline)
        painter.end()
        self._magnifier.setPixmap(pixmap)
        # A fixed quadrant of the cursor: it never jumps to the other side, it slides along the edge of the view.
        width, height = self.viewport().width(), self.viewport().height()
        x = view_pos.x() + 20 if self.magnifier_position.endswith("right") else view_pos.x() - 20 - size
        y = view_pos.y() + 20 if self.magnifier_position.startswith("bottom") else view_pos.y() - 20 - size
        self._magnifier.move(min(max(0, x), max(0, width - size)), min(max(0, y), max(0, height - size)))
        self._magnifier.show()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        # No menu in the middle of drawing, panning or measuring: it would swallow the mouse release.
        if self._draw_start is None and self._pan_last is None and self._calibration_start is None:
            self.contextMenuRequested.emit(event.pos(), event.globalPos())
        event.accept()

    def box_at(self, position) -> BoxItem | None:
        """The topmost box under a view position, looking past outlines drawn over it."""
        for item in self.items(position):
            item = getattr(item, "box", item)  # a corner handle belongs to its box
            if isinstance(item, BoxItem):
                return item
        return None

    def set_draw_mode(self, enabled: bool) -> None:
        self.draw_mode = enabled
        if not enabled:
            self.clear_drawing_guides()

    def set_reference_lines(self, enabled: bool) -> None:
        self.reference_lines = enabled
        if not enabled and self._crosshair_pos is not None:
            previous, self._crosshair_pos = self._crosshair_pos, None
            self.updateScene(self._crosshair_damage_rects(previous))
        self.viewport().update()

    def set_reference_width(self, width: float) -> None:
        self.reference_width = width
        self.viewport().update()

    def set_reference_color(self, color: QColor) -> None:
        self.reference_color = color
        self.viewport().update()

    def set_calibration_mode(self, enabled: bool) -> None:
        self.calibration_mode = enabled
        if not enabled:
            self._clear_calibration_line()
        self.setCursor(Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.ArrowCursor)
        self.calibrationModeChanged.emit(enabled)

    def _create_rubber_band(self, rect: QRectF) -> QGraphicsRectItem:
        rubber_band = ClippedRubberBandItem(rect)  # the second constructor argument is a parent item
        # Drawn like a selected box (what it becomes): the same width on screen at any zoom, and the same color.
        pen = QPen(self.draw_color, BoxItem.OUTLINE_PX, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        rubber_band.setPen(pen)
        rubber_band.setZValue(20)
        self.scene().addItem(rubber_band)
        return rubber_band

    def _clear_calibration_line(self) -> None:
        if self._calibration_line is not None and self._calibration_line.scene() is self.scene():
            self.scene().removeItem(self._calibration_line)
        self._calibration_line = None
        self._calibration_start = None

    def clear_drawing_guides(self) -> None:
        if self._rubber_band is not None and self._rubber_band.scene() is self.scene():
            self.scene().removeItem(self._rubber_band)
        self._rubber_band = None
        self._draw_start = None
        previous_crosshair = self._crosshair_pos
        self._crosshair_pos = None
        if previous_crosshair is not None:
            self.updateScene(self._crosshair_damage_rects(previous_crosshair))

    def _update_crosshair(self, point: QPointF) -> None:
        previous = self._crosshair_pos
        self._crosshair_pos = point
        damage = []
        if previous is not None:
            damage.extend(self._crosshair_damage_rects(previous))
        damage.extend(self._crosshair_damage_rects(point))
        self.updateScene(damage)

    def _crosshair_damage_rects(self, point: QPointF) -> list[QRectF]:
        if self.scene().sceneRect().isEmpty():
            return []
        # The lines run across the whole view, also past the image edge, so the old ones are cleared there too.
        scene_rect = self.mapToScene(self.viewport().rect()).boundingRect()
        zoom_x = max(abs(self.transform().m11()), 1e-12)
        zoom_y = max(abs(self.transform().m22()), 1e-12)
        margin = self.reference_width / 2 + 1.5
        pad_x = margin / zoom_x
        pad_y = margin / zoom_y
        return [
            QRectF(scene_rect.left(), point.y() - pad_y,
                   scene_rect.width(), 2 * pad_y),
            QRectF(point.x() - pad_x, scene_rect.top(),
                   2 * pad_x, scene_rect.height()),
        ]

    def set_grid(self, enabled: bool) -> None:
        self.grid_on = enabled
        self.viewport().update()

    def set_grid_labels(self, enabled: bool) -> None:
        self.grid_labels = enabled
        self.viewport().update()

    def set_grid_options(self, cols: int, rows: int) -> None:
        self.grid_cols, self.grid_rows = cols, rows
        self.viewport().update()

    def set_grid_style(self, color: QColor, width: float, label_size: int) -> None:
        self.grid_color, self.grid_width, self.grid_label_size = color, width, label_size
        self.viewport().update()

    def _draw_grid(self, painter: QPainter) -> None:
        scene_rect = self.scene().sceneRect()
        if scene_rect.isEmpty():
            return
        painter.save()
        line_color = QColor(self.grid_color)
        line_color.setAlpha(200)
        for color, width in ((QColor(0, 0, 0, 110), self.grid_width + 2), (line_color, self.grid_width)):
            pen = QPen(color, width)  # a dark edge under the line keeps it readable on any image
            pen.setCosmetic(True)
            painter.setPen(pen)
            for index in range(1, self.grid_cols):
                x = scene_rect.left() + scene_rect.width() * index / self.grid_cols
                painter.drawLine(QPointF(x, scene_rect.top()), QPointF(x, scene_rect.bottom()))
            for index in range(1, self.grid_rows):
                y = scene_rect.top() + scene_rect.height() * index / self.grid_rows
                painter.drawLine(QPointF(scene_rect.left(), y), QPointF(scene_rect.right(), y))
        if self.grid_labels:
            self._draw_grid_labels(painter, scene_rect)
        painter.restore()

    def _draw_grid_labels(self, painter: QPainter, scene_rect: QRectF) -> None:
        """Each cell's code in the middle of the cell, in screen pixels at any zoom."""
        painter.resetTransform()
        font = QFont(painter.font())
        font.setBold(True)
        font.setPixelSize(self.grid_label_size)
        painter.setFont(font)
        viewport = self.viewport().rect()
        cell_w, cell_h = scene_rect.width() / self.grid_cols, scene_rect.height() / self.grid_rows
        size = self.grid_label_size
        for col in range(self.grid_cols):
            for row in range(self.grid_rows):
                middle = self.mapFromScene(QPointF(scene_rect.left() + (col + 0.5) * cell_w,
                                                   scene_rect.top() + (row + 0.5) * cell_h))
                if not viewport.contains(middle):
                    continue
                text_rect = QRectF(middle.x() - 3 * size, middle.y() - size, 6 * size, 2 * size)
                code = f"{chr(ord('A') + col)}{row + 1}"
                painter.setPen(QColor(0, 0, 0))
                painter.drawText(text_rect.translated(1, 1), Qt.AlignmentFlag.AlignCenter, code)
                painter.setPen(self.grid_color)
                painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, code)

    def drawForeground(self, painter: QPainter, rect: QRectF) -> None:  # noqa: N802
        if self.grid_on:
            self._draw_grid(painter)
        if not self.reference_lines or self._crosshair_pos is None:
            return
        pen = QPen(self.reference_color, self.reference_width)
        pen.setCosmetic(True)
        painter.save()
        painter.setPen(pen)
        point = self._crosshair_pos
        painter.drawLine(QPointF(rect.left(), point.y()), QPointF(rect.right(), point.y()))
        painter.drawLine(QPointF(point.x(), rect.top()), QPointF(point.x(), rect.bottom()))
        painter.restore()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape and self.calibration_mode:
            self.set_calibration_mode(False)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_pressed = True
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_pressed = False
            if self._pan_last is None:
                self.unsetCursor()
            event.accept()
            return
        super().keyReleaseEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self._click_press = event.position().toPoint() if event.button() == Qt.MouseButton.LeftButton else None
        if self.calibration_mode and event.button() == Qt.MouseButton.LeftButton:
            self._calibration_start = self.mapToScene(event.position().toPoint())
            pen = QPen(QColor(0, 255, 255), BoxItem.OUTLINE_PX, Qt.PenStyle.DashLine)
            pen.setCosmetic(True)  # the same width on screen at any zoom
            self._calibration_line = self.scene().addLine(
                self._calibration_start.x(), self._calibration_start.y(),
                self._calibration_start.x(), self._calibration_start.y(), pen,
            )
            self._calibration_line.setZValue(30)
            event.accept()
            return
        if event.button() == Qt.MouseButton.MiddleButton or (
            self._space_pressed and event.button() == Qt.MouseButton.LeftButton
        ):
            if event.button() == Qt.MouseButton.MiddleButton:
                self._middle_press = event.position().toPoint()
            self._pan_last = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if (
            not self.draw_mode
            and event.button() == Qt.MouseButton.LeftButton
            and self.box_at(event.position().toPoint()) is None
            and (self.horizontalScrollBar().maximum() > 0 or self.verticalScrollBar().maximum() > 0)
        ):
            self._pan_last = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if self.draw_mode and event.button() == Qt.MouseButton.LeftButton:
            self._draw_start = self.mapToScene(event.position().toPoint())
            initial_rect = QRectF(self._draw_start, self._draw_start).intersected(
                self.scene().sceneRect()
            )
            self._rubber_band = self._create_rubber_band(initial_rect)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._pan_last is not None:
            current = event.position().toPoint()
            delta = current - self._pan_last
            self._pan_last = current
            self._magnifier.hide()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            if self.reference_lines:
                self._update_crosshair(self.mapToScene(current))  # the lines stay on the cursor while panning
            event.accept()
            return
        if self.magnifier_on:
            self._update_magnifier(event.position().toPoint())
        current_scene = self.mapToScene(event.position().toPoint())
        if self._calibration_start is not None and self._calibration_line is not None:
            self._calibration_line.setLine(
                self._calibration_start.x(), self._calibration_start.y(),
                current_scene.x(), current_scene.y(),
            )
            event.accept()
            return
        if self.reference_lines:
            self._update_crosshair(current_scene)
        if self._draw_start is not None and self._rubber_band is not None:
            preview = QRectF(self._draw_start, current_scene).normalized()
            self._rubber_band.setRect(preview.intersected(self.scene().sceneRect()))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._pan_last is not None and event.button() in {
            Qt.MouseButton.MiddleButton, Qt.MouseButton.LeftButton,
        }:
            if event.button() == Qt.MouseButton.MiddleButton and self._middle_press is not None:
                moved = (event.position().toPoint() - self._middle_press).manhattanLength()
                self._middle_press = None
                if moved <= QApplication.startDragDistance():
                    self.middleClicked.emit()
            self._pan_last = None
            self.setCursor(Qt.CursorShape.OpenHandCursor if self._space_pressed else Qt.CursorShape.ArrowCursor)
            event.accept()
            return
        if self._calibration_start is not None and self._calibration_line is not None:
            end = self.mapToScene(event.position().toPoint())
            start = self._calibration_start
            length_px = math.hypot(end.x() - start.x(), end.y() - start.y())
            self._clear_calibration_line()
            if length_px >= 2:
                self.calibrationLineCreated.emit(length_px)
            event.accept()
            return
        if self._draw_start is not None and self._rubber_band is not None:
            end = self.mapToScene(event.position().toPoint())
            rect = QRectF(self._draw_start, end).normalized().intersected(self.scene().sceneRect())
            self._rubber_band.setRect(rect)
            self.scene().removeItem(self._rubber_band)
            self._rubber_band = None
            self._draw_start = None
            if rect.width() >= 2 and rect.height() >= 2:
                self.rectangleCreated.emit(rect)
            event.accept()
            return
        press, self._click_press = self._click_press, None
        super().mouseReleaseEvent(event)
        if (event.button() == Qt.MouseButton.LeftButton and press is not None and not self.draw_mode
                and (event.position().toPoint() - press).manhattanLength() <= QApplication.startDragDistance()):
            box = self.box_at(event.position().toPoint())
            if box is not None:
                self.boxClicked.emit(box)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._magnifier.hide()
        if not self.draw_mode:
            self.clear_drawing_guides()
        super().leaveEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        delta = event.angleDelta().y() or event.angleDelta().x()  # Shift may turn the wheel sideways
        if not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            # Scroll: the magnifier's zoom (nothing while it is off). Shift + scroll: the image's zoom.
            if self.magnifier_on:
                self.magnifier_zoom = min(16.0, max(2.0, self.magnifier_zoom * 1.15 ** (delta / 120)))
                self._update_magnifier(event.position().toPoint())
                self.magnifierZoomChanged.emit(self.magnifier_zoom)
            event.accept()
            return
        rect = self.scene().sceneRect()
        if rect.isEmpty():
            event.ignore()
            return
        fit_scale = min(self.viewport().width() / rect.width(), self.viewport().height() / rect.height())
        current_scale = abs(self.transform().m11())
        if current_scale <= 0:
            return
        factor = 1.15 ** (delta / 120)
        factor = max(fit_scale / current_scale, factor)
        self.scale(factor, factor)
        self._manual_zoom = True
        self._zoom_changed()
        self.viewChanged.emit()
        event.accept()

    def _zoom_changed(self) -> None:
        """Box handles and outlines are sized in screen pixels, so refresh them per zoom."""
        for item in self.scene().items():
            if isinstance(item, BoxItem):
                item.update_handles()
        self._update_scroll_margin()

    def fit_image(self) -> None:
        if not self._manual_zoom and not self.scene().sceneRect().isEmpty():
            self.fitInView(self.scene().sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
            self._zoom_changed()
            # The image starts at the view's top-left corner, the ruler's zero.
            corner = self.mapFromScene(self.scene().sceneRect().topLeft())
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() + corner.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() + corner.y())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.fit_image()
        self._update_scroll_margin()
        self.viewChanged.emit()





