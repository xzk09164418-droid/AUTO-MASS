"""队列通知的统计窗口；只记录最终结果，不改变调度计划。"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import lcm
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from app.models.task import ScriptItem


SummaryOutcome = Literal["success", "failed", "skipped", "other"]
_OUTCOME_LABELS: dict[SummaryOutcome, str] = {
    "success": "成功",
    "failed": "失败",
    "skipped": "跳过",
    "other": "其他",
}


@dataclass
class SummaryWindow:
    started: datetime
    period: int | None
    fixed: frozenset[str]
    ended: datetime | None = None
    pending: set[str] = field(default_factory=set)
    finished_fixed: set[str] = field(default_factory=set)
    counts: dict[str, Counter[SummaryOutcome]] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    reported: bool = False

    def record(self, script: "ScriptItem") -> None:
        self.names[script.script_id] = script.name
        self.counts.setdefault(script.script_id, Counter())[script_outcome(script)] += 1


class QueueSummaryLedger:
    """未完成的同一队列项保留原窗口，后续执行不会覆盖此前结果。"""

    def __init__(self, started: datetime) -> None:
        self.started = started
        self.windows: list[SummaryWindow] = []
        self.owners: dict[str, SummaryWindow] = {}

    @staticmethod
    def policy(specs: dict[str, tuple[str, int]]) -> tuple[int | None, frozenset[str]]:
        fixed = frozenset(
            key for key, (mode, _) in specs.items() if mode == "fixed_time"
        )
        period = (
            None
            if fixed or not specs
            else lcm(*(minutes for _, minutes in specs.values()))
        )
        return period, fixed

    def observe(
        self,
        specs: dict[str, tuple[str, int]],
        due: list[tuple[str, datetime]],
        now: datetime,
    ) -> None:
        if not self.windows:
            period, fixed = self.policy(specs)
            self.windows.append(SummaryWindow(self.started, period, fixed))
        current = self.windows[-1]
        if current.ended is not None:
            period, fixed = self.policy(specs)
            if current.reported and not current.pending:
                self.windows.pop()
            current = SummaryWindow(current.ended, period, fixed)
            self.windows.append(current)
        elif (
            specs
            and current.period is None
            and not current.fixed
            and not current.counts
            and not current.pending
        ):
            current.period, current.fixed = self.policy(specs)
            current.started = now
        # 先登记到期执行，再封窗；阻塞项只登记一次，保留其原归属。
        for key, scheduled in due:
            if key in self.owners:
                continue
            window = next(
                (
                    w
                    for w in self.windows
                    if w.ended is not None and not w.reported and scheduled < w.ended
                ),
                current,
            )
            window.pending.add(key)
            self.owners[key] = window
        while (
            current.period is not None
            and (now - current.started).total_seconds() >= current.period * 60
        ):
            current.ended = current.started + timedelta(minutes=current.period)
            # 将边界之后才到期的执行转入下一窗，旧的未完成执行仍留在原窗。
            period, fixed = self.policy(specs)
            following = SummaryWindow(current.ended, period, fixed)
            for key in list(current.pending):
                scheduled = next((when for item, when in due if item == key), None)
                if scheduled is not None and scheduled >= current.ended:
                    current.pending.remove(key)
                    following.pending.add(key)
                    self.owners[key] = following
            self.windows.append(following)
            current = following

    def complete(self, key: str, script: "ScriptItem", now: datetime) -> None:
        window = self.owners.pop(key)
        window.pending.remove(key)
        # 窗口归属仍按队列项追踪，通知结果才按脚本合并。
        window.record(script)
        if key in window.fixed:
            window.finished_fixed.add(key)
        if (
            window.ended is None
            and window.fixed
            and window.fixed <= window.finished_fixed
        ):
            window.ended = now

    def take_ready(self) -> list[SummaryWindow]:
        ready = [
            w
            for w in self.windows
            if w.ended is not None and not w.pending and not w.reported
        ]
        # 保留最新窗口用于确定下一窗口起点，标记已发窗口防止重复。
        for window in ready:
            window.reported = True
            if window is not self.windows[-1]:
                self.windows.remove(window)
        return [w for w in ready if w.counts]


def script_outcome(script: "ScriptItem") -> SummaryOutcome:
    """仅用于通知：按脚本和用户的最终状态归类。"""
    if script.status == "跳过":
        return "skipped"
    statuses = [user.status for user in script.user_list]
    if script.status == "异常" or any(status == "异常" for status in statuses):
        return "failed"
    if script.status == "完成" and all(
        status in ("完成", "部分失败") for status in statuses
    ):
        return "success"
    return "other"


def build_queue_summary_text(window: SummaryWindow) -> str:
    """在同一统计窗口内每个脚本只列一次，跨类时保留各结果次数。"""
    groups: dict[SummaryOutcome, list[str]] = {key: [] for key in _OUTCOME_LABELS}
    for script_id, counts in window.counts.items():
        outcome = next(iter(counts)) if len(counts) == 1 else "other"
        detail = "、".join(
            f"{label} {counts[key]} 次"
            for key, label in _OUTCOME_LABELS.items()
            if counts[key]
        )
        groups[outcome].append(f"- {window.names[script_id]}（{detail}）")

    lines = [
        f"开始时间：{window.started:%Y-%m-%d %H:%M:%S}",
        f"结束时间：{window.ended:%Y-%m-%d %H:%M:%S}",
    ]
    for outcome, scripts in groups.items():
        if scripts:
            lines.extend(
                ("", f"{_OUTCOME_LABELS[outcome]}（{len(scripts)} 个脚本）", *scripts)
            )
    return "\n".join(lines)


async def send_queue_summary(window: SummaryWindow, name: str, task_info) -> None:
    from app.core import Config
    from app.core.notify import dispatch_task_report, global_target
    from app.models.notification import NotificationSummary, NotifyPayload

    if not Config.get("Notify", "IfSendStatistic") or not window.counts:
        return
    text = build_queue_summary_text(window)
    await dispatch_task_report(
        NotifyPayload(
            title=f"{name} · 队列汇总",
            text=text,
            summary=NotificationSummary(text=text),
        ),
        [global_target(include_system=False)],
        task_info,
    )
