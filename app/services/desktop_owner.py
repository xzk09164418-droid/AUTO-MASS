"""按安装目录、会话号和本次 Windows 登录时间核对桌面分身归属。"""

import ctypes
import json
import os
import time
from pathlib import Path
from threading import Event

import psutil

from app.services.instance_identity import backend_instance_id


def current_child_id() -> int | None:
    if os.name != "nt":
        return None
    sid = ctypes.c_uint32(0xFFFFFFFF)
    api = ctypes.WinDLL("wtsapi32", use_last_error=True)
    if not api.WTSGetChildSessionId(ctypes.byref(sid)):
        error = ctypes.get_last_error()
        if error not in (0, 1168):
            raise ctypes.WinError(error)
        return None
    return None if sid.value == 0xFFFFFFFF else sid.value


def _identity(root: Path, sid: int) -> dict:
    from app.utils.platform.windows.session import session_logon_time

    return {
        "instance": backend_instance_id(root),
        "session": sid,
        "login": session_logon_time(sid),
    }


def _record(root: Path) -> Path:
    return root / "data" / "desktop-session-owner.json"


def remember_child(root: Path, sid: int) -> None:
    """仅在本安装创建的宿主已连接、Windows 激活该登录后记录。"""
    from app.utils.io import atomic_write

    if current_child_id() != sid:
        raise RuntimeError("分身会话已切换，取消本次投递")
    identity = _identity(root, sid)
    atomic_write(_record(root), json.dumps(identity).encode(), skip_unchanged=True)


def owns_child(root: Path, sid: int) -> bool:
    """会话号在注销后可能复用，不凭编号或端口认领旧会话。"""
    try:
        saved = json.loads(_record(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    return saved == _identity(root, sid)


def logoff_owned_child(root: Path, *, wait: bool = True) -> int | None:
    """退出前再次核实登录身份；忽略其他程序的会话和已被复用的编号。"""
    sid = current_child_id()
    if sid is None:
        return None
    from app.utils.platform.windows.session import get_process_session_id

    if sid in (0, get_process_session_id()) or not owns_child(root, sid):
        return None
    if current_child_id() != sid:
        return None
    api = ctypes.WinDLL("wtsapi32", use_last_error=True)
    if not api.WTSLogoffSession(None, ctypes.c_uint32(sid), wait):
        raise ctypes.WinError(ctypes.get_last_error())
    return sid


def logoff_after_shutdown(root: Path) -> None:
    """退出清理完成后在工作线程重试暂时的系统错误，不跨登录重试。"""
    from app.services.instance_identity import instance_process_running

    record = _record(root)
    expected = None
    for delay in (0, 0.25, 1.0, 3.0):
        if delay:
            time.sleep(delay)
        try:
            current = record.read_bytes()
            if expected is None:
                expected = current
            if current != expected or instance_process_running(root):
                return
            logoff_owned_child(root)
            return
        except FileNotFoundError:
            return
        except OSError as error:
            last_error = error
    raise last_error


def other_child_login(root: Path) -> tuple[int, int] | None:
    """捕获当前外部子会话的编号和登录时间，不接受当前进程或控制台会话。"""
    sid = current_child_id()
    if sid is None:
        return None
    import pywintypes
    import win32ts

    from app.utils.platform.windows.session import (
        get_process_session_id,
        session_logon_time,
    )

    if owns_child(root, sid):
        return None
    try:
        console = win32ts.WTSGetActiveConsoleSessionId()
        if console == 0xFFFFFFFF or sid in (0, get_process_session_id(), console):
            raise OSError("Windows 正在切换桌面")
        sessions = win32ts.WTSEnumerateSessions(None, 1, 0)
    except pywintypes.error as exc:
        raise OSError("暂时无法确认 Windows 子会话状态") from exc
    if not any(
        item["SessionId"] == sid and item["State"] == win32ts.WTSActive
        for item in sessions
    ):
        raise OSError("Windows 正在切换子会话")
    login = session_logon_time(sid)
    if current_child_id() != sid or owns_child(root, sid):
        raise OSError("Windows 子会话已切换")
    return sid, login


def other_child_active(root: Path) -> bool:
    return other_child_login(root) is not None


def release_conflicting_child(root: Path, expected: tuple[int, int], cancel: Event) -> bool:
    """用户选择自动处理后，只注销提示中确认过的同一次外部登录。"""
    from app.services.instance_identity import instance_process_running

    settings = json.loads((root / "config/Config.json").read_text(encoding="utf-8"))
    if not isinstance(settings, dict) or not isinstance(settings.get("ChildSession"), dict):
        return False
    if settings["ChildSession"].get("Enabled") is not True or instance_process_running(root):
        return False
    if other_child_login(root) != expected or cancel.is_set():
        return False
    api = ctypes.WinDLL("wtsapi32", use_last_error=True)
    if not api.WTSLogoffSession(None, ctypes.c_uint32(expected[0]), False):
        raise ctypes.WinError(ctypes.get_last_error())
    return True


def local_host_running(root: Path, port: int) -> bool:
    """HTTP.sys 的监听 PID 可能是 System，因此核对宿主程序路径和命令行。"""
    directory = (root / "res" / "ChildSessionHost").resolve()
    for process in psutil.process_iter(["name"]):
        if process.info["name"] != "AutoMas.ChildSessionHost.exe":
            continue
        try:
            if not Path(process.exe()).resolve().is_relative_to(directory):
                continue
            args = process.cmdline()
            if "--port" in args and args[args.index("--port") + 1] == str(port):
                return True
        except (psutil.Error, OSError, IndexError):
            continue
    return False
