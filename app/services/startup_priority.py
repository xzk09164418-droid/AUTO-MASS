"""Windows 启动调度，仅作用于 MASS 自身进程，使用跨会话共享的单调时钟。"""

import math
import os
import sys
import threading
import time
from collections.abc import Callable

import psutil

STARTUP_SECONDS = 40.0
DEADLINE_ENV = "AUTO_MAS_PRIORITY_UNTIL"
_deadline: float | None = None


def startup_environment() -> dict[str, str]:
    """只传给桥接和任务后端。重试不会重新开始 40 秒计时。"""
    return {} if _deadline is None else {DEADLINE_ENV: str(_deadline)}


def _unchanged() -> None:
    pass


def _startup_limit(created: float) -> float:
    global _deadline
    if _deadline is None:
        inherited = os.environ.pop(DEADLINE_ENV, None)
        limit = time.monotonic() + STARTUP_SECONDS - max(0.0, time.time() - created)
        if inherited is not None:
            try:
                value = float(inherited)
                if math.isfinite(value):
                    limit = min(limit, value)
            except ValueError:
                pass
        _deadline = limit
    return _deadline


def prioritize_startup(
    pid: int | None = None, *, duration: float | None = None
) -> Callable[[], None]:
    """启动期临时请求实时级别。热开窗口仅短暂使用高于正常级别。"""
    if sys.platform != "win32":
        return _unchanged
    inherited = pid is None and os.environ.pop("AUTO_MAS_STARTUP_BOOST", "") == "1"
    try:
        process = psutil.Process(pid)
        original = initial = process.nice()
        if inherited and initial == psutil.ABOVE_NORMAL_PRIORITY_CLASS:
            original = psutil.NORMAL_PRIORITY_CLASS
        if duration is None:
            deadline = _startup_limit(process.create_time())
            choices = (
                psutil.REALTIME_PRIORITY_CLASS,
                psutil.HIGH_PRIORITY_CLASS,
                psutil.ABOVE_NORMAL_PRIORITY_CLASS,
            )
        else:
            deadline = time.monotonic() + min(duration, 5.0)
            choices = (psutil.ABOVE_NORMAL_PRIORITY_CLASS,)
        if initial not in (psutil.NORMAL_PRIORITY_CLASS, psutil.BELOW_NORMAL_PRIORITY_CLASS) and initial == original:
            return _unchanged
        if deadline <= time.monotonic():
            if original != initial:
                process.nice(original)
            return _unchanged
    except (psutil.Error, OSError):
        return _unchanged

    lock = threading.Lock()
    applied = initial
    restore_io = False

    def restore() -> None:
        with lock:
            if timer.finished.is_set():
                return
            timer.cancel()
            try:
                # psutil 校验进程身份。若用户已手动改变优先级，保留用户的新值。
                if process.nice() == applied:
                    process.nice(original)
                if restore_io and process.ionice() == psutil.IOPRIO_NORMAL:
                    process.ionice(psutil.IOPRIO_LOW)
            except (psutil.Error, OSError):
                pass

    # 先装好独立于 Qt / asyncio 事件循环的恢复定时器，再改变优先级。
    timer = threading.Timer(max(0.0, deadline - time.monotonic()), restore)
    timer.daemon = True
    with lock:
        timer.start()
        for priority in choices:
            try:
                process.nice(priority)
                applied = process.nice()
                break
            except (psutil.Error, OSError):
                continue
        try:
            if process.ionice() == psutil.IOPRIO_LOW:
                process.ionice(psutil.IOPRIO_NORMAL)
                restore_io = True
        except (psutil.Error, OSError):
            pass
    return restore
