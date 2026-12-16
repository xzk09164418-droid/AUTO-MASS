"""同一次外部子会话只询问一次。倒计时在提示真正可见后才开始。"""

import math
import time
from contextlib import suppress
from pathlib import Path
from threading import Event

from PySide6.QtCore import (
    Property,
    QObject,
    QRunnable,
    QThreadPool,
    QTimer,
    Signal,
    Slot,
)

from app.services.desktop_owner import release_conflicting_child

PROMPT_SECONDS = 120
RETRY_SECONDS = (2, 5, 15, 30)


class DesktopPrompt(QObject):
    changed = Signal()
    secondsChanged = Signal()
    showRequested = Signal()
    recheck = Signal()
    _finished = Signal(object, object)

    def __init__(self, root: Path, parent: QObject) -> None:
        super().__init__(parent)
        self._root = root
        self._login: tuple[int, int] | None = None
        self._mode = ""
        self._seconds = PROMPT_SECONDS
        self._deadline: float | None = None
        self._pending: Event | None = None
        self._retry_at = 0.0
        self._attempts = 0
        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._tick)
        self._finished.connect(self._complete)

    @Property(str, notify=changed)
    def mode(self) -> str:
        return self._mode

    @Property(int, notify=secondsChanged)
    def seconds(self) -> int:
        return self._seconds

    def clear(self) -> None:
        if self._login is None:
            return
        self._timer.stop()
        if self._pending:
            self._pending.set()
            self._pending = None
        self._login = None
        self._mode = ""
        self._deadline = None
        self._attempts = 0
        self._retry_at = 0.0
        self.changed.emit()

    def observe(self, login: tuple[int, int]) -> None:
        if self._login == login:
            if self._mode == "auto" and time.monotonic() >= self._retry_at:
                self._request()
            return
        self.clear()
        self._login = login
        self._mode = "ask"
        self._seconds = PROMPT_SECONDS
        self.secondsChanged.emit()
        self.changed.emit()
        # 首轮检查可能早于托盘及 QML 的创建。
        QTimer.singleShot(0, self._show_if_needed)

    def _show_if_needed(self) -> None:
        if self._mode == "ask":
            self.showRequested.emit()

    @Slot()
    def presented(self) -> None:
        if self._mode == "ask" and self._deadline is None:
            self._deadline = time.monotonic() + PROMPT_SECONDS
            self._timer.start()

    def _tick(self) -> None:
        if self._deadline is None:
            return
        remaining = max(0, math.ceil(self._deadline - time.monotonic()))
        if self._seconds != remaining:
            self._seconds = remaining
            self.secondsChanged.emit()
        if not remaining:
            self.answer(True)

    @Slot(bool)
    def answer(self, automatic: bool) -> None:
        if self._mode != "ask" or self._deadline is None:
            return
        self._timer.stop()
        self._deadline = None
        self._mode = "auto" if automatic else "manual"
        self.changed.emit()
        if automatic:
            self._request()
        self.recheck.emit()

    def _request(self) -> None:
        if self._pending is not None or self._login is None:
            return
        token = self._pending = Event()
        login = self._login

        def run() -> None:
            try:
                result = not token.is_set() and release_conflicting_child(self._root, login, token)
            except (OSError, ValueError):
                result = None
            with suppress(RuntimeError):
                self._finished.emit(token, result)

        QThreadPool.globalInstance().start(QRunnable.create(run))

    @Slot(object, object)
    def _complete(self, token: Event, result: bool | None) -> None:
        if token is not self._pending:
            return
        self._pending = None
        if result is False:
            self.clear()  # 配置、会话或进程归属已经变化，原选择失效。
        elif result:
            # Windows 已接受注销，等待原会话消失，不重复投递。
            self._retry_at = math.inf
        else:
            self._retry_at = time.monotonic() + RETRY_SECONDS[
                min(self._attempts, len(RETRY_SECONDS) - 1)
            ]
            self._attempts += 1
        self.recheck.emit()
