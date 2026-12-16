"""经用户操作入口驱动真实队列、轮次选择、去重及停止。"""

import unittest
from unittest.mock import AsyncMock, patch

from queue_fixture import simulated_queue
from runtime_fixture import add_queue, add_script, add_user, local_api, submit


class TestDispatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = cls.enterClassContext(local_api())

    def setUp(self):
        self.a, self.b, self.c = [
            add_script(self.api, name) for name in ("第一项", "第二项", "第三项")
        ]
        for sid in (self.a, self.b, self.c):
            self.addCleanup(submit, self.api, "scripts/delete", scriptId=sid)
        self.ua = add_user(self.api, self.a, "用户甲")
        self.ub = add_user(self.api, self.b, "用户乙")
        self.uc = add_user(self.api, self.c, "用户丙")
        self.queue = add_queue(self.api, "每日队列", [self.a, self.b, self.c])
        self.addCleanup(submit, self.api, "queue/delete", queueId=self.queue)
        self.run_queue = self.enterContext(simulated_queue(self.api))

    def tasks(self):
        return self.api.get("/api/dispatch/runtime-snapshot?includeLogs=false").json()[
            "tasks"
        ]

    def test_selected_accounts_order_status_and_duplicate_start(self):
        extra = add_user(self.api, self.b, "用户丁")
        run = self.run_queue
        tid = run.start(self.queue, queueUserIds={self.b: [extra], self.c: []})
        (current,) = self.tasks()
        self.assertEqual(current["taskId"], tid)
        self.assertEqual(
            [item["status"] for item in current["task_info"]], ["运行", "等待", "等待"]
        )
        self.assertEqual(current["task_info"][0]["userList"][0]["status"], "运行")
        repeated = self.api.post(
            "/api/dispatch/start", json={"taskId": self.queue, "mode": "AutoProxy"}
        ).json()
        self.assertIn("已在运行", repeated["message"])
        self.assertEqual(len(self.tasks()), 1)
        locked = self.api.post(
            "/api/scripts/update",
            json={"scriptId": self.a, "data": {"Info": {"Name": "不可写"}}},
        )
        self.assertIn("正在运行", locked.json()["message"])
        result = run.finish()
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(run.users, [(self.a, self.ua), (self.b, extra)])
        self.assertIn("用户丁", result["detail"])
        self.assertNotIn("用户乙", result["detail"])
        self.assertEqual(self.tasks(), [])
        submit(
            self.api,
            "scripts/update",
            scriptId=self.a,
            data={"Info": {"Name": "已解锁"}},
        )

    def test_resume_skips_earlier_scripts_and_remembers_final_status(self):
        run = self.run_queue
        run.start(self.queue, resumeFromScriptId=self.b)
        self.assertEqual(self.tasks()[0]["task_info"][0]["status"], "跳过")
        result = run.finish()
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(run.users, [(self.b, self.ub), (self.c, self.uc)])
        self.assertEqual(run.status()["queueId"], self.queue)
        self.assertEqual(run.status()["status"], "success")

    def test_stop_prevents_later_items_and_releases_configuration(self):
        run = self.run_queue
        tid = run.start(self.queue)
        submit(self.api, "dispatch/stop", taskId=tid)
        self.assertEqual(run.finish()["status"], "cancelled")
        self.assertEqual(run.users, [(self.a, self.ua)])
        self.assertFalse(self.tasks())
        submit(
            self.api,
            "scripts/update",
            scriptId=self.a,
            data={"Info": {"Name": "取消后可编辑"}},
        )

    def test_invalid_user_scope_never_runs_a_different_account(self):
        response = self.api.post(
            "/api/dispatch/start",
            json={
                "mode": "AutoProxy",
                "taskId": self.queue,
                "queueUserIds": {self.b: [self.ua]},
            },
        ).json()
        self.assertEqual(response["status"], "error")
        self.assertFalse(self.tasks())
        self.assertFalse(self.run_queue.users)

    def test_completion_action_can_be_reset_without_system_calls(self):
        from app.services import System

        with patch.object(
            System, "cancel_pending_power_task", new_callable=AsyncMock
        ) as cancel:
            for signal in ("Sleep", "NoAction"):
                submit(self.api, "dispatch/set/power", signal=signal)
                self.assertEqual(
                    submit(self.api, "dispatch/get/power")["signal"], signal
                )
            self.assertEqual(cancel.await_count, 2)
        System.start_power_task.assert_not_awaited()
