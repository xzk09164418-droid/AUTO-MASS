"""从用户能读回的结果验证 FastAPI 路由、配置和文件，不启动真实系统服务。"""

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from runtime_fixture import add_queue, add_script, add_user, local_api, sandbox, submit


class TestApplicationWorkflows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = sandbox()
        cls.api = cls.enterClassContext(local_api())

    def post(self, path, **payload):
        return submit(self.api, path, **payload)

    def script(self, name):
        uid = add_script(self.api, name)
        self.addCleanup(self.post, "scripts/delete", scriptId=uid)
        return uid

    def queue(self, name, scripts=()):
        uid = add_queue(self.api, name, scripts)
        self.addCleanup(self.post, "queue/delete", queueId=uid)
        return uid

    def test_home_dropdown_tracks_script_queue_and_user_renames(self):
        script = self.script("演示托管")
        account = add_user(self.api, script, "演示用户")
        queue = self.queue("演示队列", [script])
        choices = {
            row["value"]: row["label"] for row in self.post("info/combox/task")["data"]
        }
        self.assertIn("演示队列", choices[queue])
        self.assertIn("演示托管", choices[script])
        self.post(
            "scripts/user/update",
            scriptId=script,
            userId=account,
            data={"Info": {"Name": "新名称"}},
        )
        users = self.post("scripts/get", includeUsers=True)["users"][script]
        self.assertEqual(users["data"][account]["Info"]["Name"], "新名称")
        self.assertNotIn("演示用户", json.dumps(users, ensure_ascii=False))

    def test_script_copy_keeps_settings_and_edits_are_independent(self):
        script = self.script("原项目")
        self.post("scripts/update", scriptId=script, data={"Run": {"RunTimesLimit": 5}})
        duplicate = self.post("scripts/add", type="General", scriptId=script)[
            "scriptId"
        ]
        self.addCleanup(self.post, "scripts/delete", scriptId=duplicate)
        self.assertNotEqual(duplicate, script)
        self.post("scripts/update", scriptId=duplicate, data={"Info": {"Name": "副本"}})
        self.post("scripts/order", indexList=[duplicate, script])
        fresh = self.post("scripts/get")
        self.assertEqual([v["uid"] for v in fresh["index"]], [duplicate, script])
        self.assertEqual(fresh["data"][duplicate]["Run"]["RunTimesLimit"], 5)
        self.assertEqual(fresh["data"][script]["Info"]["Name"], "原项目")
        self.assertEqual(fresh["data"][duplicate]["Info"]["Name"], "副本")

    def test_reorder_disable_and_remove_users(self):
        script = self.script("多用户")
        a, b = (add_user(self.api, script, name) for name in ("甲", "乙"))
        self.post("scripts/user/order", scriptId=script, indexList=[b, a])
        self.post(
            "scripts/user/update",
            scriptId=script,
            userId=b,
            data={"Info": {"Status": False}},
        )
        saved = self.post("scripts/user/get", scriptId=script)
        self.assertEqual([u["uid"] for u in saved["index"]], [b, a])
        self.assertFalse(saved["data"][b]["Info"]["Status"])
        self.assertTrue(saved["data"][a]["Info"]["Status"])
        self.post("scripts/user/delete", scriptId=script, userId=b)
        self.assertEqual(
            list(self.post("scripts/user/get", scriptId=script)["data"]), [a]
        )

    def test_queue_reorder_and_script_deletion_remove_only_dependent_items(self):
        a = add_script(self.api, "待删除项目")
        b = self.script("保留项目")
        q = self.queue("测试编排", [a, b, a])
        rows = self.post("queue/item/get", queueId=q)
        order = [e["uid"] for e in rows["index"]]
        self.post(
            "queue/item/order", queueId=q, indexList=[order[1], order[2], order[0]]
        )
        saved = self.post("queue/item/get", queueId=q)
        self.assertEqual(
            [e["uid"] for e in saved["index"]], [order[1], order[2], order[0]]
        )
        self.post("scripts/delete", scriptId=a)
        remaining = self.post("queue/item/get", queueId=q)
        self.assertEqual(list(remaining["data"]), [order[1]])
        self.assertEqual(remaining["data"][order[1]]["Info"]["ScriptId"], b)
        self.post("queue/item/delete", queueId=q, queueItemId=order[1])
        self.assertFalse(self.post("queue/item/get", queueId=q)["index"])

    def test_queue_schedule_round_trip_and_deletion(self):
        q = self.queue("仅周末")
        a, b = (self.post("queue/time/add", queueId=q)["timeSetId"] for _ in range(2))
        changes = {"Time": "08:35", "Days": ["Saturday", "Sunday"], "Enabled": True}
        self.post("queue/time/update", queueId=q, timeSetId=a, data={"Info": changes})
        self.post("queue/time/order", queueId=q, indexList=[b, a])
        self.post("queue/update", queueId=q, data={"Info": {"TimeEnabled": True}})
        slots = self.post("queue/time/get", queueId=q)
        self.assertEqual([x["uid"] for x in slots["index"]], [b, a])
        self.assertEqual(slots["data"][a]["Info"], changes)
        self.assertTrue(self.post("queue/get")["data"][q]["Info"]["TimeEnabled"])
        self.post("queue/time/delete", queueId=q, timeSetId=b)
        self.assertEqual(list(self.post("queue/time/get", queueId=q)["data"]), [a])

    def test_native_editor_preserves_encoding_and_rejects_stale_revision(self):
        script = self.script("原生编辑")
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = folder / "example.json"
        source.write_bytes(b"\xef\xbb\xbf{\r\n}\r\n")
        self.post(
            "scripts/update",
            scriptId=script,
            data={"Script": {"ConfigPath": str(source), "ConfigPathMode": "File"}},
        )
        original = self.post("scripts/general/native/read", scriptId=script)
        self.assertEqual(original["content"], "{\r\n}\r\n")
        body = dict(
            scriptId=script, content='{"mode":"demo"}\n', revision=original["revision"]
        )
        changed = self.post("scripts/general/native/write", **body)
        self.assertNotEqual(changed["revision"], original["revision"])
        final = b'\xef\xbb\xbf{"mode":"demo"}\r\n'
        self.assertEqual(source.read_bytes(), final)
        stale = self.api.post(
            "/api/scripts/general/native/write", json={**body, "content": "{}"}
        ).json()
        self.assertEqual(stale["status"], "error")
        self.assertIn("重新打开", stale["message"])
        self.assertEqual(source.read_bytes(), final)

    def test_emulator_settings_and_control_target_only_requested_slot(self):
        from app.core import EmulatorManager

        uid = self.post("emulator/add")["emulatorId"]
        self.addCleanup(self.post, "emulator/delete", emulatorId=uid)
        self.post(
            "emulator/update",
            emulatorId=uid,
            data={"Info": {"Name": "演示设备", "MaxWaitTime": 200}},
        )
        info = self.post("emulator/get")["data"][uid]["Info"]
        self.assertEqual((info["Name"], info["MaxWaitTime"]), ("演示设备", 200))
        choices = self.post("info/combox/emulator")["data"]
        self.assertIn(uid, [c["value"] for c in choices])
        with patch.object(
            EmulatorManager, "operate_emulator", new_callable=AsyncMock
        ) as operate:
            for action in ("open", "hide", "show", "close"):
                self.post("emulator/operate", emulatorId=uid, operate=action, index="2")
                operate.assert_awaited_with(action, uid, "2")
            invalid = self.api.post(
                "/api/emulator/operate",
                json={"emulatorId": uid, "operate": "?", "index": "2"},
            )
            self.assertEqual(invalid.status_code, 422)
            self.assertEqual(operate.await_count, 4)

    def test_signin_group_order_and_disabling_one_group(self):
        ids = [self.post("tools/sign/account/add")["accountId"] for _ in range(2)]
        self.post(
            "tools/sign/account/update",
            accountId=ids[0],
            data={"Name": "演示一", "Enabled": False},
        )
        self.post("tools/sign/account/reorder", order=ids[::-1])
        data = self.post("tools/sign/account/list")["data"]
        self.assertEqual([x["uid"] for x in data["instances"]], ids[::-1])
        self.assertFalse(data[ids[0]]["GameSignAccount"]["Enabled"])
        self.assertTrue(data[ids[1]]["GameSignAccount"]["Enabled"])
        for uid in ids:
            self.post("tools/sign/account/delete", accountId=uid)
        self.assertFalse(self.post("tools/sign/account/list")["data"]["instances"])

    def test_calendar_completion_is_reversible_and_server_specific(self):
        now = datetime.now(tz=timezone.utc).replace(microsecond=0)
        scope = {"game": "bluearchive", "server": "jp"}
        event = dict(
            **scope,
            name="演示限时活动",
            startTime=(now - timedelta(days=1)).isoformat(),
            endTime=(now + timedelta(days=2)).isoformat(),
        )

        def names(server):
            result = self.api.get(
                "/api/info/activity/completions", params={**scope, "server": server}
            )
            return [entry["name"] for entry in result.json()["data"]]

        self.post("info/activity/completions", **event, completed=True)
        self.post("info/activity/completions", **event, completed=True)
        self.assertEqual(names("jp"), [event["name"]])
        self.assertEqual(names("cn"), [])
        self.post("info/activity/completions", **event, completed=False)
        self.assertEqual(names("jp"), [])
        invalid = {**event, "endTime": event["startTime"], "completed": True}
        self.assertEqual(
            self.api.post("/api/info/activity/completions", json=invalid).status_code,
            422,
        )

    def test_history_filters_dates_and_opens_exact_run(self):
        day = "2024-03-05"
        folder = self.root / "history" / day / "Demo.1"
        folder.mkdir(parents=True)
        for i, result in enumerate(("Success!", "操作未完成")):
            file = folder / f"run-10-0{i}-00.json"
            file.write_text(json.dumps({"general_result": result}), encoding="utf-8")
            file.with_suffix(".log").write_text(f"第 {i} 次", encoding="utf-8")
        (folder / "damaged.json").write_text("{", encoding="utf-8")
        data = self.post("history/search", mode="DAILY", start_date=day, end_date=day)[
            "data"
        ]
        rows = data[day]["Demo.1"]["index"]
        self.assertEqual([r["status"] for r in rows], ["DONE", "ERROR"])
        detail = self.post("history/data", jsonPath=rows[1]["jsonFile"])["data"]
        self.assertEqual(detail["log_content"], "第 1 次")
        self.assertIn("操作未完成", detail["error_info"].values())
        other = "2024-03-06"
        self.assertFalse(
            self.post("history/search", mode="DAILY", start_date=other, end_date=other)[
                "data"
            ]
        )

    def test_webhook_changes_are_scoped_to_the_edited_account(self):
        script = self.script("通知设置")
        uid = add_user(self.api, script, "通知用户")
        scope = dict(scriptId=script, userId=uid)
        for base, params in (("setting/webhook", {}), ("scripts/webhook", scope)):
            hook = self.post(base + "/add", **params)["webhookId"]
            data = {"Info": {"Name": "本地通知", "Enabled": False}}
            self.post(base + "/update", **params, webhookId=hook, data=data)
            saved = self.post(base + "/get", **params)["data"][hook]
            self.assertEqual(saved["Info"], data["Info"])
            if params:
                self.assertNotIn(hook, self.post("setting/webhook/get")["data"])
            self.post(base + "/delete", **params, webhookId=hook)
            self.assertNotIn(hook, self.post(base + "/get", **params)["data"])

    def test_settings_backup_contains_readable_snapshots_but_not_transient_files(self):
        self.post("setting/update", data={"UI": {"IfHideCloseButton": True}})
        omitted = self.root / "data/replays/sample.mp4"
        omitted.parent.mkdir(exist_ok=True, parents=True)
        omitted.write_bytes(b"sample")
        response = self.api.get("/api/setting/backup")
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as backup:
            self.assertIsNone(backup.testzip())
            self.assertTrue(
                json.loads(backup.read("config/Config.json"))["UI"]["IfHideCloseButton"]
            )
            self.assertNotIn("data/replays/sample.mp4", backup.namelist())
            self.assertNotIn("data/data.db-wal", backup.namelist())
            with closing(sqlite3.connect(":memory:")) as database:
                database.deserialize(backup.read("data/data.db"))
                self.assertEqual(
                    database.execute("PRAGMA integrity_check").fetchone(), ("ok",)
                )

    def test_log_preview_finds_matching_lines_and_explains_invalid_patterns(self):
        path = "setting/debug_pattern"
        text = "准备\n完成 42\n结束"
        result = self.post(
            path, pattern={"type": "regex", "match": "完成 [0-9]+"}, logText=text
        )
        self.assertIsNone(result["configError"])
        self.assertEqual(
            [line["hit"] for line in result["results"]], [False, True, False]
        )
        self.assertEqual(result["results"][1]["extracted"], "完成 42")
        invalid = self.post(path, pattern={"type": "regex", "match": "("}, logText=text)
        self.assertTrue(invalid["configError"])
        self.assertFalse(invalid["results"])

    def test_test_notification_distinguishes_unconfigured_failure_and_success(self):
        from types import SimpleNamespace

        with patch(
            "app.api.setting.send_test_notification", new_callable=AsyncMock
        ) as notify:
            for attempted, failed, succeeded, code, text in (
                (0, [], [], 400, "没有已启用"),
                (2, ["渠道乙"], ["渠道甲"], 500, "渠道乙"),
                (1, [], ["渠道甲"], 200, "渠道甲"),
            ):
                with self.subTest(code=code):
                    notify.return_value = SimpleNamespace(
                        attempted=attempted, failed=failed, succeeded=succeeded
                    )
                    result = self.api.post("/api/setting/test_notify", json={}).json()
                    self.assertEqual(result["code"], code)
                    self.assertIn(text, result["message"])

    def test_external_control_add_rotate_and_remove_without_revealing_secrets(self):
        import secrets

        base = "dispatch/external-holds/"
        prior, replacement = secrets.token_hex(20), secrets.token_hex(20)
        for key in (prior, replacement):
            self.post(
                base + "settings", enabled=False, callerId="example", callerSecret=key
            )
            state = self.api.get("/api/" + base + "management")
            self.assertNotIn(prior, state.text)
            self.assertNotIn(replacement, state.text)
            self.assertEqual(state.json()["settings"]["callers"], ["example"])
            self.assertFalse(state.json()["settings"]["enabled"])
        self.post(
            base + "settings", enabled=False, callerId="example", removeCaller=True
        )
        state = self.api.get("/api/" + base + "management").json()
        self.assertEqual(state["settings"]["callers"], [])
