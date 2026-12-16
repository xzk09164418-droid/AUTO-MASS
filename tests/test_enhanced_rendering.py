"""独立 Windows 渲染进程。无 Qt Quick 3D 的标准安装明确跳过本组。"""

import statistics
import time
import unittest

from automas_qt.enhanced import is_installed
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from qt_fixture import OPTIONS, Window, wait_until


@unittest.skipUnless(is_installed(), "本地未安装 Qt Quick 3D")
class TestNativeRendering(unittest.TestCase):
    def create(self):
        window = Window(
            self,
            motion=OPTIONS.get("motion", "enhanced"),
            standby=True,
            size=(960, 540),
        )
        self.assertEqual(window.app.platformName(), "windows")
        self.assertLess(
            window.win.x() + window.win.width(),
            min(s.virtualGeometry().left() for s in window.app.screens()),
        )
        return window

    def test_archive_array_and_queue(self):
        ui = self.create()
        ui.win.openFrontend(False)
        ui.ready()
        array = wait_until(
            lambda: ui.view.property("arrayHostItem"), "增强阵列预加载", timeout=12
        )
        ui.open(1)
        self.assertTrue(ui.view.property("arrayMode"))
        self.assertEqual(array.property("mode"), "scripts")
        self.assertGreater(array.property("laneCount"), 1)
        wait_until(lambda: array.property("reveal") > 0.98, "阵列进入")
        ui.next_frame()
        overview = ui.capture("aq_overview")
        # 页眉、文字和背景即使 3D 绘制失败仍会显示。只检查左侧模型区的明暗变化。
        shades = [
            overview.pixelColor(
                overview.width() * x // 100, overview.height() * y // 100
            ).lightness()
            for x in range(6, 42, 2)
            for y in range(25, 75, 2)
        ]
        self.assertGreater(statistics.pstdev(shades), 7, "阵列区域没有绘制模型")
        initial = array.property("lane")
        ui.key(Qt.Key_Right)
        wait_until(lambda: array.property("lane") != initial, "下一列")
        ui.next_frame()
        ui.capture("aq_lane")
        ui.key(Qt.Key_Return)
        wait_until(
            lambda: array.property("detailOpen") and array.property("detail") > 0.9,
            "读取详情",
        )
        ui.capture("aq_detail")
        ui.key(Qt.Key_Escape)
        self.assertFalse(array.property("detailOpen"))
        self.assertTrue(ui.view.property("opened"))
        ui.back()
        ui.open(3)
        self.assertEqual(array.property("mode"), "queue")
        self.assertGreater(array.property("rowCount"), 0)
        wait_until(lambda: array.property("reveal") > 0.98, "队列阵列展开")
        ui.capture("aq_queue")

    def test_preload_and_pointer_response(self):
        ui = self.create()
        ui.win.openFrontend(False)
        ui.ready()
        frames = ui.frames.times
        frames.clear()
        for n in range(24):
            if OPTIONS.get("move", True):
                point = QPointF(120 + n * 23, 180 + n * 7)
                event = QMouseEvent(
                    QEvent.MouseMove,
                    point,
                    point,
                    Qt.NoButton,
                    Qt.NoButton,
                    Qt.NoModifier,
                )
                QCoreApplication.sendEvent(ui.win, event)
            ui.next_frame()
        self.assertGreaterEqual(len(frames), 24)
        wait_until(lambda: ui.view.property("arrayHostItem"), "后台预加载", timeout=12)
        gaps = [(b - a) * 1000 for a, b in zip(frames, frames[1:])]
        print(
            f"预加载期间 {len(gaps)} 个帧间隔，平均 {statistics.mean(gaps):.1f}ms，最大 {max(gaps):.1f}ms"
        )
        self.assertTrue(ui.hub.isEnabled())

    def test_first_click_while_loading(self):
        ui = self.create()
        start = time.perf_counter()
        ui.win.openFrontend(False)
        page = OPTIONS.get("section", 1)
        ui.ready(early_tile=page)
        self.assertLess(time.perf_counter() - start, 15)
        remaining = OPTIONS.get("delay", 0) - int((time.perf_counter() - start) * 1000)
        if remaining > 0:
            QTest.qWait(remaining)
        t = ui.open(page, wait=False)
        self.assertLess(t, 0.18)
        wait_until(lambda: ui.view.property("landed"), "交互界面可用")
        if ui.win.property("currentMotion") == "enhanced":
            wait_until(lambda: ui.view.property("arrayMode"), "增强阵列接管")
        self.assertEqual(ui.view.property("index"), page)
        print(f"首次点击响应 {t * 1000:.1f}ms")
