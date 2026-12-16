"""Qt 客户端的后端监督器。

先探测本安装实例的后端是否已在运行
（GET /api/core/health，且 instanceId 与本数据根一致）；没有就用 .venv 的解释器拉起
``main.py --port N --no-admin-restart``，轮询健康接口直到就绪或超时。后端代码不做任何改动。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from collections import deque
from contextlib import suppress
from functools import cached_property
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable

from PySide6.QtCore import (
    Property,
    QCoreApplication,
    QObject,
    QRunnable,
    QThreadPool,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtNetwork import (
    QNetworkAccessManager,
    QNetworkProxy,
    QNetworkReply,
    QNetworkRequest,
)
from PySide6.QtQml import QJSValue

from app.services.instance_identity import (
    available_tcp_port,
    instance_process_running,
    local_port_listening,
    tcp_port_conflict,
)

from .backend_process import BackendStart, start_backend
from .desktop_prompt import DesktopPrompt
from .events import BackendEvents

ROOT_DIR = Path(__file__).resolve().parents[2]
HEALTH_PATH = "/api/core/health"
POLL_INTERVAL_MS = 200
START_TIMEOUT_MS = 120_000
LINK_RETRY_MS = (250, 750, 1500, 3000)
PROCESS_RETRY_DELAYS = (0.5, 2, 5, 15, 30, 60)
BRIDGE_STABLE_SECONDS = 60
MAX_LOG_LINES = 200
# 后端日志带终端配色（ANSI 转义序列），显示前去掉
ANSI_PATTERN = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
LOG_LEVEL_PATTERN = re.compile(r"\|\s*(DEBUG|INFO|SUCCESS|WARNING|ERROR|CRITICAL)\s*\|")

# 启动阶段与进度（0–1）。后端日志里的固定标记推进进度，健康检查的 backgroundStatus 收尾。
# 后台初始化共 7 步（main.py initialize_background_services），每完成一步推进一格。
BACKGROUND_STEPS = 7
STEP_DONE_PATTERN = re.compile(r"后台初始化步骤结束: ([^，,]+)")
STAGE_MARKERS = (
    ("AUTO-MAS 后端应用程序", 0.15, "加载配置"),
    ("Application startup complete", 0.40, "核心服务就绪"),
)


def instance_id(root: Path = ROOT_DIR) -> str:
    """与 app/services/instance_identity.backend_instance_id 相同的算法。"""

    canonical = str(root.resolve()).replace("\\", "/").rstrip("/").lower()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def backend_port(root: Path = ROOT_DIR) -> int:
    port = _read_instance_file(root).get("backendPort")
    if isinstance(port, int) and 1024 <= port <= 65535:
        return port
    defaults = json.loads(
        (root / "res" / "host-instance-defaults.json").read_text(encoding="utf-8")
    )
    return int(defaults["backendPort"])


def _read_instance_file(root: Path = ROOT_DIR) -> dict:
    path = root / "config" / "HostInstance.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def downloads_dir() -> Path:
    """用户的「下载」文件夹；取不到时退回用户目录。"""
    from PySide6.QtCore import QStandardPaths

    folder = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.DownloadLocation
    )
    path = Path(folder) if folder else Path.home()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _running_backend_port(root: Path) -> int | None:
    """手动另存端口后前端意外退出，找回本目录仍在使用的实际启动参数。"""
    import psutil

    for process in psutil.process_iter(["name"]):
        if process.info["name"] not in ("python.exe", "pythonw.exe"):
            continue
        try:
            if not Path(process.exe()).is_relative_to(root):
                continue
            args = process.cmdline()
            if len(args) < 4 or Path(args[1]) != root / "main.py":
                continue
            port = int(args[args.index("--port") + 1])
            if 1024 <= port <= 65535:
                return port
        except (psutil.Error, OSError, ValueError, IndexError):
            continue
    return None


class BackendSupervisor(QObject):
    """暴露给 QML 的连接状态：probing → starting → ready，失败为 error。"""

    statusChanged = Signal()
    logsChanged = Signal()
    eventReceived = Signal(str, dict)
    connectionChanged = Signal()
    portChanged = Signal()
    _logReady = Signal(object, object)
    _listenerReady = Signal(object, int, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._status = "probing"
        self._message = ""
        self._background = ""
        self._progress = 0.0
        self._stage = ""
        self._steps_done = 0
        self.startup_arguments: list[str] = []
        self._logs: deque[dict[str, str]] = deque(maxlen=MAX_LOG_LINES)
        self._port = backend_port()
        self._expected_id = instance_id()
        self._process: subprocess.Popen | None = None
        self._launched_bridge = False
        self._bridge_restarts = 0
        self._retry_at: float | None = None
        self._ready_since: float | None = None
        self._log_path = ROOT_DIR / "debug" / "qt-backend-launcher.log"
        self._log_position = 0
        self._log_pending = False
        self._logReady.connect(self._apply_process_log)
        self._listener_check: object | None = None
        self._listenerReady.connect(self._on_listener)
        self._probe_reply: QNetworkReply | None = None
        self._ever_ready = False
        self._first_probe_retries = 0
        self._health_failures = 0
        self._socket_failures = 0
        self._restart_pending = False
        self._checking_idle = False
        self._restart_requested_at = 0.0
        self._had_startup_task = False
        self._endpoint_seen = False
        self._replaced = False
        self._socket = BackendEvents(self)
        self._socket.changed.connect(self.connectionChanged)
        self._socket.disconnected.connect(self._disconnected)
        self._socket.messageReceived.connect(self._event)
        self._stopping = False
        self._started_at = time.monotonic()
        self._poll = QTimer(self)
        self._poll.setInterval(POLL_INTERVAL_MS)
        self._poll.timeout.connect(self._probe)
        self._desktop_prompt = DesktopPrompt(ROOT_DIR, self)
        self._desktop_prompt.recheck.connect(self.check_connection)

    @cached_property
    def _network(self) -> QNetworkAccessManager:
        # 所有请求都指向本机，不在 GUI 线程等待系统代理发现。
        network = QNetworkAccessManager(self)
        network.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        return network

    # ── QML 属性 ────────────────────────────────────────────────────────────
    @Property(str, notify=statusChanged)
    def status(self) -> str:
        return self._status

    @Property(str, notify=statusChanged)
    def message(self) -> str:
        return self._message

    @Property(str, notify=statusChanged)
    def backgroundStatus(self) -> str:
        return self._background

    @Property(float, notify=statusChanged)
    def progress(self) -> float:
        return self._progress

    @Property(str, notify=statusChanged)
    def stage(self) -> str:
        return self._stage

    @Property(int, notify=portChanged)
    def port(self) -> int:
        return self._port

    @Property("QVariantList", notify=logsChanged)
    def logs(self) -> list[dict[str, str]]:
        return list(self._logs)

    @Property(bool, notify=connectionChanged)
    def connected(self) -> bool:
        return self._socket.connected

    @Property(QObject, constant=True)
    def desktopPrompt(self) -> DesktopPrompt:
        return self._desktop_prompt

    # ── 操作 ────────────────────────────────────────────────────────────────
    @Slot()
    def start(self) -> None:
        self._stopping = False
        self._replaced = False
        self._listener_check = None
        self._ever_ready = False
        self._bridge_restarts = 0
        self._retry_at = None
        self._ready_since = None
        self._restart_pending = False
        # 用户在一次健康检查尚未返回时点击重新连接，沿用该检查。
        self._first_probe_retries = int(self._probe_reply is not None)
        self._health_failures = 0
        self._socket_failures = 0
        self._poll.setInterval(POLL_INTERVAL_MS)
        self._set_status("probing", "")
        self._steps_done = 0
        self._progress = 0.0
        self._set_progress(0.03, self.tr("连接后端"))
        self._started_at = time.monotonic()
        self._probe(first=True)

    @Slot()
    def retry(self) -> None:
        if self._stopping:
            return
        self._logs.clear()
        self.logsChanged.emit()
        self.start()

    def begin_close(self) -> None:
        """暂停自动探测及重连，现有连接仍可接收清理事件。"""
        self._stopping = True
        self._desktop_prompt.clear()
        self._poll.stop()
        if self._probe_reply is not None:
            self._probe_reply.abort()
        self._set_status("closing", "")

    def cancel_close(self) -> None:
        if self._status == "closing":
            self._stopping = False
            self._set_status("probing", "")
            self._poll.start()
            self._probe()

    def check_connection(self) -> None:
        """托盘请求未能确认连接时，交给同一条健康检查链路恢复。"""
        if not self._stopping and not self._replaced and self._retry_at is None:
            self._poll.start(LINK_RETRY_MS[0])

    @Slot()
    def shutdown(self) -> None:
        """释放客户端连接；后端只通过显式 /api/core/close 正常退出。"""

        self._poll.stop()
        self._stopping = True
        self._desktop_prompt.clear()
        self._socket.close()

    def _disconnected(self, code: int) -> None:
        # 与 Web 一致：新前端接管后让位，禁止两个窗口无限互踢。
        if code == 4001:
            self._replaced = True
            self._desktop_prompt.clear()
        elif not self._stopping and not self._replaced and self._ever_ready:
            # 先恢复消息通道。断线本身不能作为重启后端或重发任务的依据。
            delay = LINK_RETRY_MS[min(self._socket_failures, len(LINK_RETRY_MS) - 1)]
            self._socket_failures += 1
            self._poll.start(delay)
        self.connectionChanged.emit()

    def _event(self, text: str) -> None:
        try:
            envelope = json.loads(text)
        except ValueError:
            return
        if not isinstance(envelope, dict):
            return
        data = envelope.get("data")
        if isinstance(envelope.get("type"), str) and isinstance(data, dict):
            self.eventReceived.emit(envelope["type"], data)

    def _connect_events(self) -> None:
        if self._stopping or self._replaced or self._socket.running:
            return
        self._socket.start(
            f"ws://127.0.0.1:{self._port}/api/core/ws?taskUpdates=poll", self._expected_id
        )

    def call(
        self,
        path: str,
        body: dict | None,
        callback: Callable[[dict], None],
        *,
        timeout: int = 15000,
    ) -> None:
        """客户端控制器与 QML 共用的 HTTP 入口，保留后端返回的错误说明。"""
        request = QNetworkRequest(QUrl(f"http://127.0.0.1:{self._port}{path}"))
        if path == HEALTH_PATH:
            request.setAttribute(
                QNetworkRequest.Attribute.RedirectPolicyAttribute,
                QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
            )
        request.setRawHeader(b"x-auto-mas-instance", self._expected_id.encode("ascii"))
        request.setTransferTimeout(timeout)
        if body is None:
            reply = self._network.get(request)
        else:
            request.setHeader(
                QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json"
            )
            reply = self._network.post(request, json.dumps(body).encode("utf-8"))

        def done() -> None:
            raw = bytes(reply.readAll().data())
            try:
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise ValueError("响应不是对象")
            except ValueError:
                result = {"code": 0, "message": reply.errorString() or "后端响应无效"}
            if reply.error() != QNetworkReply.NetworkError.NoError:
                result["transportError"] = reply.error().value
                result["code"] = (
                    result.get("code") if result.get("code", 200) != 200 else 0
                )
                result.setdefault("message", reply.errorString())
            reply.deleteLater()
            callback(result)

        reply.finished.connect(done)

    # ── 内部 ────────────────────────────────────────────────────────────────
    def _set_status(self, status: str, message: str) -> None:
        if (status, message) != (self._status, self._message):
            self._status, self._message = status, message
            self.statusChanged.emit()

    def _set_progress(self, value: float, stage: str) -> None:
        value = max(self._progress if value < 1 else 0, value)
        if (value, stage) != (self._progress, self._stage):
            self._progress, self._stage = min(1.0, value), stage
            self.statusChanged.emit()

    def _track_stage(self, line: str) -> None:
        for marker, value, stage in STAGE_MARKERS:
            if marker in line:
                self._set_progress(value, self.tr(stage))
                return
        done = STEP_DONE_PATTERN.search(line)
        if done:
            self._steps_done += 1
            value = (
                0.40 + 0.55 * min(self._steps_done, BACKGROUND_STEPS) / BACKGROUND_STEPS
            )
            self._set_progress(
                value, self.tr("初始化：{0}").format(done.group(1).strip())
            )

    def _append_log(self, line: str, *, notify: bool = True) -> None:
        line = ANSI_PATTERN.sub("", line).rstrip()
        if not line:
            return
        if not self._ever_ready:
            self._track_stage(line)
        match = LOG_LEVEL_PATTERN.search(line)
        self._logs.append({"level": match.group(1) if match else "", "text": line})
        if notify:
            self.logsChanged.emit()

    @Slot(str, str, "QJSValue")
    def request(self, path: str, body: str, callback: QJSValue) -> None:
        """POST 后端接口；body 为 JSON 字符串，callback(text) 收到响应 JSON 字符串（失败时 code 为 0）。"""

        try:
            payload = json.loads(body or "{}")
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            if callback.isCallable():
                callback.call([QJSValue('{"code":0,"message":"请求数据无效"}')])
            return
        self.call(path, payload, lambda result: self._reply_qml(callback, result))

    @staticmethod
    def _reply_qml(callback: QJSValue, result: dict) -> None:
        if callback.isCallable():
            callback.call([QJSValue(json.dumps(result, ensure_ascii=False))])

    @Slot(str, "QJSValue")
    def get(self, path: str, callback: QJSValue) -> None:
        """GET 后端接口，统一使用实例身份和错误响应处理。"""
        self.call(path, None, lambda result: self._reply_qml(callback, result))

    @Slot(result="QVariantMap")
    def ports(self) -> dict:
        """当前实例后端端口，来自 config/HostInstance.json。"""

        stored = _read_instance_file()
        defaults = json.loads(
            (ROOT_DIR / "res" / "host-instance-defaults.json").read_text(
                encoding="utf-8"
            )
        )
        return {
            "backendPort": stored.get("backendPort", defaults["backendPort"]),
        }

    @Slot(int, result=str)
    def savePorts(self, backend_port: int) -> str:
        """保存后端端口，下次启动时生效；保留已有的其它实例信息。"""
        return self._write_port(backend_port)

    def _write_port(self, backend_port: int, *, previous: int | None = None) -> str:
        if not 1024 <= backend_port <= 65535:
            return "端口必须为 1024～65535 的整数"
        target = ROOT_DIR / "config" / "HostInstance.json"
        try:
            stored = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
            if not isinstance(stored, dict):
                return "实例配置格式异常，未覆盖原文件"
        except (OSError, ValueError) as error:
            return str(error)
        # 以即将写回的这一份设置为准，探测开始时读到的端口可能已经过时。
        if previous is not None and stored.get("backendPort", previous) != previous:
            return ""
        stored.update(
            {
                "instanceId": stored.get("instanceId") or self._expected_id,
                "backendPort": backend_port,
            }
        )
        temporary = target.with_suffix(f".{QCoreApplication.applicationPid()}.tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            temporary.replace(target)
        except OSError as error:
            return str(error)
        return ""

    def _switch_port(self, host_port: int) -> bool:
        """仅在确认端口冲突、当前目录没有活动后端时改用系统分配的端口。"""
        if self._stopping or self._replaced or instance_process_running(ROOT_DIR):
            return False
        if self._process is not None and self._process.poll() is None:
            return False
        previous = self._port
        stored = _read_instance_file(ROOT_DIR)
        host = "127.0.0.1" if stored.get("loopbackOnly") is True else "0.0.0.0"
        try:
            excluded = {previous, host_port}
            if isinstance(stored.get("frontendPort"), int):
                excluded.add(stored["frontendPort"])
            selected = available_tcp_port(excluded, host=host)
        except OSError as error:
            self._append_log(f"[AUTO-MAS] 无法分配端口: {error}")
            return False
        if instance_process_running(ROOT_DIR):
            return False
        error = self._write_port(selected, previous=previous)
        if error:
            self._append_log(f"[AUTO-MAS] 本次临时切换端口，未修改原配置: {error}")
        self._port = selected
        self.portChanged.emit()
        self._append_log(f"[AUTO-MAS] 端口 {previous} 被占用，已自动切换到 {selected}")
        return True

    @Slot("QJSValue")
    def exportBackup(self, callback: QJSValue) -> None:
        """导出数据备份（GET /api/setting/backup 的压缩包）到「下载」文件夹；callback(结果 JSON)。"""

        request = QNetworkRequest(
            QUrl(f"http://127.0.0.1:{self._port}/api/setting/backup")
        )
        request.setRawHeader(b"x-auto-mas-instance", self._expected_id.encode("ascii"))
        request.setTransferTimeout(600000)
        reply = self._network.get(request)

        def done() -> None:
            reply.deleteLater()
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            body = bytes(reply.readAll().data())
            if (
                reply.error() != QNetworkReply.NetworkError.NoError
                or status != 200
                or body[:2] != b"PK"
            ):
                try:
                    message = json.loads(body.decode("utf-8")).get("message", "")
                except (ValueError, UnicodeDecodeError):
                    message = reply.errorString()
                result = {"ok": False, "message": message or "导出失败"}
            else:
                temporary = None
                try:
                    target = (
                        downloads_dir()
                        / f"AUTO-MAS-backup-{time.strftime('%Y-%m-%d-%H%M%S')}.zip"
                    )
                    with NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as stream:
                        temporary = Path(stream.name)
                        stream.write(body)
                    temporary.replace(target)
                except OSError as error:
                    if temporary is not None:
                        with suppress(OSError):
                            temporary.unlink(missing_ok=True)
                    result = {"ok": False, "message": str(error) or "导出失败"}
                else:
                    result = {"ok": True, "path": str(target)}
            if callback.isCallable():
                callback.call([QJSValue(json.dumps(result, ensure_ascii=False))])

        reply.finished.connect(done)

    def _probe(self, first: bool = False) -> None:
        if (
            self._stopping or self._replaced or self._probe_reply is not None
            or self._listener_check is not None
        ):
            return
        self._read_process()
        process = self._process
        exited = process.poll() if process is not None else None
        if self._restart_pending and exited is None:
            if time.monotonic() - self._restart_requested_at < 120:
                # 已经发出正常退出请求，不能在清理期间再次投递启动。
                self._poll.start(500)
                return
            self._restart_pending = False  # 清理未完成，重新检查健康状态和占用。
        if (
            self._ever_ready and exited is None and self._retry_at is None
            and not self._first_probe_retries
        ):
            self._probe_health(first)
            return
        if first:
            # 首次探测在 Qt 事件循环启动前完成，可立即并行拉起后台进程。
            self._probe_health(first, local_port_listening(self._port))
            return
        # 启动或重连期间反复枚举 Windows 监听表，慢查询不能阻塞界面或彼此堆积。
        check = self._listener_check = object()
        port = self._port
        find_existing = self._first_probe_retries > 0 and (process is None or exited is not None)

        def inspect_port() -> None:
            actual = port
            listening = None
            try:
                if find_existing and instance_process_running(ROOT_DIR):
                    actual = _running_backend_port(ROOT_DIR) or port
                listening = local_port_listening(actual)
            finally:
                with suppress(RuntimeError):
                    self._listenerReady.emit(check, actual, listening)

        QThreadPool.globalInstance().start(QRunnable.create(inspect_port))

    @Slot(object, int, object)
    def _on_listener(self, check: object, port: int, listening: bool | None) -> None:
        if check is not self._listener_check:
            return
        self._listener_check = None
        if not self._stopping and not self._replaced and self._probe_reply is None:
            if port != self._port and listening is True:
                # 不覆盖用户为下次启动保存的端口，后续仍要核验健康接口的实例身份。
                self._port = port
                self.portChanged.emit()
            self._probe_health(False, listening)

    def _probe_health(self, first: bool, listening: bool | None = None) -> None:
        # 只有确认端口空闲才跳过 HTTP 探测。已有服务一律先校验数据目录身份。
        if listening is False:
            process = self._process
            exited = process.poll() if process is not None else None
            if self._retry_at is not None or (exited is not None and not first):
                if exited == 0 and self._ever_ready and not self._restart_pending:
                    self._poll.stop()
                    self._set_status("closing", "")
                else:
                    self._recover_process()
                return
            if first or self._first_probe_retries or process is None:
                self._first_probe_retries = 0
                self._spawn()
            elif (time.monotonic() - self._started_at) * 1000 >= START_TIMEOUT_MS:
                self._startup_timed_out()
            return
        request = QNetworkRequest(QUrl(f"http://127.0.0.1:{self._port}{HEALTH_PATH}"))
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
        )
        probing = first or self._first_probe_retries or self._retry_at is not None
        request.setTransferTimeout(1500 if probing else 6000)
        reply = self._probe_reply = self._network.get(request)
        reply.finished.connect(lambda: self._on_health(reply, first))

    def _wait_for_service(self, message: str, delay: int = 3000) -> None:
        """保留自动检查，临时故障不打断启动动画或弹出错误。"""
        if self._stopping or self._replaced:
            return
        if message != self._message:
            self._append_log(f"[AUTO-MAS] {message}")
        self._set_status("probing" if self._ever_ready else "starting", message)
        self._set_progress(self._progress, message)
        self._poll.start(delay)

    def _on_health(self, reply: QNetworkReply, first: bool) -> None:
        self._probe_reply = None
        reply.deleteLater()
        if self._stopping or self._replaced:
            return
        data = None
        if reply.error() == QNetworkReply.NetworkError.NoError:
            try:
                data = json.loads(bytes(reply.readAll().data()).decode("utf-8"))
                if not isinstance(data, dict):
                    data = None
            except ValueError:
                data = None

        first = first or self._first_probe_retries > 0 or (
            self._process is None and not self._ever_ready
        )
        if data is not None:
            self._first_probe_retries = 0

        if data is not None and data.get("instanceId") != self._expected_id:
            self._socket.close()
            self._wait_for_service(self.tr("连接端口已被占用，正在重新选择端口"))
            if self._process is None or self._process.poll() is not None:
                self._spawn(recover=self._ever_ready)
            return

        if data is not None and data.get("ready") is not False:
            self._desktop_prompt.clear()
            self._endpoint_seen = True
            background = str(data.get("backgroundStatus") or "")
            if background != self._background:
                self._background = background
                self.statusChanged.emit()
            if data.get("backgroundError") or background == "failed":
                self._wait_for_service(self.tr("后台初始化未完成，正在自动恢复"))
                self._restart_if_idle()
                return
            if background in ("", "ready"):
                # 后台初始化走完（或旧后端不报告）才算就绪，启动动画以此收尾
                now = time.monotonic()
                if self._ready_since is None:
                    self._ready_since = now
                elif (
                    now - self._ready_since >= BRIDGE_STABLE_SECONDS
                    and self._process is not None
                    and self._process.poll() is None
                ):
                    self._bridge_restarts = 0
                self._retry_at = None
                self._restart_pending = False
                self._ever_ready = True
                self._health_failures = 0
                if self._socket.connected:
                    self._socket_failures = 0
                self._poll.setInterval(3000)
                self._poll.start()
                self._set_progress(1.0, self.tr("就绪"))
                self._set_status("ready", "")
                self._connect_events()
                self.submit_startup()
                return
            self._ready_since = None
            if (time.monotonic() - self._started_at) * 1000 >= START_TIMEOUT_MS:
                self._startup_timed_out()
                return
            # 核心接口已通、后台仍在初始化：继续轮询，进度由日志推进
            self._set_progress(0.40, self._stage or self.tr("核心服务就绪"))
            if not self._poll.isActive():
                self._set_status("starting", "")
                self._poll.start()
            return

        self._ready_since = None
        if (
            not first
            and not self._replaced
            and self._process is not None
            and self._process.poll() not in (None, 0)
            and data is None
        ):
            self._recover_process()
            return

        if self._ever_ready:
            self._health_failures += 1
            if self._health_failures <= len(LINK_RETRY_MS):
                self._poll.start(LINK_RETRY_MS[self._health_failures - 1])
                if self._health_failures > 1:
                    self._set_status("probing", self.tr("正在重新连接后端"))
            elif (
                sys.platform == "win32" and data is None and self._process is None
                and not instance_process_running(ROOT_DIR)
            ):
                # 复用的进程没有本地 Popen 句柄，须确认两个角色均已释放后才能重建。
                self._recover_process()
            else:
                self._wait_for_service(self.tr("正在等待后端恢复连接"), 5000)
            return

        if (time.monotonic() - self._started_at) * 1000 >= START_TIMEOUT_MS:
            self._startup_timed_out()
            return

        if first:
            if data is None:
                if (
                    reply.error() == QNetworkReply.NetworkError.ConnectionRefusedError
                    or self._first_probe_retries >= 3
                ):
                    self._poll.stop()
                    self._first_probe_retries = 0
                    self._spawn()
                    return
                self._first_probe_retries += 1
                self._poll.start(LINK_RETRY_MS[self._first_probe_retries - 1])
                return
            self._poll.start(POLL_INTERVAL_MS)

    def _startup_timed_out(self) -> None:
        self._wait_for_service(self.tr("正在重新检查后台服务"))
        process = self._process
        if process is None or process.poll() is not None:
            self._recover_process()
        elif (
            not self._launched_bridge
            and not self._ever_ready
            and not self._had_startup_task
            and not self._endpoint_seen
            and local_port_listening(self._port) is False
        ):
            # 仅处理自己创建、从未提供接口也未接收任务的卡死子进程。
            # 已运行的队列与分身由后端自己的监督及检查点机制负责。
            with suppress(OSError):
                process.terminate()
        elif self._endpoint_seen:
            self._restart_if_idle()

    def _restart_if_idle(self) -> None:
        """只在本次启动的后端确认空闲后请求正常退出，不中断任务或借用。"""
        process = self._process
        if (
            self._checking_idle or self._restart_pending or self._stopping
            or self._replaced or process is None or process.poll() is not None
        ):
            return
        self._checking_idle = True

        def active() -> bool:
            return (
                not self._stopping and not self._replaced
                and process is self._process and process.poll() is None
                and self._status != "ready"
            )

        def closed(result: dict) -> None:
            self._checking_idle = False
            if active() and result.get("code") == 200:
                self._restart_pending = True
                self._restart_requested_at = time.monotonic()
                self._poll.start(500)

        def verified(data: dict) -> None:
            if (
                not active() or data.get("instanceId") != self._expected_id
                or (data.get("backgroundStatus") == "ready" and not data.get("backgroundError"))
            ):
                self._checking_idle = False
                return
            self.call("/api/core/close", {}, closed, timeout=120000)

        def idle(data: dict) -> None:
            if not active() or data.get("tasks") not in ([], {}):
                self._checking_idle = False
                return
            self.call("/api/core/health", None, verified)

        def holds(data: dict) -> None:
            items = data.get("holds")
            if not active() or not isinstance(items, list) or any(
                not isinstance(item, dict) or item.get("state") in ("active", "stopping", "failed")
                for item in items
            ):
                self._checking_idle = False
                return
            self.call("/api/dispatch/runtime-snapshot?includeLogs=false", None, idle)

        def desktop(data: dict) -> None:
            info = data.get("data")
            if not active() or not isinstance(info, dict) or (
                info.get("activeLeases") != [] or info.get("inSubtaskExecution") is not False
                or (info.get("hostStatus") or {}).get("externalLeaseHolder")
            ):
                self._checking_idle = False
                return
            self.call("/api/dispatch/external-holds/management", None, holds)

        if self._launched_bridge:
            self.call("/api/child-session/status", None, desktop)
        else:
            self.call("/api/dispatch/external-holds/management", None, holds)

    def _recover_process(self) -> None:
        if self._stopping or self._replaced:
            return
        now = time.monotonic()
        if self._retry_at is None:
            index = min(self._bridge_restarts, len(PROCESS_RETRY_DELAYS) - 1)
            delay = PROCESS_RETRY_DELAYS[index]
            self._retry_at = now + delay
            self._wait_for_service(
                self.tr("正在自动恢复后台服务（第 {0} 次）").format(self._bridge_restarts + 1),
                int(delay * 1000),
            )
        elif now >= self._retry_at:
            self._spawn(recover=True)
        else:
            self._poll.start(max(50, int((self._retry_at - now) * 1000)))

    def _spawn(self, *, recover: bool = False) -> None:
        if self._stopping or self._replaced:
            return
        if self._process is not None and self._process.poll() is None:
            # 上一次拉起的进程还活着，不能重复创建，也不能擅自切换端口。
            self._poll.start(1000)
            return
        if instance_process_running(ROOT_DIR):
            self._first_probe_retries = 1
            self._poll.start(1000)
            return
        stored = _read_instance_file(ROOT_DIR)
        saved_port = stored.get("backendPort")
        if (
            self._ever_ready and isinstance(saved_port, int)
            and 1024 <= saved_port <= 65535 and saved_port != self._port
        ):
            # 接管过旧端口的前端在重建后端时，也应兑现用户保存的下次启动端口。
            self._port = saved_port
            self.portChanged.emit()
        self._process = None
        self._retry_at = None
        self._restart_pending = False
        self._ever_ready = False
        host_port = 36165
        try:
            settings = json.loads(
                (ROOT_DIR / "config/Config.json").read_text(encoding="utf-8")
            )
            child = settings.get("ChildSession", {})
            self._launched_bridge = sys.platform == "win32" and child.get("Enabled") is True
            host_port = int(child.get("HostPort") or host_port)
        except (OSError, ValueError, TypeError, AttributeError):
            self._launched_bridge = False
        if self._launched_bridge:
            from app.services.desktop_owner import other_child_login

            try:
                occupied = other_child_login(ROOT_DIR)
            except (OSError, ValueError):
                self._wait_for_service(self.tr("正在核对桌面分身"))
                return
            if occupied is not None:
                self._desktop_prompt.observe(occupied)
                if self._desktop_prompt.mode == "auto":
                    self._wait_for_service(self.tr("正在释放子桌面并重新连接"), 1000)
                    return
                self._set_status("error", self.tr("桌面分身正在由其他程序使用，释放后将自动连接。"))
                self._poll.start(3000)
                return
        self._desktop_prompt.clear()
        host = "127.0.0.1" if stored.get("loopbackOnly") is True else "0.0.0.0"
        try:
            conflict = tcp_port_conflict(self._port, host=host)
        except OSError:
            self._wait_for_service(self.tr("正在重新检查连接端口"))
            return
        if conflict:
            if not self._switch_port(host_port):
                self._wait_for_service(self.tr("正在重新选择连接端口"))
                return
        if recover:
            self._bridge_restarts += 1
            self._append_log(f"[AUTO-MAS] 正在重新启动后台服务（第 {self._bridge_restarts} 次）")
        self._endpoint_seen = False
        self._started_at = time.monotonic()
        self._steps_done = 0
        self._progress = 0.0
        self._poll.setInterval(POLL_INTERVAL_MS)
        self._set_status("starting", "")
        self._set_progress(0.08, self.tr("启动后端进程"))
        try:
            launched = start_backend(
                ROOT_DIR, self._port, self.startup_arguments, self._log_path
            )
        except OSError as error:
            self._append_log(f"[AUTO-MAS] {error}")
            self._recover_process()
            return
        self._watch_launch(launched, recover=recover)

    def _watch_launch(self, launched: BackendStart, *, recover: bool) -> None:
        self._process = launched.process
        self._log_position = launched.log_position
        self._append_log(f"[AUTO-MAS] {' '.join(launched.command)}")
        self._had_startup_task = bool(self.startup_arguments)
        self.startup_arguments.clear()
        if self._launched_bridge and not recover:
            self._socket.prepare()
        self._poll.start()

    def watch_hidden_bridge(self, launched: BackendStart) -> None:
        """接管本进程已经拉起的桥接，复用完整的健康检查和重试流程。"""
        self._port = launched.port
        self._launched_bridge = True
        self._set_status("starting", "")
        self._set_progress(0.08, self.tr("启动后端进程"))
        self._watch_launch(launched, recover=False)
        self._probe()

    def submit_startup(self) -> None:
        """复用已有后端时，通过公开调度接口兑现命令行请求。"""
        if self._status != "ready" or not self.startup_arguments:
            return
        arguments, self.startup_arguments = self.startup_arguments, []
        queue = script = ""
        for index, argument in enumerate(arguments):
            if argument == "--run-queue" and index + 1 < len(arguments):
                queue = arguments[index + 1]
            elif argument == "--run-script" and index + 1 < len(arguments):
                script = arguments[index + 1]
        if "--auto-run" in arguments and not queue and not script:
            queue = "first"

        def result(data):
            if data.get("code", 200) != 200 or data.get("status") == "error":
                self.eventReceived.emit(
                    "system.notice",
                    {
                        "title": "启动任务失败",
                        "lines": [str(data.get("message") or "任务不可用")],
                    },
                )

        def launch(task_id):
            if self._stopping:
                return
            self.call(
                "/api/dispatch/start", {"taskId": task_id, "mode": "AutoProxy"}, result
            )

        if queue.lower() == "first":

            def first(data):
                entries = data.get("index") or []
                if entries:
                    launch(entries[0]["uid"])
                else:
                    result({"code": 0, "message": "没有可启动的队列"})

            self.call("/api/queue/get", {}, first)
        elif queue:
            launch(queue)
        if script:
            launch(script)

    def _read_process(self) -> None:
        if self._process is None or self._log_pending:
            return
        process, position, path = self._process, self._log_position, self._log_path
        self._log_pending = True

        def read() -> None:
            chunk = b""
            try:
                with path.open("rb") as stream:
                    stream.seek(position)
                    chunk = stream.read(256 * 1024)
            except OSError:
                pass
            with suppress(RuntimeError):
                self._logReady.emit(process, chunk)

        QThreadPool.globalInstance().start(QRunnable.create(read))

    @Slot(object, object)
    def _apply_process_log(self, process: subprocess.Popen, chunk: bytes) -> None:
        self._log_pending = False
        if process is not self._process or self._stopping:
            return
        # 不消费未结束的一行，避免拆开 UTF-8 字符或启动阶段标记。
        end = chunk.rfind(b"\n") + 1
        if end:
            self._log_position += end
            for line in chunk[:end].decode("utf-8", errors="replace").splitlines():
                self._append_log(line, notify=False)
            self.logsChanged.emit()
