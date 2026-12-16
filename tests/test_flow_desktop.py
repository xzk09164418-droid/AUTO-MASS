"""Qt 请求经生产序列化和 FastAPI 路由读写临时数据。机器级能力由可控替身提供。"""

import statistics
import time
import unittest
from collections import deque
from unittest.mock import patch

from automas_qt import backend
from PySide6.QtCore import Qt, QTimer, Slot
from PySide6.QtTest import QTest
from qt_fixture import Window, application, value, wait_until
from queue_fixture import simulated_queue
from runtime_fixture import add_queue, add_script, add_user, local_api, sandbox, submit


class LocalBridge(backend.BackendSupervisor):
    routes = {
        "info/version",
        "info/combox/task",
        "info/combox/script",
        "info/combox/emulator",
        "info/combox/emulator/devices",
        "info/activity/completions",
        "scripts/get",
        "scripts/update",
        "scripts/user/update",
        "scripts/user/get",
        "queue/get",
        "queue/update",
        "queue/time/get",
        "queue/item/get",
        "queue/item/update",
        "tools/get",
        "tools/sign/account/list",
        "setting/get",
        "setting/update",
        "emulator/get",
        "emulator/add",
        "emulator/update",
        "emulator/emulator/search",
        "dispatch/runtime-snapshot",
        "dispatch/get/power",
        "dispatch/navigation/state",
        "history/search",
        "history/replays",
        "scripts/ownership/prompts",
        "dispatch/power/countdown-snapshot",
    }

    def __init__(self, api):
        with (
            patch.object(backend, "ROOT_DIR", sandbox()),
            patch.object(backend, "backend_port", return_value=48151),
            patch.object(backend, "instance_id", return_value="isolated"),
        ):
            super().__init__()
        self.api = api
        self._set_status("ready", "")
        self.replies = {
            "setting/virtual-display/status": {"code": 200, "attached": False},
            "setting/openclaw-qq/status": {"code": 200, "enabled": False},
            "child-session/status": {"code": 200, "enabled": False},
            "emulator/status": {"code": 200, "data": {}},
            "info/get/overview": {"code": 200, "data": {}},
            "info/arknights/activity": {"code": 200, "data": []},
            "info/bluearchive/activity": {"code": 200, "data": []},
            "info/stella/activity": {"code": 200, "data": []},
        }
        self.calls = []
        self.failures = []
        self.hold = set()
        self.waiting = deque()
        self.closed = False

    def call(self, path, body, callback, *, timeout=15000):
        key = path.split("?")[0].removeprefix("/api/")
        self.calls.append((key, body))

        def send():
            if self.closed:
                return
            try:
                if key in self.replies:
                    result = self.replies[key]
                elif key in self.routes and path.startswith("/api/"):
                    r = (
                        self.api.get(path)
                        if body is None
                        else self.api.post(path, json=body)
                    )
                    r.raise_for_status()
                    result = r.json()
                    if result.get("code", 200) != 200:
                        raise AssertionError(result.get("message"))
                else:
                    raise AssertionError("意外请求")
            except Exception as e:
                self.failures.append(f"{path} {e}")
                result = {"code": 500, "message": str(e)}
            callback(result)

        if key in self.hold:
            self.waiting.append(send)
        else:
            QTimer.singleShot(0, self, send)

    @Slot(result="QVariantMap")
    def ports(self):
        return {"backendPort": 48151}

    def release(self):
        self.hold.clear()
        while self.waiting:
            self.waiting.popleft()()


class TestDesktopWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = application()
        cls.api = cls.enterClassContext(local_api())

    def setUp(self):
        self.bridge = LocalBridge(self.api)
        self.addCleanup(self.check_requests)

    def check_requests(self):
        self.bridge.closed = True
        self.bridge.deleteLater()
        self.assertEqual(self.bridge.failures, [])

    def script(self, name):
        sid = add_script(self.api, name)
        self.addCleanup(submit, self.api, "scripts/delete", scriptId=sid)
        return sid

    def queue(self, name, scripts):
        qid = add_queue(self.api, name, scripts)
        self.addCleanup(submit, self.api, "queue/delete", queueId=qid)
        return qid

    def ready(self, ui, page):
        ui.open(page)
        wait_until(lambda: ui.view.property("liveState") == "ok", "后端页面")

    def test_emulator_picker_writes_zero_and_reopens(self):
        from app.core import EmulatorManager

        emulator = submit(self.api, "emulator/add")["emulatorId"]
        self.addCleanup(submit, self.api, "emulator/delete", emulatorId=emulator)
        submit(
            self.api,
            "emulator/update",
            emulatorId=emulator,
            data={"Info": {"Type": "mumu", "Name": "模拟器甲"}},
        )
        sid = self.script("演示托管")
        game = {"Type": "Emulator", "Enabled": True, "EmulatorId": emulator}
        submit(self.api, "scripts/update", scriptId=sid, data={"Game": game})
        devices = self.enterContext(
            patch.object(
                EmulatorManager, "list_devices", return_value={"0": "初始设备"}
            )
        )
        ui = Window(self, self.bridge)
        self.ready(ui, 1)
        ui.click_text("游戏")
        field = ui.control("field:Game.EmulatorIndex")
        self.assertEqual(field.property("text"), "")
        self.assertIn("自动填写", field.property("placeholderText"))
        ui.click_text("选择实例")
        ui.click_text("选择")
        wait_until(
            lambda: any(key == "scripts/update" for key, _ in self.bridge.calls),
            "实例选择保存",
        )
        wait_until(
            lambda: ui.control("field:Game.EmulatorIndex").property("text") == "0",
            "编号显示",
        )
        devices.assert_awaited_once_with(emulator)
        ui.back()
        self.ready(ui, 1)
        ui.click_text("游戏")
        self.assertEqual(ui.control("field:Game.EmulatorIndex").property("text"), "0")
        saved = submit(self.api, "scripts/get")["data"][sid]["Game"]
        self.assertEqual((saved["EmulatorId"], saved["EmulatorIndex"]), (emulator, "0"))

    def test_search_import_does_not_change_script_binding(self):
        file = sandbox() / "MuMuManager.exe"
        file.touch()
        candidate = {"type": "mumu", "name": "示例模拟器", "path": str(file)}
        self.enterContext(
            patch("app.api.emulator.search_all_emulators", return_value=[candidate])
        )
        sid = self.script("未绑定脚本")
        ui = Window(self, self.bridge)
        self.ready(ui, 2)
        ui.click_text("搜索")
        ui.label("示例模拟器")
        ui.click_text("导入")
        wait_until(
            lambda: not ui.find("emulatorSearchResults").property("visible"), "导入成功"
        )
        emus = submit(self.api, "emulator/get")["data"]
        self.assertEqual(len(emus), 1)
        eid, record = next(iter(emus.items()))
        self.addCleanup(submit, self.api, "emulator/delete", emulatorId=eid)
        self.assertEqual(record["Info"]["Name"], candidate["name"])
        self.assertTrue(record["Info"]["Path"].endswith("MuMuManager.exe"))
        self.assertEqual(
            submit(self.api, "scripts/get")["data"][sid]["Game"]["EmulatorId"], "-"
        )

    def test_queue_and_script_round_trip(self):
        sid = self.script("示例托管")
        add_user(self.api, sid, "示例用户")
        self.queue("晚间演示队列", [sid])
        ui = Window(self, self.bridge)
        self.ready(ui, 3)
        ui.label("晚间演示队列")
        ui.back()
        self.ready(ui, 1)
        field = ui.control("field:Info.Name")
        ui.click(field)
        ui.key(Qt.Key_A, Qt.ControlModifier)
        for char in "new":
            QTest.keyClick(ui.win, char)
        ui.key(Qt.Key_Return)
        wait_until(
            lambda: (
                ("scripts/update", {"scriptId": sid, "data": {"Info": {"Name": "new"}}})
                in self.bridge.calls
            ),
            "修改托管名称",
        )
        ui.back()
        self.ready(ui, 1)
        self.assertEqual(ui.control("field:Info.Name").property("text"), "new")
        self.assertEqual(
            submit(self.api, "scripts/get")["data"][sid]["Info"]["Name"], "new"
        )

    def test_load_failure_shows_retry_and_ignores_late_response(self):
        self.script("读取恢复")
        self.bridge.replies["scripts/get"] = {"code": 503, "message": "临时不可用"}
        ui = Window(self, self.bridge)
        ui.open(1)
        wait_until(lambda: ui.view.property("liveState") == "error", "失败提示")
        self.assertEqual(ui.view.property("liveMessage"), "临时不可用")
        del self.bridge.replies["scripts/get"]
        wait_until(lambda: ui.label("重试").isEnabled(), "读取重试可用")
        ui.next_frame()
        ui.click_text("重试")
        wait_until(lambda: ui.view.property("liveState") == "ok", "重试成功")
        ui.label("读取恢复")
        ui.back()
        self.bridge.hold.add("scripts/get")
        ui.open(1)
        wait_until(lambda: self.bridge.waiting, "未完成的页面请求")
        ui.back()
        self.ready(ui, 9)
        self.bridge.release()
        QTest.qWait(80)
        self.assertEqual(value(ui.view, "d")["key"], "settings")
        ui.control("tog:UI.IfHideCloseButton")

    def test_two_rapid_saves_and_switching_pages_keep_the_last_value(self):
        def current():
            return submit(self.api, "setting/get")["data"]["UI"]["IfHideCloseButton"]

        baseline = current()
        ui = Window(self, self.bridge)
        self.ready(ui, 9)
        toggle = ui.control("tog:UI.IfHideCloseButton")
        self.bridge.hold.add("setting/update")
        ui.click(toggle)
        wait_until(lambda: self.bridge.waiting, "第一个设置写入")
        ui.click(toggle)
        ui.back()
        ui.open(9)
        self.bridge.release()
        wait_until(lambda: ui.view.property("liveState") == "ok", "设置重新加载")
        changes = [
            body["data"] for key, body in self.bridge.calls if key == "setting/update"
        ]
        self.assertEqual(
            changes,
            [{"UI": {"IfHideCloseButton": b}} for b in (not baseline, baseline)],
        )
        self.assertEqual(current(), baseline)
        ui.capture("save")

    def test_failed_save_is_visible_and_can_be_retried(self):
        ui = Window(self, self.bridge)
        self.ready(ui, 9)
        self.bridge.replies["setting/update"] = {"code": 500, "message": "磁盘忙"}
        before = submit(self.api, "setting/get")["data"]["UI"]["IfHideCloseButton"]
        ui.click(ui.control("tog:UI.IfHideCloseButton"))
        wait_until(
            lambda: "磁盘忙" in ui.find("toastText").property("text"), "保存失败提示"
        )
        self.assertEqual(
            submit(self.api, "setting/get")["data"]["UI"]["IfHideCloseButton"], before
        )
        del self.bridge.replies["setting/update"]
        wait_until(lambda: ui.label("保存").isEnabled(), "保存重试可用")
        ui.next_frame()
        ui.click_text("保存")
        wait_until(
            lambda: ui.find("toastText").property("text") == "已保存", "重试后保存成功"
        )
        self.assertEqual(
            submit(self.api, "setting/get")["data"]["UI"]["IfHideCloseButton"],
            not before,
        )

    def test_script_search_filters_accounts_and_clear_restores_rows(self):
        sid = self.script("Demo A")
        self.script("Demo B")
        add_user(self.api, sid, "test123")
        ui = Window(self, self.bridge)
        self.ready(ui, 1)
        shelf = ui.find("scriptShelf")
        ui.key(Qt.Key_F, Qt.ControlModifier)
        search = ui.control("scriptSearch")
        wait_until(search.hasActiveFocus, "脚本搜索框焦点")
        for char in "test123":
            QTest.keyClick(ui.win, char)
        wait_until(lambda: len(value(shelf, "filtered")) == 1, "匹配的账号")
        self.assertEqual(value(shelf, "filtered")[0]["uid"], sid)
        ui.key(Qt.Key_A, Qt.ControlModifier)
        ui.key(Qt.Key_Backspace)
        self.assertEqual(len(value(shelf, "filtered")), 2)

    def test_switch_installation_clears_old_number_and_can_undo(self):
        ids = []
        for name in ("MuMu-A", "MuMu-B"):
            eid = submit(self.api, "emulator/add")["emulatorId"]
            self.addCleanup(submit, self.api, "emulator/delete", emulatorId=eid)
            submit(
                self.api,
                "emulator/update",
                emulatorId=eid,
                data={"Info": {"Name": name, "Type": "mumu"}},
            )
            ids.append(eid)
        sid = self.script("已绑定")
        original = {
            "Enabled": True,
            "Type": "Emulator",
            "EmulatorId": ids[0],
            "EmulatorIndex": "8",
        }
        submit(self.api, "scripts/update", scriptId=sid, data={"Game": original})
        ui = Window(self, self.bridge)
        self.ready(ui, 1)
        ui.click_text("游戏")
        menu = ui.control("select:Game.EmulatorId")
        ui.click(menu)
        wait_until(lambda: menu.property("fullyOpen"), "模拟器下拉展开")
        ui.click_text("MuMu-B")
        wait_until(
            lambda: any(k == "scripts/update" for k, _ in self.bridge.calls), "切换安装"
        )
        ui.next_frame()
        self.assertEqual(ui.control("field:Game.EmulatorIndex").property("text"), "")
        game = submit(self.api, "scripts/get")["data"][sid]["Game"]
        self.assertEqual((game["EmulatorId"], game["EmulatorIndex"]), (ids[1], ""))
        wait_until(lambda: ui.label("回退").isEnabled(), "回退可用")
        ui.click_text("回退")
        wait_until(
            lambda: ui.control("field:Game.EmulatorIndex").property("text") == "8",
            "回退实例编号",
        )
        wait_until(
            lambda: sum(k == "scripts/update" for k, _ in self.bridge.calls) == 2,
            "回退请求",
        )
        ui.next_frame()
        game = submit(self.api, "scripts/get")["data"][sid]["Game"]
        self.assertEqual((game["EmulatorId"], game["EmulatorIndex"]), (ids[0], "8"))

    def test_all_pages_respond_while_queue_is_running(self):
        a, b = self.script("演示一"), self.script("演示二")
        u, v = add_user(self.api, a, "用户一"), add_user(self.api, b, "用户二")
        queue = self.queue("运行中的队列", [a, b])
        run = self.enterContext(simulated_queue(self.api))
        run.start(queue)
        start = time.perf_counter()
        ui = Window(self, self.bridge)
        cold = time.perf_counter() - start
        self.assertLess(cold, 15)
        timings = []
        for i in range(10):
            timings.append(ui.open(i, wait=False))
            wait_until(lambda: ui.view.property("landed"), "页面展开")
            if i == 0:
                ui.label("队列 - 运行中的队列")
            else:
                wait_until(
                    lambda: ui.view.property("liveState") == "ok",
                    f"第 {i + 1} 页加载成功",
                )
            if i == 1:
                ui.label("任务运行中，配置已锁定")
                self.assertFalse(ui.control("field:Info.Name").isEnabled())
                start = time.perf_counter()
                ui.wheel(-120)
                wait_until(lambda: ui.view.property("target") == 1, "滚轮选择下一脚本")
                timings.append(time.perf_counter() - start)
            if i == 4:
                ui.label("用户一")
                ui.capture("running")
            timings.append(ui.back())
        self.assertLess(max(timings), 0.18, timings)
        ui.win.releaseFrontend()
        wait_until(lambda: not ui.find("sections"), "托盘卸载")
        start = time.perf_counter()
        ui.win.openFrontend(True)
        ui.ready()
        warm = time.perf_counter() - start
        self.assertLess(warm, 1.5)
        self.assertEqual(run.finish()["status"], "success")
        self.assertEqual(run.users, [(a, u), (b, v)])
        print(
            f"队列运行时，窗口初次加载 {cold:.3f}s，唤起 {warm:.3f}s，"
            f"{len(timings)} 次输入平均 {statistics.mean(timings) * 1000:.1f}ms，最大 {max(timings) * 1000:.1f}ms"
        )

    def test_foreign_desktop_prompt_honors_no_and_minimize(self):
        prompt = self.bridge.desktopPrompt
        prompt.recheck.disconnect(self.bridge.check_connection)
        request = self.enterContext(patch.object(prompt, "_request"))
        ui = Window(self, self.bridge)
        self.assertFalse(ui.win.property("askingForDesktop"))
        self.bridge._set_status("error", "模拟其他程序占用")
        self.assertFalse(ui.win.property("askingForDesktop"))
        prompt.observe((13, 1))
        ui.control("desktopManual")
        self.assertTrue(ui.win.flags() & Qt.WindowStaysOnTopHint)
        ui.click_text("否，我来处理")
        self.assertEqual(prompt.mode, "manual")
        self.assertFalse(ui.win.property("askingForDesktop"))
        prompt.observe((13, 1))
        request.assert_not_called()

        prompt.observe((13, 2))
        ui.control("desktopAuto")
        wait_until(lambda: prompt._deadline is not None, "弹窗倒计时")
        ui.win.showMinimized()
        wait_until(lambda: prompt.mode == "auto", "最小化后交给程序处理")
        request.assert_called_once()
        prompt.clear()
