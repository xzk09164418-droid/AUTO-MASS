"""在真实调度器里运行可暂停的演示任务，隔离账号执行、通知和系统操作。"""

import asyncio
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime
from threading import Event
from unittest.mock import AsyncMock, patch

from runtime_fixture import sandbox, submit


class QueueRun:
    def __init__(self, client):
        self.client = client
        self.started = Event()
        self.continue_run = asyncio.Event()
        self.users = []
        self.task_id = None

    def start(self, queue, **selection):
        result = submit(
            self.client, "dispatch/start", taskId=queue, mode="AutoProxy", **selection
        )
        self.task_id = result["taskId"]
        if not self.started.wait(timeout=5):
            raise AssertionError(f"队列没有进入首个用户任务，状态为 {self.status()}")
        return self.task_id

    def status(self):
        return self.client.get(f"/api/dispatch/task/{self.task_id}").json()

    def finish(self):
        self.client.portal.call(self.continue_run.set)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            result = self.status()
            if result["status"] != "running":
                return result
            time.sleep(0.03)
        raise AssertionError("演示队列未结束")


@contextmanager
def simulated_queue(client):
    sandbox()
    from app.core import Config, TaskManager
    from app.core.desktop_recovery import DesktopRecovery
    from app.core.timer import MainTimer
    from app.core.ws import Publisher
    from app.models.task import LogRecord
    from app.services import System
    from app.task.general.manager import GeneralManager, general_ownership

    run = QueueRun(client)

    async def simulate_user(manager, user, task):
        run.users.append((manager.script_info.script_id, user.user_id))
        user.status = "运行"
        run.started.set()
        await asyncio.wait_for(run.continue_run.wait(), timeout=50)
        user.log_record[datetime.now()] = LogRecord(status="完成")
        user.status = "完成"

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "app.core.desktop_runtime.ensure_execution_session",
                new_callable=AsyncMock,
            )
        )
        stack.enter_context(
            patch(
                "app.core.task_manager.ensure_desktop_available", new_callable=AsyncMock
            )
        )
        stack.enter_context(
            patch("app.core.task_manager.send_queue_summary", new_callable=AsyncMock)
        )
        stack.enter_context(
            patch("app.task.general.manager.push_notification", new_callable=AsyncMock)
        )
        stack.enter_context(
            patch("app.task.manager_base.get_user_maintenance", return_value=None)
        )
        stack.enter_context(
            patch(
                "app.api.dispatch.HotkeyManager.notify_result", new_callable=AsyncMock
            )
        )
        stack.enter_context(patch.object(Publisher, "send", new_callable=AsyncMock))
        stack.enter_context(
            patch.object(System, "start_power_task", new_callable=AsyncMock)
        )
        stack.enter_context(patch.object(Config, "power_sign", "NoAction"))
        stack.enter_context(patch.object(MainTimer, "schedule_community_for_task"))
        stack.enter_context(
            patch.object(general_ownership, "before_run", return_value=True)
        )
        stack.enter_context(
            patch.object(GeneralManager, "run_user_task", simulate_user)
        )
        for name in ("admission", "checkpoint", "finish", "update_manual_pause"):
            stack.enter_context(patch.object(DesktopRecovery, name))
        try:
            yield run
        finally:
            if run.task_id and uuid.UUID(run.task_id) in TaskManager.task_info:
                client.portal.call(TaskManager.stop_task, run.task_id)
