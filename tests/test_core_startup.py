"""用模拟的计划任务验证开启和关闭自启只影响对应安装。"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

from runtime_fixture import sandbox


class TestStartupOwnership(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app.services.platform.windows.startup import (
            ProcessRunner,
            WindowsStartupManager,
        )

        self.path = sandbox() / "AUTO-MAS.exe"
        self.startup = WindowsStartupManager()
        self.run_process = self.enterContext(
            patch.object(ProcessRunner, "run_process", new_callable=AsyncMock)
        )

    async def test_first_launch_leaves_another_installation_alone(self):
        for command in (
            str(self.path.parent / "other/AUTO-MAS.exe"),
            "unrelated.exe",
            "",
            "bad <",
        ):
            with self.subTest(command=command):
                self.run_process.reset_mock()
                xml = f"<Task><Actions><Exec><Command>{command}</Command></Exec></Actions></Task>"
                self.run_process.return_value = SimpleNamespace(
                    returncode=0, stdout=xml
                )
                await self.startup.set_enabled(False)
                self.assertEqual(self.run_process.await_count, 1)
                self.assertIn("/query", self.run_process.await_args.args)

    async def test_current_installation_can_disable_its_own_startup(self):
        from html import escape

        xml = f"""<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
        <Actions><Exec><Command>"{escape(str(self.path))}"</Command></Exec></Actions></Task>"""
        self.run_process.return_value = SimpleNamespace(returncode=0, stdout=xml)
        await self.startup.set_enabled(False)
        self.assertEqual(self.run_process.await_count, 2)
        self.assertIn("/delete", self.run_process.await_args.args)

    async def test_program_path_with_ampersand_can_be_registered(self):
        directory = self.path.parent / "游戏 & 任务"

        async def inspect(*args):
            self.assertIn("/create", args)
            xml = Path(args[args.index("/xml") + 1])
            task = ElementTree.fromstring(xml.read_text(encoding="utf-16"))
            self.assertEqual(
                task.findtext(".//{*}Command"), str(directory / "AUTO-MAS.exe")
            )
            self.assertEqual(task.findtext(".//{*}Arguments"), "--auto-start")
            return SimpleNamespace(returncode=0)

        self.run_process.side_effect = inspect
        with (
            patch.object(Path, "cwd", return_value=directory),
            patch("getpass.getuser", return_value="Test & Demo"),
        ):
            await self.startup.set_enabled(True)
        self.run_process.assert_awaited_once()
