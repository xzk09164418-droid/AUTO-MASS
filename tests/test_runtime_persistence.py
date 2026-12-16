"""验证退出时的原子替换、队列快照及日志暂存，所有样本都在临时目录生成。"""

import asyncio
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class TestRuntimePersistence(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def test_atomic_save_preserves_old_file_and_skips_unchanged_data(self):
        from app.utils import io

        target = self.directory / "settings.json"
        old = b'{"enabled":true}'
        io.atomic_write(target, old)
        with patch.object(io, "stage_write", wraps=io.stage_write) as stage:
            io.atomic_write(target, old, skip_unchanged=True)
            stage.assert_not_called()
        with patch.object(io, "replace_staged", side_effect=OSError("simulated")):
            with self.assertRaises(OSError):
                io.atomic_write(target, b'{"enabled":false}')
        self.assertEqual(target.read_bytes(), old)
        self.assertEqual(list(self.directory.iterdir()), [target])

    async def test_cancellation_waits_for_the_submitted_write(self):
        from app.utils.io import finish_write

        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def writer():
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(timeout=5):
                raise TimeoutError("test writer was never released")
            (self.directory / "saved").write_bytes(b"done")

        task = asyncio.create_task(finish_write(writer))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual((self.directory / "saved").read_bytes(), b"done")

    async def test_queue_result_has_no_early_or_private_payload(self):
        from app.core import queue_result_store as store
        from app.models.schema import TaskStatusOut

        database = self.directory / "results.sqlite3"
        self.enterContext(patch.object(store, "_PATH", database))
        result = TaskStatusOut(
            taskId="demo-run", status="cancelled", detail="private-detail", error="private-error"
        )
        prepared = await asyncio.to_thread(store.prepare_queue_result)
        self.assertIsNotNone(prepared)
        self.assertIsNone(store.read_queue_result(result.taskId))
        store.save_queue_result(result, prepared)
        self.assertEqual(store.read_queue_result(result.taskId).status, "cancelled")
        with closing(sqlite3.connect(database)) as connection:
            raw = connection.execute("SELECT payload FROM results").fetchone()[0]
            self.assertNotIn("private-", raw)
            self.assertNotIn("detail", json.loads(raw))
            self.assertNotIn("error", json.loads(raw))
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        store.save_queue_result(TaskStatusOut(taskId=result.taskId, status="success"))
        self.assertEqual(store.read_queue_result(result.taskId).status, "success")

    async def test_staged_log_is_only_visible_after_publication(self):
        from app.core.general_history import GeneralLogBody, publish_general_log

        path = self.directory / "demo"
        body = GeneralLogBody(path, ["first\n"])
        await body.writing
        self.assertFalse(path.with_suffix(".json").exists())
        self.assertFalse(path.with_suffix(".log").exists())
        body.discard()
        self.assertEqual(list(self.directory.iterdir()), [])

        lines = ("second\n",)
        body = GeneralLogBody(path, list(lines))
        await body.writing
        publish_general_log(path, lines, {"status": "success"}, body)
        self.assertEqual(path.with_suffix(".log").read_text(encoding="utf-8"), lines[0])
        self.assertEqual(json.loads(path.with_suffix(".json").read_bytes()), {"status": "success"})
        self.assertIsNone(body.temporary)
