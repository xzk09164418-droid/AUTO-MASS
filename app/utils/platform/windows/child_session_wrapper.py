"""本地远程桌面（Child Session）子会话进程包装器（Wrapper）。

通过计划任务 `Schedule.Service` (`TASK_RUN_USE_SESSION_ID`) 在 Child Session 内拉起本包装器，
由本包装器在远程桌面会话内部启动目标脚本/外部程序，实时将运行状态、子进程 PID 与退出码（returncode）
写入共享状态文件，并在收到停止信号或需要强制清理时执行 3 遍 `taskkill /F /T`。
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import json
import mmap
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

FORCE_KILL_PASSES = 3


class BackendStatus:
    """同一次后台投递的跨会话状态副本。磁盘记录和停止文件仍按原协议维护。"""

    def __init__(self, state_file: Path) -> None:
        # 桥接在投递前创建，用每次随机生成的 job UUID 隔离不同安装和重试。
        self.page = mmap.mmap(-1, 4096, tagname=f"Global\\AutoMAS-{state_file.stem}")

    @classmethod
    def open(cls, state_file: Path) -> BackendStatus | None:
        if os.name == "nt":
            try:
                return cls(state_file)
            except (OSError, ValueError):
                pass  # 普通权限不一定能创建跨会话映射，回退到状态文件。
        return None

    def publish(self, state: dict[str, Any]) -> None:
        # 仅首个成功独占状态文件的包装器能发布。运行与结束各写一次，先写内容
        # 再切换标志，读端始终拿到完整记录；命令行、环境、错误详情不进共享区。
        slot = 1 if state["status"] == "running" else 2
        if self.page[0] >= slot:
            return
        fields = ("status", "session_id", "wrapper_pid", "target_pid", "returncode")
        data = json.dumps({key: state[key] for key in fields}).encode("ascii")
        offset = 1 if slot == 1 else 2048
        self.page[offset:offset + len(data)] = data
        self.page[0] = slot

    @property
    def ready(self) -> bool:
        return self.page[0] in (1, 2)

    def read(self) -> dict[str, Any] | None:
        slot = self.page[0]
        if slot not in (1, 2):
            return None
        raw = self.page[1:2048] if slot == 1 else self.page[2048:]
        try:
            state = json.loads(raw.rstrip(b"\0"))
        except ValueError:
            return None
        return state if isinstance(state, dict) else None


def _current_session_id() -> int | None:
    if os.name != "nt":
        return None
    try:
        session_id = ctypes.c_uint(0)
        pid = ctypes.windll.kernel32.GetCurrentProcessId()
        if ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(session_id)):
            return int(session_id.value)
    except Exception:
        pass
    return None


def _write_state_atomic(
    state_file: Path, payload: dict[str, Any], *, exclusive: bool = False
) -> bool:
    # 包装器以 -S 独立启动，不能依赖后端模块。共享冲突时保留上一份完整状态。
    tmp_file = state_file.with_name(f".job-{os.urandom(12).hex()}.tmp")
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        stream = tmp_file.open("x", encoding="utf-8")
    except OSError:
        return False
    moved = False
    try:
        with stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        for delay in (0, 0.01, 0.03, 0.08):
            if delay:
                time.sleep(delay)
            try:
                if exclusive:
                    # Windows rename 遇到已有文件会失败，不能用 replace 抢走投递。
                    if os.name != "nt":
                        os.link(tmp_file, state_file)
                        return True
                    os.rename(tmp_file, state_file)
                else:
                    os.replace(tmp_file, state_file)
                moved = True
                return True
            except OSError as error:
                if getattr(error, "winerror", None) not in (5, 32, 33):
                    break
    except OSError:
        pass
    finally:
        if not moved:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass
    return False


def force_kill_tree_three_times(pid: int | None, exe_name: str | None = None) -> None:
    """按需求强制调用 `taskkill /F /T` 强杀 3 遍，确保目标进程树彻底终止。"""

    for _ in range(FORCE_KILL_PASSES):
        if pid is not None and pid > 0:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
        if exe_name:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/IM", exe_name],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
        time.sleep(0.1)


def run_wrapper(
    state_file: Path,
    command: list[str],
    cwd: Path | None = None,
    env_file: Path | None = None,
    raw_arguments: str | None = None,
    *,
    task_backend: bool = False,
    backend_env: str | None = None,
) -> int:
    stop_file = state_file.with_suffix(state_file.suffix + ".stop")
    started_at = time.time()
    session_id = _current_session_id()

    state: dict[str, Any] = {
        "wrapper_pid": os.getpid(),
        "target_pid": None,
        "session_id": session_id,
        "command": command,
        "cwd": str(cwd) if cwd else None,
        "status": "starting",
        "returncode": None,
        "started_at": started_at,
        "updated_at": started_at,
        "ended_at": None,
        "error": None,
    }
    if task_backend:
        # RunEx 的结果可能迟到。同一投递的多个包装器只允许一个创建目标，
        # 其余实例不得覆盖先到者的 PID、心跳或退出码。
        if not _write_state_atomic(state_file, state, exclusive=True):
            return 1
    else:
        _write_state_atomic(state_file, state)

    channel = BackendStatus.open(state_file) if task_backend else None

    def update() -> bool:
        saved = _write_state_atomic(state_file, state)
        if channel is not None and state["status"] != "error":
            channel.publish(state)
        return saved

    # 计划任务可能在监督器已经超时取消后才获调度。此时不要先启动
    # 目标再强杀，尤其不能让过期后端参与本轮桌面恢复。
    if stop_file.exists():
        now = time.time()
        state.update(status="killed", returncode=-9, updated_at=now, ended_at=now)
        update()
        stop_file.unlink(missing_ok=True)
        return -9

    try:
        env = os.environ.copy()
        extra_env = {}
        if backend_env is not None:
            if not task_backend or env_file is not None:
                raise ValueError("任务后端启动参数与环境文件冲突")
            extra_env = json.loads(backend_env)
            if not isinstance(extra_env, dict):
                raise ValueError("任务后端启动参数格式错误")
            env.update(extra_env)
        elif env_file:
            try:
                extra_env = json.loads(env_file.read_text(encoding="utf-8"))
                if isinstance(extra_env, dict):
                    env.update({str(k): str(v) for k, v in extra_env.items()})
            except (OSError, ValueError):
                if task_backend:
                    raise
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if task_backend and os.name == "nt":
            if (
                session_id is None
                or not isinstance(extra_env, dict)
                or extra_env.get("AUTO_MAS_EXECUTION_SESSION_ID") != str(session_id)
            ):
                raise RuntimeError("无法确认任务后端的目标桌面，已取消启动")
            flags |= subprocess.ABOVE_NORMAL_PRIORITY_CLASS
            env["AUTO_MAS_STARTUP_BOOST"] = "1"
        if stop_file.exists():
            raise RuntimeError("监督器已取消本次启动")
        proc = subprocess.Popen(
            command
            if raw_arguments is None
            else subprocess.list2cmdline([command[0]]) + " " + raw_arguments,
            executable=None if raw_arguments is None else command[0],
            cwd=str(cwd) if cwd else None,
            env=env,
            stdin=subprocess.DEVNULL,
            # pythonw 没有标准流，不能让子进程继承无效句柄并在退出刷新时失败。
            stdout=None if sys.stdout is not None else subprocess.DEVNULL,
            stderr=None if sys.stderr is not None else subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception as exc:
        now = time.time()
        state.update(
            {
                "status": "error",
                "returncode": -1,
                "updated_at": now,
                "ended_at": now,
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        _write_state_atomic(state_file, state)
        return 1

    if task_backend and os.name == "nt":
        # 计划任务的启动优先级只覆盖包装器导入和创建后端，不留给心跳循环。
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = ctypes.wintypes.HANDLE
        kernel.SetPriorityClass.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
        kernel.SetPriorityClass(kernel.GetCurrentProcess(), subprocess.NORMAL_PRIORITY_CLASS)
    state["target_pid"] = proc.pid
    state["status"] = "running"
    state["updated_at"] = time.time()
    saved = update()

    try:
        while True:
            ret = proc.poll()
            if ret is not None:
                now = time.time()
                state.update(
                    {
                        "status": "exited",
                        "returncode": int(ret),
                        "updated_at": now,
                        "ended_at": now,
                    }
                )
                update()
                return int(ret)

            if stop_file.exists():
                force_kill_tree_three_times(proc.pid)
                try:
                    ret = proc.wait(timeout=3)
                except Exception:
                    ret = -9
                now = time.time()
                state.update(
                    {
                        "status": "killed",
                        "returncode": int(ret) if ret is not None else -9,
                        "updated_at": now,
                        "ended_at": now,
                    }
                )
                update()
                try:
                    stop_file.unlink(missing_ok=True)
                except OSError:
                    pass
                return state["returncode"]

            now = time.time()
            # 使用共享内存的任务后端只在状态迁移时落盘。无映射或上次写入
            # 失败时沿用文件心跳，普通脚本仍使用原有的文件协议。
            if (channel is None or not saved) and now - state["updated_at"] >= 1.0:
                state["updated_at"] = now
                saved = _write_state_atomic(state_file, state)

            try:
                proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
    except KeyboardInterrupt:
        force_kill_tree_three_times(proc.pid)
        now = time.time()
        state.update(
            {
                "status": "killed",
                "returncode": -9,
                "updated_at": now,
                "ended_at": now,
            }
        )
        update()
        return -9


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="AUTO-MAS Child Session Process Wrapper"
    )
    parser.add_argument("--state-file", required=True, help="JSON 状态输出文件路径")
    parser.add_argument("--task-backend", action="store_true")
    parser.add_argument("--backend-env", help=argparse.SUPPRESS)
    parser.add_argument("--raw-arguments", default=None)
    parser.add_argument("--cwd", default=None, help="工作目录")
    parser.add_argument("--env-file", default=None, help="附加环境变量 JSON 文件")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="待执行的命令及参数")

    args = parser.parse_args(argv)
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        return 2

    state_path = Path(args.state_file).resolve()
    cwd_path = Path(args.cwd).resolve() if args.cwd else None
    env_path = Path(args.env_file).resolve() if args.env_file else None
    return run_wrapper(
        state_path,
        cmd,
        cwd=cwd_path,
        env_file=env_path,
        raw_arguments=args.raw_arguments,
        task_backend=args.task_backend,
        backend_env=args.backend_env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
