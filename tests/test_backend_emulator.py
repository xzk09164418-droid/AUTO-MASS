"""复现已登记安装路径、未选实例时的任务通知。只启动模拟设备。"""

import asyncio
import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from runtime_fixture import add_script, local_api, sandbox, submit


class TestEmulatorBinding(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = sandbox()
        cls.api = cls.enterClassContext(local_api())

    def setUp(self):
        from app.core import Config, EmulatorManager
        from app.core.task_manager import (
            TaskInfo,
            _ManagerBuildContext,
            _ScriptTaskReservations,
        )
        from app.models.emulator import DeviceBase
        from app.models.task import ScriptItem
        from app.task.general.manager import GeneralManager

        self.emulators = set()
        self.addCleanup(self.remove_emulators)
        self.eid = self.emulator()
        self.sid = add_script(self.api, "单实例脚本")
        self.addCleanup(submit, self.api, "scripts/delete", scriptId=self.sid)
        self.edit(Enabled=True, Type="Emulator", EmulatorId=self.eid)
        self.uid = uuid.UUID(self.sid)
        self.config = Config.ScriptConfig[self.uid]
        self.info = TaskInfo("AutoProxy", str(uuid.uuid4()), None, self.sid, None)
        self.item = ScriptItem(self.sid, "单实例脚本", "等待")
        self.info.script_list = [self.item]
        self.locks = _ScriptTaskReservations()
        self.assertTrue(self.locks.try_acquire(self.uid, self.info.task_id))
        context = _ManagerBuildContext(
            self.uid, self.info.task_id, (), None, self.locks
        )
        self.manager = GeneralManager(
            self.item, reserve_emulator=context.reserve_emulator
        )
        self.device = MagicMock(spec=DeviceBase)
        self.device.list_devices.return_value = {"0": "默认实例"}
        self.provider = self.enterContext(
            patch.object(
                EmulatorManager, "get_emulator_instance", return_value=self.device
            )
        )

    def remove_emulators(self):
        for eid in self.emulators:
            submit(self.api, "emulator/delete", emulatorId=eid)

    def emulator(self, kind="mumu"):
        eid = submit(self.api, "emulator/add")["emulatorId"]
        self.emulators.add(eid)
        submit(
            self.api, "emulator/update", emulatorId=eid, data={"Info": {"Type": kind}}
        )
        return eid

    def edit(self, **game):
        submit(self.api, "scripts/update", scriptId=self.sid, data={"Game": game})

    def reread(self):
        live = submit(self.api, "scripts/get", includeUsers=False)["data"][self.sid][
            "Game"
        ]
        disk = json.loads((self.root / "config/ScriptConfig.json").read_bytes())[
            self.sid
        ]["Game"]
        self.assertEqual(live, disk)
        return live

    def check(self):
        return self.api.portal.call(self.manager.check)

    def test_default_zero_opens_and_closes_the_same_device_and_persists(self):
        from app.task.general.AutoProxy import AutoProxyTask

        before = self.reread()
        self.assertEqual(before["EmulatorIndex"], "-")
        self.assertEqual(self.check(), "Pass")
        self.provider.assert_awaited_once_with(self.eid, apply_settings=False)
        self.assertEqual(self.reread(), {**before, "EmulatorIndex": "0"})

        async def exercise():
            try:
                await self.manager.prepare()
                proxy = SimpleNamespace(
                    script_info=self.item,
                    script_config=self.manager.script_config,
                    game_manager=self.manager.emulator_manager,
                    script_exe_path=self.root / "fake-script.exe",
                )
                with patch("app.task.general.AutoProxy.System") as system:
                    system.kill_process = AsyncMock()
                    await AutoProxyTask._launch_game(proxy)
                    await AutoProxyTask._legacy_cleanup(proxy)
            finally:
                await self.config.unlock()

        self.api.portal.call(exercise)
        self.device.open.assert_awaited_once_with("0")
        self.device.close.assert_awaited_once_with("0")
        self.assertEqual(self.check(), "Pass")
        self.device.list_devices.assert_awaited_once()

    def test_single_nonzero_and_numeric_zero_match_picker(self):
        for index in ("7", 0):
            with self.subTest(index=index):
                self.edit(EmulatorIndex="")
                self.device.list_devices.return_value = {index: "演示实例"}
                options = submit(
                    self.api, "info/combox/emulator/devices", emulatorId=self.eid
                )
                self.assertEqual(options["data"][-1]["value"], str(index))
                self.assertEqual(self.check(), "Pass")
                self.assertEqual(self.reread()["EmulatorIndex"], str(index))

    def test_multiple_instances_send_actionable_notice_then_manual_choice_wins(self):
        from app.core.ws import Publisher

        self.device.list_devices.return_value = {"0": "主实例", "1": "副实例"}
        with patch.object(Publisher, "send", new_callable=AsyncMock) as send:
            self.api.portal.call(self.manager.main_task)
            message = send.await_args.kwargs["data"].message
            self.assertIn("多个", message)
            self.assertIn("选择实例", message)
        self.assertEqual(self.reread()["EmulatorIndex"], "-")
        self.device.open.assert_not_awaited()
        self.device.close.assert_not_awaited()
        self.edit(EmulatorIndex="1")
        self.assertEqual(self.check(), "Pass")
        self.device.list_devices.assert_awaited_once()

    def test_absent_failed_or_malformed_scan_never_assumes_zero(self):
        for result, reason in (
            ({}, "未找到"),
            ({"-": "未选择"}, "无法识别"),
            (TimeoutError(), "无法读取"),
            (OSError("模拟失败"), "无法读取"),
        ):
            with self.subTest(reason=reason):
                self.device.list_devices.side_effect = [result]
                self.assertIn(reason, self.check())
                self.assertEqual(self.reread()["EmulatorIndex"], "-")
        self.device.open.assert_not_awaited()

    def test_edit_during_scan_cannot_be_overwritten(self):
        async def select_another():
            await self.config.set("Game", "EmulatorIndex", "4")
            return {"0": "旧结果"}

        self.device.list_devices.side_effect = select_another
        self.assertIn("已更改", self.check())
        self.assertEqual(self.reread()["EmulatorIndex"], "4")
        self.assertEqual(self.check(), "Pass")
        self.device.list_devices.assert_awaited_once()

    def test_cancelled_scan_does_not_launch_or_persist(self):
        async def cancel():
            entered = asyncio.Event()

            async def blocked():
                entered.set()
                await asyncio.Event().wait()

            self.device.list_devices.side_effect = blocked
            job = asyncio.create_task(self.manager.check())
            await asyncio.wait_for(entered.wait(), timeout=2)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job

        self.api.portal.call(cancel)
        self.assertEqual(self.reread()["EmulatorIndex"], "-")
        self.device.open.assert_not_awaited()

    def test_inferred_and_explicit_numbers_share_one_reservation(self):
        uid = uuid.uuid4()
        key = self.eid + ":0"
        self.assertTrue(self.locks.try_acquire(uid, "other", emulator_key=key))
        self.assertIn("其他任务", self.check())
        self.assertEqual(self.reread()["EmulatorIndex"], "-")
        self.assertTrue(self.locks.release(uid, "other"))
        self.assertEqual(self.check(), "Pass")
        self.assertFalse(self.locks.try_acquire(uid, "other", emulator_key=key))
        self.assertTrue(
            self.locks.try_acquire(uid, "other", emulator_key=self.eid + ":1")
        )
        self.assertTrue(self.locks.release(self.uid, self.info.task_id))
        self.assertTrue(self.locks.try_acquire(uid, "other", emulator_key=key))

    def test_disabled_or_explicit_configuration_never_scans(self):
        self.edit(Enabled=False)
        self.assertEqual(self.check(), "Pass")
        self.edit(Enabled=True, EmulatorIndex="0")
        self.assertEqual(self.check(), "Pass")
        self.edit(EmulatorId="-")
        self.assertIn("选择模拟器", self.check())
        self.edit(EmulatorId=self.emulator("general"))
        self.assertIn("填写", self.check())
        self.edit(EmulatorIndex="--sample|local")
        self.assertEqual(self.check(), "Pass")
        self.provider.assert_not_awaited()

    def test_switch_and_delete_do_not_reuse_the_old_installation_index(self):
        self.edit(EmulatorIndex="9")
        new = self.emulator("ldplayer")
        self.edit(EmulatorId=new)
        self.assertEqual(self.reread()["EmulatorIndex"], "-")
        self.assertEqual(self.check(), "Pass")
        self.assertEqual(self.reread()["EmulatorIndex"], "0")
        self.edit(EmulatorId=self.eid, EmulatorIndex="2")
        self.assertEqual(self.reread()["EmulatorIndex"], "2")
        self.edit(Type="Client")
        submit(self.api, "emulator/delete", emulatorId=self.eid)
        self.emulators.remove(self.eid)
        game = self.reread()
        self.assertEqual((game["EmulatorId"], game["EmulatorIndex"]), ("-", "-"))
