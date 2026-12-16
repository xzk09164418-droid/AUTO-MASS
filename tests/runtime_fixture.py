"""使用应用自己的路由、模型、配置文件和数据库，隔离机器级操作。"""

from __future__ import annotations

import os
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import SkipTest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def sandbox() -> Path:
    directory = Path.cwd().resolve()
    if os.environ.get("AUTO_MASS_TEST_ROOT") != str(directory) or directory == ROOT:
        raise SkipTest("请用 tests/run.py 创建隔离环境")
    return directory


@contextmanager
def local_api():
    directory = sandbox()
    import main
    from app.core import Config
    from app.core.external_holds import external_holds
    from app.services import System

    if Config.config_path.resolve() != directory / "config":
        raise RuntimeError("后端数据目录不属于测试环境")

    @asynccontextmanager
    async def lifespan(app):
        await Config.init_config()
        await external_holds.initialize()
        app.state.background_status = "ready"
        yield

    with ExitStack() as stack:
        # 不启动真实托盘、登录任务、热键、邮件轮询或桌面分身。
        for name in ("set_SelfStart", "set_Sleep"):
            stack.enter_context(patch.object(System, name, new_callable=AsyncMock))
        app = main._create_app(SimpleNamespace())
        app.router.lifespan_context = lifespan
        client = TestClient(
            app, client=("127.0.0.1", 50001), base_url="http://127.0.0.1"
        )
        yield stack.enter_context(client)


def submit(client, path, **payload):
    response = client.post("/api/" + path, json=payload)
    if response.status_code != 200:
        raise AssertionError(
            f"{path} HTTP {response.status_code}: {response.text[:300]}"
        )
    body = response.json()
    if body.get("code", 200) != 200 or body.get("status") == "error":
        raise AssertionError(f"{path} {body.get('message')}")
    return body


def add_script(client, name):
    script = submit(client, "scripts/add", type="General")["scriptId"]
    submit(client, "scripts/update", scriptId=script, data={"Info": {"Name": name}})
    return script


def add_user(client, script, name):
    user = submit(client, "scripts/user/add", scriptId=script)["userId"]
    submit(
        client,
        "scripts/user/update",
        scriptId=script,
        userId=user,
        data={"Info": {"Name": name}},
    )
    return user


def add_queue(client, name, scripts=()):
    queue = submit(client, "queue/add")["queueId"]
    submit(client, "queue/update", queueId=queue, data={"Info": {"Name": name}})
    for script in scripts:
        item = submit(client, "queue/item/add", queueId=queue)["queueItemId"]
        submit(
            client,
            "queue/item/update",
            queueId=queue,
            queueItemId=item,
            data={"Info": {"ScriptId": script}},
        )
    return queue
