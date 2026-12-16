"""基于 BetterGI 远程桌面（Child Session）的本地远程桌面管理、进程包装器调度与外部让渡接口。

核心职责：
1. 常驻管理本地远程桌面（Windows Child Session）连接，复用 BetterGI 的 `ChildSessionHost`
   （`WTSEnableChildSessions` + `MsRdpClient10` ActiveX `ConnectToChildSession` + `Schedule.Service`）。
2. 提供包装器（Wrapper）跨会话进程启动与监控能力：在子会话中启动 `child_session_wrapper.py`，
   实时获取子会话内脚本的 PID、运行状态与退出码（returncode），并在结束/超时时执行 3 遍 `taskkill /F /T`。
3. 外部程序借用与回传机制：
   - 外部程序可通过 HTTP API 申请借用本地远程桌面（`acquire_external_lease`）。
   - 队列在相邻两个子任务间隔自动调用 `wait_if_external_requested()`：若检测到外部程序申请连接远程桌面，
     则暂停队列推进并释放/让渡桌面分身控制权，直到外部程序停止使用并调用回传接口（`release_external_lease`）
     后恢复常驻连接并继续执行下一个子任务。
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from http.client import HTTPConnection, HTTPException
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil

from app.services.borrowed_desktop_process import (
    BorrowedDesktopProcess,
    forget_lease_processes,
    save_lease_processes,
)
from app.services.instance_identity import (
    available_tcp_port,
    local_port_listening,
    tcp_port_conflict,
)
from app.services.startup_priority import prioritize_startup, startup_environment
from app.utils.logger import get_logger

if TYPE_CHECKING:
    from app.models.schema import ChildSessionLeaseProcessData
    from app.utils.platform.windows.child_session_wrapper import BackendStatus

logger = get_logger("远程桌面分身")

NO_CHILD_SESSION_ID = 0xFFFFFFFF
TASK_ACTION_EXECUTE = 0
TASK_CREATE = 2
TASK_LOGON_INTERACTIVE_TOKEN = 3
TASK_RUN_LEVEL_HIGHEST = 1
TASK_RUN_USE_SESSION_ID = 0x4
FORCE_KILL_PASSES = 3
BACKEND_RETRY_DELAYS = (0.25, 0.75, 2.0, 4.0)
# 与 ChildSessionDesktop.MaxWaitMs 一致，仅覆盖新登录尚未切到用户桌面的时段。
DESKTOP_READY_TIMEOUT = 40.0


def _transient_login_error(error: Any) -> int | None:
    """任务计划程序可能把实际错误放在 COM 异常的内部返回码中。"""
    import winerror

    codes = (
        winerror.HRESULT_FROM_WIN32(winerror.ERROR_FILE_NOT_FOUND),
        winerror.SCHED_E_TASK_NOT_RUNNING,
        winerror.SCHED_E_USER_NOT_LOGGED_ON,
    )
    inner = error.excepinfo[5] if error.excepinfo and len(error.excepinfo) > 5 else None
    return next((code for code in (inner, error.hresult) if code in codes), None)


def _backend_startup_args(env: dict[str, str], session_id: int) -> str | None:
    """仅把本轮分身的固定选项和进程身份交给启动包装器。"""
    # 计划任务参数可能被记录。未列出的变量或取值必须保留在环境文件里。
    marker = Path(env.get("AUTO_MAS_DESKTOP_CLEAN_EXIT", ""))
    folder = Path.cwd() / "data" / "desktop_recovery"
    if marker.parent != folder:
        return None
    try:
        token = uuid.UUID(hex=marker.name.removeprefix("closed-"))
    except ValueError:
        return None
    flags = {
        "PYTHONIOENCODING": ("utf-8",),
        "PYTHONNOUSERSITE": ("1",),
        "PYTHONUNBUFFERED": ("1",),
        "PYTHONUTF8": ("0", "1"),
        "AUTO_MAS_ENV": ("development", "production"),
        "AUTO_MAS_BROWSER_HOST": ("1",),
        "AUTO_MAS_HEADLESS": ("1",),
        "AUTO_MAS_STARTUP_TRACE": ("1",),
        "AUTO_MAS_RECOVERY_TEST_ROOT": ("",),
        "AUTO_MAS_DESKTOP_RECOVERY": ("0", "1"),
        "AUTO_MAS_EXECUTION_SESSION_ID": (str(session_id),),
        "AUTO_MAS_DESKTOP_PARENT_PID": (str(os.getpid()),),
        "AUTO_MAS_DESKTOP_PARENT_TIME": (str(psutil.Process().create_time()),),
        "AUTO_MAS_DESKTOP_CLEAN_EXIT": (str(folder / f"closed-{token.hex}"),),
    }
    flags.update({key: (value,) for key, value in startup_environment().items()})
    if any(value not in flags.get(key, ()) for key, value in env.items()):
        return None
    return json.dumps(env, ensure_ascii=False, separators=(",", ":"))


@dataclass
class ExternalDesktopLease:
    """外部程序申请使用本地远程桌面的租约记录。"""

    lease_id: str
    caller: str
    disconnect_rdp_view: bool = True
    status: str = "pending"  # "pending" | "granted" | "released"
    requested_at: str = field(
        default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    )
    granted_at: str | None = None
    expires_at_monotonic: float | None = None
    _granted_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    process: BorrowedDesktopProcess | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "leaseId": self.lease_id,
            "caller": self.caller,
            "disconnectRdpView": self.disconnect_rdp_view,
            "status": self.status,
            "requestedAt": self.requested_at,
            "grantedAt": self.granted_at,
        }


class ChildSessionWrappedProcess:
    """与 `asyncio.subprocess.Process` 兼容的跨会话包装器进程句柄。"""

    def __init__(
        self,
        job_id: str,
        state_file: Path,
        session_id: int,
        command: list[str],
        backend_status: BackendStatus | None = None,
    ) -> None:
        self.job_id = job_id
        self.state_file = state_file
        self._backend_status = backend_status
        self.stop_file = state_file.with_suffix(state_file.suffix + ".stop")
        self.session_id = session_id
        self.command = command
        self._pid: int | None = None
        self._wrapper_pid: int | None = None
        self._returncode: int | None = None
        self._status: str = "starting"
        self._error: str | None = None
        self.stdin = None
        self.stdout = None
        self.stderr = None

    @property
    def pid(self) -> int | None:
        self._refresh_from_disk()
        return self._pid or self._wrapper_pid

    @property
    def returncode(self) -> int | None:
        self._refresh_from_disk()
        return self._returncode

    def _read_state(self) -> dict[str, Any]:
        data = self._backend_status.read() if self._backend_status else None
        if data is None:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not {"status", "session_id"} <= data.keys():
            raise ValueError("进程包装器状态不完整")
        return data

    def _apply_state(self, data: dict[str, Any]) -> None:
        if data.get("target_pid") is not None:
            self._pid = int(data["target_pid"])
        if data.get("wrapper_pid") is not None:
            self._wrapper_pid = int(data["wrapper_pid"])
        status = str(data.get("status") or "starting")
        self._status = status
        if status in ("exited", "killed", "error"):
            rc = data.get("returncode")
            self._returncode = int(rc) if rc is not None else -1
            self._error = data.get("error")

    def _refresh_from_disk(self) -> None:
        with suppress(OSError, ValueError, TypeError):
            self._apply_state(self._read_state())

    async def wait_started(self, *, task_backend: bool = False) -> int | None:
        """校验投递会话。任务后端须拿到目标 PID，不能只凭包装器存在判定成功。"""
        # Windows 登录繁忙时包装器可能被延迟调度。保留首次投递，避免
        # 提前触发清理并和迟到的包装器同时启动后端。正常路径无需等满。
        timeout = 90.0 if task_backend else 10.0
        deadline = time.monotonic() + timeout
        fallback_after = time.monotonic() + 1.0
        last_error = None
        while time.monotonic() < deadline:
            try:
                if (
                    self._backend_status is not None
                    and not self._backend_status.ready
                    and time.monotonic() < fallback_after
                ):
                    await asyncio.sleep(0.05)
                    continue
                # 跨会话首次读取磁盘可能长时间等待，热键和桥接必须继续响应。
                data = (
                    await asyncio.to_thread(self._read_state)
                    if task_backend else self._read_state()
                )
                if data["session_id"] != self.session_id:
                    self.terminate()
                    raise RuntimeError("进程包装器未在指定的 RDP 子会话启动")
                self._apply_state(data)
            except (OSError, ValueError, TypeError) as exc:
                last_error = exc
                await asyncio.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
                continue
            if self._status == "error":
                raise RuntimeError(f"RDP 子会话启动失败: {self._error}")
            if task_backend and self._status == "starting":
                last_error = TimeoutError("包装器正在创建任务后端")
                await asyncio.sleep(0.1)
                continue
            if task_backend and self._pid is None:
                raise RuntimeError("RDP 包装器未能创建任务后端")
            return self._pid or self._wrapper_pid

        self.terminate()
        raise RuntimeError(
            f"RDP 子会话进程启动超时，无法读取包装器状态: {last_error}"
        ) from last_error

    async def wait(self) -> int:
        while True:
            self._refresh_from_disk()
            if self._returncode is not None:
                return self._returncode
            await asyncio.sleep(0.2)

    async def wait_for_status_change(self, interval: float) -> None:
        """包装器退出时立即唤醒监督器；无法跟踪时保持原来的健康检查间隔。"""
        deadline = time.monotonic() + interval
        if self._wrapper_pid is not None:
            try:
                wrapper = psutil.Process(self._wrapper_pid)
                await asyncio.to_thread(wrapper.wait, timeout=interval)
            except psutil.TimeoutExpired:
                return
            except (psutil.Error, OSError):
                pass
            if self.returncode is not None:
                return
        await asyncio.sleep(max(0.0, deadline - time.monotonic()))

    async def communicate(self) -> tuple[bytes, bytes]:
        await self.wait()
        return b"", b""

    def terminate(self) -> None:
        with suppress(OSError):
            self.stop_file.write_text("stop", encoding="utf-8")

    def kill(self) -> None:
        self.terminate()


class _ChildSessionManager:
    """管理基于 BetterGI 的常驻本地远程桌面（Child Session）、包装器启动与外部程序借用让渡。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._lease_lock = asyncio.Lock()
        self._reconnect_lock = asyncio.Lock()
        self._recovery_handoff_frozen = False
        self._lease_activity_seq: int = 0
        self._host_process: asyncio.subprocess.Process | None = None
        self._desktop_wait_until = 0.0
        self._leases: dict[str, ExternalDesktopLease] = {}
        self._in_subtask_execution: int = 0
        self._rdp_view_disconnected_for_external: bool = False
        self._all_leases_released_event = asyncio.Event()
        self._all_leases_released_event.set()
        self._state_dir = Path("data") / "child_session_jobs"

    @property
    def enabled(self) -> bool:
        try:
            from app.core import Config

            return bool(Config.get("ChildSession", "Enabled"))
        except Exception:
            return False

    @property
    def host_port(self) -> int:
        try:
            from app.core import Config

            return int(Config.get("ChildSession", "HostPort") or 36165)
        except Exception:
            return 36165

    @property
    def desktop_resolution(self) -> tuple[int, int]:
        try:
            from app.core import Config

            raw = str(Config.get("ChildSession", "Resolution") or "2560x1440")
            w_str, _, h_str = raw.lower().partition("x")
            return max(200, int(w_str)), max(200, int(h_str))
        except Exception:
            return (2560, 1440)

    def _http_call_sync(
        self,
        path: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any] | None:
        if os.name == "nt" and path in {"/logoff", "/shutdown"}:
            from app.services.desktop_owner import (
                current_child_id,
                local_host_running,
                owns_child,
            )

            root = Path.cwd()
            if not local_host_running(root, self.host_port):
                return None
            if path == "/logoff":
                sid = current_child_id()
                if sid is None or not owns_child(root, sid) or current_child_id() != sid:
                    return None
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        # 固定回环 IPC，无需加载系统代理、TLS 或重定向处理器。
        conn = HTTPConnection("127.0.0.1", self.host_port, timeout=timeout)
        try:
            conn.request(method, "/" + path.lstrip("/"), body=data, headers=headers)
            with conn.getresponse() as resp:
                if not 200 <= resp.status < 300:
                    return None
                body = resp.read().decode("utf-8", errors="replace")
                result = json.loads(body) if body else {"ok": True}
                return result if isinstance(result, dict) else None
        except (HTTPException, OSError, ValueError):
            return None
        finally:
            conn.close()

    async def _http_call(
        self,
        path: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any] | None:
        # 只给新登录尚未完成的宿主留出剩余时间。正常桌面及旧版宿主沿用原超时。
        if method == "POST" and path in {"/disconnect", "/logoff"}:
            timeout += max(0.0, self._desktop_wait_until - time.monotonic())
        result = await asyncio.to_thread(
            self._http_call_sync, path, method, payload, timeout
        )
        if result and path in {"/status", "/connect", "/shutdown"}:
            pending = result.get("desktopWaitMs")
            if type(pending) is int and 0 <= pending <= DESKTOP_READY_TIMEOUT * 1000:
                self._desktop_wait_until = time.monotonic() + pending / 1000
        return result

    @staticmethod
    def wts_enable_child_sessions() -> bool:
        """直接调用 wtsapi32.dll 启用 Windows Child Sessions（对齐 BGI ChildSessionNativeMethods）。"""
        if os.name != "nt":
            return False
        try:
            wtsapi32 = ctypes.windll.wtsapi32
            wtsapi32.WTSIsChildSessionsEnabled.argtypes = [
                ctypes.POINTER(ctypes.wintypes.BOOL)
            ]
            wtsapi32.WTSIsChildSessionsEnabled.restype = ctypes.wintypes.BOOL
            wtsapi32.WTSEnableChildSessions.argtypes = [ctypes.wintypes.BOOL]
            wtsapi32.WTSEnableChildSessions.restype = ctypes.wintypes.BOOL
            enabled = ctypes.wintypes.BOOL(0)
            if (
                wtsapi32.WTSIsChildSessionsEnabled(ctypes.byref(enabled))
                and enabled.value
            ):
                return True
            return bool(wtsapi32.WTSEnableChildSessions(True))
        except Exception as exc:
            logger.warning(f"调用 WTSEnableChildSessions 失败: {exc}")
            return False

    @staticmethod
    def wts_get_child_session_id(*, strict: bool = False) -> int | None:
        """直接调用 wtsapi32.dll 获取当前活跃的 Child Session ID。"""
        if os.name != "nt":
            return None
        try:
            session_id = ctypes.c_uint(NO_CHILD_SESSION_ID)
            api = ctypes.WinDLL("wtsapi32", use_last_error=True)
            ok = api.WTSGetChildSessionId(ctypes.byref(session_id))
            if ok and session_id.value != NO_CHILD_SESSION_ID:
                return int(session_id.value)
            if not ok and strict and (error := ctypes.get_last_error()) != 1168:
                raise ctypes.WinError(error)
        except OSError:
            if strict:
                raise
        return None

    @staticmethod
    def wts_terminate_child_session(wait: bool = True) -> int | None:
        """仅注销已核实归属的本安装子会话。"""
        from app.services.desktop_owner import logoff_owned_child

        try:
            return logoff_owned_child(Path.cwd(), wait=wait)
        except (OSError, ValueError) as exc:
            logger.warning(f"注销桌面分身失败: {exc}")
            return None

    @staticmethod
    def _compile_host_executable_sync() -> Path | None:
        """若尚未生成 AutoMas.ChildSessionHost.exe，使用 Windows 内置 csc.exe 或 dotnet 自动编译。"""
        if os.name != "nt":
            return None

        host_dir = Path("res/ChildSessionHost").resolve()
        if not host_dir.is_dir():
            return None

        target_exe = host_dir / "AutoMas.ChildSessionHost.exe"
        cs_files = sorted(str(p) for p in host_dir.glob("*.cs"))
        if not cs_files:
            return None

        windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
        csc_candidates = [
            windir / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe",
            windir / "Microsoft.NET" / "Framework" / "v4.0.30319" / "csc.exe",
        ]
        icon_path = Path("res/icons/AUTO-MAS.ico").resolve()

        for csc in csc_candidates:
            if csc.is_file():
                cmd = [
                    str(csc),
                    "/nologo",
                    "/target:winexe",
                    "/platform:x64",
                    "/optimize+",
                    f"/out:{target_exe}",
                    "/r:System.dll",
                    "/r:System.Core.dll",
                    "/r:System.Drawing.dll",
                    "/r:System.Windows.Forms.dll",
                    "/r:Microsoft.CSharp.dll",
                ]
                if icon_path.is_file():
                    cmd.append(f"/win32icon:{icon_path}")
                cmd.extend(cs_files)
                try:
                    proc = subprocess.run(
                        cmd,
                        cwd=str(host_dir),
                        capture_output=True,
                        text=True,
                        timeout=30,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    if proc.returncode == 0 and target_exe.is_file():
                        logger.success(
                            f"已使用系统内置 csc.exe 自动编译远程桌面宿主: {target_exe}"
                        )
                        return target_exe
                    logger.warning(
                        f"csc.exe 编译返回码 {proc.returncode}: {proc.stdout} {proc.stderr}"
                    )
                except Exception as exc:
                    logger.warning(f"调用 csc.exe 编译远程桌面宿主失败: {exc}")

        dotnet_bin = shutil.which("dotnet")
        if dotnet_bin:
            try:
                proc = subprocess.run(
                    [dotnet_bin, "build", "-c", "Release"],
                    cwd=str(host_dir),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                built = (
                    host_dir
                    / "bin"
                    / "Release"
                    / "net8.0-windows"
                    / "AutoMas.ChildSessionHost.exe"
                )
                if proc.returncode == 0 and built.is_file():
                    return built.resolve()
            except Exception as exc:
                logger.warning(f"调用 dotnet build 编译远程桌面宿主失败: {exc}")

        return None

    @classmethod
    def _find_host_executable(cls) -> Path | None:
        candidates = [
            Path("res/ChildSessionHost/AutoMas.ChildSessionHost.exe"),
            Path(
                "res/ChildSessionHost/bin/Release/net8.0-windows/AutoMas.ChildSessionHost.exe"
            ),
            Path(
                "res/ChildSessionHost/bin/Debug/net8.0-windows/AutoMas.ChildSessionHost.exe"
            ),
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate.resolve()
        return cls._compile_host_executable_sync()

    async def start(self) -> None:
        """启动常驻远程桌面宿主（当配置启用时自动拉起并保持连接）。"""
        if os.name != "nt" or not self.enabled:
            return
        await self.ensure_connected()

    async def prepare_host_port(self, backend_port: int) -> None:
        """只在桥接持有本目录单实例锁、尚未创建宿主时处理端口冲突。"""
        from app.core import Config
        from app.services.desktop_owner import local_host_running

        port = self.host_port
        if port != backend_port and not await asyncio.to_thread(tcp_port_conflict, port):
            return
        if await asyncio.to_thread(local_host_running, Path.cwd(), port):
            return
        replacement = available_tcp_port({port, backend_port})
        await Config.set("ChildSession", "HostPort", replacement)
        logger.warning(f"分身宿主端口 {port} 被占用，已自动改用 {replacement}")

    async def stop(self) -> None:
        """关闭远程桌面宿主服务。"""
        if os.name != "nt" or not self.enabled:
            return
        # 任务后端退出时不能关闭自己所在的桌面；宿主生命周期由主桌面桥接管理。
        from app.utils.platform.windows.session import EXECUTION_SESSION_ENV

        if os.environ.get(EXECUTION_SESSION_ENV) is not None:
            return
        host = self._host_process
        response = None
        with suppress(Exception):
            response = await self._http_call(
                "/shutdown", method="POST", payload={}, timeout=3.0
            )
        if self._host_process is not host or host is None:
            return
        # 宿主先回执，再由 UI 线程安全断开 ActiveX。回执丢失时也不能在
        # Windows 仍在准备桌面时强制终止宿主，沿用最近一次状态的期限。
        grace = max(0.0, self._desktop_wait_until - time.monotonic())
        if grace > 0 or (response and response.get("ok") is True):
            if grace > 0:
                logger.info("分身刚刚登录，等 Windows 桌面就绪后断开画面")
            with suppress(Exception):
                await asyncio.wait_for(host.wait(), timeout=3.0 + grace)
        if self._host_process is not host:
            return
        if host.returncode is None:
            with suppress(Exception):
                host.terminate()
                await asyncio.wait_for(host.wait(), timeout=3.0)
        self._host_process = None
        self._desktop_wait_until = 0.0

    async def ensure_host_running(
        self, *, force_visible: bool = False, prepare_backend: bool = False
    ) -> dict[str, Any] | None:
        """确保 C# 远程桌面宿主进程已启动且 HTTP IPC 可达。"""
        if os.name != "nt":
            return None

        from app.utils.platform.windows.session import EXECUTION_SESSION_ENV

        parent = os.environ.get(EXECUTION_SESSION_ENV) is None
        if parent and self._host_process is None:
            from app.services.desktop_owner import other_child_active

            if await asyncio.to_thread(other_child_active, Path.cwd()):
                raise RuntimeError("桌面分身正在由其他程序使用")

        # 宿主未启动时，Windows 连接空端口会等满超时；先只读核对系统监听表。
        # 无权读取或状态不明时仍走原查询，不用短超时把繁忙宿主误判成不存在。
        status = None
        if await asyncio.to_thread(local_port_listening, self.host_port) is not False:
            status = await self._http_call("/status", method="GET", timeout=2.0)
            if isinstance(status, dict) and "connectedState" in status and "childSessionId" in status:
                return status

        if not parent:
            raise RuntimeError("主桌面 RDP 宿主不可用，不能在执行会话中创建嵌套子桌面")

        if self._host_process is not None and self._host_process.returncode is None:
            logger.warning(
                "远程桌面宿主仍在运行但尚未响应，请检查宿主启动状态，跳过重复启动"
            )
            return None

        host_exe = await asyncio.to_thread(self._find_host_executable)
        if host_exe is None:
            return None

        width, height = self.desktop_resolution
        args = [
            str(host_exe),
            "--port",
            str(self.host_port),
            "--width",
            str(width),
            "--height",
            str(height),
        ]
        if not force_visible:
            try:
                from app.core import Config

                if Config.get("ChildSession", "StartHidden"):
                    args.append("--hidden")
            except Exception:
                pass

        logger.info(f"正在启动 BetterGI 风格远程桌面宿主: {args}")
        self._host_process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        host = self._host_process
        restore = prioritize_startup(host.pid)
        try:
            deadline = time.monotonic() + 45
            if prepare_backend:
                # 宿主在独立进程中自动连接。用登录期间的空档导入后续依赖，
                # 此时不注册热键、不提交任务，COM 调用仍在原线程内完成。
                for name in ("app.core.hotkey_relay", "win32com.client", "win32ts"):
                    try:
                        import_module(name)
                    except Exception as error:
                        logger.debug(f"将在实际启动时重新加载 {name}: {error}")
            while time.monotonic() < deadline:
                if host.returncode is not None or self._host_process is not host:
                    break
                if await asyncio.to_thread(local_port_listening, self.host_port) is not False:
                    status = await self._http_call("/status", method="GET", timeout=1.5)
                    if status is not None:
                        return status
                await asyncio.sleep(0.1)
            return None
        finally:
            restore()

    async def ensure_connected(self, *, prepare_backend: bool = False) -> int | None:
        """确保常驻本地远程桌面已建立连接，并返回 ChildSessionId。"""
        if os.name != "nt":
            return None

        async with self._lock:
            status = await self.ensure_host_running(prepare_backend=prepare_backend)
            if status is not None:
                sid = status.get("childSessionId")
                from app.utils.platform.windows.session import (
                    EXECUTION_SESSION_ENV,
                    get_process_session_id,
                )

                expected = os.environ.get(EXECUTION_SESSION_ENV)
                if expected is not None and (
                    sid != int(expected) or get_process_session_id() != int(expected)
                ):
                    raise RuntimeError("RDP 执行会话已改变，请重新启动主程序")
                if status.get("externalLeaseHolder"):
                    # 借出期间不能把主动断开的画面当作网络故障，归还仍走 /reconnect。
                    raise RuntimeError("桌面分身已借给外部程序，等待归还")
                if sid is not None and status.get("connectedState") == 1:
                    return int(sid)
                width, height = self.desktop_resolution
                host = self._host_process
                restore = (
                    prioritize_startup(host.pid)
                    if host is not None and host.returncode is None
                    else None
                )
                try:
                    conn_resp = await self._http_call(
                        "/connect",
                        method="POST",
                        payload={"width": width, "height": height},
                        timeout=65.0,
                    )
                finally:
                    if restore:
                        restore()
                if (
                    conn_resp
                    and conn_resp.get("ok") is True
                    and conn_resp.get("childSessionId") is not None
                ):
                    if expected is not None and conn_resp["childSessionId"] != int(
                        expected
                    ):
                        raise RuntimeError("RDP 重连后执行会话已改变，请重新启动主程序")
                    return int(conn_resp["childSessionId"])

            # 存在会话 ID 不代表桌面已连接，不能据此放行识别和输入任务。
            raise RuntimeError("无法确认 RDP 子桌面连接成功")

    @staticmethod
    def _launch_via_task_scheduler_sync(
        session_id: int,
        executable_path: str,
        arguments: str,
        working_directory: str,
        *,
        task_backend: bool = False,
        backend_status: BackendStatus | None = None,
    ) -> None:
        """线程池中的每次调度自行持有 COM apartment。"""
        import pythoncom

        pythoncom.CoInitialize()
        failure = None
        try:
            _ChildSessionManager._run_scheduled_task(
                session_id,
                executable_path,
                arguments,
                working_directory,
                task_backend=task_backend,
                backend_status=backend_status,
            )
        except pythoncom.com_error as exc:
            # 别把持有 COM 对象的 traceback 带出已关闭的线程 apartment。
            failure = pythoncom.com_error(*exc.args)
        finally:
            pythoncom.CoUninitialize()
        if failure is not None:
            raise failure

    @staticmethod
    def _run_scheduled_task(
        session_id: int,
        executable_path: str,
        arguments: str,
        working_directory: str,
        *,
        task_backend: bool = False,
        backend_status: BackendStatus | None = None,
    ) -> None:
        """Python 原生调用 Schedule.Service COM 在目标 Child Session 启动进程（与 BGI 逻辑完全一致）。"""
        import pythoncom
        import win32api
        import win32com.client  # type: ignore[import-untyped]
        import win32con

        trace = task_backend and os.getenv("AUTO_MAS_STARTUP_TRACE") == "1"
        started = time.monotonic()
        scheduler = win32com.client.Dispatch("Schedule.Service")
        scheduler.Connect()
        root_folder = scheduler.GetFolder("\\")
        task_def = scheduler.NewTask(0)

        task_def.RegistrationInfo.Author = "AUTO-MAS"
        task_def.RegistrationInfo.Description = (
            f"临时启动 {Path(executable_path).name} 到 Child Session {session_id}"
        )
        task_def.Settings.Enabled = True
        task_def.Settings.Hidden = True
        task_def.Settings.AllowDemandStart = True
        task_def.Settings.DisallowStartIfOnBatteries = False
        task_def.Settings.StopIfGoingOnBatteries = False
        task_def.Settings.ExecutionTimeLimit = "PT0S"
        if task_backend:
            # 仅提高 MASS 后端包装器的启动优先级，投递完成后恢复普通级别。
            task_def.Settings.Priority = 3

        account = win32api.GetUserNameEx(win32con.NameSamCompatible)
        task_def.Principal.UserId = account
        task_def.Principal.LogonType = TASK_LOGON_INTERACTIVE_TOKEN
        task_def.Principal.RunLevel = TASK_RUN_LEVEL_HIGHEST

        action = task_def.Actions.Create(TASK_ACTION_EXECUTE)
        action.Path = executable_path
        action.Arguments = arguments
        action.WorkingDirectory = working_directory

        task_name = f"AutoMAS-ChildSession-Launch-{uuid.uuid4().hex}"
        try:
            registered = root_folder.RegisterTaskDefinition(
                task_name,
                task_def,
                TASK_CREATE,
                account,
                None,
                TASK_LOGON_INTERACTIVE_TOKEN,
                None,
            )
            if trace:
                logger.info(f"[startup] task-registered {(time.monotonic() - started) * 1000:.1f} ms")
            # 显式传 VT_NULL 和空用户名，避免动态 COM 将 Python 的 None 转为错误参数。
            running = registered.RunEx(
                win32com.client.VARIANT(pythoncom.VT_NULL, None),
                TASK_RUN_USE_SESSION_ID,
                int(session_id),
                "",
            )
            if trace:
                logger.info(f"[startup] task-submitted {(time.monotonic() - started) * 1000:.1f} ms")
            # 计划任务的 State 有时一直停在排队。只有本次独占投递的包装器
            # 能发布回执，收到后即可删除临时定义。会话与 PID 仍由 wait_started 校验。
            deadline = time.monotonic() + 15.0
            while running is not None and time.monotonic() < deadline:
                if task_backend and backend_status is not None and backend_status.ready:
                    break
                if int(running.State) == 4:
                    break
                time.sleep(0.1)
        finally:
            with suppress(Exception):
                root_folder.DeleteTask(task_name, 0)

    async def _ready_backend_session(self) -> int:
        import win32ts

        # 刚注销再登录时，宿主短暂保留上轮 ID。登录会话进入 Active 后才能投递交互任务。
        deadline = None
        delay = 0.1
        while True:
            sid = await self.ensure_connected()
            if deadline is None:
                # 保留登录状态确认窗口，建立宿主连接的耗时不计入其中。
                deadline = time.monotonic() + 15.0
            sessions = await asyncio.to_thread(win32ts.WTSEnumerateSessions, None, 1, 0)
            if sid is not None and any(
                item["SessionId"] == sid and item["State"] == win32ts.WTSActive
                for item in sessions
            ):
                if self._host_process is not None and self._host_process.returncode is None:
                    from app.services.desktop_owner import remember_child

                    await asyncio.to_thread(remember_child, Path.cwd(), sid)
                if os.getenv("AUTO_MAS_STARTUP_TRACE") == "1":
                    logger.info("[startup] desktop-confirmed")
                return sid
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # 刚登录的会话通常只差一次状态刷新。连续未就绪时退回每秒一次。
            await asyncio.sleep(min(delay, remaining))
            delay = min(0.25 if remaining > 11.0 else 1.0, delay * 2)
        raise RuntimeError("桌面分身已连接，但 Windows 登录会话尚未就绪")

    async def launch_in_child_session(
        self,
        program: Path | str,
        *args: str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        raw_arguments: str | None = None,
        task_backend: bool = False,
    ) -> ChildSessionWrappedProcess:
        """通过包装器模式（Wrapper）在本地远程桌面（Child Session）中启动程序并跟踪运行状态与退出码。"""

        from app.utils.platform.windows.session import EXECUTION_SESSION_ENV

        session_id = (
            await self._ready_backend_session()
            if task_backend
            else await self.ensure_connected()
        )
        if session_id is None:
            raise RuntimeError("未能获取可用的本地远程桌面 (Child Session) 会话 ID")

        self._state_dir.mkdir(parents=True, exist_ok=True)
        job_id = uuid.uuid4().hex
        state_file = (self._state_dir / f"job_{job_id}.json").resolve()
        env_file: Path | None = None
        backend_args = None
        backend_status = None
        if task_backend:
            from app.utils.platform.windows.child_session_wrapper import BackendStatus

            backend_status = BackendStatus.open(state_file)
            env = {**(env or {}), EXECUTION_SESSION_ENV: str(session_id)}
            backend_args = _backend_startup_args(env, session_id)
        if env and backend_args is None:
            env_file = (self._state_dir / f"job_{job_id}.env.json").resolve()
            env_file.write_text(json.dumps(env, ensure_ascii=False), encoding="utf-8")

        wrapper_script = (
            Path(__file__).resolve().parents[1]
            / "utils"
            / "platform"
            / "windows"
            / "child_session_wrapper.py"
        )
        resolved_cwd = str(
            (
                cwd or (Path(program).parent if Path(program).is_file() else Path.cwd())
            ).resolve()
        )
        target_cmd = [str(program), *[str(a) for a in args]]

        wrapper_args_list = [
            str(wrapper_script),
            "--state-file",
            str(state_file),
            "--cwd",
            resolved_cwd,
        ]
        if task_backend:
            # 包装器只用标准库，跳过 site 初始化。实际后端仍按原环境启动。
            wrapper_args_list.insert(0, "-S")
            wrapper_args_list.append("--task-backend")
        if backend_args is not None:
            wrapper_args_list.append("--backend-env")
            backend_env_index = len(wrapper_args_list)
            wrapper_args_list.append(backend_args)
        elif env_file is not None:
            wrapper_args_list.extend(["--env-file", str(env_file)])
        if raw_arguments is not None:
            wrapper_args_list.append("--raw-arguments=" + raw_arguments)
        wrapper_args_list.append("--")
        wrapper_args_list.extend(target_cmd)

        quoted_args = subprocess.list2cmdline(wrapper_args_list)
        python_exe = sys.executable
        pythonw_exe = Path(python_exe).with_name("pythonw.exe")
        if pythonw_exe.is_file():
            python_exe = str(pythonw_exe)

        # 普通程序沿用宿主 /launch。任务后端的环境和监督器都绑定同一会话，
        # 因此用指定 ID 的 RunEx，避免宿主在登录切换时另选一个会话。
        resp = None
        if not task_backend:
            resp = await self._http_call(
                "/launch",
                method="POST",
                payload={
                    "executablePath": python_exe,
                    "arguments": quoted_args,
                    "workingDirectory": str(Path.cwd().resolve()),
                },
                timeout=40.0,
            )
        if not resp or not resp.get("ok"):
            from pywintypes import com_error

            delays = BACKEND_RETRY_DELAYS if task_backend else ()
            for attempt in range(len(delays) + 1):
                if state_file.is_file():
                    break  # 宿主的回复丢失，但包装器已启动。
                try:
                    await asyncio.to_thread(
                        self._launch_via_task_scheduler_sync,
                        session_id,
                        python_exe,
                        quoted_args,
                        str(Path.cwd().resolve()),
                        task_backend=task_backend,
                        backend_status=backend_status,
                    )
                    break
                except com_error as exc:
                    if task_backend and state_file.is_file():
                        break
                    code = _transient_login_error(exc)
                    if attempt == len(delays) or code is None:
                        raise
                    delay = delays[attempt]
                    logger.warning(
                        f"计划任务尚未进入 Session={session_id} (0x{code & 0xFFFFFFFF:08X})，"
                        f"{delay:g} 秒后重新确认登录会话 ({attempt + 1}/{len(delays)})"
                    )
                    await asyncio.sleep(delay)
                    if state_file.is_file():
                        break
                    session_id = await self._ready_backend_session()
                    assert env is not None
                    env[EXECUTION_SESSION_ENV] = str(session_id)
                    if env_file is not None:
                        env_file.write_text(
                            json.dumps(env, ensure_ascii=False), encoding="utf-8"
                        )
                    else:
                        # RunEx 重试可能切换了会话，必须使用新 ID 重新校验。
                        updated = _backend_startup_args(env, session_id)
                        if updated is None:
                            raise RuntimeError("分身启动参数已改变") from exc
                        wrapper_args_list[backend_env_index] = updated
                        quoted_args = subprocess.list2cmdline(wrapper_args_list)

        wrapped = ChildSessionWrappedProcess(
            job_id=job_id,
            state_file=state_file,
            session_id=session_id,
            command=target_cmd,
            backend_status=backend_status,
        )

        pid = await wrapped.wait_started(task_backend=task_backend)
        logger.info(
            f"已在远程桌面 (Session={session_id}) 通过包装器启动进程: {target_cmd}, PID={pid}"
        )
        return wrapped

    # ==================== 外部程序借用远程桌面与回传机制 ====================

    def _prune_expired_leases(self) -> None:
        now = time.monotonic()
        expired_ids = [
            lid
            for lid, lease in self._leases.items()
            if lease.expires_at_monotonic is not None
            and now >= lease.expires_at_monotonic
        ]
        for lid in expired_ids:
            lease = self._leases.get(lid)
            if lease is not None and lease.status == "pending":
                forget_lease_processes(lid)
                self._leases.pop(lid)
                lease.status = "expired"
                lease._granted_event.set()
        if not self._leases and not self._rdp_view_disconnected_for_external:
            self._all_leases_released_event.set()

    def has_external_lease_requests(self) -> bool:
        """检查当前是否有外部程序正在申请或正在使用本地远程桌面。"""
        self._prune_expired_leases()
        return bool(self._leases) or self._rdp_view_disconnected_for_external

    def has_granted_external_lease(self) -> bool:
        self._prune_expired_leases()
        return any(lease.status == "granted" for lease in self._leases.values())

    def lease_activity_seq(self) -> int:
        return self._lease_activity_seq

    async def freeze_and_export_external_leases(self) -> list[dict[str, Any]]:
        """在租约锁内原子冻结写入并导出待交接的外部桌面申请，避免快照与后续响应分叉。"""
        async with self._lease_lock:
            self._recovery_handoff_frozen = True
            return self.export_external_leases()

    async def unfreeze_external_leases(self) -> None:
        async with self._lease_lock:
            self._recovery_handoff_frozen = False

    def export_external_leases(self) -> list[dict[str, Any]]:
        self._prune_expired_leases()
        now_mono = time.monotonic()
        now_wall = time.time()
        exported: list[dict[str, Any]] = []
        for lease in self._leases.values():
            remaining = max(
                1.0,
                lease.expires_at_monotonic - now_mono
                if lease.expires_at_monotonic is not None
                else 3600.0,
            )
            exported.append(
                {
                    "leaseId": lease.lease_id,
                    "caller": lease.caller,
                    "disconnectRdpView": lease.disconnect_rdp_view,
                    "remainingSeconds": remaining,
                    "expiresAt": now_wall + remaining,
                    "requestedAt": lease.requested_at,
                }
            )
        return exported

    async def restore_external_leases(self, records: list[dict[str, Any]]) -> int:
        restored = 0
        now_wall = time.time()
        async with self._lease_lock:
            self._prune_expired_leases()
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                lease_id = rec.get("leaseId")
                if not isinstance(lease_id, str) or not lease_id.strip() or lease_id in self._leases:
                    continue
                try:
                    if "expiresAt" in rec and rec["expiresAt"] is not None:
                        remaining = float(rec["expiresAt"]) - now_wall
                    else:
                        remaining = float(rec["remainingSeconds"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                if not 0 < remaining < float("inf"):
                    continue
                lease = ExternalDesktopLease(
                    lease_id=lease_id,
                    caller=str(rec.get("caller") or "external"),
                    disconnect_rdp_view=bool(rec.get("disconnectRdpView", True)),
                    status="pending",
                    expires_at_monotonic=time.monotonic() + remaining,
                )
                if isinstance(requested_at := rec.get("requestedAt"), str):
                    lease.requested_at = requested_at
                self._leases[lease_id] = lease
                restored += 1

            if restored:
                self._all_leases_released_event.clear()
                if self._in_subtask_execution == 0:
                    try:
                        await self._grant_pending_leases_locked()
                    except Exception:
                        logger.opt(exception=True).warning("恢复外部桌面租约后让渡失败，保留待批申请")
        return restored

    def list_leases(self) -> list[dict[str, Any]]:
        self._prune_expired_leases()
        return [lease.to_dict() for lease in self._leases.values()]

    async def acquire_external_lease(
        self,
        caller: str,
        *,
        disconnect_rdp_view: bool = True,
        timeout_seconds: float = 3600.0,
        wait_for_grant: bool = False,
        wait_timeout: float = 300.0,
        process_identity: ChildSessionLeaseProcessData | None = None,
    ) -> ExternalDesktopLease:
        """供外部程序申请连接/使用本地远程桌面。

        - 若当前没有正在执行的子任务（处于空闲或子任务间隔），立即批准（`status="granted"`）；
        - 若当前有子任务正在运行，则记为 `status="pending"`，在当前子任务结束、进入下一个子任务前
          的间隔处自动让渡并切换为 `status="granted"`。
        """
        self._prune_expired_leases()
        lease_id = str(uuid.uuid4())
        expires_at = time.monotonic() + timeout_seconds if timeout_seconds > 0 else None
        lease = ExternalDesktopLease(
            lease_id=lease_id,
            caller=caller or "external",
            disconnect_rdp_view=disconnect_rdp_view,
            status="pending",
            expires_at_monotonic=expires_at,
            process=(
                BorrowedDesktopProcess(
                    process_identity.pid,
                    process_identity.createdAt,
                    process_identity.sessionId,
                )
                if process_identity is not None
                else None
            ),
        )
        async with self._lease_lock:
            if self._recovery_handoff_frozen:
                raise RuntimeError("远程桌面正在重启恢复，请稍后重新申请")
            save_lease_processes(lease_id, lease.caller, lease.process)
            self._leases[lease_id] = lease
            self._lease_activity_seq += 1
            self._all_leases_released_event.clear()
            logger.info(
                f"收到外部程序 [{lease.caller}] 的本地远程桌面使用申请 (leaseId={lease_id}, "
                f"disconnectRdpView={disconnect_rdp_view})"
            )

            if self._in_subtask_execution == 0:
                try:
                    await self._grant_pending_leases_locked()
                except (Exception, asyncio.CancelledError):
                    forget_lease_processes(lease_id)
                    self._leases.pop(lease_id, None)
                    lease.status = "failed"
                    lease._granted_event.set()
                    if not self._leases and not self._rdp_view_disconnected_for_external:
                        self._all_leases_released_event.set()
                    raise

        if wait_for_grant and lease.status != "granted":
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    lease._granted_event.wait(), timeout=wait_timeout
                )

        return lease

    async def _grant_pending_leases(self) -> None:
        async with self._lease_lock:
            await self._grant_pending_leases_locked()

    async def _grant_pending_leases_locked(self, *, after_reconnect: bool = False) -> None:
        self._prune_expired_leases()
        if (
            not self._leases
            or self._in_subtask_execution != 0
            or (self._reconnect_lock.locked() and not after_reconnect)
        ):
            return

        need_disconnect = any(
            lease.disconnect_rdp_view for lease in self._leases.values()
        )
        callers = ", ".join(sorted({lease.caller for lease in self._leases.values()}))

        if need_disconnect:
            # 请求超时也可能已断开，先保持队列阻塞，不能把未知当作未发生。
            self._rdp_view_disconnected_for_external = True
            response = await self._http_call(
                "/disconnect",
                method="POST",
                payload={"caller": callers, "disconnectRdpView": True},
                # 宿主最多等 12 秒核实 Windows 确已让出画面。
                timeout=13.0,
            )
            if response is None or response.get("ok") is not True:
                raise RuntimeError("远程桌面让渡失败，尚未批准外部程序使用")
            self._rdp_view_disconnected_for_external = True

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for lease in self._leases.values():
            if lease.status == "pending":
                lease.status = "granted"
                lease.granted_at = now_str
                lease._granted_event.set()

    async def release_external_lease(
        self,
        *,
        lease_id: str | None = None,
        caller: str | None = None,
    ) -> list[str]:
        """外部程序停止使用本地远程桌面时的回传接口。

        释放对应的租约；当所有外部租约均已释放时，自动通知 C# 宿主重连常驻 RDP 画面并唤醒队列继续执行。
        """
        async with self._lease_lock:
            if self._recovery_handoff_frozen:
                raise RuntimeError("远程桌面正在重启恢复，请稍后重试归还")
            released = self._release_external_lease_locked(lease_id=lease_id, caller=caller)
            reconnect = not self._leases and self._rdp_view_disconnected_for_external
        if reconnect:
            await self._reconnect_if_needed()
        return released

    def _release_external_lease_locked(
        self, *, lease_id: str | None = None, caller: str | None = None
    ) -> list[str]:
        self._prune_expired_leases()
        released: list[str] = []

        for lid, lease in list(self._leases.items()):
            if (
                (lease_id and lid == lease_id)
                or (caller and lease.caller == caller)
                or (not lease_id and not caller)
            ):
                forget_lease_processes(lid)
                self._leases.pop(lid, None)
                lease.status = "released"
                lease._granted_event.set()
                self._lease_activity_seq += 1
                released.append(lid)
                logger.info(
                    f"外部程序 [{lease.caller}] 已回传释放远程桌面租约 (leaseId={lid})"
                )

        if not self._leases and not self._rdp_view_disconnected_for_external:
            self._all_leases_released_event.set()
        return released

    async def _reconnect_if_needed(self) -> None:
        async with self._reconnect_lock:
            async with self._lease_lock:
                if self._leases or not self._rdp_view_disconnected_for_external:
                    return

            for attempt in range(3):
                response = await self._http_call(
                    "/reconnect", method="POST", payload={}, timeout=65.0
                )
                if response is not None and response.get("ok") is True:
                    break
                logger.warning(f"远程桌面重连失败（{attempt + 1}/3）")
                if attempt < 2:
                    await asyncio.sleep(5)
            else:
                from app.core.desktop_recovery import DesktopRecovery

                await DesktopRecovery.request(
                    "远程桌面重连三次均失败，已暂停任务并请求主桌面恢复"
                )
                raise RuntimeError("远程桌面重连失败，任务队列保持暂停")

            async with self._lease_lock:
                self._rdp_view_disconnected_for_external = False
                if not self._leases:
                    self._all_leases_released_event.set()
                elif self._in_subtask_execution == 0:
                    try:
                        await self._grant_pending_leases_locked(after_reconnect=True)
                    except Exception:
                        logger.opt(exception=True).warning("重连后自动授予待批租约失败")

    async def maintain_external_leases(self) -> None:
        """在后端监督循环回收超时进程；只读状态查询不执行关闭程序。"""
        from app.core.desktop_recovery import DesktopRecovery, guard_ready

        async with self._lease_lock:
            self._prune_expired_leases()
            for lease in tuple(self._leases.values()):
                if lease.status != "granted":
                    continue
                if lease.process is not None:
                    try:
                        lease.process.collect()
                        save_lease_processes(
                            lease.lease_id, lease.caller, lease.process
                        )
                    except (psutil.Error, OSError, ValueError):
                        lease.status = "blocked"
                        await DesktopRecovery.notify(
                            "外部借用进程身份无法确认，已暂停自动回收"
                        )
                        continue
                if (
                    lease.expires_at_monotonic is None
                    or time.monotonic() < lease.expires_at_monotonic
                ):
                    continue
                if lease.process is None or not await guard_ready():
                    lease.status = "blocked"
                    await DesktopRecovery.notify(
                        "桌面借用已超时，进程身份或回退保护不可用，等待明确归还"
                    )
                    continue
                try:
                    await lease.process.close()
                except (psutil.Error, OSError, RuntimeError, ValueError):
                    lease.status = "blocked"
                    await DesktopRecovery.notify(
                        "外部借用程序未能完全关闭，任务保持暂停"
                    )
                    continue
                await DesktopRecovery.notify(
                    "桌面借用已超时，已关闭登记的外部程序并回收桌面"
                )
                self._release_external_lease_locked(lease_id=lease.lease_id)
            reconnect = not self._leases and self._rdp_view_disconnected_for_external
        if reconnect:
            await self._reconnect_if_needed()

    async def wait_if_external_requested(
        self, boundary_label: str = "子任务间隔"
    ) -> bool:
        """在队列相邻两个子任务间隔调用：检查是否有其他程序需要连接该远程桌面，并在其停止使用回传后继续。

        Returns:
            bool: 若期间发生了让渡等待则返回 True，未发生返回 False。
        """
        self._prune_expired_leases()
        if not self.has_external_lease_requests():
            return False

        callers = ", ".join(sorted({lease.caller for lease in self._leases.values()}))
        logger.info(
            f"[{boundary_label}] 检测到外部程序 ({callers}) 需要使用本地远程桌面，"
            "正在让渡远程桌面并暂停后续任务，等待外部程序停止使用回传..."
        )
        await self._grant_pending_leases()

        while self.has_external_lease_requests():
            try:
                await asyncio.wait_for(
                    self._all_leases_released_event.wait(), timeout=2.0
                )
            except asyncio.TimeoutError:
                self._prune_expired_leases()
                if self._in_subtask_execution == 0 and any(
                    lease.status == "pending" for lease in self._leases.values()
                ):
                    await self._grant_pending_leases()

        logger.info(
            f"[{boundary_label}] 外部程序已停止使用本地远程桌面并完成回传，恢复任务队列执行"
        )
        return True

    def enter_subtask(self) -> None:
        self._in_subtask_execution += 1

    def exit_subtask(self) -> None:
        self._in_subtask_execution = max(0, self._in_subtask_execution - 1)

    async def get_status(self) -> dict[str, Any]:
        self._prune_expired_leases()
        host_status = None
        sid = None
        if self.enabled or (self._host_process is not None and self._host_process.returncode is None):
            host_status = await self._http_call("/status", method="GET", timeout=2.0)
            sid = (
                host_status.get("childSessionId")
                if host_status
                else await asyncio.to_thread(self.wts_get_child_session_id)
            )
        return {
            "enabled": self.enabled,
            "hostPort": self.host_port,
            "childSessionId": sid,
            "hostConnected": bool(
                host_status and host_status.get("connectedState") == 1
            ),
            "hostStatus": host_status,
            "inSubtaskExecution": self._in_subtask_execution > 0,
            "activeLeases": self.list_leases(),
        }


ChildSessionManager = _ChildSessionManager()
