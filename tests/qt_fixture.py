"""实际加载 Main.qml，通过 Qt 的鼠标、滚轮和键盘事件操作可见控件。"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from unittest.mock import patch

from automas_qt import backend, desktop_tools, enhanced, exeicon
from automas_qt.exeicon import ExeIconCache
from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QSettings,
    Qt,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import QFontDatabase, QSurfaceFormat, QWheelEvent
from PySide6.QtQml import QJSValue, QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from runtime_fixture import ROOT, sandbox

OPTIONS = json.loads(os.environ.get("AUTO_MASS_TEST_OPTIONS", "{}"))


def wait_until(condition, label, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = condition()
        if result:
            return result
        QTest.qWait(10)
    raise AssertionError(f"等待超时，未出现{label}")


def value(obj, key):
    data = obj.property(key)
    return data.toVariant() if isinstance(data, QJSValue) else data


class OfflineFeed(QObject):
    received = Signal(str, int, str)

    @Slot(str, int)
    def load(self, game, version):
        self.received.emit(game, version, '{"code":200,"data":[]}')


class PresentedFrames(QObject):
    """渲染线程仅发送排队信号。整个窗口复用同一接收者。"""

    def __init__(self, window):
        super().__init__(window)
        self.times = []
        window.frameSwapped.connect(self.record, Qt.QueuedConnection)

    @Slot()
    def record(self):
        self.times.append(time.perf_counter())


def application():
    root = sandbox()
    app = QApplication.instance()
    if app is not None:
        return app
    native = os.environ.get("QT_QPA_PLATFORM") == "windows"
    if native:
        fmt = QSurfaceFormat.defaultFormat()
        fmt.setSwapInterval(1)
        fmt.setSamples(4)
        QSurfaceFormat.setDefaultFormat(fmt)
    app = QApplication(["mass-tests"])
    app.setOrganizationName("AUTO-MASS-Tests")
    app.setApplicationName("isolated")
    app.setQuitOnLastWindowClosed(False)
    # Windows 的 offscreen 平台不会自动枚举系统字体。
    if "Microsoft YaHei UI" not in QFontDatabase.families():
        for font in ("msyh.ttc", "msyhbd.ttc"):
            path = Path(os.environ["WINDIR"]) / "Fonts" / font
            if path.exists():
                QFontDatabase.addApplicationFont(str(path))
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(root))
    if native:
        from qt import main as qtmain

        # 使用正式包的材质和着色器种子。管线缓存和测试账号目录不能指向实际安装。
        (root / "config").mkdir(exist_ok=True)
        shaders = Path("qt/assets3d/shaders")
        shutil.copytree(ROOT / shaders, root / shaders, dirs_exist_ok=True)
        with patch.object(qtmain, "QT_DIR", root / "qt"):
            qtmain.configure_graphics_cache()
        enhanced.preload_libraries_async()
    return app


class Window:
    def __init__(
        self, case, api=None, *, size=(1280, 720), motion="reduced", standby=False
    ):
        self.app = application()
        case.enterContext(patch.object(backend, "ROOT_DIR", sandbox()))
        case.enterContext(patch.object(desktop_tools, "ROOT_DIR", sandbox()))
        case.enterContext(
            patch.object(exeicon, "CACHE_DIR", sandbox() / "config/QtIconCache")
        )
        self.engine = QQmlApplicationEngine()
        self.warnings = []
        self.engine.warnings.connect(
            lambda lines: self.warnings.extend(w.toString() for w in lines)
        )
        self.icons = ExeIconCache(self.engine)
        self.feed = OfflineFeed(self.engine)
        self.tools = desktop_tools.DesktopTools(self.engine)
        ctx = self.engine.rootContext()
        ctx.setContextProperty("activityFeed", self.feed)
        ctx.setContextProperty("exeIcons", self.icons)
        ctx.setContextProperty("fileLocations", self.tools)
        self.enhanced = None
        if motion == "enhanced":
            case.enterContext(patch.object(enhanced, "ROOT_DIR", sandbox()))
            case.enterContext(
                patch.object(
                    enhanced, "CLIENT_CONFIG", sandbox() / "config/QtClient.json"
                )
            )
            case.enterContext(
                patch.object(
                    enhanced,
                    "REMOVE_MARKER",
                    sandbox() / "config/QtEnhancedRemove.flag",
                )
            )
            self.enhanced = enhanced.EnhancedComponent(self.engine)
        native = self.app.platformName() == "windows"
        self.engine.setInitialProperties(
            dict(
                backendEnabled=bool(api),
                backend=api,
                skipBoot=True,
                standby=standby or native,
                themeMode="light",
                motionMode=motion,
                **({"enhanced": self.enhanced} if self.enhanced else {}),
            )
        )
        case.addCleanup(self.close)
        self.engine.load(QUrl.fromLocalFile(str(ROOT / "qt/qml/Main.qml")))
        case.assertTrue(self.engine.rootObjects(), self.warnings)
        self.win = self.engine.rootObjects()[0]
        case.assertIsInstance(self.win, QQuickWindow)
        self.frames = PresentedFrames(self.win)
        self.win.resize(*size)
        if native:
            self.win.setFlags(
                Qt.Tool
                | Qt.FramelessWindowHint
                | Qt.WindowDoesNotAcceptFocus
                | Qt.WindowTransparentForInput
            )
            self.win.setPosition(
                min(s.virtualGeometry().left() for s in self.app.screens())
                - size[0]
                - 100,
                20,
            )
            if not standby:
                self.win.openFrontend(False)
        if not standby:
            self.ready()

    def ready(self, *, early_tile=None):
        wait_until(
            lambda: self.win.property("booted") and self.find("sections"),
            "可交互窗口",
            timeout=15,
        )
        self.hub = self.find("hub")
        self.view = self.find("sections")
        self.panel = self.find("archivePanel")

        def visible_entry():
            if early_tile is None:
                return self.hub.property("intro") >= 1
            return self.hub.tileItem(early_tile).property("intro") >= 0.95

        wait_until(
            lambda: self.hub.isEnabled() and visible_entry(), "首页入口", timeout=15
        )

    def close(self):
        if hasattr(self, "win"):
            self.win.hide()
            self.win.releaseFrontend()
            QTest.qWait(15)
        self.icons.close()
        self.engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if self.warnings:
            raise AssertionError("\n".join(self.warnings[:5]))

    def find(self, name):
        return self.win.findChild(QObject, name)

    def center(self, item):
        return item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()

    def visible(self):
        stack = [self.win.contentItem()]
        while stack:
            item = stack.pop()
            if not item.isVisible() or item.opacity() <= 0:
                continue
            stack.extend(item.childItems())
            if item.width() <= 0 or item.height() <= 0:
                continue
            p = self.center(item)
            if not (0 <= p.x() < self.win.width() and 0 <= p.y() < self.win.height()):
                continue
            ancestor = item.parentItem()
            while ancestor:
                if ancestor.clip() and not ancestor.contains(
                    ancestor.mapFromScene(QPointF(p))
                ):
                    break
                ancestor = ancestor.parentItem()
            else:
                yield item

    def next_frame(self):
        count = len(self.frames.times)
        self.win.update()
        wait_until(lambda: len(self.frames.times) > count, "控件绘制")

    def control(self, name):
        return wait_until(
            lambda: next((x for x in self.visible() if x.objectName() == name), None),
            name,
        )

    def label(self, text):
        return wait_until(
            lambda: next(
                (x for x in self.visible() if x.property("text") == text), None
            ),
            text,
        )

    def click(self, item):
        point = item if isinstance(item, QPoint) else self.center(item)
        QTest.mouseClick(self.win, Qt.LeftButton, Qt.NoModifier, point)

    def click_text(self, text):
        # 动态按钮可能已经设置文字，但仍在排版或等待前一次提交。
        # 比较连续两帧的可用控件和中心位置，确认命中后只点击一次。
        previous = None

        def target():
            nonlocal previous
            self.next_frame()
            item = next(
                (
                    x
                    for x in self.visible()
                    if x.property("text") == text and x.isEnabled()
                ),
                None,
            )
            current = (item, self.center(item)) if item else None
            stable = current is not None and previous == current
            previous = current
            return current[1] if stable else None

        self.click(wait_until(target, f"可点击的「{text}」"))

    def key(self, key, modifiers=Qt.NoModifier):
        QTest.keyClick(self.win, key, modifiers)

    def wheel(self, delta, pos=None):
        pos = pos or QPoint(int(self.win.width() * 0.18), self.win.height() // 2)
        event = QWheelEvent(
            QPointF(pos),
            QPointF(self.win.mapToGlobal(pos)),
            QPoint(),
            QPoint(0, delta),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        QCoreApplication.sendEvent(self.win, event)

    def open(self, index, *, wait=True):
        wait_until(
            lambda: self.hub.isEnabled() and not self.view.property("returning"),
            "首页恢复",
        )
        start = time.perf_counter()
        self.click(self.hub.tileItem(index))
        wait_until(
            lambda: (
                self.view.property("opened") and self.view.property("index") == index
            ),
            f"第 {index + 1} 页",
        )
        response = time.perf_counter() - start
        if wait:
            wait_until(
                lambda: (
                    self.view.property("landed")
                    and self.view.property("reveal") >= 0.99
                ),
                "页面展开",
            )
            self.next_frame()
        return response

    def back(self):
        start = time.perf_counter()
        self.key(Qt.Key_Escape)
        wait_until(lambda: not self.view.property("opened"), "返回首页")
        return time.perf_counter() - start

    def capture(self, name):
        if self.app.platformName() == "windows":
            # 异步读取场景，在渲染线程交付图像后再继续操作。
            result = self.win.contentItem().grabToImage()
            if not result:
                raise AssertionError("窗口尚未就绪")
            wait_until(lambda: not result.image().isNull(), "渲染截图")
            image = result.image()
        else:
            image = self.win.grabWindow()
        if image.isNull() or image.width() <= 0 or image.height() <= 0:
            raise AssertionError("没有绘制窗口")
        folder = os.environ.get("AUTO_MASS_TEST_SHOTS")
        if folder and not image.save(str(Path(folder) / f"{name}.png")):
            raise AssertionError("无法保存测试截图")
        return image
