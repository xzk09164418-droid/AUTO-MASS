"""桌面恢复编排：后端记录进度，主桌面只恢复本安装的子会话和进程。"""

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
POST_RECOVERY_IDLE_SECONDS = 30.0


def _recovery_idle_seconds() -> float:
    raw = os.getenv("AUTO_MAS_RECOVERY_IDLE_SECONDS", "").strip()
    if not raw:
        return POST_RECOVERY_IDLE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return POST_RECOVERY_IDLE_SECONDS
    if not math.isfinite(value) or value < 0:
        return POST_RECOVERY_IDLE_SECONDS
    return value


class _DesktopRecovery:
    def __init__(self) -> None:
        self.frozen = False
        self.restoring = False
        self.startup_claimed = False
        self._request_lock = asyncio.Lock()
        self._store: DesktopRecoveryStore | None = None

    @property
    def store(self) -> DesktopRecoveryStore:
        root = Path.cwd()
        if self._store is None or self._store.install_root != root:
            self._store = DesktopRecoveryStore(root)
        return self._store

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
            "cleanup_restarted_script_ids": sorted(task_info.cleanup_restarted_script_ids),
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
            if task_id in tasks:
                del tasks[task_id]
                store.write("tasks.json", {"tasks": tasks})
            if not tasks and success and not self.restoring:
                control = store.control()
                cleared = {"phase": "idle", "reboot_used": False}
                if control["phase"] == "idle" and control != {**cleared, "version": 1}:
                    store.write("control.json", cleared)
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

    async def request(
        self,
        reason: str,
        *,
        allow_reboot: bool = True,
        checkpoint_overrides: dict[str, str] | None = None,
        cleanup_restarted_overrides: dict[str, list[str]] | None = None,
    ) -> bool:
        if not self.enabled:
            return False
        from app.core.child_session import ChildSessionManager
        from app.core.config import Config
        from app.core.task_manager import TaskManager
        from app.runtime_tasks import RuntimeTasks

        async with self._request_lock:
            if self.frozen:
                return False
            store = self.store
            leases_frozen = False
            previous_tasks: dict[str, Any] | None = None
            try:
                for info in tuple(TaskManager.task_info.values()):
                    self.update_manual_pause(info)
                    if (
                        checkpoint_overrides is not None
                        and info.task_id in checkpoint_overrides
                    ):
                        self.checkpoint(info, checkpoint_overrides[info.task_id])
                    elif 0 <= info.current_index < len(info.script_list):
                        self.checkpoint(
                            info, info.script_list[info.current_index].script_id
                        )
                if cleanup_restarted_overrides:
                    tasks = store.tasks()
                    previous_tasks = {
                        k: dict(v) for k, v in tasks.items()
                    }
                    for task_id, script_ids in cleanup_restarted_overrides.items():
                        if task_id in tasks:
                            tasks[task_id]["cleanup_restarted_script_ids"] = sorted(
                                script_ids
                            )
                    store.write("tasks.json", {"tasks": tasks})
                exported = await ChildSessionManager.freeze_and_export_external_leases()
                leases_frozen = True
                if exported:
                    store.write("external-leases.json", {"leases": exported})
                else:
                    (store.root / "external-leases.json").unlink(missing_ok=True)
                effective_allow_reboot = bool(allow_reboot)
                request_path = store.root / "request.json"
                if request_path.exists():
                    try:
                        existing = store.read("request.json")
                    except (OSError, RecoveryRecordError) as error:
                        if request_path.exists():
                            raise RecoveryRecordError("无法读取已有桌面恢复请求") from error
                    else:
                        if existing.get("allow_reboot") is False:
                            effective_allow_reboot = False
                store.write(
                    "request.json",
                    {"reason": reason, "allow_reboot": effective_allow_reboot},
                )
            except (OSError, RecoveryRecordError):
                if previous_tasks is not None:
                    try:
                        store.write("tasks.json", {"tasks": previous_tasks})
                    except OSError:
                        logger.warning("回滚恢复任务配额记录失败")
                if leases_frozen:
                    await ChildSessionManager.unfreeze_external_leases()
                logger.exception("恢复请求落盘失败，已回滚配额并取消本次冻结提交")
                committed = False
            else:
                self.frozen = True
                Config.power_sign = "NoAction"
                # 请求可能来自队列任务本身，不能在该任务中等待取消自己。
                RuntimeTasks.spawn(
                    TaskManager.stop_task("ALL"), name="desktop-recovery-pause"
                )
                committed = True

        # 可自动处理的断连只记日志，外部桌面借用仍由租约管理器单独通知。
        if committed:
            logger.warning(f"已提交桌面恢复请求：{reason}")
        return committed

    async def restore(self) -> bool:
        """后台初始化完成后恢复一次；返回 True 时禁止额外启动默认队列。"""
        if not self.enabled:
            return False
        control = self.store.control()
        if control["phase"] == "paused":
            self.startup_claimed = True
            return True
        if os.environ.get(RESUME_ENV) != "1":
            return False
        if self.startup_claimed:
            return True
        self.startup_claimed = True
        self.restoring = True
        from app.core.child_session import ChildSessionManager
        from app.core.desktop_runtime import DesktopSessionUnavailable
        from app.core.task_manager import TaskManager

        try:
            lease_path = self.store.root / "external-leases.json"
            if lease_path.is_file():
                try:
                    leases = self.store.read("external-leases.json").get("leases", [])
                except RecoveryRecordError:
                    logger.exception("外部桌面租约记录不可读，跳过租约还原")
                else:
                    if isinstance(leases, list):
                        await ChildSessionManager.restore_external_leases(leases)
                    else:
                        logger.warning("外部桌面租约清单格式错误，跳过租约还原")
                lease_path.unlink(missing_ok=True)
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
                    cleanup_restarted_script_ids=entry.get("cleanup_restarted_script_ids"),
                    post_recovery_idle_seconds=_recovery_idle_seconds(),
                    manual_paused=bool(entry.get("manual_paused", False)),
                    trigger_source="startup_task",
                )
            control["phase"] = "idle"
            self.store.write("control.json", control)
            return True
        except DesktopSessionUnavailable as error:
            # 重放检查点期间桌面再次掉线，已登记的任务与尚未登记的任务都要保留。
            if not self.frozen and not await self.request(f"恢复队列时桌面不可用：{error}"):
                raise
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
    """恢复仅针对本安装创建的同一次登录，不请求或倒计时重启电脑。"""
    from app.services.desktop_owner import current_child_id, owns_child

    check_recovery_needed(clean_exit)
    if session_id is None or current_child_id() != session_id:
        return False
    return await asyncio.to_thread(owns_child, Path.cwd(), session_id)


async def pause_recovery(store: DesktopRecoveryStore, reason: str) -> None:
    control = store.control()
    control.pop("logoff_retry", None)
    control.update(phase="paused", pause_reason=reason)
    store.write("control.json", control)
    # 连接失败不等于运行记录损坏。按原检查点重连，不能重置计数、定时或任务进度。
    logger.warning(f"{reason}。保留记录并自动重试")


def _request_session_logoff(manager: Any, retry: dict, clean_exit: Path | None) -> None:
    import win32ts

    from app.services.desktop_owner import owns_child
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
    if session_logon_time(sid) != retry["logon_time"] or not owns_child(Path.cwd(), sid):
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
                        control.pop("allow_reboot", None)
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
    """保留原恢复记录格式，重建失败时只恢复 MASS，不触发系统电源操作。"""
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
    if (store.root / "request.json").is_file():
        try:
            request = store.read("request.json")
        except RecoveryRecordError:
            await pause_recovery(store, "无法读取桌面恢复请求，已停止恢复")
            return None
        control["allow_reboot"] = request.get("allow_reboot", True) is True
    else:
        control.setdefault("allow_reboot", True)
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
    response = None
    if original is not None:
        if not await confirm_desktop_action(clean_exit, session_id=original):
            logger.warning("子会话不属于本安装，等待占用释放")
            await asyncio.sleep(5)
            return None
        status = await manager._http_call("/status", timeout=2)
        if status and (
            status.get("externalLeaseHolder") or status.get("childSessionId") != original
        ):
            await asyncio.sleep(5)
            return None
        check_recovery_needed(clean_exit)
        if status:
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
            logger.warning(f"注销后重建远程桌面失败（{attempt + 1}/3）")
        else:
            check_recovery_needed(clean_exit)
            if session_id is not None:
                control.pop("allow_reboot", None)
                control["phase"] = "resuming"
                store.write("control.json", control)
                return session_id
        if attempt < 2:
            await asyncio.sleep(5)
    check_recovery_needed(clean_exit)
    if control.get("allow_reboot", True) is False:
        await pause_recovery(store, "残留进程清理失败后未能重建远程桌面，已停止升级整机重启")
        return None
    await pause_recovery(store, "重建分身失败，只恢复本目录的 MASS")
    return None
