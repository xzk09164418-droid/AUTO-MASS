"""桌面恢复编排：后端记录进度，主桌面监督注销、重建及电源升级。"""

import asyncio
import json
import math
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from app.services.desktop_recovery_store import (
    DesktopRecoveryStore,
    RecoveryRecordError,
)
from app.utils import get_logger

logger = get_logger("桌面恢复")
RESUME_ENV = "AUTO_MAS_DESKTOP_RECOVERY"
LOGOFF_WINDOW = 30 * 60
LOGOFF_RETRY_INTERVAL = 10


class _DesktopRecovery:
    def __init__(self) -> None:
        self.frozen = False
        self.restoring = False
        self.startup_claimed = False

    @property
    def store(self) -> DesktopRecoveryStore:
        return DesktopRecoveryStore(Path.cwd())

    @property
    def enabled(self) -> bool:
        return os.name == "nt" and "AUTO_MAS_EXECUTION_SESSION_ID" in os.environ

    def admission(self, *, restoring: bool = False) -> None:
        if not self.enabled:
            return
        control = self.store.control()
        if self.frozen or (control["phase"] != "idle" and not restoring):
            raise RuntimeError("远程桌面恢复中或已暂停，暂不接受新的任务")

    async def confirm_clean_start(self) -> None:
        store = self.store
        if self.frozen or not store.reset_trial.is_file():
            return
        if self.enabled:
            if (store.root / "request.json").exists() or store.control()[
                "phase"
            ] != "idle":
                return
            from app.core.desktop_runtime import ensure_execution_session

            try:
                await ensure_execution_session()
            except Exception as error:
                await pause_recovery(store, f"重置后无法确认任务桌面已就绪: {error}")
                raise
            if (
                self.frozen
                or (store.root / "request.json").exists()
                or store.control()["phase"] != "idle"
            ):
                return
        elif (store.root / "control.json").is_file() and store.control()[
            "phase"
        ] == "paused":
            # 重置已经执行。用户关闭分身后，主桌面后端成功就绪也结束这次故障。
            (store.root / "request.json").unlink(missing_ok=True)
            store.write("control.json", {"phase": "idle", "reboot_used": False})
        store.reset_trial.unlink(missing_ok=True)

    def enroll(self, task_info: Any, *, previous_id: str | None = None) -> None:
        if not self.enabled or task_info.mode != "AutoProxy":
            return
        store = self.store
        if (store.root / "tasks.json").exists():
            tasks = store.tasks()
        else:
            tasks = {}
        entry = {
            "id": task_info.queue_id or task_info.script_id,
            "mode": "CycleRun" if task_info.is_cycle else "AutoProxy",
            "user_id": task_info.user_id,
            "user_ids": sorted(task_info.user_ids)
            if task_info.user_ids is not None
            else None,
            "queue_user_ids": {
                key: sorted(value)
                for key, value in task_info.user_ids_by_script.items()
            }
            if task_info.user_ids_by_script is not None
            else None,
        }
        if previous_id is not None:
            position = store.position(previous_id)
            if position:
                store.save_position(task_info.task_id, position)
            tasks.pop(previous_id, None)
        tasks[task_info.task_id] = entry
        # 首次身份清单必须写成功才允许开始；运行中检查点失败保留旧版本。
        store.write("tasks.json", {"tasks": tasks})

    def checkpoint(self, task_info: Any, script_id: str) -> None:
        if not self.enabled or self.frozen or task_info.mode != "AutoProxy":
            return
        try:
            self.store.save_position(task_info.task_id, script_id)
        except OSError:
            logger.exception("保存任务进度失败，将保留旧检查点")

    def update_manual_pause(self, task_info: Any) -> None:
        if not self.enabled or self.frozen:
            return
        tasks = self.store.tasks()
        if task_info.task_id in tasks:
            tasks[task_info.task_id]["manual_paused"] = task_info.control.paused
            self.store.write("tasks.json", {"tasks": tasks})

    def finish(self, task_id: str, *, success: bool) -> None:
        if not self.enabled or self.frozen:
            return
        try:
            store = self.store
            tasks = store.tasks()
            tasks.pop(task_id, None)
            store.write("tasks.json", {"tasks": tasks})
            if not tasks and success and not self.restoring:
                control = store.control()
                if control["phase"] == "idle":
                    store.write("control.json", {"phase": "idle", "reboot_used": False})
        except (OSError, RecoveryRecordError):
            logger.exception("更新恢复队列记录失败")

    async def notify(self, message: str) -> None:
        logger.error(message)
        try:
            from app.core.notify import dispatch, global_target
            from app.core.notify_channels import initialize_notification_channels
            from app.models.notification import NotifyPayload

            initialize_notification_channels()
            result = await dispatch(
                NotifyPayload(title="AUTO-MAS 远程桌面异常", text=message),
                [global_target(include_system=True)],
            )
            if result.failed:
                logger.warning("远程桌面异常通知有渠道投递失败")
        except Exception:
            logger.exception("远程桌面异常通知发送失败")

    async def request(self, reason: str) -> None:
        if not self.enabled or self.frozen:
            return
        from app.core.config import Config
        from app.core.task_manager import TaskManager
        from app.runtime_tasks import RuntimeTasks

        for info in tuple(TaskManager.task_info.values()):
            self.update_manual_pause(info)
            if 0 <= info.current_index < len(info.script_list):
                self.checkpoint(info, info.script_list[info.current_index].script_id)
        self.frozen = True
        try:
            self.store.write("request.json", {"reason": reason})
        except OSError:
            # 主桌面还会独立监测宿主与后端，不把保存失败当成恢复成功。
            logger.exception("恢复请求落盘失败")
        await self.notify(reason)
        Config.power_sign = "NoAction"
        # 请求可能来自队列任务本身，不能在该任务中等待取消自己。
        RuntimeTasks.spawn(TaskManager.stop_task("ALL"), name="desktop-recovery-pause")

    async def restore(self) -> bool:
        """后台初始化完成后恢复一次；返回 True 时禁止额外启动默认队列。"""
        if not self.enabled:
            return False
        control = self.store.control()
        if control["phase"] == "paused":
            self.store.request_clean_restart("desktop_paused")
            self.startup_claimed = True
            return True
        if os.environ.get(RESUME_ENV) != "1":
            return False
        if self.startup_claimed:
            return True
        self.startup_claimed = True
        self.restoring = True
        from app.core.task_manager import TaskManager

        try:
            tasks = self.store.tasks()
            for task_id, entry in tasks.items():
                await TaskManager.add_task(
                    entry["mode"],
                    entry["id"],
                    resume_from_script_id=self.store.position(task_id),
                    user_id=entry.get("user_id"),
                    user_ids=entry.get("user_ids"),
                    queue_user_ids=entry.get("queue_user_ids"),
                    desktop_recovery_task_id=task_id,
                    manual_paused=bool(entry.get("manual_paused", False)),
                    trigger_source="startup_task",
                )
            control["phase"] = "idle"
            self.store.write("control.json", control)
            return True
        except Exception:
            logger.exception("桌面已恢复，重新加载队列失败，请求独立助手清理运行数据")
            self.frozen = True
            # 主桌面启动独立助手，请求先落盘，停任务受阻也能交接。
            if not self.store.request_clean_restart("queue_restore_failed"):
                await pause_recovery(
                    store=self.store, reason="清理运行数据后队列仍无法还原"
                )
            await TaskManager.stop_task("ALL")
            if not self.store.reset_trial.exists():
                await self.notify(
                    "桌面已恢复，队列还原失败，已请求备份配置并清理运行记录后重启"
                )
            return True
        finally:
            self.restoring = False


DesktopRecovery = _DesktopRecovery()


class DesktopBackendClosed(Exception):
    """本轮后端已经正常退出，无需继续桌面恢复。"""


def check_recovery_needed(clean_exit: Path | None) -> None:
    if clean_exit is not None and clean_exit.exists():
        raise DesktopBackendClosed


async def guard_ready() -> bool:
    """显式实机测试时核实本轮 SYSTEM 回退保护。"""
    test_root = os.environ.get("AUTO_MAS_RECOVERY_TEST_ROOT")
    if test_root is None:
        return True
    if not test_root.strip():
        return False
    script = Path(__file__).resolve().parents[2] / "scripts" / "rdp-recovery-guard.ps1"
    try:
        process = await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Action",
            "Status",
            "-Root",
            test_root,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        logger.exception("无法执行桌面恢复保护检查")
        return False
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=15)
        if process.returncode != 0:
            return False
        status = json.loads(stdout)
        return isinstance(status, dict) and status.get("ready") is True
    except (ValueError, asyncio.TimeoutError):
        return False
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def confirm_desktop_action(
    clean_exit: Path | None, *, session_id: int | None = None
) -> bool:
    arguments = ["-LogoffSession", str(session_id)] if session_id is not None else []
    try:
        process = await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(
                Path(__file__).resolve().parents[2]
                / "scripts"
                / "rdp-reboot-confirm.ps1"
            ),
            *arguments,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        logger.exception("无法显示桌面恢复确认窗口")
        return False
    try:
        async with asyncio.timeout(75):
            while process.returncode is None:
                check_recovery_needed(clean_exit)
                try:
                    await asyncio.wait_for(process.wait(), timeout=1)
                except TimeoutError:
                    continue
            return process.returncode == 0
    except TimeoutError:
        return False
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def pause_recovery(store: DesktopRecoveryStore, reason: str) -> None:
    control = store.control()
    control.pop("logoff_retry", None)
    control.update(phase="paused", pause_reason=reason)
    store.write("control.json", control)
    requested = store.request_clean_restart("desktop_paused")
    action = (
        "将备份配置、清理运行记录并重启 MASS"
        if requested
        else "本轮已尝试重置，等待人工处理"
    )
    try:
        await asyncio.wait_for(DesktopRecovery.notify(f"{reason}。{action}"), timeout=5)
    except TimeoutError:
        logger.warning("恢复通知发送超时，继续处理已落盘的暂停状态")


def _request_session_logoff(manager: Any, retry: dict, clean_exit: Path | None) -> None:
    import win32ts

    from app.utils.platform.windows.session import (
        get_process_session_id,
        session_logon_time,
    )

    sid = retry["session_id"]
    if (
        sid in (0, get_process_session_id())
        or manager.wts_get_child_session_id(strict=True) != sid
    ):
        return
    if session_logon_time(sid) != retry["logon_time"]:
        return
    check_recovery_needed(clean_exit)
    if time.time() < retry["deadline"]:
        # 不等待 Windows 完成注销；下一次观察负责确认，也不会阻塞 30 分钟期限。
        win32ts.WTSLogoffSession(None, sid, False)


def _same_login(retry: dict, login: int) -> bool:
    if retry["logon_time"] is None:
        return login <= retry["observed_at_ns"]
    return login == retry["logon_time"]


async def _retry_session_once(
    manager: Any,
    store: DesktopRecoveryStore,
    control: dict,
    clean_exit: Path | None,
) -> int | None:
    from app.utils.platform.windows.session import session_logon_time

    retry = control["logoff_retry"].copy()
    sid = retry["session_id"]
    current = await asyncio.to_thread(manager.wts_get_child_session_id, strict=True)
    same = current == sid
    if same:
        try:
            login = await asyncio.to_thread(session_logon_time, sid)
        except OSError:
            login = None
        if login is not None:
            same = _same_login(retry, login)
            if same:
                retry["logon_time"] = login

    if not same:
        replacement = await manager._ready_backend_session()
        if (
            await asyncio.to_thread(manager.wts_get_child_session_id, strict=True)
            != replacement
        ):
            return None
        if replacement == sid and _same_login(
            retry, await asyncio.to_thread(session_logon_time, sid)
        ):
            return None  # 短暂查不到编号，随后又查到原登录，不能启动第二份后端。
        return replacement

    if retry["decision"] == "pending":
        check_recovery_needed(clean_exit)
        agreed = await confirm_desktop_action(clean_exit, session_id=sid)
        check_recovery_needed(clean_exit)
        retry["decision"] = "yes" if agreed else "no"
    if retry != control["logoff_retry"]:
        store.write("control.json", {**control, "logoff_retry": retry})
        control["logoff_retry"] = retry

    if retry["decision"] == "yes" and retry["logon_time"] is not None:
        if not await guard_ready():
            raise RuntimeError("恢复保护暂未就绪，等待下次检查")
        await asyncio.to_thread(_request_session_logoff, manager, retry, clean_exit)
    return None


async def retry_residual_session(
    manager: Any,
    store: DesktopRecoveryStore,
    control: dict,
    clean_exit: Path | None,
) -> int | None:
    retry = control["logoff_retry"]
    if not (
        isinstance(retry, dict)
        and type(retry.get("session_id")) is int
        and retry["session_id"] > 0
        and type(retry.get("observed_at_ns")) is int
        and retry["observed_at_ns"] > 0
        and type(retry.get("deadline")) in (int, float)
        and math.isfinite(retry["deadline"])
        and retry.get("decision") in ("pending", "yes", "no")
        and (retry.get("logon_time") is None or type(retry["logon_time"]) is int)
    ):
        await pause_recovery(store, "无法读取强制注销的目标或期限")
        return None
    deadline = retry["deadline"]
    last_error = ""
    try:
        # 单调时钟限制本进程的等待，落盘的截止时间使睡眠或重启后也不能重新计时。
        async with asyncio.timeout(max(0, min(LOGOFF_WINDOW, deadline - time.time()))):
            while time.time() < deadline:
                check_recovery_needed(clean_exit)
                try:
                    replacement = await _retry_session_once(
                        manager, store, control, clean_exit
                    )
                except DesktopBackendClosed:
                    raise
                except Exception as error:
                    if str(error) != last_error:
                        logger.warning(
                            f"桌面会话 {retry['session_id']} 尚未恢复: {error}"
                        )
                        last_error = str(error)
                else:
                    check_recovery_needed(clean_exit)
                    if replacement is not None and time.time() < deadline:
                        control.pop("logoff_retry")
                        control["phase"] = "resuming"
                        store.write("control.json", control)
                        return replacement
                await asyncio.sleep(
                    min(LOGOFF_RETRY_INTERVAL, max(0, deadline - time.time()))
                )
    except TimeoutError:
        pass
    check_recovery_needed(clean_exit)
    await pause_recovery(store, "30 分钟内未能完成桌面会话注销和重建")
    return None


async def rebuild_or_reboot(
    manager: Any, store: DesktopRecoveryStore, *, clean_exit: Path | None = None
) -> int | None:
    """在主桌面执行一次重建；失败才进入用户确认的电脑重启流程。"""
    check_recovery_needed(clean_exit)
    control = store.supervisor_control()
    if store.reset_trial.exists():
        await pause_recovery(store, "保留配置重置后仍无法连接桌面分身")
        return None
    if "logoff_retry" in control:
        return await retry_residual_session(manager, store, control, clean_exit)
    ready = await guard_ready()
    check_recovery_needed(clean_exit)
    if not ready:
        await pause_recovery(store, "实机测试回退保护未就绪")
        return None
    control["phase"] = "recovering"
    store.write("control.json", control)
    from app.utils.platform.windows.session import session_logon_time

    observed_at_ns = time.time_ns()
    try:
        original = await asyncio.to_thread(
            manager.wts_get_child_session_id, strict=True
        )
    except OSError as error:
        check_recovery_needed(clean_exit)
        await pause_recovery(store, f"无法核实待注销的子会话: {error}")
        return None
    original_login = None
    if original is not None:
        try:
            original_login = await asyncio.to_thread(session_logon_time, original)
        except OSError:
            pass  # 掉线期间登录信息可能暂不可读，强制操作前还会重新核实。
    check_recovery_needed(clean_exit)
    response = await manager._http_call(
        "/logoff", method="POST", payload={}, timeout=20
    )
    check_recovery_needed(clean_exit)
    try:
        remaining = await asyncio.to_thread(
            manager.wts_get_child_session_id, strict=True
        )
    except OSError as error:
        check_recovery_needed(clean_exit)
        if original is None:
            await pause_recovery(store, f"注销后无法核实子会话: {error}")
            return None
        logger.warning(
            f"注销后暂时无法查询子会话，将继续核实 Session={original}: {error}"
        )
        remaining = original
    check_recovery_needed(clean_exit)
    if remaining is not None:
        target = (response or {}).get("terminatedSessionId") or original or remaining
        control["logoff_retry"] = {
            "session_id": target,
            "logon_time": original_login if target == original else None,
            "observed_at_ns": observed_at_ns,
            "deadline": time.time() + LOGOFF_WINDOW,
            "decision": "pending",
        }
        store.write("control.json", control)
        return await retry_residual_session(manager, store, control, clean_exit)
    for attempt in range(3):
        check_recovery_needed(clean_exit)
        try:
            session_id = await manager.ensure_connected()
        except Exception:
            check_recovery_needed(clean_exit)
            await DesktopRecovery.notify(f"注销后重建远程桌面失败（{attempt + 1}/3）")
        else:
            check_recovery_needed(clean_exit)
            if session_id is not None:
                control["phase"] = "resuming"
                store.write("control.json", control)
                return session_id
        if attempt < 2:
            await asyncio.sleep(5)
    check_recovery_needed(clean_exit)
    if control["reboot_used"]:
        await pause_recovery(store, "同一故障已自动重启过电脑")
        return None
    ready = await guard_ready()
    check_recovery_needed(clean_exit)
    confirmed = ready and await confirm_desktop_action(clean_exit)
    check_recovery_needed(clean_exit)
    if not confirmed:
        await pause_recovery(
            store, "未获整机重启确认" if ready else "重启前恢复保护未就绪"
        )
        return None
    # 用户确认/倒计时结束后再次检查，不能使用弹窗前的旧保护状态。
    ready = await guard_ready()
    check_recovery_needed(clean_exit)
    if not ready:
        await pause_recovery(store, "重启确认后恢复保护未就绪")
        return None
    control.update(phase="reboot", reboot_used=True)
    store.write("control.json", control)
    # 此安全标记必须可靠落盘，否则无法满足“同一故障最多重启一次”。
    check_recovery_needed(clean_exit)
    try:
        process = await asyncio.create_subprocess_exec(
            "shutdown.exe",
            "/r",
            "/t",
            "0",
            "/d",
            "p:0:0",
            "/c",
            "AUTO-MAS 远程桌面恢复失败，重启后恢复队列",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        rejected = await process.wait() != 0
    except OSError:
        rejected = True
    if rejected:
        await pause_recovery(store, "系统拒绝重启")
    return None
