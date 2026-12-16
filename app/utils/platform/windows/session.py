"""Windows 进程会话查询，供桌面执行与进程匹配共用。"""

import ctypes
import os

EXECUTION_SESSION_ENV = "AUTO_MAS_EXECUTION_SESSION_ID"


class _WTSInfo(ctypes.Structure):
    """wtsapi32.h 的 WTSINFOW。LogonTime 用来区分复用了同一编号的两次登录。"""

    _fields_ = [
        ("state", ctypes.c_int),
        ("session_id", ctypes.c_uint32),
        ("incoming_bytes", ctypes.c_uint32),
        ("outgoing_bytes", ctypes.c_uint32),
        ("incoming_frames", ctypes.c_uint32),
        ("outgoing_frames", ctypes.c_uint32),
        ("incoming_compressed", ctypes.c_uint32),
        ("outgoing_compressed", ctypes.c_uint32),
        ("station", ctypes.c_wchar * 32),
        ("domain", ctypes.c_wchar * 17),
        ("user", ctypes.c_wchar * 21),
        ("connect_time", ctypes.c_int64),
        ("disconnect_time", ctypes.c_int64),
        ("last_input", ctypes.c_int64),
        ("logon_time", ctypes.c_int64),
        ("current_time", ctypes.c_int64),
    ]


def session_logon_time(session_id: int) -> int:
    """返回登录时刻的 Unix 纳秒时间戳，同编号重新登录时值会改变。"""
    api = ctypes.WinDLL("wtsapi32", use_last_error=True)
    info = ctypes.POINTER(_WTSInfo)()
    size = ctypes.c_uint32()
    # WTS_INFO_CLASS.WTSSessionInfo = 24。
    if not api.WTSQuerySessionInformationW(
        None, session_id, 24, ctypes.byref(info), ctypes.byref(size)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if (
            not info
            or size.value < ctypes.sizeof(_WTSInfo)
            or info.contents.session_id != session_id
            or info.contents.logon_time <= 0
        ):
            raise OSError(f"无法确认会话 {session_id} 的登录时间")
        return (info.contents.logon_time - 116444736000000000) * 100
    finally:
        api.WTSFreeMemory(info)


def get_process_session_id(pid: int | None = None) -> int:
    """读取实际会话编号；查询失败不能当作当前桌面继续执行。"""
    session_id = ctypes.c_uint()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(
        pid if pid is not None else os.getpid(), ctypes.byref(session_id)
    ):
        raise ctypes.WinError()
    return session_id.value


def in_execution_session(pid: int | None = None) -> bool:
    """未启用隔离时维持原行为，启用后只匹配指定的执行会话。"""
    expected = os.environ.get(EXECUTION_SESSION_ENV)
    if expected is None:
        return True
    try:
        return get_process_session_id(pid) == int(expected)
    except OSError:
        return False
