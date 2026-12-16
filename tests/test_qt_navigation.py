"""用实际 Qt 窗口检验从首页进入、切换、返回及重新唤起。"""

import time
import unittest

from PySide6.QtCore import Qt
from qt_fixture import OPTIONS, Window, value, wait_until


class TestNavigation(unittest.TestCase):
    def test_every_tile_opens_its_own_page_and_returns(self):
        ui = Window(self)
        pages = (
            "home",
            "scripts",
            "emulators",
            "queue",
            "scheduler",
            "localControls",
            "gamesign",
            "history",
            "activity",
            "settings",
        )
        for index, key in enumerate(pages):
            with self.subTest(key=key):
                response = ui.open(index)
                self.assertEqual(value(ui.view, "d")["key"], key)
                self.assertFalse(ui.hub.isEnabled())
                self.assertLess(response, 0.18)
                self.assertLess(ui.back(), 0.18)

    def test_wheel_keyboard_and_remembered_selection(self):
        ui = Window(self)
        index = OPTIONS.get("section", 1)
        ui.open(index)
        self.assertEqual(ui.view.property("target"), 0)
        ui.capture("c0")
        ui.wheel(-120)
        wait_until(lambda: ui.view.property("target") == 1, "第二条托管")
        ui.key(Qt.Key_Up)
        self.assertEqual(ui.view.property("target"), 0)
        ui.key(Qt.Key_Up)
        self.assertGreater(ui.view.property("target"), 0)
        previous = ui.view.property("target")
        ui.next_frame()
        ui.capture("c1")
        ui.back()
        ui.open(index)
        self.assertEqual(ui.view.property("target"), previous)
        ui.key(Qt.Key_Down)
        self.assertEqual(ui.view.property("target"), 0)
        ui.next_frame()
        ui.capture("c2")

    def test_standby_release_and_reopen(self):
        ui = Window(self, standby=True)
        self.assertFalse(ui.win.isVisible())
        for _ in range(2):
            start = time.perf_counter()
            ui.win.openFrontend(True)
            ui.ready()
            self.assertLess(time.perf_counter() - start, 1.5)
            ui.open(9)
            ui.win.releaseFrontend()
            self.assertFalse(ui.win.isVisible())
            self.assertFalse(ui.win.property("booted"))
            wait_until(lambda: not ui.find("sections"), "旧页面卸载")

    def test_tab_selection_and_cancel_removal(self):
        ui = Window(self, size=(1120, 690))
        ui.open(1)
        ui.click_text("游戏")
        wait_until(lambda: ui.control("tog:Game.Enabled"), "游戏选项")
        self.assertGreater(ui.panel.property("tab"), 0)
        ui.capture("t_tab")
        ui.key(Qt.Key_1)
        wait_until(lambda: ui.panel.property("tab") == 0, "第一个标签页")
        ui.key(Qt.Key_Down)
        self.assertEqual(ui.view.property("target"), 1)
        ui.next_frame()
        ui.capture("t_sel")
        ui.back()
        ui.open(2)
        manager = ui.find("emulatorConfigs")
        before = len(value(manager, "records"))
        ui.click_text("删除")
        dialog = ui.find("confirmModal")
        wait_until(lambda: dialog.property("shown"), "删除确认")
        ui.capture("t_modal")
        ui.key(Qt.Key_Escape)
        wait_until(lambda: not dialog.property("shown"), "取消删除")
        self.assertTrue(ui.view.property("opened"))
        self.assertEqual(len(value(manager, "records")), before)

    def test_fast_return_before_animation_finishes(self):
        ui = Window(self, motion="standard")
        for page in (3, 1, 9, 4, 3):
            self.assertLess(ui.open(page, wait=False), 0.18)
            self.assertLess(ui.back(), 0.18)
        ui.open(2)
        self.assertEqual(value(ui.view, "d")["key"], "emulators")
        self.assertTrue(ui.label("搜索").isEnabled())

    def test_login_qr_is_decodable_and_invalid_content_stays_blank(self):
        import base64

        from PySide6.QtGui import QImage

        ui = Window(self)
        content = ui.tools.qrImage("https://example.invalid/test-login")
        self.assertTrue(content.startswith("data:image/png;base64,"))
        image = QImage.fromData(base64.b64decode(content.split(",", 1)[1]), "PNG")
        self.assertFalse(image.isNull())
        self.assertEqual(image.width(), image.height())
        self.assertGreater(image.width(), 20)
        self.assertEqual(image.pixelColor(0, 0).lightness(), 255)
        self.assertEqual(image.pixelColor(4, 4).lightness(), 0)
        self.assertEqual(ui.tools.qrImage(""), "")
        self.assertEqual(ui.tools.qrImage("x" * 2001), "")
