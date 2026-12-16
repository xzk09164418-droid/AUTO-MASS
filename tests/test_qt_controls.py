"""在临时实例中检查自动选端口、用户手动覆盖和桌面冲突倒计时。"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from automas_qt import backend
from automas_qt.client import ClientController
from automas_qt.desktop_prompt import DesktopPrompt
from qt_fixture import application
from runtime_fixture import sandbox


class TestPortChanges(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = application()

    def setUp(self):
        self.root = sandbox()
        self.file = self.root / "config" / "HostInstance.json"
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.settings = {
            "backendPort": 48001,
            "frontendPort": 48002,
            "instanceId": "demo",
            "loopbackOnly": True,
        }
        self.file.write_text(json.dumps(self.settings), encoding="utf8")
        self.enterContext(patch.object(backend, "ROOT_DIR", self.root))
        self.enterContext(patch.object(backend, "backend_port", return_value=48001))
        self.enterContext(patch.object(backend, "instance_id", return_value="demo"))
        self.running = self.enterContext(
            patch.object(backend, "instance_process_running", return_value=False)
        )
        self.choose = self.enterContext(
            patch.object(backend, "available_tcp_port", return_value=48004)
        )
        self.service = backend.BackendSupervisor()
        self.addCleanup(self.service.deleteLater)

    def test_confirmed_conflict_updates_backend_port_only(self):
        self.assertTrue(self.service._switch_port(48003))
        self.choose.assert_called_once_with({48001, 48002, 48003}, host="127.0.0.1")
        self.assertEqual(self.service.port, 48004)
        self.assertEqual(
            json.loads(self.file.read_bytes()), {**self.settings, "backendPort": 48004}
        )

    def test_active_instance_and_invalid_values_keep_the_old_port(self):
        self.running.return_value = True
        self.assertFalse(self.service._switch_port(48003))
        self.choose.assert_not_called()
        for port in (0, 1023, 65536):
            self.assertTrue(self.service.savePorts(port))
        self.assertEqual(json.loads(self.file.read_bytes()), self.settings)
        self.file.write_text("{", encoding="utf-8")
        self.assertTrue(self.service.savePorts(48004))
        self.assertEqual(self.file.read_bytes(), b"{")

    def test_manual_port_saved_while_probing_wins_on_next_start(self):
        def manual_save(*args, **kwargs):
            self.assertEqual(self.service.savePorts(48005), "")
            return 48004

        self.choose.side_effect = manual_save
        self.assertTrue(self.service._switch_port(48003))
        self.assertEqual(self.service.port, 48004)
        self.assertEqual(json.loads(self.file.read_bytes())["backendPort"], 48005)


class TestDesktopPrompt(unittest.TestCase):
    def setUp(self):
        self.app = application()
        self.prompt = DesktopPrompt(sandbox(), self.app)
        self.addCleanup(self.prompt.deleteLater)
        self.addCleanup(self.prompt.clear)
        self.release = self.enterContext(patch.object(self.prompt, "_request"))
        self.prompt.observe((7, 10))

    def test_timer_starts_on_presentation_and_timeout_submits_only_once(self):
        with patch("automas_qt.desktop_prompt.time") as timer:
            timer.monotonic.return_value = 500
            self.prompt._tick()
            self.assertEqual(self.prompt.seconds, 120)
            self.prompt.presented()
            timer.monotonic.return_value = 619
            self.prompt.presented()
            self.prompt._tick()
            self.assertEqual(self.prompt.seconds, 1)
            self.release.assert_not_called()
            timer.monotonic.return_value = 620
            self.prompt._tick()
            self.prompt._tick()
            self.assertEqual(self.prompt.mode, "auto")
            self.release.assert_called_once()

    def test_manual_choice_survives_close_and_new_session_gets_a_new_prompt(self):
        self.prompt.presented()
        self.prompt.answer(False)
        self.prompt.observe((7, 10))
        self.close_frontend()
        self.assertEqual(self.prompt.mode, "manual")
        self.release.assert_not_called()
        self.prompt.observe((7, 11))
        self.assertEqual(self.prompt.mode, "ask")
        self.assertEqual(self.prompt.seconds, 120)

    def close_frontend(self):
        client = SimpleNamespace(
            busy=False,
            _release_action="",
            window=object(),
            _prepare_release=Mock(),
            backend=SimpleNamespace(desktopPrompt=self.prompt),
        )
        ClientController.release_frontend(client)
        client._prepare_release.assert_called_once_with("frontend")

    def test_close_accepts_visible_prompt_without_real_logout(self):
        self.prompt.presented()
        self.close_frontend()
        self.assertEqual(self.prompt.mode, "auto")
        self.release.assert_called_once()
