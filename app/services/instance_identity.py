"""按实际数据根识别后端实例，不信任调用方回传的预期身份。"""

import hashlib
import json
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Literal

DEFAULT_PORTS = json.loads(
    (Path(__file__).resolve().parents[2] / "res/host-instance-defaults.json").read_text(
        encoding="utf-8"
    )
)


def configured_backend_host() -> str:
    """Honor the local instance's loopback-only setting on every backend entry point."""
    path = Path.cwd() / "config/HostInstance.json"
    if (
        path.is_file()
        and json.loads(path.read_text(encoding="utf-8")).get("loopbackOnly") is True
    ):
        return "127.0.0.1"
    return "0.0.0.0"


def configured_backend_port(*, development: bool) -> int:
    path = Path.cwd() / "config/HostInstance.json"
    if path.exists():
        port = json.loads(path.read_text(encoding="utf-8"))["backendPort"]
        if not isinstance(port, int) or not 1024 <= port <= 65535:
            raise ValueError("实例后端端口配置不合法")
        return port
    return DEFAULT_PORTS["developmentBackendPort" if development else "backendPort"]


def _resolved_instance_id(root: Path) -> str:
    canonical = str(root.resolve()).replace("\\", "/").rstrip("/").lower()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def _working_directory_id(directory: Path) -> str:
    # 同一运行目录沿用取得单实例锁时的身份，避免在每个 HTTP 请求中同步打开目录。
    return _resolved_instance_id(directory)


def backend_instance_id(root: Path | None = None) -> str:
    if root is not None:
        return _resolved_instance_id(root)
    return _working_directory_id(Path.cwd())


def local_port_listening(port: int) -> bool | None:
    """只读检查 Windows 本机 IPv4 监听表。未知时仍需正常探测服务。"""
    if sys.platform != "win32":
        return None
    import psutil

    try:
        return any(
            conn.status == psutil.CONN_LISTEN and conn.laddr.port == port
            for conn in psutil.net_connections(kind="tcp4")
        )
    except (psutil.Error, OSError, RuntimeError):
        return None


def available_tcp_port(excluded: set[int], *, host: str = "127.0.0.1") -> int:
    """由系统选择可绑定的端口，避开本安装中已分配给其他服务的端口。"""
    import socket

    for _ in range(8):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sys.platform == "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((host, 0))
            port = sock.getsockname()[1]
            if port >= 1024 and port not in excluded:
                return port
    raise OSError("暂时没有可用的本机端口")


def tcp_port_conflict(port: int, *, host: str = "127.0.0.1") -> bool:
    """只把地址占用和系统保留端口判为冲突，不能凭一次请求超时换端口。"""
    import errno
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            if sys.platform == "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((host, port))
        except OSError as error:
            if error.errno in (errno.EADDRINUSE, errno.EACCES, 10048, 10013):
                return True
            raise
    return False


def _mutex_name(role: Literal["bridge", "backend"], root: Path | None) -> str:
    # 桥接与任务后端位于不同 Windows 会话，使用同一数据根的全局命名空间。
    return rf"Global\AUTO-MAS-{backend_instance_id(root)}-{role}"


@contextmanager
def claim_instance_role(role: Literal["bridge", "backend"]) -> Iterator[bool]:
    """在开始会话管理或业务初始化前独占本角色，进程异常退出时由系统释放。"""
    if sys.platform != "win32":
        yield True
        return
    import pywintypes
    import win32event
    import winerror

    try:
        handle = win32event.CreateMutex(None, False, _mutex_name(role, None))
    except pywintypes.error as exc:
        if exc.winerror != winerror.ERROR_ACCESS_DENIED:
            raise
        yield False
        return
    with closing(handle):
        result = win32event.WaitForSingleObject(handle, 0)
        if result == win32event.WAIT_TIMEOUT:
            yield False
            return
        try:
            yield True
        finally:
            win32event.ReleaseMutex(handle)


def instance_process_running(root: Path) -> bool:
    """只读检查本安装是否已有桥接或后端。无法确认锁已释放时按占用处理。"""
    if sys.platform != "win32":
        return False
    import pywintypes
    import win32con
    import win32event
    import winerror

    try:
        # 监督器反复确认同一工作目录的锁，复用后端取得锁时采用的目录身份。
        directory = None if root == Path.cwd() else root
    except OSError:
        return True
    for role in ("bridge", "backend"):
        try:
            handle = win32event.OpenMutex(
                win32con.SYNCHRONIZE, False, _mutex_name(role, directory)
            )
        except pywintypes.error as exc:
            if exc.winerror == winerror.ERROR_FILE_NOT_FOUND:
                continue
            return True
        except OSError:
            return True
        handle.Close()
        return True
    return False
