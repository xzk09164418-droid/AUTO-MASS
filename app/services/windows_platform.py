"""使用 Windows 的本机信息预热便携版 Python 的平台缓存。"""

import sys


def prime_windows_platform() -> bool:
    """仅在能确定 CPython 会返回同一结果时省去 WMI 和外部 ver 命令。"""
    if (
        sys.platform != "win32"
        or sys.implementation.name != "cpython"
        or sys.version_info[:2] != (3, 12)
        or sys.maxsize <= 2**32
    ):
        return False
    import ctypes
    import platform
    import socket
    import winreg

    if getattr(platform, "_uname_cache", False) is not None:
        return False
    try:
        # Windows 兼容模式、系统更新待重启和其他平台交给标准库原有实现。
        native = sys.getwindowsversion()
        if native.product_type != 1 or native.major != 10:
            return False
        version = native[:3]
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
        ) as key:
            installed = tuple(
                int(winreg.QueryValueEx(key, name)[0])
                for name in ("CurrentMajorVersionNumber", "CurrentMinorVersionNumber", "CurrentBuildNumber")
            )
        if installed != version:
            return False
        # SYSTEM_INFO 的首个 WORD 为 wProcessorArchitecture。只处理原生 AMD64。
        system_info = ctypes.create_string_buffer(64)
        ctypes.windll.kernel32.GetNativeSystemInfo(ctypes.byref(system_info))
        if ctypes.c_ushort.from_buffer(system_info).value != 9:
            return False
        release = next(
            name for minimum, name in platform._WIN32_CLIENT_RELEASES if minimum <= version
        )
        info = platform.uname_result(
            "Windows", socket.gethostname(), release, ".".join(map(str, version)), "AMD64"
        )
        if platform._uname_cache is None:
            platform._uname_cache = info
            return True
    except (AttributeError, OSError, StopIteration, TypeError, ValueError):
        pass
    return False
