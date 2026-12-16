"""AUTO-MASS 的队列、恢复、桌面会话、Qt 客户端及本地接口回归测试。"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import json
import os
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

MASS2_ROOT = Path(__file__).resolve().parents[1]
if str(MASS2_ROOT) not in sys.path:
    sys.path.insert(0, str(MASS2_ROOT))
if str(MASS2_ROOT / "qt") not in sys.path:
    sys.path.insert(0, str(MASS2_ROOT / "qt"))


class TestChildSessionFixes(unittest.IsolatedAsyncioTestCase):
    async def test_release_revokes_persisted_process_auth_and_wakes_waiter(self):
        from app.core.child_session import _ChildSessionManager

        mgr = _ChildSessionManager()
        mgr._in_subtask_execution = 1  # Keep lease pending so waiter blocks

        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            os.chdir(tmp)
            try:
                lease_task = asyncio.create_task(
                    mgr.acquire_external_lease(
                        "ext_caller",
                        disconnect_rdp_view=False,
                        wait_for_grant=True,
                        wait_timeout=5.0,
                    )
                )
                await asyncio.sleep(0.05)
                self.assertEqual(len(mgr._leases), 1)
                lease_id = next(iter(mgr._leases))
                auth_file = Path("data/external-processes") / f"{uuid.UUID(lease_id)}.json"
                self.assertTrue(auth_file.is_file(), "Lease auth file should be persisted")

                released = await mgr.release_external_lease(lease_id=lease_id)
                self.assertEqual(released, [lease_id])
                self.assertFalse(
                    auth_file.exists(),
                    "Normal release MUST revoke persisted process kill authorization",
                )
                lease = await asyncio.wait_for(lease_task, timeout=2.0)
                self.assertEqual(lease.status, "released")
            finally:
                os.chdir(old_cwd)

    async def test_new_lease_during_reconnect_does_not_wake_queue_early(self):
        from app.core.child_session import _ChildSessionManager

        mgr = _ChildSessionManager()
        reconnect_started = asyncio.Event()
        allow_reconnect_finish = asyncio.Event()
        calls: list[str] = []

        async def fake_http(path, method="GET", payload=None, timeout=10.0):
            calls.append(path)
            if path == "/disconnect":
                return {"ok": True}
            if path == "/reconnect":
                reconnect_started.set()
                await allow_reconnect_finish.wait()
                return {"ok": True}
            return {"ok": True}

        mgr._http_call = fake_http

        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            os.chdir(tmp)
            try:
                l1 = await mgr.acquire_external_lease("c1", disconnect_rdp_view=True)
                self.assertEqual(l1.status, "granted")
                self.assertFalse(mgr._all_leases_released_event.is_set())

                rel_task = asyncio.create_task(
                    mgr.release_external_lease(lease_id=l1.lease_id)
                )
                await asyncio.wait_for(reconnect_started.wait(), timeout=2.0)

                # While /reconnect is in flight, L2 arrives
                l2 = await mgr.acquire_external_lease("c2", disconnect_rdp_view=True)
                self.assertEqual(l2.status, "pending")
                self.assertFalse(mgr._all_leases_released_event.is_set())

                # Allow /reconnect to complete
                allow_reconnect_finish.set()
                await asyncio.wait_for(rel_task, timeout=2.0)

                # Queue MUST remain blocked because L2 is still active; L2 should now be granted
                self.assertFalse(mgr._all_leases_released_event.is_set())
                self.assertEqual(l2.status, "granted")
                self.assertTrue(mgr._rdp_view_disconnected_for_external)

                # Cleanup L2
                await mgr.release_external_lease(lease_id=l2.lease_id)
                self.assertTrue(mgr._all_leases_released_event.is_set())
                self.assertFalse(mgr._rdp_view_disconnected_for_external)
            finally:
                os.chdir(old_cwd)

    async def test_concurrent_subtask_blocks_premature_grant(self):
        from app.core.child_session import _ChildSessionManager

        mgr = _ChildSessionManager()
        disconnected = False

        async def fake_http(path, method="GET", payload=None, timeout=10.0):
            nonlocal disconnected
            if path == "/disconnect":
                disconnected = True
            return {"ok": True}

        mgr._http_call = fake_http
        mgr.enter_subtask()
        mgr.enter_subtask()

        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            os.chdir(tmp)
            try:
                lease = await mgr.acquire_external_lease("ext", disconnect_rdp_view=True)
                self.assertEqual(lease.status, "pending")
                # First subtask exits, second still running
                mgr.exit_subtask()
                await mgr._grant_pending_leases()
                self.assertEqual(lease.status, "pending")
                self.assertFalse(disconnected)
                # Second subtask exits -> now allowed to grant
                mgr.exit_subtask()
                await mgr._grant_pending_leases()
                self.assertEqual(lease.status, "granted")
                self.assertTrue(disconnected)
                await mgr.release_external_lease(lease_id=lease.lease_id)
            finally:
                os.chdir(old_cwd)

    def test_wts_enable_uses_4byte_win32_bool(self):
        from app.core.child_session import _ChildSessionManager

        captured = {}

        class FakeFunc:
            def __init__(self, name):
                self.name = name
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                captured[self.name] = (self.argtypes, self.restype, args)
                if self.name == "WTSIsChildSessionsEnabled":
                    # Dereference pointer and confirm 4-byte wintypes.BOOL
                    ptr = args[0]
                    captured["pointee_size"] = ctypes.sizeof(ptr._obj)
                    ptr._obj.value = 1
                    return 1
                return 1

        fake_dll = SimpleNamespace(
            WTSIsChildSessionsEnabled=FakeFunc("WTSIsChildSessionsEnabled"),
            WTSEnableChildSessions=FakeFunc("WTSEnableChildSessions"),
        )
        with patch.object(ctypes, "windll", SimpleNamespace(wtsapi32=fake_dll)):
            self.assertTrue(_ChildSessionManager.wts_enable_child_sessions())
        self.assertEqual(captured["pointee_size"], 4)
        self.assertEqual(
            captured["WTSIsChildSessionsEnabled"][1], ctypes.wintypes.BOOL
        )


class TestDesktopRecoveryAndGuardFixes(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_request_stops_tasks_before_slow_notify(self):
        from app.core.config import Config
        from app.core.desktop_recovery import _DesktopRecovery
        from app.core.task_manager import TaskManager
        from app.runtime_tasks import RuntimeTasks

        rec = _DesktopRecovery()
        events: list[str] = []
        old_power = Config.power_sign

        async def slow_notify(msg: str):
            events.append("notify_start")
            await asyncio.sleep(10)

        def fake_spawn(coro, name=None):
            events.append(f"spawn:{name}:power={Config.power_sign}")
            coro.close()

        async def fake_stop(tid):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            os.chdir(tmp)
            try:
                with (
                    patch.dict(os.environ, {"AUTO_MAS_EXECUTION_SESSION_ID": "2"}),
                    patch.object(rec, "notify", side_effect=slow_notify),
                    patch.object(RuntimeTasks, "spawn", side_effect=fake_spawn),
                    patch.object(TaskManager, "stop_task", side_effect=fake_stop),
                    patch("app.core.desktop_recovery.asyncio.wait_for", side_effect=TimeoutError),
                ):
                    Config.power_sign = "Shutdown"
                    await rec.request("test failure")
                    self.assertEqual(Config.power_sign, "NoAction")
                    self.assertTrue(
                        any("spawn:desktop-recovery-pause:power=NoAction" in e for e in events)
                    )
            finally:
                Config.power_sign = old_power
                os.chdir(old_cwd)

    async def test_desktop_guard_keeps_state_on_teardown_failure_and_shields_cancel(self):
        from app.core import desktop_guard

        guard = desktop_guard._DesktopGuard()
        cleared = []

        class FailingDisplay:
            def close(self):
                raise RuntimeError("driver busy")

        guard._display = FailingDisplay()
        with patch.object(desktop_guard, "_clear_state", side_effect=lambda: cleared.append(1)):
            await guard._teardown("test")
        self.assertEqual(cleared, [], "State MUST NOT be cleared when display.close() raises")

        # Test orphan cleanup keeps state when remove_display_index returns False
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "vdd.json"
            state_path.write_text(json.dumps({"pid": 999999, "index": 3}), encoding="utf-8")
            with (
                patch.object(desktop_guard, "STATE_FILE", state_path),
                patch.object(desktop_guard, "_pid_alive", return_value=False),
                patch("app.utils.platform.vdd.remove_display_index", return_value=False),
            ):
                desktop_guard.cleanup_orphan_display()
            self.assertTrue(state_path.exists(), "Orphan state must remain when removal fails")

            with (
                patch.object(desktop_guard, "STATE_FILE", state_path),
                patch.object(desktop_guard, "_pid_alive", return_value=False),
                patch("app.utils.platform.vdd.remove_display_index", return_value=True),
            ):
                desktop_guard.cleanup_orphan_display()
            self.assertFalse(state_path.exists(), "Orphan state should clear when removal succeeds")

        # Test check_virtual_display cancellation waits for __enter__ and calls close() before releasing lock
        order: list[str] = []
        enter_started = asyncio.Event()
        loop = asyncio.get_running_loop()

        class SlowVirtualDisplay:
            applied_mode = (1920, 1080, 60)

            def __init__(self, mode=None):
                pass

            def __enter__(self):
                loop.call_soon_threadsafe(enter_started.set)
                time.sleep(0.15)
                order.append("enter_done")
                return self

            def close(self):
                order.append("close_done")

        from app.utils.platform.vdd import VddStatus

        fake_probe = SimpleNamespace(
            status=VddStatus.OK, version="45", installed=True, detail=""
        )
        with (
            patch("app.utils.platform.vdd.probe", return_value=fake_probe),
            patch("app.utils.platform.vdd.VirtualDisplay", SlowVirtualDisplay),
            patch.object(desktop_guard, "parse_mode", return_value=(1920, 1080, 60)),
            patch.object(desktop_guard, "_describe", return_value=[]),
            patch.object(desktop_guard.Config, "get", return_value="1920x1080@60"),
        ):
            task = asyncio.create_task(desktop_guard.check_virtual_display_driver())
            await asyncio.wait_for(enter_started.wait(), timeout=2.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(order, ["enter_done", "close_done"])
            self.assertFalse(desktop_guard.DesktopGuard.lock.locked())


class TestSchedulerAndSummaryFixes(unittest.IsolatedAsyncioTestCase):
    async def test_cycle_queue_validation_failure_does_not_leak_flag(self):
        from app.core.config import Config
        from app.core.task_manager import _TaskManager

        tm = _TaskManager()
        qid = uuid.uuid4()

        class FakeQueue:
            def get(self, section, key):
                if (section, key) == ("Info", "CycleEnabled"):
                    return True
                if (section, key) == ("Info", "Name"):
                    return "TestCycle"
                return None

        old_queues = Config.QueueConfig
        Config.running_cycle_queue_ids.discard(qid)
        try:
            with (
                patch.object(Config, "QueueConfig", {qid: FakeQueue()}),
                patch.object(tm, "_queue_script_entries", return_value=[]),
                patch.object(
                    tm,
                    "_resolve_queue_user_scope",
                    side_effect=ValueError("invalid user scope"),
                ),
            ):
                with self.assertRaises(ValueError):
                    await tm.add_task("CycleRun", str(qid), queue_user_ids={"bad": ["u1"]})
            self.assertNotIn(qid, Config.running_cycle_queue_ids)
        finally:
            Config.running_cycle_queue_ids.discard(qid)

    async def test_deferred_timed_queue_retries_transient_error_without_wiping_pending(self):
        from app.core.config import Config
        from app.core.task_manager import _TaskManager

        tm = _TaskManager()
        qid = uuid.uuid4()
        attempts = 0

        class FakeQueue:
            def get(self, section, key):
                if (section, key) == ("Info", "CycleEnabled"):
                    return False
                if (section, key) == ("Info", "TimeEnabled"):
                    return True
                if (section, key) == ("Info", "Name"):
                    return "TimedQ"
                return None

        async def fake_add_task(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise RuntimeError("temporary recovery pause")
            return uuid.uuid4()

        tm._pending_timed_queue_runs[qid] = 2
        tm._queue_finished_at[qid] = time.perf_counter() - 20

        with (
            patch.object(Config, "QueueConfig", {qid: FakeQueue()}),
            patch.object(tm, "is_queue_running", return_value=False),
            patch.object(tm, "add_task", side_effect=fake_add_task),
            patch("app.core.task_manager.asyncio.sleep", new_callable=AsyncMock),
        ):
            worker = asyncio.create_task(tm._run_deferred_timed_queue(qid))
            tm._timed_queue_workers[qid] = worker
            await asyncio.wait_for(worker, timeout=3.0)

        # 2 transient failures + 2 successful runs = 4 attempts total, remaining pending == 0
        self.assertEqual(attempts, 4)
        self.assertNotIn(qid, tm._pending_timed_queue_runs)

    async def test_general_manager_saves_userdata_before_unlock_even_on_manual_pause(self):
        from app.core.config import Config
        from app.task.general.manager import GeneralManager

        sid = uuid.uuid4()
        order: list[str] = []

        class FakeUserCfg:
            async def toDict(self):
                return {"userA": {"ProxyTimes": 1}}

        mgr = GeneralManager.__new__(GeneralManager)
        mgr._ownership_skipped = False
        mgr.check_result = "Pass"
        mgr._prepared = True
        mgr._cleanup_error = ""
        mgr._cleanup_script_completed = False
        mgr.script_info = SimpleNamespace(script_id=str(sid), status="运行中")
        mgr.task_info = SimpleNamespace(mode="AutoProxy", manual_pause_requested=True)
        mgr.user_config = FakeUserCfg()

        class FakeScriptCfg:
            def __init__(self):
                self.locked = True
                self.UserData = self

            async def load(self, data):
                if self.locked:
                    raise ValueError("配置已锁定, 无法修改")
                order.append(f"load:{data}")

            async def unlock(self):
                self.locked = False
                order.append("unlock")

        fake_cfg = FakeScriptCfg()

        class FakeScriptMap:
            def __getitem__(self, k):
                return fake_cfg

            async def save(self):
                order.append("save")

        with patch.object(Config, "ScriptConfig", FakeScriptMap()):
            await mgr.final_task()

        # ConfigBase forbids UserData.load() while locked, so unlock MUST precede load/save,
        # and manual pause MUST still persist completed users' UserData.
        self.assertEqual(order, ["unlock", "load:{'userA': {'ProxyTimes': 1}}", "save"])
        self.assertEqual(mgr.script_info.status, "已暂停")

    def test_queue_summary_empty_policy_upgrade_and_fixed_window_pruning(self):
        from app.core.queue_summary import QueueSummaryLedger

        t0 = datetime(2026, 11, 30, 6, 0, 0)
        ledger = QueueSummaryLedger(t0)

        # Start with empty specs
        ledger.observe({}, [], t0)
        self.assertEqual(len(ledger.windows), 1)
        self.assertIsNone(ledger.windows[0].period)

        # 2 hours later, enable a 30-min schedule -> window policy should update and start at t1
        t1 = t0 + timedelta(hours=2)
        ledger.observe({"item1": ("interval", 30)}, [("item1", t1)], t1)
        self.assertEqual(ledger.windows[0].period, 30)
        self.assertEqual(ledger.windows[0].started, t1)

        # Complete item and advance 30 minutes -> window closes and reports
        script = SimpleNamespace(
            script_id="s1",
            name="Script1",
            status="完成",
            user_list=[SimpleNamespace(status="完成")],
        )
        ledger.complete("item1", script, t1 + timedelta(minutes=5))
        ledger.observe({"item1": ("interval", 30)}, [], t1 + timedelta(minutes=30))
        ready = ledger.take_ready()
        self.assertEqual(len(ready), 1)

        # Fixed-time windows across 5 rounds must not leak in ledger.windows
        fixed_ledger = QueueSummaryLedger(t0)
        for i in range(5):
            ti = t0 + timedelta(hours=i)
            fixed_ledger.observe({"f1": ("fixed_time", 0)}, [("f1", ti)], ti)
            fixed_ledger.complete("f1", script, ti + timedelta(minutes=1))
            got = fixed_ledger.take_ready()
            self.assertEqual(len(got), 1)
        self.assertLessEqual(len(fixed_ledger.windows), 1)


class TestQtFixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_backend_start_resets_ever_ready_and_retries_first_probe_timeout(self):
        from PySide6.QtNetwork import QNetworkReply
        from automas_qt.backend import BackendSupervisor

        sup = BackendSupervisor()
        sup._ever_ready = True
        with patch.object(sup, "_probe"):
            sup.start()
        self.assertFalse(sup._ever_ready)
        self.assertEqual(sup._first_probe_retries, 0)

        # Simulate first probe timeout -> should NOT spawn immediately
        spawned = []
        sup._spawn = lambda: spawned.append(1)

        class FakeReply:
            def __init__(self, err):
                self._err = err

            def deleteLater(self):
                pass

            def error(self):
                return self._err

            def readAll(self):
                return SimpleNamespace(data=lambda: b"")

        sup._on_health(FakeReply(QNetworkReply.NetworkError.TimeoutError), first=True)
        self.assertEqual(len(spawned), 0, "Single timeout must not double-spawn")
        self.assertEqual(sup._first_probe_retries, 1)

        # Two more timeouts -> still waiting, 4th triggers spawn
        sup._on_health(FakeReply(QNetworkReply.NetworkError.TimeoutError), first=False)
        sup._on_health(FakeReply(QNetworkReply.NetworkError.TimeoutError), first=False)
        self.assertEqual(len(spawned), 0)
        sup._on_health(FakeReply(QNetworkReply.NetworkError.TimeoutError), first=False)
        self.assertEqual(len(spawned), 1)

        # ConnectionRefusedError on first probe spawns immediately
        spawned.clear()
        sup._first_probe_retries = 0
        sup._on_health(
            FakeReply(QNetworkReply.NetworkError.ConnectionRefusedError), first=True
        )
        self.assertEqual(len(spawned), 1)

    def test_client_owned_process_not_orphaned_on_refused_and_logout_times_out(self):
        from PySide6.QtNetwork import QNetworkReply
        from automas_qt.backend import BackendSupervisor
        from automas_qt.client import ClientController

        sup = BackendSupervisor()
        ctrl = ClientController(sup)
        ctrl._close_deadline = time.monotonic() + 60
        ctrl._close_child = False

        # Live owned process -> ConnectionRefused must NOT trigger shutdown
        alive_proc = SimpleNamespace(poll=lambda: None)
        sup._process = alive_proc
        shutdown_called = []
        sup.shutdown = lambda: shutdown_called.append(1)

        def fake_call(path, body, cb, timeout=15000):
            cb({"transportError": QNetworkReply.NetworkError.ConnectionRefusedError.value})

        sup.call = fake_call
        ctrl._wait_for_close()
        ctrl._wait_for_close()
        ctrl._wait_for_close()
        self.assertEqual(shutdown_called, [], "Live owned process must not be treated as exited")

        # 同一目录的另一个角色可能仍在运行，测试不依赖本机真实实例锁。
        alive_proc.poll = lambda: 0
        with patch("automas_qt.client.instance_process_running", return_value=True):
            ctrl._wait_for_close()
        self.assertEqual(shutdown_called, [])
        with patch("automas_qt.client.instance_process_running", return_value=False):
            ctrl._wait_for_close()
        self.assertEqual(len(shutdown_called), 1)

        # Exited old Popen handle MUST NOT trigger shutdown if health still returns matching instanceId
        shutdown_called.clear()
        ctrl._close_sent = True
        timer_started = []
        ctrl._close_timer.start = lambda: timer_started.append(1)
        sup.call = lambda path, body, cb, timeout=15000: cb(
            {"instanceId": sup._expected_id, "ready": True}
        )
        ctrl._wait_for_close()
        self.assertEqual(shutdown_called, [], "Healthy backend must never trigger shutdown")
        self.assertEqual(len(timer_started), 1)

        # Logout timeout recovers tray AND preserves in-flight logout future to prevent duplicate submit
        failed_msgs = []
        ctrl._fail = lambda msg: failed_msgs.append(msg)
        in_flight = SimpleNamespace(done=lambda: False)
        ctrl._logout = in_flight
        ctrl._logout_deadline = time.monotonic() - 1.0
        ctrl._finish_close()
        self.assertEqual(len(failed_msgs), 1)
        self.assertIs(ctrl._logout, in_flight)
        ctrl.tray.hide()

    def test_section_view_qml_compiles_cleanly(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtQml import QQmlComponent, QQmlEngine

        engine = QQmlEngine()
        qml_path = MASS2_ROOT / "qt" / "qml" / "SectionView.qml"
        comp = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_path)))
        self.assertFalse(
            comp.isError(),
            f"SectionView.qml errors: {[e.toString() for e in comp.errors()]}",
        )

    def test_export_backup_invokes_callback_on_write_oserror(self):
        from PySide6.QtNetwork import QNetworkReply
        from automas_qt import backend as backend_mod

        sup = backend_mod.BackendSupervisor()
        received = []

        class FakeSignal:
            def __init__(self):
                self._cb = None

            def connect(self, cb):
                self._cb = cb

        class FakeReply:
            def __init__(self):
                self.finished = FakeSignal()

            def deleteLater(self):
                pass

            def attribute(self, attr):
                return 200

            def error(self):
                return QNetworkReply.NetworkError.NoError

            def readAll(self):
                return SimpleNamespace(data=lambda: b"PK\x03\x04fakezip")

        fake_reply = FakeReply()
        sup._network = SimpleNamespace(get=lambda req: fake_reply)

        class FakeCallback:
            def isCallable(self):
                return True

            def call(self, args):
                received.append(json.loads(args[0].toString()))

        with patch.object(
            backend_mod, "downloads_dir", side_effect=OSError("permission denied")
        ):
            sup.exportBackup(FakeCallback())
            fake_reply.finished._cb()

        self.assertEqual(len(received), 1)
        self.assertFalse(received[0]["ok"])
        self.assertIn("permission denied", received[0]["message"])


class TestItem3CleanupRecoveryAndIdleWait(unittest.IsolatedAsyncioTestCase):
    async def test_general_manager_cleanup_failure_distinguishes_finished_vs_unfinished(self):
        from app.core.config import Config
        from app.models.config import GeneralConfig
        from app.task.general import manager as gm_mod

        sid = str(uuid.uuid4())
        u1_id, u2_id = str(uuid.uuid4()), str(uuid.uuid4())

        async def run_case(users, task_outcomes):
            mgr = gm_mod.GeneralManager.__new__(gm_mod.GeneralManager)
            mgr._ownership_skipped = False
            mgr._config_locked = True
            mgr._prepared = False
            mgr.check_result = "Pass"
            mgr.script_config = MagicMock(spec=GeneralConfig)
            mgr.script_config.get.return_value = False
            class FakeUserConfigMap:
                def __getitem__(self, k):
                    return SimpleNamespace()

                async def toDict(self):
                    return {}

            mgr.user_config = FakeUserConfigMap()
            mgr.script_info = SimpleNamespace(
                script_id=sid,
                name="S1",
                status="运行中",
                user_list=users,
                current_index=0,
            )
            mgr.task_info = SimpleNamespace(
                mode="AutoProxy",
                trigger_source="manual_task",
                manual_pause_requested=False,
                cleanup_failure_script_id=None,
                cleanup_failure_reason="",
                cleanup_failure_script_completed=False,
            )

            async def fake_check():
                return "Pass"

            async def fake_prepare():
                pass

            async def fake_check_user(u, cfg):
                return True

            ran_users = []

            async def fake_run_user_task(u, task):
                ran_users.append(u.user_id)
                outcome = task_outcomes[u.user_id]
                task.run_book = outcome["run_book"]
                task._cleanup_error = outcome["cleanup_error"]
                u.status = "完成" if outcome["run_book"] else "异常"

            mgr.check = fake_check
            mgr.prepare = fake_prepare
            mgr.check_user_before_run = fake_check_user
            mgr.run_user_task = fake_run_user_task
            mgr.collect_user_results = lambda: SimpleNamespace(uncompleted_count=0)
            mgr.build_proxy_report = lambda result_text="": "ok"

            class FakeScriptCfg:
                UserData = SimpleNamespace(load=AsyncMock())
                unlock = AsyncMock()

            class FakeScriptMap:
                def __getitem__(self, k):
                    return FakeScriptCfg()

                async def save(self):
                    pass

            with (
                patch.object(
                    gm_mod.general_ownership,
                    "before_run",
                    new=AsyncMock(return_value=True),
                ),
                patch.object(
                    gm_mod,
                    "METHOD_BOOK",
                    {"AutoProxy": lambda *a, **kw: SimpleNamespace()},
                ),
                patch.object(gm_mod, "push_notification", new=AsyncMock()),
                patch.object(Config, "ScriptConfig", FakeScriptMap()),
            ):
                await mgr.main_task()
                await mgr.final_task()
            return mgr, ran_users

        # Case 1: User 1 succeeded but cleanup failed, User 2 not yet run -> unfinished, stops before User 2!
        mgr1, ran1 = await run_case(
            [
                SimpleNamespace(user_id=u1_id, name="U1", status="等待", result="", push_log=[]),
                SimpleNamespace(user_id=u2_id, name="U2", status="等待", result="", push_log=[]),
            ],
            {u1_id: {"run_book": True, "cleanup_error": "残余进程无法关闭"}},
        )
        self.assertEqual(ran1, [u1_id])
        self.assertEqual(mgr1.task_info.cleanup_failure_script_id, sid)
        self.assertFalse(mgr1.task_info.cleanup_failure_script_completed)
        self.assertEqual(mgr1.script_info.status, "异常")

        # Case 2: Only user (or last user) succeeded AND cleanup failed -> completed!
        mgr2, ran2 = await run_case(
            [SimpleNamespace(user_id=u1_id, name="U1", status="等待", result="", push_log=[])],
            {u1_id: {"run_book": True, "cleanup_error": "残余进程无法关闭"}},
        )
        self.assertEqual(ran2, [u1_id])
        self.assertEqual(mgr2.task_info.cleanup_failure_script_id, sid)
        self.assertTrue(mgr2.task_info.cleanup_failure_script_completed)
        self.assertEqual(mgr2.script_info.status, "完成")

    async def test_external_lease_export_restore_and_no_reboot_on_cleanup_failure(self):
        from app.core.child_session import _ChildSessionManager
        from app.core.desktop_recovery import rebuild_or_reboot
        from app.services.desktop_recovery_store import DesktopRecoveryStore

        mgr = _ChildSessionManager()
        mgr._in_subtask_execution = 1  # Keep lease pending
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            os.chdir(tmp)
            try:
                lease = await mgr.acquire_external_lease(
                    "ext_tool", disconnect_rdp_view=False, timeout_seconds=120.0
                )
                exported = mgr.export_external_leases()
                self.assertEqual(len(exported), 1)
                self.assertEqual(exported[0]["leaseId"], lease.lease_id)
                self.assertIn("expiresAt", exported[0])

                # Restore into a fresh manager (with 1 valid + 1 already-expired record)
                fresh = _ChildSessionManager()
                fresh._in_subtask_execution = 1
                expired_rec = dict(exported[0], leaseId="expired-1", expiresAt=time.time() - 5)
                count = await fresh.restore_external_leases([exported[0], expired_rec])
                self.assertEqual(count, 1)
                self.assertIn(lease.lease_id, fresh._leases)
                self.assertNotIn("expired-1", fresh._leases)
                self.assertFalse(fresh._all_leases_released_event.is_set())

                # Verify allow_reboot=False stops short of PC reboot when 3 rebuilds fail
                store = DesktopRecoveryStore(Path(tmp))
                store.write("control.json", {"phase": "idle", "reboot_used": False})
                store.write("request.json", {"reason": "cleanup fail", "allow_reboot": False})

                fake_cs = SimpleNamespace(
                    wts_get_child_session_id=lambda strict=False: None,
                    _http_call=AsyncMock(return_value={"ok": True}),
                    ensure_connected=AsyncMock(side_effect=RuntimeError("connect fail")),
                )
                paused_reasons = []

                async def fake_pause(s, reason):
                    paused_reasons.append(reason)

                with (
                    patch("app.core.desktop_recovery.guard_ready", new=AsyncMock(return_value=True)),
                    patch("app.core.desktop_recovery.pause_recovery", side_effect=fake_pause),
                    patch("app.core.desktop_recovery.DesktopRecovery.notify", new=AsyncMock()),
                    patch("app.core.desktop_recovery.confirm_desktop_action", new=AsyncMock()) as confirm_mock,
                    patch("app.core.desktop_recovery.asyncio.sleep", new=AsyncMock()),
                ):
                    result = await rebuild_or_reboot(fake_cs, store)
                self.assertIsNone(result)
                confirm_mock.assert_not_called()
                self.assertTrue(any("停止升级整机重启" in r for r in paused_reasons))
            finally:
                os.chdir(old_cwd)

    async def test_post_recovery_idle_wait_yields_to_external_lease_and_waits(self):
        from app.core.child_session import ChildSessionManager
        from app.core.task_manager import Task, TaskInfo

        info = TaskInfo(
            mode="AutoProxy",
            task_id=str(uuid.uuid4()),
            queue_id=None,
            script_id=None,
            user_id=None,
        )
        info.post_recovery_idle_seconds = 0.25
        task = Task(info, [], MagicMock())
        events: list[str] = []

        lease_active = True

        async def fake_wait_external(boundary_label=""):
            nonlocal lease_active
            if lease_active:
                events.append("yielded_external")
                await asyncio.sleep(0.05)
                lease_active = False
                return True
            return False

        with (
            patch.object(ChildSessionManager, "wait_if_external_requested", side_effect=fake_wait_external),
            patch.object(ChildSessionManager, "has_external_lease_requests", side_effect=lambda: lease_active),
        ):
            t0 = time.monotonic()
            await task._wait_post_recovery_idle()
            elapsed = time.monotonic() - t0

        self.assertIn("yielded_external", events)
        self.assertGreaterEqual(elapsed, 0.22)
        self.assertEqual(info.post_recovery_idle_seconds, 0.0)

    async def test_lease_freeze_and_unfreeze_on_handoff(self):
        from app.core.child_session import _ChildSessionManager

        mgr = _ChildSessionManager()
        mgr._in_subtask_execution = 1
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            os.chdir(tmp)
            try:
                lease = await mgr.acquire_external_lease("c1", disconnect_rdp_view=False)
                exported = await mgr.freeze_and_export_external_leases()
                self.assertEqual(len(exported), 1)
                # While frozen for recovery handoff, acquire & release must fail cleanly
                with self.assertRaises(RuntimeError):
                    await mgr.acquire_external_lease("c2", disconnect_rdp_view=False)
                with self.assertRaises(RuntimeError):
                    await mgr.release_external_lease(lease_id=lease.lease_id)
                # After unfreeze (e.g. write rollback), normal release works again
                await mgr.unfreeze_external_leases()
                released = await mgr.release_external_lease(lease_id=lease.lease_id)
                self.assertEqual(released, [lease.lease_id])
            finally:
                os.chdir(old_cwd)

    async def test_recovery_request_rollback_on_tasks_or_request_write_error(self):
        from app.core.child_session import ChildSessionManager
        from app.core.desktop_recovery import _DesktopRecovery
        from app.services.desktop_recovery_store import DesktopRecoveryStore

        rec = _DesktopRecovery()
        tid = str(uuid.uuid4())
        qid = str(uuid.uuid4())
        sid = str(uuid.uuid4())

        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            os.chdir(tmp)
            try:
                store = DesktopRecoveryStore(Path(tmp))
                store.write(
                    "tasks.json",
                    {
                        "tasks": {
                            tid: {
                                "id": qid,
                                "mode": "AutoProxy",
                                "cleanup_restarted_script_ids": [],
                            }
                        }
                    },
                )
                real_write = DesktopRecoveryStore.write

                def fail_on_request(self_store, name, value):
                    if name == "request.json":
                        raise OSError("disk full")
                    return real_write(self_store, name, value)

                with (
                    patch.dict(os.environ, {"AUTO_MAS_EXECUTION_SESSION_ID": "2"}),
                    patch.object(DesktopRecoveryStore, "write", fail_on_request),
                    patch.object(rec, "notify", new=AsyncMock()),
                ):
                    committed = await rec.request(
                        "cleanup fail",
                        allow_reboot=False,
                        cleanup_restarted_overrides={tid: [sid]},
                    )
                self.assertFalse(committed)
                self.assertFalse(rec.frozen)
                self.assertFalse(ChildSessionManager._recovery_handoff_frozen)
                # tasks.json MUST be rolled back so sid is NOT persisted as consumed!
                self.assertEqual(
                    store.tasks()[tid]["cleanup_restarted_script_ids"], []
                )
            finally:
                os.chdir(old_cwd)


class TestItem4LocalGuardAndCors(unittest.TestCase):
    def test_require_local_blocks_external_origin_and_non_loopback_allows_empty_release(self):
        from fastapi import FastAPI
        from fastapi.middleware.cors import CORSMiddleware
        from fastapi.testclient import TestClient

        from app.api.child_session import router as cs_router
        from app.api.dispatch import router as dispatch_router
        from app.core.child_session import ChildSessionManager

        app = FastAPI()
        app.add_middleware(
            CORSMiddleware,
            allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$",
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
        app.include_router(cs_router)
        app.include_router(dispatch_router)

        with (
            patch.object(ChildSessionManager, "release_external_lease", new=AsyncMock(return_value=["l1"])) as rel_mock,
            patch.object(ChildSessionManager, "list_leases", return_value=[]),
        ):
            client = TestClient(app, client=("127.0.0.1", 50000))
            # Native loopback client (no Origin) sending {} MUST succeed and clear all leases
            r_ok = client.post("/api/child-session/release", json={})
            self.assertEqual(r_ok.status_code, 200)
            rel_mock.assert_awaited_once_with(lease_id=None, caller=None)

            # Localhost Origin MUST succeed
            r_local_origin = client.post(
                "/api/child-session/release",
                json={},
                headers={"Origin": "http://127.0.0.1:36163"},
            )
            self.assertEqual(r_local_origin.status_code, 200)
            self.assertEqual(
                r_local_origin.headers.get("access-control-allow-origin"),
                "http://127.0.0.1:36163",
            )

            # External website Origin MUST be blocked with 403 and no CORS allow header
            r_evil = client.post(
                "/api/child-session/release",
                json={},
                headers={"Origin": "https://evil.example.com"},
            )
            self.assertEqual(r_evil.status_code, 403)
            self.assertIsNone(r_evil.headers.get("access-control-allow-origin"))

            # Dispatch endpoint also protected against external website Origin
            r_disp_evil = client.get(
                "/api/dispatch/runtime-snapshot",
                headers={"Origin": "https://evil.example.com"},
            )
            self.assertEqual(r_disp_evil.status_code, 403)

            # Non-loopback client IP MUST be blocked with 403
            remote_client = TestClient(app, client=("192.0.2.1", 50000))
            r_remote = remote_client.post("/api/child-session/release", json={})
            self.assertEqual(r_remote.status_code, 403)


class TestBridgeExitBackendSelfExit(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_exit_stops_tasks_preserves_recovery_and_sets_should_exit(self):
        import app.core.desktop_runtime as dr
        from app.core.config import Config
        from app.core.desktop_recovery import DesktopRecovery
        from app.core.task_manager import TaskManager
        from app.core.ws import MainConnection
        from app.services.desktop_recovery_store import DesktopRecoveryStore

        events: list[str] = []
        fake_server = SimpleNamespace(should_exit=False)

        async def fake_request(reason: str, **kwargs):
            events.append(f"request:{reason}")
            DesktopRecovery.frozen = True
            return True

        async def fake_stop_task(tid: str):
            events.append(f"stop_task:{tid}")

        async def fake_ws_shutdown():
            events.append("ws_shutdown")

        with tempfile.TemporaryDirectory() as tmp:
            clean_marker = Path(tmp) / "closed-marker"
            store = DesktopRecoveryStore(Path(tmp))
            with (
                patch.dict(
                    os.environ,
                    {
                        "AUTO_MAS_EXECUTION_SESSION_ID": "3",
                        dr.PARENT_PID_ENV: "999999",
                        dr.PARENT_TIME_ENV: "1000.0",
                        dr.CLEAN_EXIT_ENV: str(clean_marker),
                    },
                ),
                patch.object(dr.psutil, "Process", side_effect=dr.psutil.NoSuchProcess(999999)),
                patch.object(type(DesktopRecovery), "store", new_callable=unittest.mock.PropertyMock, return_value=store),
                patch.object(DesktopRecovery, "frozen", False),
                patch.object(DesktopRecovery, "request", side_effect=fake_request),
                patch.object(TaskManager, "stop_task", side_effect=fake_stop_task),
                patch.object(MainConnection, "begin_shutdown", side_effect=fake_ws_shutdown),
                patch.object(Config, "server", fake_server),
            ):
                await dr.watch_execution_session()

            self.assertEqual(
                events,
                ["request:主桌面启动桥接已退出", "stop_task:ALL", "ws_shutdown"],
            )
            self.assertTrue(fake_server.should_exit)
            self.assertTrue(dr.is_bridge_exit_closing())
            self.assertFalse(dr.is_bridge_exit_force_needed())
            self.assertIsNotNone(dr.get_bridge_exit_stop_task())
            self.assertFalse(clean_marker.exists())

    async def test_frozen_recovery_keeps_watching_bridge_and_exits_if_bridge_dies(self):
        import app.core.desktop_runtime as dr
        from app.core.config import Config
        from app.core.desktop_recovery import DesktopRecovery
        from app.core.task_manager import TaskManager
        from app.core.ws import MainConnection
        from app.services.desktop_recovery_store import DesktopRecoveryStore

        events: list[str] = []
        fake_server = SimpleNamespace(should_exit=False)
        checks = {"n": 0}

        def fake_bridge_status(_pid, _time):
            checks["n"] += 1
            return "exited" if checks["n"] >= 2 else "alive"

        async def fake_request(reason: str, **kwargs):
            events.append(f"request:{reason}")
            return False

        async def fake_stop_task(tid: str):
            events.append(f"stop_task:{tid}")

        async def fake_ws_shutdown():
            events.append("ws_shutdown")

        with tempfile.TemporaryDirectory() as tmp:
            store = DesktopRecoveryStore(Path(tmp))
            store.write("request.json", {"reason": "原故障", "allow_reboot": False})
            with (
                patch.dict(
                    os.environ,
                    {
                        "AUTO_MAS_EXECUTION_SESSION_ID": "3",
                        dr.PARENT_PID_ENV: "12345",
                        dr.PARENT_TIME_ENV: "1000.0",
                    },
                ),
                patch.object(dr, "_check_bridge_status", side_effect=fake_bridge_status),
                patch.object(dr.asyncio, "sleep", new=AsyncMock()),
                patch.object(type(DesktopRecovery), "store", new_callable=unittest.mock.PropertyMock, return_value=store),
                patch.object(DesktopRecovery, "frozen", True),
                patch.object(DesktopRecovery, "request", side_effect=fake_request),
                patch.object(TaskManager, "stop_task", side_effect=fake_stop_task),
                patch.object(MainConnection, "begin_shutdown", side_effect=fake_ws_shutdown),
                patch.object(Config, "server", fake_server),
            ):
                await dr.watch_execution_session()

            self.assertEqual(checks["n"], 2)
            # Already frozen -> should NOT overwrite request.json or call request() again
            self.assertEqual(events, ["stop_task:ALL", "ws_shutdown"])
            self.assertTrue(fake_server.should_exit)
            self.assertEqual(store.read("request.json")["reason"], "原故障")

    async def test_access_denied_is_unknown_and_disk_failure_freezes_before_stop(self):
        import app.core.desktop_runtime as dr
        from app.core.config import Config
        from app.core.desktop_recovery import DesktopRecovery
        from app.core.task_manager import TaskManager
        from app.core.ws import MainConnection
        from app.services.desktop_recovery_store import DesktopRecoveryStore

        # 1. AccessDenied MUST return "unknown", never "exited"
        with patch.object(dr.psutil, "Process", side_effect=dr.psutil.AccessDenied(123)):
            self.assertEqual(dr._check_bridge_status(123, 1000.0), "unknown")

        # 2. If request() fails all 3 attempts (e.g. request.json write error),
        #    watcher MUST freeze DesktopRecovery BEFORE stopping tasks, and set timed_out flag on stop timeout
        frozen_when_stopped = []
        request_calls = {"n": 0}
        fake_server = SimpleNamespace(should_exit=False)

        async def failing_request(reason: str, **kwargs):
            request_calls["n"] += 1
            return False  # Not frozen

        async def timeout_stop_task(tid: str):
            frozen_when_stopped.append((DesktopRecovery.frozen, Config.power_sign))
            await asyncio.Event().wait()

        with tempfile.TemporaryDirectory() as tmp:
            store = DesktopRecoveryStore(Path(tmp))
            real_await_existing = dr._await_existing_task_bounded

            async def fast_existing(task, timeout: float) -> bool:
                return await real_await_existing(task, timeout=0.05)

            with (
                patch.dict(
                    os.environ,
                    {
                        "AUTO_MAS_EXECUTION_SESSION_ID": "3",
                        dr.PARENT_PID_ENV: "12345",
                        dr.PARENT_TIME_ENV: "1000.0",
                    },
                ),
                patch.object(dr, "_check_bridge_status", return_value="exited"),
                patch.object(dr, "_await_existing_task_bounded", side_effect=fast_existing),
                patch.object(dr.asyncio, "sleep", new=AsyncMock()),
                patch.object(type(DesktopRecovery), "store", new_callable=unittest.mock.PropertyMock, return_value=store),
                patch.object(DesktopRecovery, "frozen", False),
                patch.object(DesktopRecovery, "request", side_effect=failing_request),
                patch.object(TaskManager, "stop_task", side_effect=timeout_stop_task),
                patch.object(MainConnection, "begin_shutdown", new=AsyncMock()),
                patch.object(Config, "server", fake_server),
            ):
                await dr.watch_execution_session()

            self.assertEqual(request_calls["n"], 3)
            self.assertEqual(frozen_when_stopped, [(True, "NoAction")])
            self.assertTrue(dr.is_bridge_exit_closing())
            self.assertTrue(dr.is_bridge_exit_force_needed())
            self.assertTrue(fake_server.should_exit)

    async def test_bounded_wait_nonpositive_time_and_allow_reboot_preservation(self):
        import app.core.desktop_runtime as dr
        from app.core.desktop_recovery import _DesktopRecovery
        from app.services.desktop_recovery_store import DesktopRecoveryStore

        # 1. _await_bounded returns False immediately even if coroutine ignores cancellation!
        release = asyncio.Event()

        async def cancel_resistant():
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()

        t0 = time.monotonic()
        done = await dr._await_bounded(cancel_resistant(), timeout=0.05)
        elapsed = time.monotonic() - t0
        self.assertFalse(done)
        self.assertLess(elapsed, 0.5)
        release.set()

        # 2. DesktopRecovery.request() preserves existing allow_reboot=False atomically
        rec = _DesktopRecovery()
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            os.chdir(tmp)
            try:
                store = DesktopRecoveryStore(Path(tmp))
                store.write("request.json", {"reason": "cleanup", "allow_reboot": False})
                with (
                    patch.dict(os.environ, {"AUTO_MAS_EXECUTION_SESSION_ID": "3"}),
                    patch.object(rec, "notify", new=AsyncMock()),
                    patch("app.runtime_tasks.RuntimeTasks.spawn"),
                ):
                    committed = await rec.request("主桌面已请求恢复执行环境")
                self.assertTrue(committed)
                self.assertFalse(store.read("request.json")["allow_reboot"])
            finally:
                os.chdir(old_cwd)

        # 3. Non-positive PARENT_TIME_ENV ("0" / "-1") is skipped, not treated as exited
        from app.core.child_session import ChildSessionManager
        from app.core.desktop_recovery import DesktopRecovery

        for bad_time in ("0", "-1"):
            with tempfile.TemporaryDirectory() as tmp:
                store = DesktopRecoveryStore(Path(tmp))
                calls = {"status": 0}

                async def fake_status(path, timeout=2):
                    calls["status"] += 1
                    return {"childSessionId": 3}

                async def stop_after_one_loop(_sec):
                    raise asyncio.CancelledError()

                with (
                    patch.dict(
                        os.environ,
                        {
                            "AUTO_MAS_EXECUTION_SESSION_ID": "3",
                            dr.PARENT_PID_ENV: str(os.getpid()),
                            dr.PARENT_TIME_ENV: bad_time,
                        },
                    ),
                    patch.object(type(DesktopRecovery), "store", new_callable=unittest.mock.PropertyMock, return_value=store),
                    patch.object(DesktopRecovery, "frozen", False),
                    patch.object(DesktopRecovery, "request", new=AsyncMock()) as req_mock,
                    patch.object(ChildSessionManager, "maintain_external_leases", new=AsyncMock()),
                    patch.object(ChildSessionManager, "_http_call", side_effect=fake_status),
                    patch.object(dr.asyncio, "sleep", side_effect=stop_after_one_loop),
                ):
                    with self.assertRaises(asyncio.CancelledError):
                        await dr.watch_execution_session()
                req_mock.assert_not_awaited()
                self.assertEqual(calls["status"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
