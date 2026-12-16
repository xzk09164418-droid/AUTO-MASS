"""不依赖 Qt 的后端启动入口，复用同一进程、端口和日志。"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable, NamedTuple

from app.services.instance_identity import (
    backend_instance_id,
    instance_process_running,
    local_port_listening,
    tcp_port_conflict,
)
from app.services.startup_priority import startup_environment


class BackendStart(NamedTuple):
    process: subprocess.Popen
    port: int
    log_position: int
    command: list[str]
    release: Callable[[], None] | None = None


def python_executable(root: Path) -> str:
    for candidate in (
        root / ".venv" / "Scripts" / "pythonw.exe",
        root / ".venv" / "Scripts" / "python.exe",
        root / "venv" / "Scripts" / "python.exe",
        root / "python" / "python.exe",
        root / ".venv" / "bin" / "python",
    ):
        if candidate.exists():
            return str(candidate)
    return sys.executable


def start_backend(
    root: Path, port: int, arguments: list[str], log_path: Path
) -> BackendStart:
    # Qt 与桥接使用相同的 UTF-8 输出、完整退出和临时优先级约定。
    env = os.environ.copy()
    env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", AUTO_MAS_BROWSER_HOST="1")
    if sys.platform == "win32":
        env.update(startup_environment())
        env.update(AUTO_MAS_STARTUP_BOOST="1", AUTO_MAS_BRIDGE_CACHE="1")
    command = [
        python_executable(root),
        str(root / "main.py"),
        "--port",
        str(port),
        "--no-admin-restart",
        *arguments,
    ]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as output:
        position = output.tell()
        process = subprocess.Popen(
            command,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=(
                subprocess.CREATE_NO_WINDOW | subprocess.ABOVE_NORMAL_PRIORITY_CLASS
            )
            if sys.platform == "win32"
            else 0,
            start_new_session=sys.platform != "win32",
        )
    return BackendStart(process, port, position, command)


def _tray_absent(root: Path) -> bool:
    import ctypes

    # 不连接或占用管道。只有 Windows 明确报告管道不存在时才可提前启动。
    name = rf"\\.\pipe\AUTO-MAS-Qt-{backend_instance_id(root)[:24]}"
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    return not api.WaitNamedPipeW(name, 1) and ctypes.get_last_error() == 2


def _reserve_start(root: Path) -> Callable[[], None] | None:
    """覆盖创建 Qt 管道之前的空窗，避免两个登录入口同时提前创建桥接。"""
    import pywintypes
    import win32api
    import win32event
    import winerror

    try:
        name = rf"Local\AUTO-MAS-Qt-Starting-{backend_instance_id(root)}"
        handle = win32event.CreateMutex(None, False, name)
        if win32api.GetLastError() != winerror.ERROR_ALREADY_EXISTS:
            return handle.Close
        handle.Close()
    except pywintypes.error:
        pass
    return None


def start_hidden_bridge(root: Path, arguments: list[str]) -> BackendStart | None:
    """仅为普通静默启动并行登录。状态不明、端口冲突、任务参数都交回 Qt。"""
    if sys.platform != "win32" or len(arguments) != 1 or arguments[0] not in (
        "--no-browser", "--auto-start", "--headless", "--no-window"
    ):
        return None
    release = None
    try:
        config = root / "config"
        settings = json.loads((config / "Config.json").read_text(encoding="utf-8"))
        if settings.get("ChildSession", {}).get("Enabled") is not True:
            return None
        stored = json.loads((config / "HostInstance.json").read_text(encoding="utf-8"))
        port = stored.get("backendPort")
        if not isinstance(port, int) or not 1024 <= port <= 65535:
            return None
        release = _reserve_start(root)
        if release is None or not _tray_absent(root) or instance_process_running(root):
            return None
        host = "127.0.0.1" if stored.get("loopbackOnly") is True else "0.0.0.0"
        if local_port_listening(port) is not False or tcp_port_conflict(port, host=host):
            return None
        from app.services.desktop_owner import current_child_id

        # 已有登录一律交给监督器判断归属及是否可以复用。
        if current_child_id() is not None:
            return None
        launched = start_backend(root, port, [], root / "debug/qt-backend-launcher.log")
        # 监督器接管进程后释放启动占位，正式桥接仍按原有的全局实例锁互斥。
        pending = launched._replace(release=release)
        release = None
        return pending
    except (OSError, ValueError, AttributeError):
        # 后端监督器会重新核实实例和会话归属，并执行正常的分级重试。
        return None
    finally:
        if release is not None:
            release()
