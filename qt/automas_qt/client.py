"""Qt 托盘与窗口生命周期，复用浏览器托盘的后端控制接口。"""

from __future__ import annotations

import json
import mmap
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QCursor, QIcon
from PySide6.QtNetwork import QNetworkReply
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from app.services.instance_identity import (
    instance_process_running,
    local_port_listening,
)

from .backend import LINK_RETRY_MS, ROOT_DIR, BackendSupervisor


def logoff_child_session() -> None:
    """完整退出仅注销本目录创建的同一次登录。"""
    from app.services.desktop_owner import logoff_after_shutdown

    logoff_after_shutdown(ROOT_DIR)


class ClientController(QObject):
    showRequested = Signal()
    releaseRequested = Signal()
    quitRequested = Signal()
    errorOccurred = Signal(str)

    def __init__(
        self, backend: BackendSupervisor, parent: QObject | None = None
    ) -> None:
        super().__init__(parent)
        self.backend = backend
        self.window = None
        self._release_token = 0
        self._release_action = ""
        self._tray_theme = None
        self.child_session_enabled = False
        try:
            settings = json.loads(
                (ROOT_DIR / "config/Config.json").read_text(encoding="utf-8")
            )
            child = settings.get("ChildSession") if isinstance(settings, dict) else None
            self.child_session_enabled = (
                isinstance(child, dict) and child.get("Enabled") is True
            )
            start = settings.get("Start", {})
            self.start_hidden = isinstance(start, dict) and start.get("IfMinimizeDirectly") is True
        except (OSError, ValueError, AttributeError):
            self.start_hidden = False
        self.busy = False
        self._control_request = None
        self._restart = False
        self._close_deadline = 0.0
        self._logout_deadline = 0.0
        self._close_sent = False
        self._hidden_for_exit = False
        self._misses = 0
        self._display_prompt = None
        self._workers = ThreadPoolExecutor(max_workers=1)
        self._logout = None
        self._close_timer = QTimer(self)
        self._close_timer.setInterval(500)
        self._close_timer.timeout.connect(self._wait_for_close)
        self.tray = QSystemTrayIcon(
            QIcon(str(ROOT_DIR / "res/icons/AUTO-MAS.ico")), self
        )
        self.tray.setToolTip("AUTO-MAS")
        self.menu = QMenu()
        self._menu_dark = None
        self.actions = {}
        self._add("show", "打开 AUTO-MAS Qt 控制台", self.show_window)
        self.menu.addSeparator()
        self._add(
            "rdp_show",
            "显示 BetterGI 本地远程桌面窗口",
            lambda: self.control("/api/child-session/window", {"visible": True}),
        )
        self._add(
            "rdp_hide",
            "隐藏远程桌面窗口到托盘",
            lambda: self.control("/api/child-session/window", {"visible": False}),
        )
        self.menu.addSeparator()
        self._add(
            "toggle",
            "启停任务队列",
            lambda: self.control("/api/dispatch/navigation/toggle", {}),
        )
        self._add(
            "previous",
            "上一个任务",
            lambda: self.control("/api/dispatch/navigation/previous", {}),
        )
        self._add(
            "next",
            "下一个任务",
            lambda: self.control("/api/dispatch/navigation/next", {}),
        )
        self.menu.addSeparator()
        self._add("frontend", "仅退出前端", self.release_frontend)
        self._add(
            "pause",
            "暂停后端服务（停止队列）",
            lambda: self.control("/api/dispatch/stop", {"taskId": "ALL"}),
        )
        self._add("restart", "强制重启 MAS（清空运行状态）", self.force_restart)
        self._add("exit", "完全退出", self.shutdown_all)
        # Windows 的原生 HMENU 不绘制 Qt 样式，右键时弹出实际的 QMenu。
        if sys.platform != "win32":
            self.tray.setContextMenu(self.menu)
        self.menu.aboutToShow.connect(self._style_menu)
        self.menu.aboutToShow.connect(self._refresh_hotkeys)
        self.tray.activated.connect(self._activated)
        self.tray.show()
        self.errorOccurred.connect(self._show_error)
        backend.eventReceived.connect(self._event)
        backend.desktopPrompt.showRequested.connect(self.show_window)

    def set_window(self, window) -> None:
        if self.window is not None:
            self.window.frontendReleaseFinished.disconnect(self._edits_finished)
            if self._tray_theme is not None:
                self.window.trayDarkChanged.disconnect(self._sync_tray_theme)
        self.window = window
        if window is not None:
            window.frontendReleaseFinished.connect(self._edits_finished)
        self.tray.setToolTip(
            "AUTO-MAS（前端已打开）" if window is not None else "AUTO-MAS（前端已退出，后端仍在运行）"
        )
        if sys.platform != "win32":
            return
        if window is None:
            self._tray_theme = None
            return
        # The RDP host can read the live theme even before either tray opens.
        self._tray_theme = mmap.mmap(-1, 1, tagname=r"Local\AutoMas.QtTrayDark")
        window.trayDarkChanged.connect(self._sync_tray_theme)
        self._sync_tray_theme()

    def _sync_tray_theme(self) -> None:
        if self._tray_theme is not None:
            self._tray_theme[0] = int(self.window.property("trayDark"))

    def _style_menu(self) -> None:
        dark = (
            self.window.property("trayDark")
            if self.window is not None
            else QApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
        )
        if dark == self._menu_dark:
            return
        self._menu_dark = dark
        paper, ink, hair, accent = (
            ("#1c272c", "#e0e3dc", "#536166", "#e07a2c")
            if dark
            else ("#f6f4f1", "#0b0c0b", "#aaa59a", "#e8701f")
        )
        self.menu.setStyleSheet(f"""
            QMenu {{ background: {paper}; color: {ink}; border: 1px solid {hair};
                    border-top: 3px solid {accent}; padding: 5px 0;
                    font-family: "Microsoft YaHei UI"; font-size: 10pt; }}
            QMenu::item {{ padding: 6px 22px 6px 16px; border-left: 3px solid transparent; }}
            QMenu::item:selected {{ background: {ink}; color: {paper}; border-left-color: {accent}; }}
            QMenu::item:disabled {{ color: {hair}; }}
            QMenu::separator {{ height: 1px; background: {hair}; margin: 4px 12px; }}
        """)

    def _refresh_hotkeys(self) -> None:
        if self.busy or self.backend.status != "ready":
            return
        port, process = self.backend.port, self.backend._process

        def current() -> bool:
            return (
                not self.busy
                and self.backend.status == "ready"
                and port == self.backend.port
                and process is self.backend._process
                and (process is None or process.poll() is None)
            )

        def loaded(result):
            if not current() or not self._ok(result):
                return
            keys = result.get("data", {}).get("Hotkey", {})
            for action, label, key in (
                ("toggle", "启停任务队列", "ToggleStartStop"),
                ("previous", "上一个任务", "PreviousTask"),
                ("next", "下一个任务", "NextTask"),
            ):
                shortcut = keys.get(key) if keys.get("Enabled", True) else None
                self.actions[action].setText(
                    label + (f" ({shortcut})" if shortcut else "")
                )

        def verified(result):
            if not current():
                return
            if result.get("instanceId") != self.backend._expected_id or not result.get("ready"):
                self.backend.check_connection()
                return
            self.backend.call("/api/setting/get", {}, loaded)

        # 菜单立即弹出。刷新热键前先确认端口未易主，忽略旧连接的迟到响应。
        self.backend.call("/api/core/health", None, verified, timeout=1500)

    def _add(self, key, label, action) -> None:
        item = self.menu.addAction(label)
        item.triggered.connect(action)
        self.actions[key] = item

    def _activated(self, reason) -> None:
        if (
            sys.platform == "win32"
            and reason == QSystemTrayIcon.ActivationReason.Context
        ):
            if self.actions["exit"].isEnabled():
                self.menu.popup(QCursor.pos())
            return
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_window()

    @Slot()
    def show_window(self) -> None:
        if self.busy and not self._can_show_during_control():
            return
        if self._release_action == "frontend":
            self._release_action = ""
        if self.backend._replaced:
            self.backend.start()
        self.showRequested.emit()
        if self.window:
            self.window.showNormal()
            self.window.raise_()
            self.window.requestActivate()

    @Slot()
    def release_frontend(self) -> None:
        if (
            (self.busy and self._control_request is None)
            or self._release_action
            or self.window is None
        ):
            return
        self.backend.desktopPrompt.answer(True)
        # 无托盘时也能通过再次启动控制台，经本地单实例连接重建窗口。
        self._prepare_release("frontend")

    def _prepare_release(self, action: str) -> None:
        self._release_token += 1
        self._release_action = action
        if self.window is None:
            self._edits_finished(self._release_token, True)
            return
        # 先响应关闭。保存失败仍由 _edits_finished 恢复原窗口和未保存编辑。
        if action == "frontend":
            self.window.hide()
        self.window.prepareFrontendRelease(self._release_token)

    @Slot(int, bool)
    def _edits_finished(self, token: int, ok: bool) -> None:
        if token != self._release_token or not self._release_action:
            return
        action, self._release_action = self._release_action, ""
        if not ok:
            if action == "all":
                self._hidden_for_exit = False
                self._set_busy(False)
            if self.window:
                self.window.showNormal()
                self.window.requestActivate()
            box = QMessageBox(
                QMessageBox.Icon.Warning,
                "编辑尚未保存",
                "保存未完成，可以返回修改或放弃未保存的编辑。",
            )
            keep = box.addButton("返回修改", QMessageBox.ButtonRole.RejectRole)
            discard = box.addButton(
                "放弃修改并退出", QMessageBox.ButtonRole.DestructiveRole
            )
            box.setDefaultButton(keep)
            box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

            def answered() -> None:
                if box.clickedButton() != discard or token != self._release_token:
                    return
                if action == "frontend":
                    self.releaseRequested.emit()
                else:
                    self._set_busy(True)
                    if self.window:
                        self._hidden_for_exit = self.window.isVisible()
                        self.window.hide()
                    self._close_backend()

            box.finished.connect(answered)
            self._error_box = box
            box.open()
        elif action == "frontend":
            self.releaseRequested.emit()
        else:
            self._close_backend()

    def _can_show_during_control(self) -> bool:
        return self._control_request is not None and self.backend.status == "ready"

    def _set_busy(self, value: bool) -> None:
        self.busy = value
        for key, action in self.actions.items():
            action.setEnabled(
                not value
                or (key == "exit" and self._control_request is not None)
                or (key == "show" and self._can_show_during_control())
            )

    def _show_error(self, text: str) -> None:
        box = QMessageBox(QMessageBox.Icon.Warning, "AUTO-MAS 操作未完成", text)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.open()
        self._error_box = box

    def _fail(self, text: str) -> None:
        self._close_timer.stop()
        self._control_request = None
        self.backend.cancel_close()
        reopen = self._hidden_for_exit
        self._hidden_for_exit = False
        self._set_busy(False)
        if reopen:
            if self.window:
                self.window.showNormal()
            else:
                self.show_window()
        self.errorOccurred.emit(text)

    @staticmethod
    def _ok(result: dict) -> bool:
        return (
            result.get("code", 200) == 200
            and result.get("success", True) is not False
            and result.get("status") != "error"
        )

    def control(self, path: str, body: dict) -> None:
        if self.busy:
            return
        request = self._control_request = object()
        self._set_busy(True)
        process = self.backend._process
        retries = iter(LINK_RETRY_MS)

        def reconnect() -> None:
            self._control_request = None
            self._set_busy(False)
            self.backend.check_connection()

        def check() -> None:
            if self._control_request is request:
                self.backend.call("/api/core/health", None, health, timeout=1500)

        def health(result):
            if self._control_request is not request:
                return
            # 只重试发送前的身份核对，不能把上一个进程的切换请求延后投给新队列。
            if process is not self.backend._process or (
                process is not None and process.poll() is not None
            ):
                reconnect()
                return
            if result.get("instanceId") != self.backend._expected_id or not result.get("ready"):
                delay = next(retries, None)
                if delay is None or result.get("instanceId") not in (None, self.backend._expected_id):
                    reconnect()
                else:
                    self.backend.check_connection()
                    QTimer.singleShot(delay, check)
                return
            self.backend.call(path, body, done, timeout=120000)

        def done(result):
            if self._control_request is not request:
                return
            if result.get("transportError") and not result.get("code"):
                # 操作可能已经执行，连接恢复后只刷新状态，不重放命令。
                reconnect()
                return
            self._control_request = None
            self._set_busy(False)
            if not self._ok(result):
                self.errorOccurred.emit(str(result.get("message") or "后端操作失败"))
            elif path == "/api/dispatch/stop":
                self.tray.setToolTip("AUTO-MAS（队列已停止，后端仍在运行）")

        check()

    def shutdown_all(self, *, restart: bool = False) -> None:
        if self.busy and self._control_request is None:
            return
        # 完全退出本身会停止所有任务，在途控制的迟到回复不能再次启用托盘。
        self._control_request = None
        self._set_busy(True)
        self._restart = restart
        self._hidden_for_exit = bool(self.window and self.window.isVisible())
        if self._hidden_for_exit:
            self.window.hide()
        self._prepare_release("all")

    def _close_backend(self) -> None:
        self._close_sent = False
        self._close_timer.setInterval(500)
        self._misses = 0
        self._close_deadline = time.monotonic() + 120
        try:
            config = json.loads(
                (ROOT_DIR / "config/Config.json").read_text(encoding="utf-8")
            )
            child = config.get("ChildSession") if isinstance(config, dict) else None
            self._close_child = isinstance(child, dict) and child.get("Enabled") is True
        except FileNotFoundError:
            self._close_child = False
        except (OSError, ValueError) as error:
            self._fail(str(error))
            return

        def health(result):
            if result.get("instanceId") != self.backend._expected_id:
                # 短时断连或端口易主，继续核对退出状态，绝不向未知服务发送关闭请求。
                self._close_timer.start()
                return
            self._send_close()

        self.backend.begin_close()
        self.backend.call("/api/core/health", None, health)

    def _send_close(self) -> None:
        def accepted(result):
            # 服务可能在关闭响应送达前断开，仍须用独立健康检查确认退出。
            if result.get("transportError") and not result.get("code"):
                # 仅在重新核实仍是本安装的服务后，才可补发幂等的关闭请求。
                self._close_sent = False
                self._close_timer.start(500)
                return
            if not self._ok(result):
                self._fail(str(result.get("message") or "后端拒绝退出"))
                return
            # 表单已保存且后端已接受退出，此时可并行回收页面。若后续清理
            # 失败，托盘按正常唤起路径重建窗口，不会丢失未提交的编辑。
            if self.window:
                self.releaseRequested.emit()
            self._close_timer.setInterval(50)
            self._close_timer.start()

        self._close_sent = True
        self.backend.call("/api/core/close", {}, accepted, timeout=120000)

    def _wait_for_close(self) -> None:
        self._close_timer.stop()
        if time.monotonic() >= self._close_deadline:
            self._fail("后端尚未完成清理，已保留托盘，请查看日志后重试。")
            return

        def finished():
            self.backend.shutdown()
            if self._close_child:
                self._logout_deadline = time.monotonic() + 30.0
                if self._logout is None or self._logout.done():
                    self._logout = self._workers.submit(logoff_child_session)
            else:
                self._logout = None
            self._finish_close()

        # 已请求退出且监听已释放时，不必阻塞在下一次空端口连接上。
        # 仍需同时确认自有进程和本目录的两个角色均已退出。
        owned = self.backend._process
        if self._close_sent and self.backend._stopping:
            if owned is not None and owned.poll() is None:
                self._close_timer.start()
                return
            # 托盘接管已有后端时没有 Popen，也可以先核对两个角色的互斥锁。
            if instance_process_running(ROOT_DIR):
                self._close_timer.start()
                return
            if local_port_listening(self.backend.port) is False:
                finished()
                return

        def checked(result):
            process = self.backend._process
            if result.get("instanceId") == self.backend._expected_id:
                self._misses = 0
                if not self._close_sent:
                    self._send_close()
                else:
                    self._close_timer.start()
                return
            if process is not None:
                gone = process.poll() is not None
            elif result.get("instanceId") is not None:
                gone = True
            elif (
                sys.platform == "win32"
                or result.get("transportError")
                == QNetworkReply.NetworkError.ConnectionRefusedError.value
            ):
                # 接管的后端退出后，端口可能立即被返回 404 的其他程序接走。
                # Windows 连续两次未找到本实例时仍须核实桥接、后端的锁均已释放。
                self._misses += 1
                gone = self._misses >= 2
            else:
                self._misses = 0
                gone = False
            if gone and not instance_process_running(ROOT_DIR):
                finished()
            else:
                self._close_timer.start()

        # Windows 回环连接也可能在两秒后才报告拒绝，过早取消会打断连续确认。
        self.backend.call("/api/core/health", None, checked, timeout=6000)

    def _finish_close(self) -> None:
        if self._logout is not None:
            if not self._logout.done():
                if time.monotonic() >= self._logout_deadline:
                    if self.busy and self._close_child and self.backend._stopping:
                        # Windows 可能仍在等待应用响应注销。不要在这时取消关闭、
                        # 重新拉起后端或再次注销，沿用同一个 Future 等待系统完成。
                        self.tray.setToolTip("AUTO-MAS（正在等待 Windows 注销桌面分身）")
                        QTimer.singleShot(500, self._finish_close)
                        return
                    # 保留仍在执行的注销 Future，防止重试时向单线程执行器重复提交注销。
                    self._fail("远程桌面子会话注销等待超时，请确认状态后重试。")
                    return
                QTimer.singleShot(50, self._finish_close)
                return
            logout, self._logout = self._logout, None
            try:
                logout.result()
            except Exception as error:
                self._fail(str(error))
                return
        if self._restart:
            self._hidden_for_exit = False
            self._set_busy(False)
            self.backend.start()
            self.show_window()
        else:
            self.tray.hide()
            self.quitRequested.emit()

    def force_restart(self) -> None:
        if self.busy:
            return
        answer = QMessageBox.warning(
            None,
            "强制重启 MAS",
            "将强制终止当前任务及身份已核实的外部占用进程树，清除占用和临时运行状态，并注销已启用的远程桌面子会话。保留配置，不续跑旧队列。是否继续？",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Ok:
            return
        try:
            script = ROOT_DIR / "scripts/force-restart.ps1"
            if not script.exists():
                raise FileNotFoundError("缺少强制重启助手，请使用完整发行包。")
            subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(script),
                    "-Root",
                    str(ROOT_DIR),
                    "-Frontend",
                    "Qt",
                ],
                cwd=ROOT_DIR,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self._set_busy(True)
            # 助手失败时允许重试，错误报告由现有助手负责。
            QTimer.singleShot(15000, lambda: self._set_busy(False))
        except OSError as error:
            self.errorOccurred.emit(str(error))

    def _event(self, kind: str, data: dict) -> None:
        if kind == "frontend.close.requested":
            self.shutdown_all()
        elif kind == "frontend.restart.requested":
            self.shutdown_all(restart=True)
        elif kind == "display.detach.prompt":
            self._display_question(data)
        elif kind == "display.detach.prompt.closed" and self._display_prompt:
            self._display_prompt.close()
        elif kind in (
            "system.notice",
            "task.notice",
            "emulator.notice",
            "task.config.discarded",
        ):
            self.tray.showMessage(
                str(data.get("title") or "AUTO-MAS"),
                str(
                    data.get("message")
                    or data.get("content")
                    or "\n".join(data.get("lines", []))
                    or "任务状态已更新"
                ),
            )

    def _display_question(self, data: dict) -> None:
        if self._display_prompt:
            self._display_prompt.close()
        box = QMessageBox(
            QMessageBox.Icon.Question,
            "虚拟显示器",
            "真实显示器已接回，任务仍在运行。立即拆除可能使游戏窗口移动，是否拆除？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        box.finished.connect(
            lambda result: (
                self.control("/api/setting/virtual-display/detach", {})
                if result == QMessageBox.StandardButton.Yes
                else None
            )
        )
        box.show()
        # 使用后端指定的真实显示器位置，避免提示落在不可见的虚拟屏上。
        rect = data.get("monitor") or {}
        if all(
            isinstance(rect.get(k), int) for k in ("left", "top", "right", "bottom")
        ):
            # 后端给物理像素，Qt 在高 DPI 下使用逻辑坐标。
            for screen in QApplication.screens():
                ratio = screen.devicePixelRatio()
                area = screen.geometry()
                if (
                    abs(area.x() * ratio - rect["left"]) < 10
                    and abs(area.y() * ratio - rect["top"]) < 10
                ):
                    area = screen.availableGeometry()
                    box.move(
                        area.right() - box.width() - 24,
                        area.bottom() - box.height() - 24,
                    )
                    break
        self._display_prompt = box
