"""脚本启动程序的图标。后台提取后向 QML 提供 PNG 地址，程序移动后仍可读取上次的磁盘缓存。"""

from __future__ import annotations

import ctypes
import hashlib
import sys
from pathlib import Path
from queue import Queue
from threading import Thread

from PySide6.QtCore import (
    Property,
    QBuffer,
    QIODevice,
    QObject,
    QSaveFile,
    Qt,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen

ROOT_DIR = Path(__file__).resolve().parents[2]
CACHE_DIR = ROOT_DIR / "config" / "QtIconCache"
ICON_SIZE = 256


def _cache_file(path: str) -> Path:
    key = hashlib.sha1(path.lower().encode("utf-8")).hexdigest()[:20]
    return CACHE_DIR / f"{key}.png"


def extract_icon(path: str, size: int = ICON_SIZE) -> QImage:
    """取 exe / dll / ico 内嵌的最大图标；失败时返回空图。仅 Windows。"""

    if sys.platform != "win32" or not path or not Path(path).exists():
        return QImage()
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    icons = (wintypes.HICON * 1)()
    ids = (wintypes.UINT * 1)()
    count = user32.PrivateExtractIconsW(str(path), 0, size, size, icons, ids, 1, 0)
    if count <= 0 or not icons[0]:
        return QImage()
    try:
        return QImage.fromHICON(icons[0])
    finally:
        user32.DestroyIcon(icons[0])


def _png_url(image: QImage) -> str:
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        return ""
    return "data:image/png;base64," + bytes(buffer.data().toBase64()).decode("ascii")


def _icon_url(path: str) -> str:
    image = extract_icon(path)
    cache = _cache_file(path)
    local_url = QUrl.fromLocalFile(str(cache)).toString()
    if image.isNull():
        return "" if QImage(str(cache)).isNull() else local_url
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        output = QSaveFile(str(cache))
        if (
            output.open(QIODevice.OpenModeFlag.WriteOnly)
            and image.save(output, "PNG")
            and output.commit()
        ):
            return local_url
    except OSError:
        pass
    return _png_url(image)


def placeholder_icon() -> QImage:
    """取不到程序图标时的占位：AUTO-MAS 档案章（切角方框 + A 形折线 + 琥珀方块）。"""

    image = QImage(ICON_SIZE, ICON_SIZE, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#2a2b2a"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(24, 24, 208, 208, 28, 28)
    k = 160 / 40
    p.translate(48, 48)
    pen = QPen(QColor("#ffffff"), 2.6 * k)
    pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    frame = QPainterPath()
    frame.moveTo(9 * k, 2 * k)
    frame.lineTo(38 * k, 2 * k)
    frame.lineTo(38 * k, 26 * k)
    frame.moveTo(26 * k, 38 * k)
    frame.lineTo(2 * k, 38 * k)
    frame.lineTo(2 * k, 9 * k)
    frame.lineTo(9 * k, 2 * k)
    p.drawPath(frame)
    pen.setWidthF(3.25 * k)
    p.setPen(pen)
    a = QPainterPath()
    a.moveTo(10 * k, 31 * k)
    a.lineTo(20 * k, 9 * k)
    a.lineTo(30 * k, 31 * k)
    a.moveTo(14.5 * k, 23 * k)
    a.lineTo(25.5 * k, 23 * k)
    p.drawPath(a)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#e8701f"))
    p.drawRect(int(31 * k), int(31 * k), int(7 * k), int(7 * k))
    p.end()
    return image


class _IconSource(QObject):
    changed = Signal()

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self.source = ""

    @Property(str, notify=changed)
    def url(self) -> str:
        return self.source


class ExeIconCache(QObject):
    """让 Qt 图片线程只读取普通图片，切页清理贴图时不需要取得 Python 锁。"""

    _resolved = Signal(str, str)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._icons: dict[str, _IconSource] = {}
        self._pending: Queue[str | None] = Queue()
        self._closed = False
        self._worker: Thread | None = None
        self._placeholder = _png_url(placeholder_icon())
        self._resolved.connect(self._publish, Qt.ConnectionType.QueuedConnection)
        parent.destroyed.connect(self.close)

    @Property(str, constant=True)
    def placeholder(self) -> str:
        return self._placeholder

    @Slot(str, result=QObject)
    def lookup(self, path: str) -> QObject:
        if path not in self._icons:
            self._icons[path] = _IconSource(self)
            if not self._closed:
                self._pending.put(path)
                if self._worker is None:
                    self._worker = Thread(
                        target=self._load, name="Qt exe icons", daemon=True
                    )
                    self._worker.start()
        return self._icons[path]

    def _load(self) -> None:
        while not self._closed:
            path = self._pending.get()
            if path is None:
                return
            try:
                url = _icon_url(path)
            except (OSError, ValueError):
                url = ""
            if url and not self._closed:
                self._resolved.emit(path, url)

    @Slot(str, str)
    def _publish(self, path: str, url: str) -> None:
        icon = self._icons[path]
        icon.source = url
        icon.changed.emit()

    @Slot()
    def close(self) -> None:
        self._closed = True
        self._pending.put(None)
