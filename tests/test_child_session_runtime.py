"""用临时程序和虚构的宿主回执验证分身登录、让渡和关闭时序。"""

import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@unittest.skipUnless(os.name == "nt", "需要 Windows 分身宿主")
class TestDesktopLifetime(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app.core.child_session import _ChildSessionManager
        from app.utils.platform.windows.session import EXECUTION_SESSION_ENV

        class EnabledManager(_ChildSessionManager):
            enabled = True

        self.session_env = EXECUTION_SESSION_ENV
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(self.session_env, None)
        self.manager = EnabledManager()
        self.request = Mock()
        self.manager._http_call_sync = self.request

    async def test_grace_is_bounded_and_only_for_disconnecting_operations(self):
        for ms, grace in [(12000, 12), (40000, 40), (0, 0), (-1, 0), (40001, 0), (True, 0), ("1", 0)]:
            with self.subTest(ms=ms):
                self.manager._desktop_wait_until = 0
                self.request.return_value = {"desktopWaitMs": ms}
                await self.manager._http_call("/status")
                for path in ("/disconnect", "/logoff", "/window", "/connect", "/status"):
                    await self.manager._http_call(path, method="POST", timeout=5)
                    timeout = self.request.call_args.args[-1]
                    extra = grace if path in ("/disconnect", "/logoff") else 0
                    self.assertAlmostEqual(timeout, 5 + extra, delta=0.5)

    async def test_shutdown_uses_remaining_grace_even_if_receipt_is_lost(self):
        class Host:
            returncode = None
            terminate = Mock()

            async def wait(self):
                self.returncode = 0
                return 0

        for pending, reply, expected in [
            (0, {"ok": True}, 3),
            (0, {"ok": True, "desktopWaitMs": 32000}, 35),
            (32000, {"ok": True, "desktopWaitMs": 0}, 3),
            (32000, None, 35),
            (32000, OSError("lost receipt"), 35),
        ]:
            with self.subTest(pending=pending, reply=reply):
                host = self.manager._host_process = Host()
                self.request.side_effect = [{"desktopWaitMs": pending}, reply]
                await self.manager._http_call("/status")
                with patch("app.core.child_session.asyncio.wait_for", wraps=asyncio.wait_for) as wait:
                    await self.manager.stop()
                wait.assert_awaited_once()
                self.assertAlmostEqual(wait.await_args.kwargs["timeout"], expected, delta=0.5)
                host.terminate.assert_not_called()
                self.assertIsNone(self.manager._host_process)
                self.assertEqual(self.manager._desktop_wait_until, 0)

    async def test_backend_cannot_stop_its_own_session(self):
        host = self.manager._host_process = Mock()
        with patch.dict(os.environ, {self.session_env: "12"}):
            await self.manager.stop()
        self.request.assert_not_called()
        host.terminate.assert_not_called()
        self.assertIs(self.manager._host_process, host)


@unittest.skipUnless(os.name == "nt", "需要 .NET Framework 编译器")
class TestHostCoordination(unittest.TestCase):
    def test_reentrant_login_and_early_disconnect(self):
        csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        if not csc.is_file():
            self.skipTest("未安装 x64 .NET Framework 编译器")
        host = ROOT / "res/ChildSessionHost"
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / "ChildSessionRuntimeTests.exe"
            subprocess.run(
                [
                    str(csc), "/nologo", "/codepage:65001", "/platform:x64",
                    f"/out:{exe}", str(host / "ChildSessionConnectionAttempt.cs"),
                    str(host / "ChildSessionDesktop.cs"), str(ROOT / "tests/ChildSessionRuntimeTests.cs"),
                ],
                cwd=temp, check=True, timeout=30,
            )
            subprocess.run([str(exe)], cwd=temp, check=True, timeout=20)


if __name__ == "__main__":
    unittest.main()
