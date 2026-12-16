#   AUTO-MAS: A Multi-Script, Multi-Config Management and Automation Software
#   Copyright © 2024-2025 DLmaster361
#   Copyright © 2025-2026 AUTO-MAS Team

#   This file is part of AUTO-MAS.

#   AUTO-MAS is free software: you can redistribute it and/or modify
#   it under the terms of the GNU Affero General Public License as
#   published by the Free Software Foundation, either version 3 of
#   the License, or (at your option) any later version.

#   AUTO-MAS is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty
#   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See
#   the GNU Affero General Public License for more details.

#   You should have received a copy of the GNU Affero General Public License
#   along with AUTO-MAS. If not, see <https://www.gnu.org/licenses/>.

#   Contact: DLmaster_361@163.com


import asyncio
import os
import sqlite3
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, Literal

import app.task as task
from app.core.child_session import ChildSessionManager
from app.core.desktop_guard import ensure_desktop_available
from app.core.external_holds import ExternalHoldDeferred, external_holds
from app.models.config import CLASS_BOOK
from app.models.schema import (
    ReplayRecord,
    TaskRuntimeSnapshot,
    TaskRuntimeSnapshotItem,
    TaskStatusOut,
    WSPowerSignData,
    WSTaskCompletedData,
    WSTaskCreatedData,
    WSTaskCyclePreviewData,
    WSTaskInfoUpdatedData,
    WSTaskLogUpdatedData,
    WSTaskNoticeData,
    WSTaskScriptIdentityData,
)
from app.models.task import (
    ScriptItem,
    TaskExecuteBase,
    TaskItem,
    TaskTriggerSource,
    UserItem,
)
from app.runtime_tasks import RuntimeTasks
from app.tools.push_log import build_task_result_text
from app.utils import LazyProxy, get_logger
from app.utils.constants import UTC4
from app.utils.network_policy import require_network_feature

from .config import Config, GeneralConfig
from .queue_control import QueueControl, QueueControlChanged
from .queue_cycle import (
    CycleEntry,
    collect_cycle_entries,
    due_entries,
    format_cycle_time,
    format_next_run,
    is_empty_cycle_time,
    is_script_success,
    next_after_finish,
    next_after_start,
    parse_cycle_time,
    sort_for_preview,
)
from .queue_result_store import prepare_queue_result, save_queue_result
from .queue_summary import (
    QueueSummaryLedger,
    SummaryWindow,
    send_queue_summary,
)
from .ws import MainConnection, Publisher, protocol

System = LazyProxy("app.services", "System")

if TYPE_CHECKING:
    from .notify import TaskCommunitySignNotification

_SCRIPT_TYPE_BY_CLASS = {cls.__name__: key for key, cls in CLASS_BOOK.items()}

_RECENT_RESULTS_MAX = 200
_RECENT_RESULTS_TTL_SECONDS = 1800


@dataclass(frozen=True)
class _ManagerBuildContext:
    """构造脚本调度器所需的额外输入（占用归属与互斥资源）。"""

    script_uid: uuid.UUID
    reservation_owner: str
    root_paths: tuple[Path, ...]
    emulator_key: str | None
    reservations: "_ScriptTaskReservations"

    def reserve_emulator(self, emulator_id: str, index: str) -> bool:
        # 自动识别发生在调度后。用同一所有者补占实例，与手动选中的任务互斥并一起释放。
        return self.reservations.try_acquire(
            self.script_uid, self.reservation_owner, emulator_key=f"{emulator_id}:{index}"
        )


_MANAGER_BOOK: dict[
    type, Callable[[ScriptItem, _ManagerBuildContext], TaskExecuteBase]
] = {
    GeneralConfig: lambda script_item, ctx: task.GeneralManager(
        script_item, reserve_emulator=ctx.reserve_emulator
    ),
}

logger = get_logger("业务调度")

CYCLE_IDLE_SLEEP_SECONDS = 60
CYCLE_MAX_SLEEP_SECONDS = 30
CYCLE_RETRY_SLEEP_SECONDS = 30
CYCLE_PREVIEW_REFRESH_SECONDS = 5
CYCLE_PREVIEW_SIZE = 4


class _ScriptTaskReservations:
    """为脚本任务提供原子、带所有者的进程内占用。"""

    def __init__(self) -> None:
        self._owners: dict[tuple[str, str], str] = {}
        self._owner_keys: dict[str, dict[uuid.UUID, set[tuple[str, str]]]] = {}
        self._reserved_root_paths: dict[tuple[str, str], Path] = {}

    @staticmethod
    def _resource_keys(
        script_uid: uuid.UUID,
        root_paths: tuple[Path, ...],
        emulator_key: str | None,
    ) -> set[tuple[str, str]]:
        keys = {("script", str(script_uid))}
        for root_path in root_paths:
            keys.add(("install-root", _normalize_src_root_path(root_path)))
        if emulator_key is not None:
            keys.add(("emulator", emulator_key))
        return keys

    def try_acquire(
        self,
        script_uid: uuid.UUID,
        owner: str,
        *,
        root_paths: Iterable[Path] = (),
        emulator_key: str | None = None,
    ) -> bool:
        resolved_root_paths = tuple(path.resolve() for path in root_paths)
        keys = self._resource_keys(script_uid, resolved_root_paths, emulator_key)
        if any(self._owners.get(key) not in (None, owner) for key in keys):
            return False

        for key, existing_owner in self._owners.items():
            if key[0] != "install-root" or existing_owner == owner:
                continue
            existing_src_root_path = self._reserved_root_paths.get(key)
            if existing_src_root_path is None:
                continue
            existing_root_path = _normalize_src_root_path(existing_src_root_path)
            for root_path in resolved_root_paths:
                root_path_key = _normalize_src_root_path(root_path)
                if (
                    root_path_key == existing_root_path
                    or _is_relative_src_root(root_path_key, existing_root_path)
                    or _is_relative_src_root(existing_root_path, root_path_key)
                ):
                    return False

        for key in keys:
            self._owners[key] = owner
        self._owner_keys.setdefault(owner, {}).setdefault(script_uid, set()).update(
            keys
        )
        for root_path in resolved_root_paths:
            root_key = ("install-root", _normalize_src_root_path(root_path))
            self._reserved_root_paths[root_key] = root_path
        return True

    def release(self, script_uid: uuid.UUID, owner: str) -> bool:
        script_key = ("script", str(script_uid))
        if self._owners.get(script_key) != owner:
            return False
        keys = self._owner_keys.get(owner, {}).pop(script_uid, set())
        for key in keys:
            key_still_reserved = any(
                key in other_keys
                for other_keys in self._owner_keys.get(owner, {}).values()
            )
            if not key_still_reserved and self._owners.get(key) == owner:
                self._owners.pop(key)
            if key[0] == "install-root" and not key_still_reserved:
                self._reserved_root_paths.pop(key, None)
        if not self._owner_keys.get(owner):
            self._owner_keys.pop(owner, None)
        return True


def _normalize_src_root_path(path: Path) -> str:
    return os.path.normcase(str(path)).casefold()


def _is_relative_src_root(path: Path | str, parent: Path | str) -> bool:
    path = str(path)
    parent = str(parent).rstrip(os.sep)
    return path.startswith(parent + os.sep)


def _exclusive_resources(
    script_config: object,
) -> tuple[tuple[Path, ...], str | None]:
    # 通用脚本不独占安装目录，只按模拟器实例互斥
    return (), _emulator_key(script_config)


def _emulator_key(script_config: object) -> str | None:
    if isinstance(script_config, GeneralConfig):
        if not script_config.get("Game", "Enabled") or (
            script_config.get("Game", "Type") != "Emulator"
        ):
            return None
        emulator_id = script_config.get("Game", "EmulatorId")
        index = script_config.get("Game", "EmulatorIndex")
    else:
        return None
    if emulator_id in (None, "", "-") or index in (None, "", "-"):
        return None
    return f"{emulator_id}:{index}"


@dataclass(eq=False)
class _ReplayRequest:
    script: ScriptItem
    user: UserItem | None
    explicit_reason: bool
    reason: str
    history_paths: list[str]


@dataclass
class TaskInfo(TaskItem):
    control: QueueControl = field(default_factory=QueueControl, init=False, repr=False)
    manual_pause_requested: bool = field(default=False, init=False)
    pause_cleanup_error: str = field(default="", init=False)
    cleanup_failure_script_id: str | None = field(default=None, init=False)
    cleanup_failure_reason: str = field(default="", init=False)
    cleanup_failure_script_completed: bool = field(default=False, init=False)
    cleanup_restarted_script_ids: set[str] = field(
        default_factory=set, init=False, repr=False
    )
    post_recovery_idle_seconds: float = field(default=0.0, init=False, repr=False)
    community_sign_notification: "TaskCommunitySignNotification | None" = field(
        default=None, init=False, repr=False
    )
    replay_cancelled: bool = field(default=False, init=False, repr=False)
    _replay_runs: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _replay_active: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _replay_candidates: dict[str, dict[str, UserItem]] = field(
        default_factory=dict, init=False, repr=False
    )
    _replay_seen: set[tuple[str, str | None]] = field(
        default_factory=set, init=False, repr=False
    )
    _replay_requests: dict[str, dict[str, _ReplayRequest]] = field(
        default_factory=dict, init=False, repr=False
    )

    def begin_script_run(self, script: ScriptItem) -> None:
        from app.core.desktop_recovery import DesktopRecovery

        DesktopRecovery.checkpoint(self, script.script_id)
        self.flush_replays(script)
        previous = self._replay_runs.get(script.script_id)
        self._replay_seen = {key for key in self._replay_seen if key[0] != previous}
        self._replay_runs[script.script_id] = str(uuid.uuid4())
        self._replay_candidates.pop(script.script_id, None)
        self._replay_active.pop(script.script_id, None)
        script.user_list = []
        script.current_index = -1
        # 普通和循环队列均已取得资源并开始执行，清空上一轮用户时不能退回等待。
        script.status = "运行"

    def on_status_changed(
        self, item: UserItem | ScriptItem, previous: str | None, status: str
    ) -> None:
        if self.mode != "AutoProxy" or self.replay_cancelled:
            return
        script = (
            item
            if isinstance(item, ScriptItem)
            else next(
                (
                    script
                    for script in self.script_list
                    if any(user is item for user in script.user_list)
                ),
                None,
            )
        )
        if script is None:
            return
        if isinstance(item, UserItem):
            candidates = self._replay_candidates.setdefault(script.script_id, {})
            if status != "异常":
                candidates.pop(item.user_id, None)
            elif self._replay_active.get(script.script_id, 0):
                candidates[item.user_id] = item
            else:
                self._request_replay(script, item)
        elif status == "异常" and not self._replay_active.get(script.script_id, 0):
            self._request_replay(script)

    def on_user_execution_started(self, script: ScriptItem) -> None:
        self._replay_active[script.script_id] = (
            self._replay_active.get(script.script_id, 0) + 1
        )

    def on_user_execution_finished(self, script: ScriptItem) -> None:
        active = max(0, self._replay_active.get(script.script_id, 0) - 1)
        self._replay_active[script.script_id] = active
        if self.manual_pause_requested:
            self._replay_candidates.pop(script.script_id, None)
            return
        if active:
            return
        candidates = self._replay_candidates.pop(script.script_id, {})
        for user in candidates.values():
            if user.status == "异常":
                self._request_replay(script, user)
        if script.status == "异常":
            self._request_replay(script)

    def _request_replay(
        self,
        script: ScriptItem | None,
        user: UserItem | None = None,
        *,
        reason: str = "",
    ) -> None:
        if self.mode != "AutoProxy" or self.replay_cancelled:
            return
        try:
            if not Config.get("Replay", "Enabled"):
                return
            script_id = script.script_id if script else "scheduler"
            run_id = self._replay_runs.setdefault(script_id, str(uuid.uuid4()))
            key = (run_id, user.user_id if user else None)
            if key in self._replay_seen or (
                user is None and any(seen[0] == run_id for seen in self._replay_seen)
            ):
                return
            self._replay_seen.add(key)
            options = Config.obs_replay_options()
            record = ReplayRecord(
                replayId=str(uuid.uuid4()),
                taskId=self.task_id,
                scriptId=script.script_id if script else None,
                userId=user.user_id if user else None,
                scriptName=script.name if script else "调度任务",
                userName=user.name if user else "",
                failedAt=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                reason=reason or self._replay_reason(user),
                historyPaths=self._replay_history_paths(script, user),
            )
            RuntimeTasks.spawn(
                self._save_replay(options, record), name=f"obs-replay:{record.replayId}"
            )
            if script is not None:
                self._replay_requests.setdefault(script_id, {})[record.replayId] = (
                    _ReplayRequest(
                        script=script,
                        user=user,
                        explicit_reason=bool(reason),
                        reason=record.reason,
                        history_paths=list(record.historyPaths),
                    )
                )
        except Exception as error:
            logger.warning(f"无法安排失败回放: {type(error).__name__}")

    @staticmethod
    def _replay_reason(user: UserItem | None) -> str:
        if user is None:
            return "脚本执行异常"
        return user.result if user.log_record else "账号执行异常"

    @staticmethod
    def _replay_history_paths(
        script: ScriptItem | None, user: UserItem | None
    ) -> list[str]:
        if script is None or user is None:
            return []
        return [
            str(
                Config.build_history_log_path(
                    script_name=script.name,
                    user_name=user.name,
                    log_time=start.astimezone(UTC4),
                ).with_suffix(".json")
            )
            for start in user.log_record
        ]

    def flush_replays(self, script: ScriptItem | None = None) -> None:
        try:
            if script is None:
                pending = list(self._replay_requests.values())
                self._replay_requests.clear()
            else:
                pending = [self._replay_requests.pop(script.script_id, {})]
            for requests in pending:
                for replay_id, request in requests.items():
                    reason = (
                        request.reason
                        if request.explicit_reason
                        else self._replay_reason(request.user)
                    )
                    history_paths = self._replay_history_paths(
                        request.script, request.user
                    )
                    if (
                        reason == request.reason
                        and history_paths == request.history_paths
                    ):
                        continue
                    RuntimeTasks.spawn(
                        self._update_replay(replay_id, reason, history_paths),
                        name=f"obs-replay-update:{replay_id}",
                    )
        except Exception as error:
            logger.warning(f"无法补齐失败回放信息: {type(error).__name__}")

    async def _save_replay(self, options, record: ReplayRecord) -> None:
        from app.services.obs_replay import ObsReplay

        try:
            await ObsReplay.save(options, record)
        except Exception as error:
            logger.warning(f"失败回放未保存: {error}")
            await Publisher.send(
                id=self.task_id,
                type=protocol.TASK_NOTICE,
                data=WSTaskNoticeData(
                    level="warning", message=f"失败回放未保存：{error}"
                ),
            )

    async def _update_replay(
        self, replay_id: str, reason: str, history_paths: list[str]
    ) -> None:
        from app.services.obs_replay import ObsReplay

        await ObsReplay.update_record(
            replay_id, reason=reason, history_paths=history_paths
        )

    async def on_change(self):
        await Publisher.send(
            id=self.task_id,
            type=protocol.TASK_INFO_UPDATED,
            data=WSTaskInfoUpdatedData(
                task_info=self.asdict,
                cycleNextList=[
                    WSTaskCyclePreviewData(**item) for item in self.cycle_next_list
                ],
            ),
        )
        if self.current_index != -1:
            script = self.script_list[self.current_index]
            log = script.log
            if (
                log == self._last_pushed_log
                and script.log_first_line == self._last_pushed_log_first_line
            ):
                return
            if (
                self._last_pushed_log
                and log.startswith(self._last_pushed_log)
                and script.log_first_line == self._last_pushed_log_first_line
            ):
                payload = log[len(self._last_pushed_log) :]
                append = True
                first_line = WSTaskLogUpdatedData.model_fields["firstLine"].default
            else:
                payload = log[-200_000:]
                append = False
                dropped_hint = log[: len(log) - len(payload)]
                first_line = script.log_first_line + dropped_hint.count("\n")
            self._log_seq += 1
            await Publisher.send(
                id=self.task_id,
                type=protocol.TASK_LOG_UPDATED,
                data=WSTaskLogUpdatedData(
                    log=payload,
                    seq=self._log_seq,
                    append=append,
                    firstLine=first_line,
                ),
            )
            self._last_pushed_log = log
            if not append:
                self._last_pushed_log_first_line = script.log_first_line


class Task(TaskExecuteBase):
    wait_for_finalizer_on_cancel = True

    def __init__(
        self,
        task_info: TaskInfo,
        script_identities: list[WSTaskScriptIdentityData],
        script_reservations: _ScriptTaskReservations | None = None,
        script_run_days: list[list[str]] | None = None,
        on_finished: Callable[[TaskStatusOut], None] | None = None,
    ):
        super().__init__()
        self.task_info = task_info
        self.script_identities = script_identities
        self._on_finished = on_finished
        self._result_connection: asyncio.Task[sqlite3.Connection | None] | None = None
        self.script_run_days = script_run_days
        self.run_weekday = datetime.now().strftime("%A")
        self.script_reservations = script_reservations or _ScriptTaskReservations()
        self.is_closing = False
        self._exit_result = "success"
        self._exit_error: str | None = None
        self._queue_run_started = False
        self._queue_before_script_ran = False
        self._queue_after_script_ran = False
        self._queue_script_task: asyncio.Task | None = None
        # 支持全局热键上/下一个任务跳转
        self._active_child_task: asyncio.Task | None = None
        self._pending_nav_offset: int | None = None
        self._external_deferred_cycle: set[str] = set()
        self._manual_cycle_entry: str | None = None
        self._summary_started = datetime.now()
        self._summary_ledger = QueueSummaryLedger(self._summary_started)
        self._summary_complete = False
        self._summary_run_finished = False

    def request_pause(self) -> None:
        self.task_info.control.pause()
        if self.task_info.control.cleaning:
            return
        child = self._active_child_task or self._queue_script_task
        if child is not None and not child.done():
            from app.utils.platform.common.process_scope import (
                request_task_process_stop,
            )

            self.task_info.manual_pause_requested = True
            self.task_info.control.cleaning = True
            self.task_info.control.interrupted = True
            request_task_process_stop(child)
            child.cancel()

    def request_navigate(self, offset: int) -> bool:
        """请求跳转到上一个（offset=-1）或下一个（offset=+1）子任务。"""
        if self.is_closing:
            return False
        if self.task_info.is_cycle:
            return False
        control = self.task_info.control
        if control.all_blocked:
            raise RuntimeError("所有项目均不可用，仅可使用启停键")
        self.request_pause()
        control.navigate(offset, count=len(self.task_info.script_list))
        return True

    def _finish_manual_pause(self, child: asyncio.Task | None) -> None:
        from app.utils.platform.common.process_scope import task_process_stop_failed

        control = self.task_info.control
        control.cleaning = False
        control.error = self.task_info.pause_cleanup_error
        if child is not None and task_process_stop_failed(child):
            control.error = control.error or "进程树未清理干净，禁止继续执行"
        control.touch()

    def _record_error(self, error: str) -> None:
        if self._exit_result == "success":
            self._exit_result = "error"
            self._exit_error = error

    def cancel(self) -> bool:
        self.task_info.replay_cancelled = True
        self.stopped_manually = True
        if (
            self._queue_after_script_ran
            and self._queue_script_task is not None
            and not self._queue_script_task.done()
        ):
            self._queue_script_task.cancel()
        cancelled = super().cancel()
        if cancelled and self._exit_result == "success":
            self._exit_result = "cancelled"
            self._exit_error = "任务执行被取消"
        return cancelled

    async def prepare(self):
        script_ids = [identity.scriptId for identity in self.script_identities]

        self.task_info.script_list = [
            ScriptItem(
                script_id=script_id,
                status="等待",
                name=Config.ScriptConfig[uuid.UUID(script_id)].get("Info", "Name"),
                user_list=(
                    []
                    if self.task_info.mode == "AutoProxy"
                    else [
                        UserItem(
                            user_id=str(uuid.uuid4()), name="暂未加载", status="等待"
                        )
                    ]
                ),
            )
            for script_id in script_ids
        ]
        self.task_info.schedule_on_change()

        if (
            self.task_info.queue_id is not None
            and self._on_finished is not None
            and self._result_connection is None
        ):
            self._result_connection = asyncio.create_task(
                asyncio.to_thread(prepare_queue_result)
            )

        logger.success(
            f"任务 {self.task_info.task_id} 检索完成，包含 {len(self.task_info.script_list)} 个脚本项"
        )

    def _build_task_item(
        self,
        script_item: ScriptItem,
        script_config,
        *,
        script_uid: uuid.UUID,
        reservation_owner: str,
        root_paths: tuple[Path, ...],
        emulator_key: str | None,
    ):
        build = _MANAGER_BOOK.get(type(script_config))
        if build is None:
            return None
        return build(
            script_item,
            _ManagerBuildContext(
                script_uid=script_uid,
                reservation_owner=reservation_owner,
                root_paths=root_paths,
                emulator_key=emulator_key,
                reservations=self.script_reservations,
            ),
        )

    async def _run_cycle_task(self) -> None:
        if self.task_info.queue_id is None:
            raise RuntimeError("循环运行必须指定队列")

        queue_uid = uuid.UUID(self.task_info.queue_id)
        logger.info(f"循环队列开始运行: {queue_uid}")
        try:
            await self.prepare()
            await self._notice_scope_skipped_scripts()
            self._queue_run_started = True
            await self._run_queue_extra_script(
                queue_uid,
                "IfScriptBeforeTask",
                "ScriptBeforeTask",
                "队列运行前脚本",
            )
            while True:
                await self._run_cycle_round(queue_uid)
        finally:
            Config.running_cycle_queue_ids.discard(queue_uid)
            self.task_info.cycle_next_list = []
            logger.info(f"循环队列停止运行: {queue_uid}")

    async def _run_cycle_round(self, queue_uid: uuid.UUID) -> None:
        await self.task_info.control.wait_paused()
        queue = Config.QueueConfig[queue_uid]
        now = datetime.now()
        entries = self._collect_entries(queue_uid)
        self._observe_cycle_summary(queue_uid, entries, now)
        await self._send_ready_summaries(queue_uid)

        for entry in entries:
            queue_item = queue.QueueItem[uuid.UUID(entry.queue_item_id)]
            stored = parse_cycle_time(queue_item.get("Schedule", "NextRunAt"))
            if is_empty_cycle_time(stored) and entry.next_run_at > now:
                await queue_item.set(
                    "Schedule", "NextRunAt", format_cycle_time(entry.next_run_at)
                )

        await self._publish_cycle_preview(entries)

        if not entries:
            await asyncio.sleep(CYCLE_IDLE_SLEEP_SECONDS)
            return

        pending = due_entries(entries)
        # 恢复的中断项不等待它上次执行时预先写入的 NextRunAt。
        recovery_entries = [
            entry
            for entry in entries
            if entry.script_id in self.task_info.desktop_restart_script_ids
            or entry.queue_item_id == self._manual_cycle_entry
        ]
        if recovery_entries:
            recovery_ids = {entry.queue_item_id for entry in recovery_entries}
            pending = recovery_entries + [
                entry for entry in pending if entry.queue_item_id not in recovery_ids
            ]
        if not pending:
            await self._sleep_until(min(entry.next_run_at for entry in entries))
            return

        await self._run_due_entries(queue_uid, pending)

    async def _sleep_until(self, target: datetime) -> None:
        delay = (target - datetime.now()).total_seconds()
        await self.task_info.control.wait_resource(
            asyncio.sleep(max(1.0, min(delay, CYCLE_MAX_SLEEP_SECONDS)))
        )

    async def _run_due_entries(
        self, queue_uid: uuid.UUID, pending: list[CycleEntry]
    ) -> None:
        results: list[str] = []
        control = self.task_info.control
        await control.wait_paused()
        blocked, released = await external_holds.availability(
            [entry.script_id for entry in pending]
        )
        for entry in pending:
            if entry.script_id in blocked:
                self._external_deferred_cycle.add(entry.queue_item_id)
                self.task_info.script_list[entry.index].status = "外部占用，等待释放"
        runnable = [entry for entry in pending if entry.script_id not in blocked]
        runnable.sort(
            key=lambda entry: (
                entry.queue_item_id in self._external_deferred_cycle,
                released.get(entry.script_id, 0)
                if entry.queue_item_id in self._external_deferred_cycle
                else 0,
            )
        )
        if not runnable:
            control.all_blocked = True
            if not control.all_blocked_notified:
                control.all_blocked_notified = True
                control.warn(
                    "暂无可运行项目，请使用启停键切换等待状态",
                    action="blocked",
                    buttons=False,
                )
                return
            # 有限等待还需重新计算循环计划，避免等待占用时错过其他项目的新到期点。
            try:
                await asyncio.wait_for(
                    control.wait_resource(
                        external_holds.wait_changed(
                            [entry.script_id for entry in pending]
                        )
                    ),
                    timeout=CYCLE_MAX_SLEEP_SECONDS,
                )
            except TimeoutError:
                pass
            return
        control.all_blocked = False
        control.all_blocked_notified = False
        for stale in runnable:
            await control.wait_paused()
            # 循环队列相邻两个子任务间隔检查是否有其他程序需要连接本地远程桌面
            released_desktop = await control.wait_resource(
                ChildSessionManager.wait_if_external_requested(
                    boundary_label=f"循环队列[{queue_uid}]子任务间隔"
                )
            )
            if not released_desktop or control.paused:
                return
            entries = self._collect_entries(queue_uid)
            entry = next(
                (e for e in entries if e.queue_item_id == stale.queue_item_id), None
            )
            if entry is None or (
                not entry.is_due
                and entry.script_id not in self.task_info.desktop_restart_script_ids
                and entry.queue_item_id != self._manual_cycle_entry
            ):
                continue
            self.task_info.manual_pause_requested = False
            self.task_info.pause_cleanup_error = ""
            control.index = entry.index
            if entry.queue_item_id == self._manual_cycle_entry:
                self.task_info.external_restart_script_ids.discard(entry.script_id)
                self.task_info.desktop_restart_script_ids.discard(entry.script_id)
            result = await self._run_cycle_entry(queue_uid, entry, entries)
            if control.paused or self.task_info.manual_pause_requested:
                return
            if result != "blocked" and entry.queue_item_id == self._manual_cycle_entry:
                self._manual_cycle_entry = None
            if result != "blocked":
                self._summary_ledger.complete(
                    entry.queue_item_id,
                    self.task_info.script_list[entry.index],
                    datetime.now(),
                )
                self._observe_cycle_summary(
                    queue_uid, self._collect_entries(queue_uid), datetime.now()
                )
                await self._send_ready_summaries(queue_uid)
            if result != "blocked":
                self.task_info.desktop_restart_script_ids.discard(entry.script_id)
            results.append(result)
            if result == "blocked":
                self._external_deferred_cycle.add(entry.queue_item_id)
            else:
                self._external_deferred_cycle.discard(entry.queue_item_id)

        if results and not any(result in ("success", "skipped") for result in results):
            await asyncio.sleep(CYCLE_RETRY_SLEEP_SECONDS)

    def _observe_cycle_summary(self, queue_uid, entries, now) -> None:
        queue = Config.QueueConfig[queue_uid]
        specs = {}
        for entry in entries:
            item = queue.QueueItem[uuid.UUID(entry.queue_item_id)]
            specs[entry.queue_item_id] = (
                item.get("Schedule", "Mode"),
                max(1, int(item.get("Schedule", "IntervalMinutes"))),
            )
        self._summary_ledger.observe(
            specs,
            [
                (entry.queue_item_id, min(entry.next_run_at, now))
                for entry in entries
                if entry.is_due
                or entry.script_id in self.task_info.desktop_restart_script_ids
            ],
            now,
        )

    async def _send_ready_summaries(self, queue_uid) -> None:
        for window in self._summary_ledger.take_ready():
            try:
                await send_queue_summary(
                    window,
                    Config.QueueConfig[queue_uid].get("Info", "Name"),
                    self.task_info,
                )
            except Exception as error:
                logger.opt(exception=True).warning(
                    f"推送队列汇总失败: {type(error).__name__}"
                )

    def _scope_skipped_script_ids(self) -> set[str]:
        scope = self.task_info.user_ids_by_script
        if not scope:
            return set()
        return {script_id for script_id, user_ids in scope.items() if not user_ids}

    async def _notice_scope_skipped_scripts(self) -> None:
        skipped = self._scope_skipped_script_ids()
        if not skipped:
            return
        for script_item in self.task_info.script_list:
            if script_item.script_id not in skipped:
                continue
            script_item.status = "跳过"
            logger.info(f"跳过任务: {script_item.script_id}, 本次未选择任何用户")
            await Publisher.send(
                id=self.task_info.task_id,
                type=protocol.TASK_NOTICE,
                data=WSTaskNoticeData(
                    level="warning",
                    message=f"任务 {script_item.name} 本次未选择任何用户, 已跳过",
                ),
            )

    def _collect_entries(self, queue_uid: uuid.UUID) -> list[CycleEntry]:
        entries = collect_cycle_entries(
            Config.QueueConfig[queue_uid], Config.ScriptConfig, datetime.now()
        )
        skipped = self._scope_skipped_script_ids()
        if not skipped:
            return entries
        return [entry for entry in entries if entry.script_id not in skipped]

    async def _run_cycle_entry(
        self,
        queue_uid: uuid.UUID,
        entry: CycleEntry,
        entries: list[CycleEntry],
    ) -> Literal["success", "failed", "blocked", "skipped"]:
        try:
            queue_item = Config.QueueConfig[queue_uid].QueueItem[
                uuid.UUID(entry.queue_item_id)
            ]
        except KeyError:
            raise RuntimeError(
                "循环队列的结构在运行中被改动，已停止循环，请重新启动"
            ) from None
        script_list = self.task_info.script_list
        if (
            entry.index >= len(script_list)
            or script_list[entry.index].script_id != entry.script_id
        ):
            raise RuntimeError("循环队列的结构在运行中被改动，已停止循环，请重新启动")
        script_uid = uuid.UUID(entry.script_id)
        script_item = script_list[entry.index]

        if script_uid not in Config.ScriptConfig:
            self.task_info.begin_script_run(script_item)
            script_item.status = "异常"
            logger.warning(f"循环跳过: {script_uid} 对应脚本已被删除")
            return "failed"

        script_config = Config.ScriptConfig[script_uid]
        self.task_info.current_index = entry.index
        root_paths, emulator_key = _exclusive_resources(script_config)
        reservation_owner = self.task_info.task_id

        if script_config.is_locked or not self.script_reservations.try_acquire(
            script_uid,
            reservation_owner,
            root_paths=root_paths,
            emulator_key=emulator_key,
        ):
            script_item.status = "等待"
            logger.info(f"循环等待: {entry.script_name} 已被其他任务占用")
            return "blocked"

        started_at = datetime.now()
        previous_started_at = queue_item.get("Data", "LastCycleStartedAt")
        previous_next_run = queue_item.get("Schedule", "NextRunAt")
        success = False
        ChildSessionManager.enter_subtask()
        try:
            await queue_item.set(
                "Data", "LastCycleStartedAt", format_cycle_time(started_at)
            )
            if queue_item.get("Schedule", "IntervalAnchor") == "start":
                await queue_item.set(
                    "Schedule",
                    "NextRunAt",
                    format_next_run(next_after_start(queue_item, started_at)),
                )

            task_item = self._build_task_item(
                script_item,
                script_config,
                script_uid=script_uid,
                reservation_owner=reservation_owner,
                root_paths=root_paths,
                emulator_key=emulator_key,
            )
            if task_item is None:
                script_item.status = "异常"
                logger.error(f"不支持的脚本类型: {type(script_config).__name__}")
            else:
                self.task_info.current_index = entry.index
                script_item.status = "运行"
                logger.info(f"循环任务开始: {script_uid}")
                await self._publish_cycle_preview(entries, running=entry)

                await self._spawn_with_preview(task_item, entry, queue_uid)

                success = is_script_success(
                    script_item.status,
                    (user.status for user in script_item.user_list),
                )
        except (asyncio.CancelledError, QueueControlChanged):
            if (
                not self.task_info.manual_pause_requested
                and not self.task_info.control.paused
            ) or self.is_closing:
                raise
            self._manual_cycle_entry = entry.queue_item_id
            await queue_item.set("Data", "LastCycleStartedAt", previous_started_at)
            await queue_item.set("Schedule", "NextRunAt", previous_next_run)
            script_item.status = "已暂停"
            return "blocked"
        except ExternalHoldDeferred as deferred:
            if deferred.interrupted:
                self.task_info.external_restart_script_ids.add(entry.script_id)
            await queue_item.set("Data", "LastCycleStartedAt", previous_started_at)
            await queue_item.set("Schedule", "NextRunAt", previous_next_run)
            script_item.status = "外部占用，等待释放"
            logger.info(f"循环项目因外部占用延后: {script_uid}")
            return "blocked"
        except Exception as e:
            script_item.status = "异常"
            logger.exception(f"循环任务出现异常: {entry.script_name}: {e}")
        finally:
            ChildSessionManager.exit_subtask()
            self.script_reservations.release(script_uid, reservation_owner)
            self.task_info.flush_replays(script_item)

        if (
            script_item.status == "跳过"
            and script_item.user_list
            and all(user.maintenance_skipped for user in script_item.user_list)
        ):
            await queue_item.set("Data", "LastCycleStartedAt", previous_started_at)
            await self._advance_cycle_after_maintenance(queue_item)
            return "skipped"

        self.task_info.external_restart_script_ids.discard(entry.script_id)
        finished_at = datetime.now()
        await queue_item.set(
            "Data", "LastCycleFinishedAt", format_cycle_time(finished_at)
        )
        if queue_item.get("Schedule", "IntervalAnchor") == "start":
            next_run_at = next_after_start(queue_item, started_at, after=finished_at)
        else:
            next_run_at = next_after_finish(queue_item, finished_at)
        await queue_item.set("Schedule", "NextRunAt", format_next_run(next_run_at))

        if not success:
            logger.warning(f"循环任务未成功: {entry.script_name}")
        return "success" if success else "failed"

    async def _advance_cycle_after_maintenance(self, queue_item) -> None:
        skipped_at = datetime.now()
        if queue_item.get("Schedule", "IntervalAnchor") == "start":
            next_run_at = next_after_start(queue_item, skipped_at)
        else:
            next_run_at = next_after_finish(queue_item, skipped_at)
        await queue_item.set("Schedule", "NextRunAt", format_next_run(next_run_at))

    async def _spawn_with_preview(
        self,
        task_item: TaskExecuteBase,
        entry: CycleEntry,
        queue_uid: uuid.UUID,
    ) -> None:
        def start_child():
            if self.task_info.control.paused:
                raise QueueControlChanged
            self.task_info.begin_script_run(self.task_info.script_list[entry.index])
            child = self.spawn(task_item)
            self._active_child_task = child
            return child

        refresher = RuntimeTasks.spawn(
            self._refresh_preview_while_running(queue_uid, entry),
            name=f"cycle-preview:{self.task_info.task_id}",
        )
        try:
            await external_holds.run(entry.script_id, start_child)
        except asyncio.CancelledError:
            if self._pending_nav_offset is not None and not self.is_closing:
                self._pending_nav_offset = None
                current_task = asyncio.current_task()
                if current_task is not None:
                    while current_task.cancelling():
                        current_task.uncancel()
                logger.info(f"循环队列子任务已响应热键跳过: {entry.script_name}")
                return
            raise
        finally:
            if self.task_info.manual_pause_requested:
                self._finish_manual_pause(self._active_child_task)
            self._active_child_task = None
            if refresher is not None:
                refresher.cancel()

    async def _refresh_preview_while_running(
        self, queue_uid: uuid.UUID, running: CycleEntry
    ) -> None:
        while True:
            await asyncio.sleep(CYCLE_PREVIEW_REFRESH_SECONDS)
            await self._publish_cycle_preview(
                self._collect_entries(queue_uid), running=running
            )

    async def _publish_cycle_preview(
        self, entries: list[CycleEntry], running: CycleEntry | None = None
    ) -> None:
        preview: list[dict] = []
        for entry in sort_for_preview(entries):
            preview.append(
                {
                    "queueItemId": entry.queue_item_id,
                    "scriptId": entry.script_id,
                    "scriptName": entry.script_name,
                    "nextRunAt": format_cycle_time(entry.next_run_at),
                    "isDue": entry.is_due,
                    "isRunning": running is not None
                    and entry.queue_item_id == running.queue_item_id,
                }
            )

        preview.sort(key=lambda item: not item["isRunning"])
        self.task_info.cycle_next_list = preview[:CYCLE_PREVIEW_SIZE]
        self.task_info.schedule_on_change()

    async def _wait_post_recovery_idle(self) -> None:
        if self.task_info.post_recovery_idle_seconds <= 0:
            return
        control = self.task_info.control

        async def yield_desktop(label: str) -> None:
            while True:
                if self.is_closing:
                    raise asyncio.CancelledError
                await control.wait_resource(
                    ChildSessionManager.wait_if_external_requested(boundary_label=label)
                )
                if not ChildSessionManager.has_external_lease_requests():
                    return
                # 控制状态变化可能打断资源等待，不能把中断视为桌面已归还。
                await control.wait_paused()

        await yield_desktop("桌面恢复后外部申请让渡")
        idle_seconds = self.task_info.post_recovery_idle_seconds
        seq = ChildSessionManager.lease_activity_seq()
        deadline = time.monotonic() + idle_seconds
        while True:
            if control.paused:
                await control.wait_paused()
                seq = ChildSessionManager.lease_activity_seq()
                deadline = time.monotonic() + idle_seconds
                continue
            if self.is_closing:
                raise asyncio.CancelledError
            if ChildSessionManager.has_external_lease_requests():
                await yield_desktop("桌面恢复空闲期外部申请让渡")
                # 外部程序借用并归还后重新计满连续空闲缓冲，避免归还瞬间立刻抢跑。
                seq = ChildSessionManager.lease_activity_seq()
                deadline = time.monotonic() + idle_seconds
                continue
            current_seq = ChildSessionManager.lease_activity_seq()
            if current_seq != seq:
                seq = current_seq
                deadline = time.monotonic() + idle_seconds
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.5, remaining))
        self.task_info.post_recovery_idle_seconds = 0.0

    async def main_task(self):
        if self.task_info.is_cycle:
            await self._wait_post_recovery_idle()
            await self._run_cycle_task()
            return

        if self.task_info.mode == "AutoProxy":
            from app.core.notify import TaskCommunitySignNotification
            from app.core.timer import MainTimer

            sign_source = {
                "scheduled_task": "task_scheduled",
                "manual_task": "task_manual",
                "startup_task": "task_startup",
            }.get(self.task_info.trigger_source, "task_manual")
            community_sign = TaskCommunitySignNotification(self.task_info)
            self.task_info.community_sign_notification = community_sign
            MainTimer.schedule_community_for_task(
                source=sign_source, on_completed=community_sign.receive
            )

        await self.prepare()

        if self.task_info.queue_id is not None:
            self._queue_run_started = True
            await self._run_queue_extra_script(
                self.task_info.queue_id,
                "IfScriptBeforeTask",
                "ScriptBeforeTask",
                "队列运行前脚本",
            )

        logger.info(
            f"开始运行任务: {self.task_info.task_id}, 模式: {self.task_info.mode}"
        )

        start_index = 0
        if (
            getattr(self.task_info, "resume_from_script_id", None)
            and self.task_info.queue_id is not None
        ):
            resume_id = str(self.task_info.resume_from_script_id)
            for idx, item in enumerate(self.task_info.script_list):
                if item.script_id == resume_id:
                    start_index = idx
                    break
            else:
                logger.warning(
                    f"未找到 resume_from_script_id={resume_id}，将从队列首项开始执行"
                )

        for i in range(start_index):
            self.task_info.script_list[i].status = "跳过"

        await self._wait_post_recovery_idle()
        await ensure_desktop_available()
        await self._run_script_list(start_index)
        self._summary_run_finished = True

    async def _run_queue_extra_script(
        self, queue_id: str | uuid.UUID, if_key: str, path_key: str, label: str
    ) -> bool:
        queue_uid = uuid.UUID(str(queue_id))
        if queue_uid not in Config.QueueConfig:
            return False
        queue_config = Config.QueueConfig[queue_uid]
        if not queue_config.get("Info", if_key):
            return False
        run_to_completion = if_key == "IfScriptAfterTask" and queue_config.get(
            "Info", "RunAfterScriptOnStop"
        )
        if (self.stopped_manually or self.is_closing) and not run_to_completion:
            return False

        script_path = str(queue_config.get("Info", path_key) or "").strip()
        if not script_path:
            return False

        if if_key == "IfScriptBeforeTask":
            if self._queue_before_script_ran:
                return False
            self._queue_before_script_ran = True
        elif if_key == "IfScriptAfterTask":
            if self._queue_after_script_ran:
                return False
            self._queue_after_script_ran = True

        await Publisher.send(
            id=self.task_info.task_id,
            type=protocol.TASK_NOTICE,
            data=WSTaskNoticeData(level="info", message=f"开始执行{label}"),
        )
        # 只有配置了前后置脚本才加载执行工具，避免启动时连带加载通用专项。
        from app.task.general.tools import execute_script_task
        if run_to_completion:
            # 已退出游戏任务的收尾阶段无需等暂停或桌面借用。根任务的 finalizer 会等待此调用。
            succeeded = await execute_script_task(Path(script_path), label)
            if not succeeded:
                logger.warning(f"{label}执行失败: {script_path}")
                self._record_error(f"{label}执行失败")
            return succeeded
        control = self.task_info.control
        while not self.stopped_manually and not self.is_closing:
            await control.wait_paused()
            if ChildSessionManager.has_external_lease_requests():
                await control.wait_resource(
                    ChildSessionManager.wait_if_external_requested(label)
                )
                continue
            self.task_info.manual_pause_requested = False
            self.task_info.pause_cleanup_error = ""
            script_task = asyncio.create_task(
                execute_script_task(Path(script_path), label)
            )
            self._queue_script_task = script_task
            try:
                succeeded = await script_task
                await Publisher.send(
                    id=self.task_info.task_id,
                    type=protocol.TASK_NOTICE,
                    data=WSTaskNoticeData(
                        level="info" if succeeded else "warning",
                        message=f"{label}执行{'成功' if succeeded else '失败'}",
                    ),
                )
                return succeeded
            except asyncio.CancelledError:
                if (
                    self.task_info.manual_pause_requested
                    and not self.stopped_manually
                    and not self.is_closing
                ):
                    continue
                if self.stopped_manually and if_key == "IfScriptAfterTask":
                    return False
                raise
            finally:
                if self.task_info.manual_pause_requested:
                    self._finish_manual_pause(script_task)
                if self._queue_script_task is script_task:
                    self._queue_script_task = None
        return False

    def _is_script_scheduled_today(self, index: int) -> bool:
        if self.script_run_days is None or index >= len(self.script_run_days):
            return True
        return self.run_weekday in self.script_run_days[index]

    async def _run_script_list(self, start_index: int) -> None:
        idx = start_index
        control = self.task_info.control
        control.index = idx
        has_started_any = False
        deferred: set[int] = set()
        initial_items = list(self.task_info.script_list)
        initial_days = (
            list(self.script_run_days) if self.script_run_days is not None else None
        )

        while 0 <= idx < len(self.task_info.script_list):
            await control.wait_paused()
            idx = control.index
            if control.boundary == "finish":
                self.task_info.script_list[-1].status = "跳过"
                control.boundary = None
                break
            if control.boundary == "restart":
                self.task_info.script_list[:] = initial_items
                if initial_days is not None:
                    self.script_run_days[:] = initial_days
                idx = control.index = 0
                deferred.clear()
                control.boundary = None
                has_started_any = False
            if not 0 <= idx < len(self.task_info.script_list):
                break
            # 只排列本次执行快照；保存的 QueueConfig、用户范围和日期条件不变。
            remaining = self.task_info.script_list[idx:]
            revision = control.revision
            blocked, released = await external_holds.availability(
                [item.script_id for item in remaining]
            )
            if revision != control.revision or control.paused:
                continue
            # 已删除、未选择用户或今天不排期的项仍按原规则跳过，不能被占用拖住。
            blocked_items = {
                id(item)
                for offset, item in enumerate(remaining, start=idx)
                if item.script_id in blocked
                and uuid.UUID(item.script_id) in Config.ScriptConfig
                and self.task_info.script_user_scope(item.script_id) != frozenset()
                and self._is_script_scheduled_today(offset)
            }
            selected_blocked = id(self.task_info.script_list[idx]) in blocked_items
            selected_name = self.task_info.script_list[idx].name
            for item in remaining:
                if id(item) in blocked_items:
                    deferred.add(id(item))
                    item.status = "外部占用，等待释放"
            paired = list(
                zip(
                    remaining,
                    self.script_run_days[idx:]
                    if self.script_run_days is not None
                    else [None] * len(remaining),
                )
            )
            paired.sort(
                key=lambda pair: (
                    2
                    if id(pair[0]) in blocked_items
                    else 1
                    if id(pair[0]) in deferred
                    else 0,
                    released.get(pair[0].script_id, 0)
                    if id(pair[0]) in deferred
                    else 0,
                )
            )
            if paired:
                self.task_info.script_list[idx:] = [pair[0] for pair in paired]
                if self.script_run_days is not None:
                    self.script_run_days[idx:] = [pair[1] for pair in paired]
                self.task_info.schedule_on_change()
            control.all_blocked = bool(paired) and all(
                id(pair[0]) in blocked_items for pair in paired
            )
            if not control.all_blocked:
                control.all_blocked_notified = False
            if control.all_blocked and not control.all_blocked_notified:
                control.all_blocked_notified = True
                control.warn(
                    "暂无可运行项目，请使用启停键切换等待状态",
                    action="blocked",
                    buttons=False,
                )
                continue
            if control.explicit_resume and selected_blocked and not control.all_blocked:
                control.warn(
                    f"{selected_name} 不可用，已延后；下一项 {self.task_info.script_list[idx].name}。到期仍保持暂停",
                    action="unavailable",
                )
                continue
            control.explicit_resume = False
            if id(self.task_info.script_list[idx]) in blocked_items:
                await control.wait_resource(
                    external_holds.wait_changed([item.script_id for item in remaining])
                )
                continue
            # 队列中相邻两个子任务间隔检查是否有其他程序需要连接本地远程桌面，并在其停止使用时机接受回传
            if has_started_any or ChildSessionManager.has_external_lease_requests():
                if ChildSessionManager.has_external_lease_requests():
                    await control.wait_resource(
                        ChildSessionManager.wait_if_external_requested(
                            boundary_label=f"队列任务[{self.task_info.task_id}]子任务间隔"
                        )
                    )
                    continue

            if control.paused:
                continue
            control.boundary = None
            self.task_info.manual_pause_requested = False
            self.task_info.pause_cleanup_error = ""
            if control.interrupted:
                selected_id = self.task_info.script_list[idx].script_id
                self.task_info.external_restart_script_ids.discard(selected_id)
                self.task_info.desktop_restart_script_ids.discard(selected_id)
                control.interrupted = False

            self.task_info.current_index = idx
            script_item = self.task_info.script_list[idx]
            current_script_uid = uuid.UUID(script_item.script_id)

            if current_script_uid not in Config.ScriptConfig:
                script_item.status = "异常"
                self._record_error(f"脚本 {current_script_uid} 已被删除")
                logger.info(f"跳过任务: {current_script_uid}, 该任务对应脚本已被删除")
                await Publisher.send(
                    id=self.task_info.task_id,
                    type=protocol.TASK_NOTICE,
                    data=WSTaskNoticeData(
                        level="error",
                        message=f"任务 {script_item.name} 对应脚本已被删除",
                    ),
                )
                idx += 1
                control.index = idx
                continue

            script_scope = self.task_info.script_user_scope(script_item.script_id)
            if script_scope is not None and not script_scope:
                script_item.status = "跳过"
                logger.info(f"跳过任务: {current_script_uid}, 本次未选择任何用户")
                await Publisher.send(
                    id=self.task_info.task_id,
                    type=protocol.TASK_NOTICE,
                    data=WSTaskNoticeData(
                        level="warning",
                        message=f"任务 {script_item.name} 本次未选择任何用户, 已跳过",
                    ),
                )
                idx += 1
                control.index = idx
                continue

            if not self._is_script_scheduled_today(idx):
                script_item.status = "跳过"
                logger.info(
                    f"跳过任务: {current_script_uid}, 队列项未安排在 {self.run_weekday} 运行"
                )
                idx += 1
                control.index = idx
                continue

            reservation_owner = self.task_info.task_id
            script_config = Config.ScriptConfig[current_script_uid]
            root_paths, emulator_key = _exclusive_resources(script_config)
            if not self.script_reservations.try_acquire(
                current_script_uid,
                reservation_owner,
                root_paths=root_paths,
                emulator_key=emulator_key,
            ):
                script_item.status = "跳过"
                logger.info(
                    f"跳过任务: {current_script_uid}, 该任务已被其他任务调度器锁定"
                )
                await Publisher.send(
                    id=self.task_info.task_id,
                    type=protocol.TASK_NOTICE,
                    data=WSTaskNoticeData(
                        level="warning",
                        message=f"任务 {script_item.name} 已被其他任务调度器锁定",
                    ),
                )
                idx += 1
                control.index = idx
                continue

            nav_offset: int | None = None
            has_started_any = True
            ChildSessionManager.enter_subtask()
            try:
                if script_config.is_locked:
                    script_item.status = "跳过"
                    logger.info(f"跳过任务: {current_script_uid}, 该任务配置已被锁定")
                    await Publisher.send(
                        id=self.task_info.task_id,
                        type=protocol.TASK_NOTICE,
                        data=WSTaskNoticeData(
                            level="warning",
                            message=f"任务 {script_item.name} 已被锁定",
                        ),
                    )
                    idx += 1
                    control.index = idx
                    continue

                script_item.status = "运行"
                logger.info(f"任务开始: {current_script_uid}")

                task_item = self._build_task_item(
                    script_item,
                    script_config,
                    script_uid=current_script_uid,
                    reservation_owner=reservation_owner,
                    root_paths=root_paths,
                    emulator_key=emulator_key,
                )
                if task_item is None:
                    script_item.status = "异常"
                    self._record_error(
                        f"不支持的脚本类型: {type(script_config).__name__}"
                    )
                    logger.error(f"不支持的脚本类型: {type(script_config).__name__}")
                    await Publisher.send(
                        id=self.task_info.task_id,
                        type=protocol.TASK_NOTICE,
                        data=WSTaskNoticeData(level="error", message="脚本类型不支持"),
                    )
                    idx += 1
                    control.index = idx
                    continue

                def start_child():
                    if control.paused or control.index != idx:
                        raise QueueControlChanged
                    self.task_info.begin_script_run(script_item)
                    child = self.spawn(task_item)
                    self._active_child_task = child
                    return child

                try:
                    await external_holds.run(str(current_script_uid), start_child)
                except asyncio.CancelledError:
                    if (
                        self.task_info.manual_pause_requested
                        and not self.is_closing
                    ):
                        script_item.status = "已暂停"
                        nav_offset = 0
                    elif (
                        self._pending_nav_offset is not None and not self.is_closing
                    ):
                        nav_offset = self._pending_nav_offset
                        self._pending_nav_offset = None
                        current_task = asyncio.current_task()
                        if current_task is not None:
                            while current_task.cancelling():
                                current_task.uncancel()
                        script_item.status = "跳过"
                        logger.info(
                            f"已响应全局热键切换任务 (offset={nav_offset:+d}): 中止当前脚本 {script_item.name}"
                        )
                    else:
                        raise
                finally:
                    if self.task_info.manual_pause_requested:
                        self._finish_manual_pause(self._active_child_task)
                    self._active_child_task = None
            except QueueControlChanged:
                script_item.status = "已暂停"
                continue
            except ExternalHoldDeferred as held:
                if held.interrupted:
                    self.task_info.external_restart_script_ids.add(
                        script_item.script_id
                    )
                deferred.add(id(script_item))
                script_item.status = "外部占用，等待释放"
                logger.info(f"项目因外部占用延后: {current_script_uid}")
                continue
            finally:
                ChildSessionManager.exit_subtask()
                self.script_reservations.release(current_script_uid, reservation_owner)
                self.task_info.flush_replays(script_item)

            info = self.task_info
            if info.cleanup_failure_script_id == script_item.script_id:
                from app.core.desktop_recovery import DesktopRecovery

                cleanup_reason = info.cleanup_failure_reason
                script_completed = info.cleanup_failure_script_completed
                info.cleanup_failure_script_id = None
                info.cleanup_failure_reason = ""
                info.cleanup_failure_script_completed = False

                if script_completed and idx + 1 == len(info.script_list):
                    skip_reason = "队列末项已完成，正常结束队列"
                elif not DesktopRecovery.enabled:
                    skip_reason = "桌面恢复未启用"
                elif script_item.script_id in info.cleanup_restarted_script_ids:
                    skip_reason = "该脚本已达到一次清理重启上限"
                elif ChildSessionManager.has_granted_external_lease():
                    skip_reason = "外部程序正在使用桌面"
                else:
                    if script_completed:
                        target_script_id = info.script_list[idx + 1].script_id
                    else:
                        target_script_id = script_item.script_id
                        info.cleanup_restarted_script_ids.add(target_script_id)
                    committed = await DesktopRecovery.request(
                        f"残留进程清理失败（{cleanup_reason}），重启远程桌面后继续",
                        allow_reboot=False,
                        checkpoint_overrides={info.task_id: target_script_id},
                        cleanup_restarted_overrides={
                            info.task_id: sorted(info.cleanup_restarted_script_ids)
                        },
                    )
                    if committed:
                        self.is_closing = True
                        return
                    if not script_completed:
                        info.cleanup_restarted_script_ids.discard(target_script_id)
                    skip_reason = "桌面恢复请求未能提交，已撤销本次重启配额"

                logger.warning(
                    f"脚本 {script_item.name} 残留进程清理失败（{cleanup_reason}），"
                    f"跳过桌面重启：{skip_reason}"
                )
                if not script_completed:
                    script_item.status = "异常"

            self.task_info.external_restart_script_ids.discard(script_item.script_id)
            self.task_info.desktop_restart_script_ids.discard(script_item.script_id)
            if nav_offset is not None:
                idx = control.index
            else:
                idx += 1
                control.index = idx

    async def final_task(self) -> None:
        try:
            await self._finish_task()
        finally:
            # 收尾脚本、通知或发布中断时也要释放尚未使用的连接。
            if self._result_connection is not None:
                db = await self._result_connection
                self._result_connection = None
                if db is not None:
                    await asyncio.to_thread(db.close)

    async def _finish_task(self) -> None:
        self.task_info.flush_replays()

        if self._queue_run_started and self.task_info.queue_id is not None:
            await self._run_queue_extra_script(
                self.task_info.queue_id,
                "IfScriptAfterTask",
                "ScriptAfterTask",
                "队列运行后脚本",
            )

        logger.info(f"任务结束: {self.task_info.task_id}")

        if self.task_info.community_sign_notification is not None:
            self.task_info.community_sign_notification.finish()

        result_text = build_task_result_text(self.task_info.script_list)
        if (
            self.task_info.queue_id is not None
            and self.task_info.mode == "AutoProxy"
            and not self.task_info.is_cycle
            and not self.stopped_manually
            and not self.is_closing
            and self._summary_run_finished
            and not self._summary_complete
        ):
            self._summary_complete = True
            window = SummaryWindow(
                self._summary_started, None, frozenset(), ended=datetime.now()
            )
            for script in self.task_info.script_list:
                window.record(script)
            queue_uid = uuid.UUID(self.task_info.queue_id)
            queue = (
                Config.QueueConfig[queue_uid]
                if queue_uid in Config.QueueConfig
                else None
            )
            try:
                await send_queue_summary(
                    window,
                    queue.get("Info", "Name") if queue else "队列",
                    self.task_info,
                )
            except Exception as error:
                logger.opt(exception=True).warning(
                    f"推送队列汇总失败: {type(error).__name__}"
                )
        final_steps = self.task_info.asdict
        await Publisher.send(
            id=str(self.task_info.task_id),
            type=protocol.TASK_COMPLETED,
            data=WSTaskCompletedData(
                result=result_text,
                outcome=self._exit_result,
                error=self._exit_error,
                task_info=final_steps,
            ),
        )
        if self._on_finished is not None:
            result = TaskStatusOut(
                taskId=str(self.task_info.task_id),
                status=self._exit_result,
                detail=result_text,
                error=self._exit_error,
                mode=self.task_info.mode,
                isCycle=self.task_info.is_cycle,
                queueId=self.task_info.queue_id,
                scriptId=self.task_info.script_id,
                userId=self.task_info.user_id,
                task_info=final_steps,
                finishedAt=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            self._on_finished(result)
            if result.queueId:
                try:
                    db = None
                    if self._result_connection is not None:
                        db = await self._result_connection
                        self._result_connection = None
                    await asyncio.to_thread(save_queue_result, result, db)
                except (OSError, sqlite3.Error) as error:
                    logger.warning(f"保存队列结束快照失败: {error}")

        if (
            not self.is_closing
            and not self.stopped_manually
            and not self.task_info.is_cycle
            and self.task_info.mode == "AutoProxy"
            and self.task_info.queue_id is not None
        ):
            if Config.power_sign == "NoAction":
                queue_uid = uuid.UUID(self.task_info.queue_id)
                if queue_uid not in Config.QueueConfig:
                    logger.info(f"队列 {queue_uid} 已删除，跳过完成后操作")
                    return
                queue_config = Config.QueueConfig[queue_uid]
                Config.power_sign = queue_config.get("Info", "AfterAccomplish")
                Config.power_delay = (
                    queue_config.get("Info", "AfterAccomplishDelay") * 60
                )
                await Publisher.send(
                    id=protocol.ID_MAIN,
                    type=protocol.POWER_SIGN_UPDATED,
                    data=WSPowerSignData(signal=Config.power_sign),
                )

    async def on_crash(self, e: Exception) -> None:
        current = self.task_info.current_index
        script = (
            self.task_info.script_list[current]
            if 0 <= current < len(self.task_info.script_list)
            else None
        )
        self.task_info._request_replay(
            script, reason=f"任务执行异常：{type(e).__name__}: {e}"
        )
        if self._exit_result == "success":
            self._exit_result = "error"
            self._exit_error = f"{type(e).__name__}: {e}"

        logger.exception(f"任务 {self.task_info.task_id} 出现异常: {e}")
        await Publisher.send(
            id=self.task_info.task_id,
            type=protocol.TASK_NOTICE,
            data=WSTaskNoticeData(
                level="error",
                message=f"任务出现异常: {type(e).__name__}: {str(e)}",
            ),
        )


class _TaskManager:
    """业务调度器"""

    def __init__(self):
        self._controlled_queue: str | None = None
        super().__init__()

        self.task_info: Dict[uuid.UUID, TaskInfo] = {}
        self.task_handler: Dict[uuid.UUID, Task] = {}
        self._recent_results: OrderedDict[str, tuple[float, TaskStatusOut]] = (
            OrderedDict()
        )
        self._script_reservations = _ScriptTaskReservations()
        self._cleanup_tasks: set[asyncio.Task[None]] = set()
        self._stop_all_lock = asyncio.Lock()
        self._stopping_all = False
        self._creating_tasks = 0
        self._creating_tasks_idle = asyncio.Event()
        self._creating_tasks_idle.set()
        self._startup_queue_started = False
        self._startup_queue_task: asyncio.Task | None = None
        self._last_standalone_script_idx: int = -1
        self._pending_timed_queue_runs: dict[uuid.UUID, int] = {}
        self._timed_queue_workers: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._queue_finished_at: dict[uuid.UUID, float] = {}

    def is_queue_running(self, queue_id: str | uuid.UUID) -> bool:
        """包含正在停止和收尾的任务，避免上一轮释放资源前再次启动。"""
        return any(info.queue_id == str(queue_id) for info in self.task_info.values())

    def has_pending_timed_queue_run(self, queue_id: str | uuid.UUID) -> bool:
        return uuid.UUID(str(queue_id)) in self._timed_queue_workers

    def defer_timed_queue_run(self, queue_id: uuid.UUID, *, count: int = 1) -> None:
        """保留撞上当前轮的定时请求，整轮收尾后间隔 10 秒依次运行。"""
        if self._stopping_all or any(
            info.queue_id == str(queue_id)
            and getattr(self.task_handler.get(task_id), "is_closing", False)
            for task_id, info in self.task_info.items()
        ):
            return
        self._pending_timed_queue_runs[queue_id] = (
            self._pending_timed_queue_runs.get(queue_id, 0) + count
        )
        if queue_id not in self._timed_queue_workers:
            self._timed_queue_workers[queue_id] = asyncio.create_task(
                self._run_deferred_timed_queue(queue_id)
            )
        logger.info(
            f"队列 {queue_id} 定时已顺延，待运行 {self._pending_timed_queue_runs[queue_id]} 轮"
        )

    async def _run_deferred_timed_queue(self, queue_id: uuid.UUID) -> None:
        consecutive_failures = 0
        initial_finished_at = time.perf_counter()
        try:
            while self._pending_timed_queue_runs.get(queue_id, 0) > 0:
                while self.is_queue_running(queue_id):
                    await asyncio.sleep(0.2)
                if queue_id not in Config.QueueConfig:
                    return
                finished_at = self._queue_finished_at.get(queue_id, initial_finished_at)
                logger.info(f"队列 {queue_id} 将于收尾 10 秒后启动顺延定时")
                remaining = finished_at + 10 - time.perf_counter()
                while remaining > 0:
                    await asyncio.sleep(remaining)
                    remaining = finished_at + 10 - time.perf_counter()
                # 等待期间手动开了一轮时，等该轮完整结束后再重新计时。
                if (
                    self.is_queue_running(queue_id)
                    or self._queue_finished_at.get(queue_id, finished_at) != finished_at
                ):
                    continue
                if queue_id not in Config.QueueConfig:
                    return
                queue = Config.QueueConfig[queue_id]
                if queue.get("Info", "CycleEnabled") or not queue.get(
                    "Info", "TimeEnabled"
                ):
                    return
                try:
                    await self.add_task(
                        "AutoProxy",
                        str(queue_id),
                        new_task_info={
                            "queueId": str(queue_id),
                            "taskName": f"队列 - {queue.get('Info', 'Name')}",
                            "taskType": "顺延定时代理",
                        },
                        trigger_source="scheduled_task",
                    )
                except ValueError:
                    logger.exception(f"队列 {queue_id} 顺延定时配置无效")
                    self._pending_timed_queue_runs.pop(queue_id, None)
                    return
                except Exception as error:
                    if isinstance(error, RuntimeError) and self.is_queue_running(queue_id):
                        continue
                    consecutive_failures += 1
                    delay = min(60, 5 * (2 ** (consecutive_failures - 1)))
                    logger.exception(
                        f"队列 {queue_id} 顺延定时启动失败（第 {consecutive_failures} 次），{delay} 秒后重试"
                    )
                    await asyncio.sleep(delay)
                    continue
                self._pending_timed_queue_runs[queue_id] -= 1
                consecutive_failures = 0
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"队列 {queue_id} 顺延定时启动失败")
        finally:
            if self._timed_queue_workers.get(queue_id) is asyncio.current_task():
                self._timed_queue_workers.pop(queue_id, None)
                if (
                    self._pending_timed_queue_runs.get(queue_id, 0) <= 0
                    or queue_id not in Config.QueueConfig
                    or Config.QueueConfig[queue_id].get("Info", "CycleEnabled")
                    or not Config.QueueConfig[queue_id].get("Info", "TimeEnabled")
                ):
                    self._pending_timed_queue_runs.pop(queue_id, None)

    async def cancel_pending_timed_queue_runs(
        self, queue_id: str | uuid.UUID | None = None
    ) -> None:
        queue_ids = (
            self._timed_queue_workers.keys() | self._pending_timed_queue_runs.keys()
            if queue_id is None
            else [uuid.UUID(str(queue_id))]
        )
        workers = []
        for uid in queue_ids:
            self._pending_timed_queue_runs.pop(uid, None)
            worker = self._timed_queue_workers.pop(uid, None)
            if worker is not None:
                worker.cancel()
                workers.append(worker)
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)

    @staticmethod
    def _queue_script_entries(
        queue_id: uuid.UUID,
    ) -> list[tuple[uuid.UUID, list[str]]]:
        return [
            (uuid.UUID(script_id), list(queue_item.get("Schedule", "Days")))
            for queue_item in Config.QueueConfig[queue_id].QueueItem.values()
            if (script_id := str(queue_item.get("Info", "ScriptId") or "").strip())
            and script_id != "-"
        ]

    @classmethod
    def _queue_script_ids(cls, queue_id: uuid.UUID) -> list[uuid.UUID]:
        return [script_id for script_id, _ in cls._queue_script_entries(queue_id)]

    @staticmethod
    def _script_identity(script_id: uuid.UUID) -> WSTaskScriptIdentityData:
        class_name = type(Config.ScriptConfig[script_id]).__name__
        return WSTaskScriptIdentityData(
            scriptId=str(script_id),
            scriptType=_SCRIPT_TYPE_BY_CLASS.get(class_name, class_name),
        )

    def _scheduled_script_identities(self) -> list[WSTaskScriptIdentityData]:
        identities: dict[uuid.UUID, WSTaskScriptIdentityData] = {}
        for queue_id, queue in Config.QueueConfig.items():
            if queue.get("Info", "CycleEnabled"):
                continue
            if not queue.get("Info", "TimeEnabled"):
                continue
            if not any(
                time_set.get("Info", "Enabled") and time_set.get("Info", "Days")
                for time_set in queue.TimeSet.values()
            ):
                continue

            for script_id in self._queue_script_ids(queue_id):
                if script_id not in Config.ScriptConfig:
                    continue
                identities.setdefault(script_id, self._script_identity(script_id))

        return list(identities.values())

    def _remember_result(self, status: TaskStatusOut) -> None:
        from app.core.desktop_recovery import DesktopRecovery

        DesktopRecovery.finish(status.taskId, success=status.status == "success")
        self._recent_results.pop(status.taskId, None)
        self._recent_results[status.taskId] = (time.monotonic(), status)
        while len(self._recent_results) > _RECENT_RESULTS_MAX:
            self._recent_results.popitem(last=False)

    def _prune_recent_results(self) -> None:
        deadline = time.monotonic() - _RECENT_RESULTS_TTL_SECONDS
        while self._recent_results:
            finished_at, _ = next(iter(self._recent_results.values()))
            if finished_at > deadline:
                break
            self._recent_results.popitem(last=False)

    def get_task_status(self, task_id: str) -> TaskStatusOut | None:
        try:
            task_uid = uuid.UUID(task_id)
        except ValueError:
            return None

        task_info = self.task_info.get(task_uid)
        if task_info is not None:
            handler = self.task_handler.get(task_uid)
            return TaskStatusOut(
                taskId=task_id,
                status="running",
                mode=task_info.mode,
                isCycle=task_info.is_cycle,
                queueId=task_info.queue_id,
                scriptId=task_info.script_id,
                userId=task_info.user_id,
                stopping=bool(handler and handler.is_closing),
            )

        self._prune_recent_results()
        remembered = self._recent_results.get(task_id)
        return remembered[1] if remembered is not None else None

    def get_runtime_snapshot(self, *, include_logs: bool = True) -> TaskRuntimeSnapshot:
        tasks: list[TaskRuntimeSnapshotItem] = []
        for task_uid, task_info in list(self.task_info.items()):
            handler = self.task_handler.get(task_uid)
            tasks.append(
                TaskRuntimeSnapshotItem(
                    taskId=str(task_uid),
                    mode=task_info.mode,
                    isCycle=task_info.is_cycle,
                    queueId=task_info.queue_id,
                    scriptId=task_info.script_id,
                    userId=task_info.user_id,
                    stopping=bool(handler and handler.is_closing),
                    scripts=handler.script_identities if handler else [],
                    queueControlState=task_info.control.state if task_info.queue_id else None,
                    task_info=task_info.asdict,
                    cycleNextList=[
                        WSTaskCyclePreviewData(**item)
                        for item in task_info.cycle_next_list
                    ],
                    log=task_info._last_pushed_log[-200_000:] if include_logs else "",
                    logSeq=task_info._log_seq,
                    logFirstLine=(
                        task_info._last_pushed_log_first_line
                        + task_info._last_pushed_log.count(
                            "\n", 0, max(0, len(task_info._last_pushed_log) - 200_000)
                        )
                        if include_logs else 1
                    ),
                )
            )
        return TaskRuntimeSnapshot(
            tasks=tasks,
            scheduledScripts=self._scheduled_script_identities(),
        )

    def _schedule_clean_task(self, task_uid: uuid.UUID) -> None:
        clean_task = asyncio.create_task(self.clean_task(task_uid))
        self._cleanup_tasks.add(clean_task)

        def _on_done(done_task: asyncio.Task[None]) -> None:
            self._cleanup_tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.error(f"任务收尾异常({task_uid}): {type(exc).__name__}: {exc}")

        clean_task.add_done_callback(_on_done)

    @staticmethod
    def _resolve_target_user(
        script_uid: uuid.UUID, user_id: str | None
    ) -> uuid.UUID | None:
        if user_id is None:
            return None

        script_config = Config.ScriptConfig[script_uid]
        script_name = script_config.get("Info", "Name")
        try:
            user_uid = uuid.UUID(user_id)
        except ValueError as e:
            raise ValueError(f"用户 {user_id} 不属于脚本 {script_name}") from e
        if user_uid not in script_config.UserData:
            raise ValueError(f"用户 {user_id} 不属于脚本 {script_name}")

        user_config = script_config.UserData[user_uid]
        if (
            not user_config.get("Info", "Status")
            or user_config.get("Info", "RemainedDay") == 0
        ):
            raise ValueError(
                f"用户 {user_config.get('Info', 'Name')} 未启用或代理天数已耗尽"
            )
        return user_uid

    def _resolve_target_users(
        self, script_uid: uuid.UUID, user_ids: list[str] | None
    ) -> frozenset[str] | None:
        if user_ids is None:
            return None
        if not user_ids:
            raise ValueError("至少选择一个用户")

        selected: set[str] = set()
        for user_id in user_ids:
            user_uid = self._resolve_target_user(script_uid, user_id)
            if user_uid is not None:
                selected.add(str(user_uid))

        return frozenset(selected)

    def _resolve_queue_user_scope(
        self, queue_id: uuid.UUID, queue_user_ids: dict[str, list[str]]
    ) -> dict[str, frozenset[str]]:
        queue_script_ids = {
            str(script_id) for script_id in self._queue_script_ids(queue_id)
        }
        scope: dict[str, frozenset[str]] = {}
        for script_id, user_ids in queue_user_ids.items():
            if script_id not in queue_script_ids:
                queue_name = Config.QueueConfig[queue_id].get("Info", "Name")
                raise ValueError(f"脚本 {script_id} 不属于队列 {queue_name}")
            if not user_ids:
                scope[script_id] = frozenset()
                continue
            scope[script_id] = (
                self._resolve_target_users(uuid.UUID(script_id), list(user_ids))
                or frozenset()
            )
        return scope

    async def add_task(
        self,
        mode: Literal["AutoProxy", "ScriptConfig", "Update", "CycleRun"],
        id: str,
        new_task_info: dict | None = None,
        resume_from_script_id: str | None = None,
        user_id: str | None = None,
        user_ids: list[str] | None = None,
        queue_user_ids: dict[str, list[str]] | None = None,
        trigger_source: TaskTriggerSource = "manual_task",
        view_only: bool = False,
        instance_idx: int | None = None,
        desktop_recovery_task_id: str | None = None,
        manual_paused: bool = False,
        cleanup_restarted_script_ids: list[str] | None = None,
        post_recovery_idle_seconds: float = 0.0,
    ) -> uuid.UUID:
        from app.core.desktop_recovery import DesktopRecovery

        DesktopRecovery.admission(restoring=desktop_recovery_task_id is not None)
        if mode == "Update":
            require_network_feature("updates")
        from app.core.desktop_runtime import ensure_execution_session

        await ensure_execution_session()
        uid = uuid.UUID(id)

        if self._stopping_all:
            raise RuntimeError("正在停止全部任务，暂不接受新任务")

        if uid in Config.QueueConfig and self.is_queue_running(uid):
            raise RuntimeError(
                f"队列 {Config.QueueConfig[uid].get('Info', 'Name')} 已在运行，请等待本轮结束"
            )

        if user_id is not None and user_ids is not None:
            raise ValueError("多选用户不能与单独运行用户同时使用")

        if (user_id is not None or user_ids is not None) and (
            mode != "AutoProxy" or uid not in Config.ScriptConfig
        ):
            raise ValueError("指定运行用户仅支持脚本的自动代理任务")

        if queue_user_ids is not None and (
            mode not in ("AutoProxy", "CycleRun") or uid not in Config.QueueConfig
        ):
            raise ValueError("按脚本指定运行用户仅支持队列任务")

        is_cycle = mode == "CycleRun"
        exec_mode: Literal["AutoProxy", "ScriptConfig", "Update"] = (
            "AutoProxy" if is_cycle else mode
        )

        if is_cycle:
            if uid not in Config.QueueConfig:
                raise ValueError(f"循环运行的任务 {uid} 必须是调度队列")
            if not Config.QueueConfig[uid].get("Info", "CycleEnabled"):
                raise ValueError(
                    f"队列 {Config.QueueConfig[uid].get('Info', 'Name')} 不是循环队列"
                )
            if uid in Config.running_cycle_queue_ids:
                raise RuntimeError(
                    f"循环队列 {Config.QueueConfig[uid].get('Info', 'Name')} 已在运行"
                )

        selected_user_ids: frozenset[str] | None = None
        selected_user_scope: dict[str, frozenset[str]] | None = None

        if mode in ("ScriptConfig", "Update"):
            if uid in Config.ScriptConfig:
                task_uid = uuid.uuid4()
                queue_id = None
                script_uid = uid
                user_uid = "Default"
            else:
                for script_id, script in Config.ScriptConfig.items():
                    if uid in script.UserData:
                        task_uid = uuid.uuid4()
                        queue_id = None
                        script_uid = script_id
                        user_uid = uid
                        break
                else:
                    raise ValueError(f"任务 {uid} 无法找到对应脚本配置")
        elif uid in Config.QueueConfig:
            task_uid = uuid.uuid4()
            queue_id = uid
            script_uid = None
            user_uid = None
        elif uid in Config.ScriptConfig:
            task_uid = uuid.uuid4()
            queue_id = None
            script_uid = uid
            user_uid = self._resolve_target_user(uid, user_id)
            selected_user_ids = self._resolve_target_users(uid, user_ids)
        else:
            raise ValueError(f"任务 {uid} 无法找到对应脚本配置")

        script_run_days: list[list[str]] | None = None
        if queue_id is not None:
            queue_entries = [
                entry
                for entry in self._queue_script_entries(queue_id)
                if entry[0] in Config.ScriptConfig
            ]
            target_script_ids = [script_id for script_id, _ in queue_entries]
            script_run_days = [days for _, days in queue_entries]
            if queue_user_ids is not None:
                selected_user_scope = self._resolve_queue_user_scope(
                    queue_id, queue_user_ids
                )
        elif script_uid is not None and script_uid in Config.ScriptConfig:
            target_script_ids = [script_uid]
        else:
            target_script_ids = []
        script_identities = [
            self._script_identity(script_id) for script_id in target_script_ids
        ]

        reservation_owner = str(task_uid)
        reservation_acquired = False
        if script_uid is not None:
            script_config = Config.ScriptConfig[script_uid]
            root_paths, emulator_key = _exclusive_resources(script_config)
            if script_config.is_locked or not self._script_reservations.try_acquire(
                script_uid,
                reservation_owner,
                root_paths=root_paths,
                emulator_key=emulator_key,
            ):
                raise RuntimeError(f"任务 {script_config.get('Info', 'Name')} 已在运行")
            reservation_acquired = True

        self._creating_tasks += 1
        self._creating_tasks_idle.clear()
        cycle_reserved = False
        if is_cycle:
            Config.running_cycle_queue_ids.add(uid)
            cycle_reserved = True
        try:
            logger.info(
                f"创建任务: {task_uid}, 模式: {mode}, 触发来源: {trigger_source}"
            )
            self.task_info[task_uid] = TaskInfo(
                mode=exec_mode,
                task_id=str(task_uid),
                queue_id=str(queue_id) if queue_id else None,
                script_id=str(script_uid) if script_uid else None,
                user_id=str(user_uid) if user_uid else None,
                user_ids=selected_user_ids,
                user_ids_by_script=selected_user_scope,
                resume_from_script_id=resume_from_script_id,
                trigger_source=trigger_source,
                is_cycle=is_cycle,
                view_only=view_only and exec_mode == "ScriptConfig",
                instance_idx=instance_idx if exec_mode == "ScriptConfig" else None,
            )
            self.task_info[task_uid].cleanup_restarted_script_ids = set(
                cleanup_restarted_script_ids or ()
            )
            self.task_info[task_uid].post_recovery_idle_seconds = max(
                0.0, float(post_recovery_idle_seconds)
            )
            self.task_handler[task_uid] = Task(
                self.task_info[task_uid],
                script_identities,
                self._script_reservations,
                script_run_days=script_run_days,
                on_finished=self._remember_result,
            )
            if desktop_recovery_task_id is not None:
                restart_id = resume_from_script_id or (
                    str(script_uid) if script_uid else None
                )
                if restart_id is not None:
                    self.task_info[task_uid].desktop_restart_script_ids.add(restart_id)
                    self.task_info[task_uid].external_restart_script_ids.add(restart_id)
            DesktopRecovery.enroll(
                self.task_info[task_uid], previous_id=desktop_recovery_task_id
            )
            if manual_paused:
                self.task_info[task_uid].control.pause()
                DesktopRecovery.update_manual_pause(self.task_info[task_uid])
            await Publisher.send(
                id=protocol.ID_TASK_MANAGER,
                type=protocol.TASK_CREATED,
                data=WSTaskCreatedData(
                    taskId=str(task_uid),
                    mode=mode,
                    scripts=script_identities,
                    queueId=str(queue_id) if queue_id else None,
                    taskName=new_task_info.get("taskName") if new_task_info else None,
                    taskType=new_task_info.get("taskType") if new_task_info else None,
                ),
            )
            self.task_handler[task_uid].execute()
            self._schedule_clean_task(task_uid)
        except BaseException:
            if reservation_acquired and script_uid is not None:
                self._script_reservations.release(script_uid, reservation_owner)
            if cycle_reserved:
                Config.running_cycle_queue_ids.discard(uid)
            self.task_handler.pop(task_uid, None)
            self.task_info.pop(task_uid, None)
            raise
        finally:
            self._creating_tasks -= 1
            if self._creating_tasks == 0:
                self._creating_tasks_idle.set()

        return task_uid

    async def clean_task(self, task_uid: uuid.UUID) -> None:
        task_info = self.task_info[task_uid]
        try:
            await self.task_handler[task_uid].accomplish.wait()
        finally:
            if task_info.script_id is not None:
                self._script_reservations.release(
                    uuid.UUID(task_info.script_id), task_info.task_id
                )

        power_enabled = bool(task_info.mode != "ScriptConfig")
        self.task_info.pop(task_uid, None)
        self.task_handler.pop(task_uid, None)
        if task_info.queue_id is not None:
            self._queue_finished_at[uuid.UUID(task_info.queue_id)] = time.perf_counter()

        if (
            power_enabled
            and not self._stopping_all
            and not self._timed_queue_workers
            and len(self.task_handler) == 0
            and Config.power_sign != "NoAction"
        ):
            logger.info(f"所有任务已结束，准备执行电源操作: {Config.power_sign}")
            from app.core.timer import MainTimer

            await System.start_power_task(before_power=MainTimer.drain_community_tasks)

    async def stop_task(self, task_id: str) -> None:
        logger.info(f"中止任务: {task_id}")

        if task_id == "ALL":
            async with self._stop_all_lock:
                self._stopping_all = True
                Config.power_sign = "NoAction"
                Config.power_delay = 0
                try:
                    # 先取消当前任务并发出受管进程强制清理，再等待其他调度收尾。
                    for task_item in list(self.task_handler.values()):
                        if not task_item.is_closing and task_item.cancel():
                            task_item.is_closing = True
                    await self.cancel_pending_timed_queue_runs()
                    if System.power_task is not None and not System.power_task.done():
                        await System.cancel_power_task()

                    await self._creating_tasks_idle.wait()

                    task_item_list = list(self.task_handler.values())
                    if task_item_list:
                        logger.info("等待全部任务中的子任务结束...")
                    for task_item in task_item_list:
                        if not task_item.is_closing:
                            task_item.cancel()
                            task_item.is_closing = True
                    await asyncio.gather(
                        *(task_item.accomplish.wait() for task_item in task_item_list)
                    )
                    for task_item in task_item_list:
                        logger.info(f"子任务已结束: {task_item.task_info.task_id}")
                    cleanup_tasks = [
                        cleanup for cleanup in self._cleanup_tasks if not cleanup.done()
                    ]
                    if cleanup_tasks:
                        await asyncio.gather(*cleanup_tasks)
                finally:
                    Config.power_sign = "NoAction"
                    Config.power_delay = 0
                    self._stopping_all = False
            await Publisher.send(
                id=protocol.ID_MAIN,
                type=protocol.POWER_SIGN_UPDATED,
                data=WSPowerSignData(signal=Config.power_sign),
            )
        else:
            uid = uuid.UUID(task_id)
            if uid not in self.task_handler:
                logger.info(f"任务 {task_id} 已结束，无需中止")
                return
            if self.task_handler[uid].is_closing:
                raise RuntimeError("任务已在中止中")
            handler = self.task_handler[uid]
            handler.cancel()
            handler.is_closing = True
            queue_id = self.task_info[uid].queue_id
            if queue_id is not None:
                await self.cancel_pending_timed_queue_runs(queue_id)
            logger.info(f"等待任务 {task_id} 结束...")
            await handler.accomplish.wait()
            logger.info(f"任务 {task_id} 已结束")

    # ==================== 全局热键与快捷任务控制 ====================

    def control_snapshot(self) -> dict:
        queues = [
            {
                "id": str(uid),
                "name": q.get("Info", "Name"),
                "isCycle": bool(q.get("Info", "CycleEnabled")),
            }
            for uid, q in Config.QueueConfig.items()
        ]
        if len(queues) == 1:
            self._controlled_queue = queues[0]["id"]
        elif self._controlled_queue not in {q["id"] for q in queues}:
            self._controlled_queue = None
        controls = []
        for handler in self.task_handler.values():
            info = handler.task_info
            control = info.control
            index = info.current_index if info.is_cycle else control.index
            name = (
                info.script_list[index].name
                if 0 <= index < len(info.script_list)
                else "等待队列初始化"
            )
            controls.append(
                control.snapshot(
                    task_id=info.task_id, queue_id=info.queue_id, name=name
                )
            )
        return {
            "queues": queues,
            "selectedQueueId": self._controlled_queue,
            "controls": controls,
        }

    def select_controlled_queue(self, queue_id: str) -> dict:
        if uuid.UUID(queue_id) not in Config.QueueConfig:
            raise ValueError("队列不存在")
        changed = self._controlled_queue != queue_id
        self._controlled_queue = queue_id
        cycle = Config.QueueConfig[uuid.UUID(queue_id)].get("Info", "CycleEnabled")
        return {
            "action": "selected",
            "message": "循环队列不支持上下切换"
            if cycle and changed
            else "已选择受控队列",
            "state": self.control_snapshot(),
        }

    def _controlled_handler(self):
        self.control_snapshot()
        if self._controlled_queue is None:
            raise ValueError("请先在本机与热键中选择受控队列")
        return next(
            (
                h
                for h in self.task_handler.values()
                if h.task_info.queue_id == self._controlled_queue
            ),
            None,
        )

    async def toggle_start_stop(self) -> dict[str, Any]:
        """启停只控制所选队列：未启动则启动，运行则暂停，暂停则继续。"""
        from app.core.desktop_recovery import DesktopRecovery

        handler = self._controlled_handler()
        if handler is None:
            queue = Config.QueueConfig[uuid.UUID(self._controlled_queue)]
            mode = "CycleRun" if queue.get("Info", "CycleEnabled") else "AutoProxy"
            task_id = await self.add_task(
                mode, self._controlled_queue, trigger_source="manual_task"
            )
            return {
                "action": "started",
                "taskId": str(task_id),
                "message": "队列已启动；资源占用期间保持等待",
            }
        if handler.is_closing:
            raise RuntimeError("队列正在退出，请等待收尾")
        control = handler.task_info.control
        if control.paused:
            control.resume()
            message = "已请求继续，执行前将重新检查资源占用"
        else:
            handler.request_pause()
            message = "正在暂停" if control.cleaning else "队列已暂停"
        DesktopRecovery.update_manual_pause(handler.task_info)
        return {
            "action": "controlled",
            "message": message,
            "state": self.control_snapshot(),
        }

    async def control_prompt(self, task_id: str, token: str, action: str) -> dict:
        from app.core.desktop_recovery import DesktopRecovery

        handler = self.task_handler.get(uuid.UUID(task_id))
        if handler is None or handler.is_closing:
            raise ValueError("通知对应的队列已结束")
        handler.task_info.control.act_on_prompt(token, action)
        DesktopRecovery.update_manual_pause(handler.task_info)
        return {
            "action": "controlled",
            "message": "队列保持暂停" if action == "pause" else "已请求继续",
            "state": self.control_snapshot(),
        }

    def control_running_queue(
        self, task_id: str, action: Literal["resume", "previous", "next"]
    ) -> dict:
        """执行页只控制所显示的这一次队列运行。"""
        from app.core.desktop_recovery import DesktopRecovery

        handler = self.task_handler.get(uuid.UUID(task_id))
        if handler is None or handler.is_closing or not handler.task_info.queue_id:
            raise ValueError("这次队列运行已结束或正在停止")
        if action == "resume":
            control = handler.task_info.control
            if not control.paused:
                raise ValueError("队列当前未暂停")
            control.resume()
            message = "已请求继续"
        else:
            if not handler.request_navigate(-1 if action == "previous" else 1):
                raise ValueError("当前队列不能切换托管")
            message = "已移动选择，暂停就绪后点击「继续运行」"
        DesktopRecovery.update_manual_pause(handler.task_info)
        return {"action": "controlled", "message": message}

    async def start_default_task(self) -> dict[str, Any]:
        """启动默认队列（优先首个配置了脚本的队列，否则启动首个脚本）。"""
        for q_uid, queue in Config.QueueConfig.items():
            if self._queue_script_ids(q_uid):
                is_cycle = bool(queue.get("Info", "CycleEnabled"))
                mode: Literal["CycleRun", "AutoProxy"] = (
                    "CycleRun" if is_cycle else "AutoProxy"
                )
                task_uid = await self.add_task(
                    mode, str(q_uid), trigger_source="manual_task"
                )
                return {
                    "action": "started",
                    "targetType": "queue",
                    "targetId": str(q_uid),
                    "taskId": str(task_uid),
                }

        script_uids = list(Config.ScriptConfig.keys())
        if script_uids:
            self._last_standalone_script_idx = 0
            s_uid = script_uids[0]
            task_uid = await self.add_task(
                "AutoProxy", str(s_uid), trigger_source="manual_task"
            )
            return {
                "action": "started",
                "targetType": "script",
                "targetId": str(s_uid),
                "taskId": str(task_uid),
            }

        return {"action": "none", "message": "当前没有可启动的队列或脚本配置"}

    async def navigate_task(self, direction: Literal[-1, 1]) -> dict[str, Any]:
        from app.core.desktop_recovery import DesktopRecovery

        handler = self._controlled_handler()
        queue = Config.QueueConfig[uuid.UUID(self._controlled_queue)]
        if queue.get("Info", "CycleEnabled"):
            return {"action": "ignored", "state": self.control_snapshot()}
        if handler is None:
            return {"action": "none", "message": "所选队列尚未启动，请先使用启停键"}
        if not handler.request_navigate(direction):
            raise RuntimeError("队列正在结束，不能切换")
        DesktopRecovery.update_manual_pause(handler.task_info)
        return {
            "action": "controlled",
            "message": "已移动选择，按启停键继续",
            "state": self.control_snapshot(),
        }

    async def start_startup_queue(self):
        """开始运行启动时运行的调度队列"""
        from app.core.desktop_recovery import DesktopRecovery

        if DesktopRecovery.enabled and (
            DesktopRecovery.startup_claimed
            or DesktopRecovery.store.control()["phase"] != "idle"
        ):
            return

        while (running_task := self._startup_queue_task) is not None:
            logger.info("启动时任务正在等待运行，等待其结束后再判断")
            await asyncio.wait({running_task})

        if self._startup_queue_started:
            logger.info("启动时任务已触发，跳过重复运行")
            return

        self._startup_queue_task = asyncio.current_task()

        try:
            await asyncio.sleep(10)

            if not MainConnection.is_connected:
                logger.info("主 WebSocket 已断开，启动时任务等待下次连接后运行")
                return

            curday = datetime.now().strftime("%Y-%m-%d")

            self._startup_queue_started = True
            logger.info("开始运行启动时任务")
            for uid, queue in Config.QueueConfig.items():
                is_cycle = bool(queue.get("Info", "CycleEnabled"))
                start_mode = "CycleRun" if is_cycle else "AutoProxy"
                task_type = "启动时循环" if is_cycle else "启动时代理"

                StartUpMode = queue.get("Info", "StartUpMode")
                if StartUpMode == "Always":
                    logger.info(f"启动时需要运行的队列：{uid}")
                    try:
                        await TaskManager.add_task(
                            start_mode,
                            str(uid),
                            new_task_info={
                                "queueId": str(uid),
                                "taskName": f"队列 - {queue.get('Info', 'Name')}",
                                "taskType": task_type,
                            },
                            trigger_source="startup_task",
                        )
                    except (RuntimeError, ValueError) as error:
                        logger.error(f"启动时队列 {uid} 无法创建任务：{error}")
                        continue
                    await queue.set("Data", "LastStartupTime", curday)

                elif StartUpMode == "DailyFirst":
                    if queue.get("Data", "LastStartupTime") == curday:
                        logger.info(f"队列 {uid} 已在今日运行过，跳过该次运行")
                        continue

                    logger.info(f"启动时需要运行的队列：{uid}")
                    try:
                        await TaskManager.add_task(
                            start_mode,
                            str(uid),
                            new_task_info={
                                "queueId": str(uid),
                                "taskName": f"队列 - {queue.get('Info', 'Name')}",
                                "taskType": task_type,
                            },
                            trigger_source="startup_task",
                        )
                    except (RuntimeError, ValueError) as error:
                        logger.error(f"启动时队列 {uid} 无法创建任务：{error}")
                        continue
                    await queue.set("Data", "LastStartupTime", curday)

        finally:
            self._startup_queue_task = None

        logger.success("启动时任务开始运行")


TaskManager = _TaskManager()
