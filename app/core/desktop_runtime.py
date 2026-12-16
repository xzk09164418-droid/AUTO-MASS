"""将整个任务后端放入同一个 RDP 子会话，主桌面仅保留宿主与启动桥接。"""

import asyncio
import math
import os
import subprocess
import sys
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from time import monotonic
from typing import Literal

import psutil

from app.services.desktop_recovery_store import (
    DesktopRecoveryStore,
    RecoveryRecordError,
)
from app.services.instance_identity import claim_instance_role, local_port_listening
from app.services.startup_priority import startup_environment
from app.utils.logger import get_logger

logger = get_logger("桌面执行环境")
PARENT_PID_ENV = "AUTO_MAS_DESKTOP_PARENT_PID"
PARENT_TIME_ENV = "AUTO_MAS_DESKTOP_PARENT_TIME"
CLEAN_EXIT_ENV = "AUTO_MAS_DESKTOP_CLEAN_EXIT"
_bridge_exit_closing: bool = False
_bridge_exit_forced_needed: bool = False
_bridge_exit_stop_task: asyncio.Task | None = None


def is_bridge_exit_closing() -> bool:
    return _bridge_exit_closing


def is_bridge_exit_force_needed() -> bool:
    return _bridge_exit_forced_needed


def mark_bridge_exit_force_needed() -> None:
    global _bridge_exit_forced_needed
    _bridge_exit_forced_needed = True


def get_bridge_exit_stop_task() -> asyncio.Task | None:
    return _bridge_exit_stop_task


async def _await_existing_task_bounded(task: asyncio.Task, timeout: float) -> bool:
    try:
        _, pending = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if pending:
        task.cancel()
        return False
    if not task.cancelled():
        task.result()
    return True


async def _await_bounded(coro, timeout: float) -> bool:
    task = asyncio.create_task(coro)
    task.add_done_callback(
        lambda finished: None if finished.cancelled() else finished.exception()
    )
    return await _await_existing_task_bounded(task, timeout)


def _start_clean_restart() -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "force-restart.ps1"
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Root",
            str(Path.cwd()),
            "-CleanRecovery",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    logger.warning("主桌面已启动保留配置的独立重置助手")


class _RetryBridge(Exception):
    """连接失败时让 Qt 按退避间隔重新拉起桥接，保留任务记录。"""


async def _handoff_or_wait(
    store: DesktopRecoveryStore,
    *,
    wait_reboot: bool = False,
    clean_exit: Path | None = None,
) -> bool:
    from app.core.desktop_recovery import check_recovery_needed

    while True:
        check_recovery_needed(clean_exit)
        phase = store.supervisor_control()["phase"]
        if (store.root / "clean-restart.json").is_file():
            _start_clean_restart()
            return True
        if phase == "paused":
            raise _RetryBridge
        if not (wait_reboot and phase == "reboot"):
            return False
        await asyncio.sleep(2)


def acknowledge_clean_exit() -> None:
    """完整退出清理成功后通知本轮桥接，即使注销令包装器来不及写退出码。"""
    marker = os.environ.get(CLEAN_EXIT_ENV)
    if marker:
        try:
            Path(marker).touch()
        except OSError:
            # 包装器仍会正常上报退出码；记录失败不能让已清理的后端挂在端口上。
            logger.exception("向主桌面报告正常退出失败")


class DesktopSessionUnavailable(RuntimeError):
    """执行桌面暂不可用，不能把本次连接错误当作队列记录损坏。"""


async def ensure_execution_session() -> None:
    """调度前确认后端仍在目标子桌面，运行中开启隔离需要重启后端。"""
    if os.name != "nt":
        return
    from app.core.child_session import ChildSessionManager
    from app.utils.platform.windows.session import (
        EXECUTION_SESSION_ENV,
        in_execution_session,
    )

    expected = os.environ.get(EXECUTION_SESSION_ENV)
    if expected is None and not ChildSessionManager.enabled:
        return
    if expected is None or not in_execution_session():
        raise DesktopSessionUnavailable("请重新启动主程序，将任务后端迁入 RDP 子桌面后再运行任务")
    # 合法借用只断开预览，不销毁执行会话；注册任务时不得抢回连接。
    if ChildSessionManager.has_external_lease_requests():
        # 子会话内 WTSGetChildSessionId 不一定返回父桌面创建的子会话。
        # 只读主桌面宿主身份，不调用会重新连接预览的 ensure_connected。
        status = await ChildSessionManager._http_call("/status", timeout=2)
        if status is None or status.get("childSessionId") != int(expected):
            raise DesktopSessionUnavailable("RDP 执行会话已改变")
        return
    try:
        session_id = await ChildSessionManager.ensure_connected()
    except (OSError, RuntimeError) as error:
        raise DesktopSessionUnavailable(str(error)) from error
    if session_id != int(expected):
        raise DesktopSessionUnavailable("RDP 执行会话已改变")


async def relay_to_execution_session(
    argv: list[str],
    *,
    http_port: int,
    release_bridge_cache: Callable[[], int] | None = None,
) -> int | None:
    """主桌面启动后端并等待退出；已在目标会话或未启用时返回 None。"""
    if os.name != "nt":
        return None

    from app.utils.platform.windows.session import (
        EXECUTION_SESSION_ENV,
        get_process_session_id,
    )

    actual_session = get_process_session_id()
    expected = os.environ.get(EXECUTION_SESSION_ENV)
    if expected is not None:
        if actual_session != int(expected):
            raise RuntimeError(
                f"执行会话不匹配：期望 Session={expected}，实际 Session={actual_session}"
            )
        logger.info(
            f"窗口检测、识别、点击与程序启动统一在 Session={actual_session} 执行"
        )
        return None

    from app.core import Config
    from app.core.child_session import ChildSessionManager
    from app.core.desktop_recovery import DesktopRecovery

    # 桥接进程只加载全局设置，不启动定时器、不迁移脚本配置、不创建第二份任务队列。
    await Config.connect(Config.config_path / "Config.json")
    store = DesktopRecovery.store
    reset_request = store.root / "clean-restart.json"
    if not ChildSessionManager.enabled:
        # 关闭分身时直接启动本机后端，不检查、连接或注销其他 Windows 子会话。
        return None
    from app.services.desktop_owner import local_host_running, other_child_active

    # 登录任务也会被子会话登录触发；只有主桌面的桥接进程可以创建后端。
    existing_session = ChildSessionManager.wts_get_child_session_id()
    if (
        existing_session is None
        and await asyncio.to_thread(local_port_listening, ChildSessionManager.host_port) is not False
        and await asyncio.to_thread(local_host_running, Path.cwd(), ChildSessionManager.host_port)
    ):
        status = await ChildSessionManager._http_call("/status", timeout=2)
        if status is not None:
            existing_session = status.get("childSessionId")
    if actual_session == existing_session:
        logger.info("忽略子会话内重复触发的启动入口，等待主桌面启动任务后端")
        return 0
    with claim_instance_role("bridge") as acquired:
        if not acquired:
            logger.info("本安装已有主桌面桥接，跳过重复启动")
            return 0
        if await asyncio.to_thread(other_child_active, Path.cwd()):
            logger.warning("桌面分身正在由其他程序使用，等待释放后再连接")
            return 1
        if reset_request.is_file():
            _start_clean_restart()
            return 0
        await ChildSessionManager.prepare_host_port(http_port)
        # 桥接会常驻到任务后端退出，进入监督循环前先释放启动期缓存。
        if release_bridge_cache is not None:
            reads = release_bridge_cache()
            if os.getenv("AUTO_MAS_STARTUP_TRACE") == "1":
                logger.info(f"主桌面桥接从本地缓存包读取字节码 {reads} 次")
        try:
            return await _supervise_execution_session(
                argv, http_port=http_port, actual_session=actual_session
            )
        except _RetryBridge:
            logger.warning("保留恢复记录，稍后重新连接桌面分身")
            return 1


def _prefetch_session_files(store: DesktopRecoveryStore, config: Path) -> None:
    """登录期间预热上次由分身写出的文件，不缓存内容或替代后端的校验。"""
    from datetime import datetime
    from itertools import islice

    from app.utils.constants import UTC4

    # Windows 跨会话首次打开文件时可能等待数秒。只读首字节就能将这段等待
    # 与登录重叠。新安装时文件可能还不存在，仍由后端按原顺序创建、迁移和读取。
    for path in (
        store.root / "tasks.json",
        config / "ScriptConfig.json",
        config / "QueueConfig.json",
        config / "EmulatorConfig.json",
        config / "GameSignAccounts.json",
        config / "ToolsConfig.json",
    ):
        with suppress(OSError), path.open("rb", buffering=0) as stream:
            stream.read(1)

    # 主页只查当前业务日。限制预读量，不遍历旧日期或打开脚本日志正文。
    today = datetime.now(tz=UTC4).strftime("%Y-%m-%d")
    history = store.install_root / "history" / today
    deadline = monotonic() + 0.25
    with suppress(OSError):
        for path in islice(history.glob("*/*.json"), 128):
            if monotonic() >= deadline:
                break
            with suppress(OSError), path.open("rb", buffering=0) as stream:
                stream.read(1)


async def _supervise_execution_session(
    argv: list[str], *, http_port: int, actual_session: int
) -> int:
    from app.core import Config
    from app.core.child_session import ChildSessionManager
    from app.core.desktop_recovery import (
        RESUME_ENV,
        DesktopBackendClosed,
        DesktopRecovery,
        check_recovery_needed,
        pause_recovery,
        rebuild_or_reboot,
    )
    from app.utils.platform.windows.session import EXECUTION_SESSION_ENV

    store = DesktopRecovery.store
    reset_request = store.root / "clean-restart.json"
    control = store.initialize()
    if control["phase"] == "paused":
        # 只重试连接。不能因连接失败重复清空运行数据或丢弃队列检查点。
        pending = store.tasks() if (store.root / "tasks.json").exists() else {}
        control["phase"] = "resuming" if pending else "idle"
        control.pop("pause_reason", None)
        store.write("control.json", control)
    if not (store.root / "tasks.json").exists() and control["phase"] == "idle":
        store.write("tasks.json", {"tasks": {}})
    if await _handoff_or_wait(store):
        return 0
    asyncio.get_running_loop().run_in_executor(
        None, _prefetch_session_files, store, Config.config_path
    )
    session_id = None
    if "logoff_retry" not in store.control():
        delays = (0.5, 2.0, 5.0)
        for attempt in range(len(delays) + 1):
            try:
                session_id = await ChildSessionManager.ensure_connected(
                    prepare_backend=True
                )
                if session_id is not None:
                    break
            except Exception as error:
                logger.warning(f"分身连接暂未就绪（第 {attempt + 1} 次）: {error}")
            if attempt < len(delays):
                await asyncio.sleep(delays[attempt])
    while session_id is None:
        session_id = await rebuild_or_reboot(ChildSessionManager, store)
        if session_id is None and await _handoff_or_wait(store, wait_reboot=True):
            return 0
    if actual_session == session_id:
        logger.info("忽略子会话内未受监督的启动入口")
        return 0

    # 计划任务继承宿主环境；显式传递运行时端口和开发模式等启动约定。
    env = {
        key: value
        for key, value in os.environ.items()
        if key.startswith(("AUTO_MAS_", "PYTHON"))
    }
    env.update(startup_environment())
    env.update(
        {
            EXECUTION_SESSION_ENV: str(session_id),
            PARENT_PID_ENV: str(os.getpid()),
            PARENT_TIME_ENV: str(psutil.Process().create_time()),
        }
    )
    from app.core.hotkey_relay import run_hotkey_relay

    process = None
    hotkeys = None
    clean_exit = None
    try:
        hotkeys = asyncio.create_task(run_hotkey_relay(http_port))
        while True:
            if await _handoff_or_wait(store):
                return 0
            control = store.control()
            resuming = control["phase"] in {"resuming", "reboot", "recovering"}
            if not resuming and (store.root / "request.json").is_file():
                try:
                    resuming = bool(store.tasks())
                except RecoveryRecordError:
                    if (store.root / "tasks.json").exists():
                        raise
            env[EXECUTION_SESSION_ENV] = str(session_id)
            env[RESUME_ENV] = "1" if resuming else "0"
            if resuming:
                control["phase"] = "resuming"
                store.write("control.json", control)
            (store.root / "request.json").unlink(missing_ok=True)
            clean_exit = store.root / f"closed-{uuid.uuid4().hex}"
            env[CLEAN_EXIT_ENV] = str(clean_exit)
            try:
                process = await ChildSessionManager.launch_in_child_session(
                    sys.executable,
                    str(Path(__file__).resolve().parents[2] / "main.py"),
                    *argv,
                    cwd=Path.cwd(),
                    env=env,
                    task_backend=True,
                )
            except Exception as error:
                if not resuming and not store.reset_trial.is_file():
                    raise
                await pause_recovery(store, f"恢复后的任务后端未能启动: {error}")
                continue
            session_id = process.session_id
            logger.info(f"主桌面监督任务后端，Session={session_id}，恢复={resuming}")
            failures = 0
            while True:
                check_recovery_needed(clean_exit)
                if reset_request.is_file():
                    _start_clean_restart()
                    return 0
                request = (store.root / "request.json").exists()
                if process.returncode is not None and not request:
                    if store.reset_trial.is_file():
                        await pause_recovery(
                            store,
                            f"重置后任务后端在就绪前退出（退出码 {process.returncode}）",
                        )
                        if await _handoff_or_wait(store, clean_exit=clean_exit):
                            return 0
                        return process.returncode or 1
                    if process.returncode == 0 or not store.tasks():
                        return process.returncode
                    store.write("request.json", {"reason": "任务后端异常退出"})
                    logger.warning("任务后端异常退出，准备从检查点恢复")
                    break
                if request:
                    break
                status = await ChildSessionManager._http_call("/status", timeout=2)
                healthy = (
                    status is not None
                    and status.get("childSessionId") == session_id
                    and (
                        status.get("connectedState") == 1
                        or bool(status.get("externalLeaseHolder"))
                    )
                )
                # 外部借用会主动断开画面，保留原会话时不触发故障恢复。
                failures = 0 if healthy else failures + 1
                if failures >= 3:
                    check_recovery_needed(clean_exit)
                    store.write(
                        "request.json", {"reason": "主桌面检测到执行会话或宿主失联"}
                    )
                    logger.warning("主桌面检测到执行会话或宿主失联，准备恢复")
                    break
                await process.wait_for_status_change(2)
            # 后端检测到 request 后冻结检查点并停任务；即使它已失联也由主桌面继续监督。
            await asyncio.sleep(2)
            while True:
                check_recovery_needed(clean_exit)
                replacement = await rebuild_or_reboot(
                    ChildSessionManager, store, clean_exit=clean_exit
                )
                check_recovery_needed(clean_exit)
                if replacement is not None:
                    break
                if await _handoff_or_wait(
                    store, wait_reboot=True, clean_exit=clean_exit
                ):
                    return 0
            # 注销后包装器无法再更新退出文件，不等待旧文件变成 exited。
            process.state_file.with_name(f"job_{process.job_id}.env.json").unlink(
                missing_ok=True
            )
            process = None
            session_id = replacement
    except DesktopBackendClosed:
        # 显式退出和故障恢复相撞时，结束本轮恢复；保留人工暂停与防重复重启标记。
        request = store.root / "request.json"
        control = store.control()
        if control["phase"] != "paused" and (
            request.exists() or control["phase"] in {"recovering", "resuming", "reboot"}
        ):
            store.write("tasks.json", {"tasks": {}})
            if control["phase"] != "idle":
                control.pop("logoff_retry", None)
                store.write("control.json", {**control, "phase": "idle"})
        request.unlink(missing_ok=True)
        return 0
    finally:
        if hotkeys is not None:
            hotkeys.cancel()
            with suppress(asyncio.CancelledError):
                await hotkeys
        if process is not None:
            if clean_exit is not None and clean_exit.exists():
                # 后端已经清理完毕，让它自行结束。会话已注销时包装器的状态文件可能永远停在 running。
                pid = process.pid
                if process.returncode is None and pid is not None:
                    with suppress(psutil.Error):
                        await asyncio.to_thread(psutil.Process(pid).wait, timeout=15)
            elif process.returncode is None:
                process.terminate()
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=15)
            process.state_file.with_name(f"job_{process.job_id}.env.json").unlink(
                missing_ok=True
            )
        if clean_exit is not None:
            try:
                clean_exit.unlink(missing_ok=True)
            except OSError:
                logger.warning("无法移除本轮桌面退出标记")
        # 只回收本桥接创建的宿主，不关闭已在运行的共享宿主。
        host = ChildSessionManager._host_process
        if host is not None and host.returncode is None:
            await ChildSessionManager.stop()


def _check_bridge_status(
    bridge_pid: int, bridge_time: float
) -> Literal["alive", "exited", "unknown"]:
    try:
        parent = psutil.Process(bridge_pid)
        if not parent.is_running():
            return "exited"
        # Windows/.NET 与 psutil 的 FILETIME 转换精度不同，仍核对 PID 与创建时间。
        if abs(parent.create_time() - bridge_time) > 0.001:
            return "exited"
        return "alive"
    except psutil.NoSuchProcess:  # 包括 ZombieProcess
        return "exited"
    except psutil.Error:  # 包括 AccessDenied
        return "unknown"


async def watch_execution_session() -> None:
    """桥接退出或目标会话丢失时停止后端，避免监督器强杀后留下第二份调度器。"""
    global _bridge_exit_closing, _bridge_exit_forced_needed, _bridge_exit_stop_task
    _bridge_exit_closing = False
    _bridge_exit_forced_needed = False
    _bridge_exit_stop_task = None
    if os.name != "nt":
        return
    from app.core.child_session import ChildSessionManager
    from app.core.desktop_recovery import DesktopRecovery
    from app.utils.platform.windows.session import EXECUTION_SESSION_ENV

    expected = os.environ.get(EXECUTION_SESSION_ENV)
    if expected is None:
        return
    bridge_identity: tuple[int, float] | None = None
    raw_pid = os.environ.get(PARENT_PID_ENV)
    if raw_pid is not None:
        try:
            bridge_pid = int(raw_pid)
            bridge_time = float(os.environ[PARENT_TIME_ENV])
            if bridge_pid <= 0 or not math.isfinite(bridge_time) or bridge_time <= 0:
                raise ValueError
        except (KeyError, ValueError):
            logger.error("主桌面启动桥接身份参数无效，已跳过桥接退出检测")
        else:
            bridge_identity = bridge_pid, bridge_time

    next_bridge_warning = -math.inf
    failures = 0
    while True:
        bridge_status = _check_bridge_status(*bridge_identity) if bridge_identity else None
        if bridge_status == "unknown":
            now = monotonic()
            if now >= next_bridge_warning:
                logger.warning("无法确认主桌面启动桥接状态，继续监视")
                next_bridge_warning = now + 30
        elif bridge_status == "exited":
            from app.core.config import Config

            _bridge_exit_closing = True
            try:
                from app.core.task_manager import TaskManager
                from app.core.ws import MainConnection

                for attempt in range(3):
                    if DesktopRecovery.frozen:
                        break
                    try:
                        await DesktopRecovery.request("主桌面启动桥接已退出")
                    except Exception:
                        logger.exception(f"桥接退出恢复请求失败（{attempt + 1}/3）")
                    if DesktopRecovery.frozen:
                        break
                    if attempt < 2:
                        await asyncio.sleep(1)

                if not DesktopRecovery.frozen:
                    DesktopRecovery.frozen = True
                    Config.power_sign = "NoAction"
                    logger.error("恢复请求未能提交，已冻结任务记录并禁用电源动作")

                try:
                    stop_task = asyncio.create_task(TaskManager.stop_task("ALL"))
                    stop_task.add_done_callback(
                        lambda finished: None
                        if finished.cancelled()
                        else finished.exception()
                    )
                    _bridge_exit_stop_task = stop_task
                    if not await _await_existing_task_bounded(stop_task, timeout=60):
                        _bridge_exit_forced_needed = True
                        logger.warning("等待任务停止超过 60 秒，继续退出后端")
                except Exception:
                    logger.exception("停止任务失败，继续退出后端")
                try:
                    if not await _await_bounded(MainConnection.begin_shutdown(), timeout=10):
                        _bridge_exit_forced_needed = True
                        logger.warning("等待 WebSocket 连接关闭超过 10 秒，继续退出后端")
                except Exception:
                    logger.exception("关闭 WebSocket 连接失败，继续退出后端")
                logger.warning("主桌面启动桥接已退出，子会话后端正在退出")
            finally:
                if Config.server is not None:
                    Config.server.should_exit = True
            return

        if DesktopRecovery.frozen or (DesktopRecovery.store.root / "request.json").exists():
            if not DesktopRecovery.frozen:
                await DesktopRecovery.request("主桌面已请求恢复执行环境")
            await asyncio.sleep(2)
            continue

        try:
            await ChildSessionManager.maintain_external_leases()
        except Exception:
            logger.exception("维护外部桌面租约失败")
        status = await ChildSessionManager._http_call("/status", timeout=2)
        failures = failures + 1 if status is None else 0
        if status is not None and status.get("childSessionId") != int(expected):
            await DesktopRecovery.request("RDP 执行会话已改变")
        elif failures >= 3:
            await DesktopRecovery.request("RDP 宿主已失联")
        await asyncio.sleep(2)
