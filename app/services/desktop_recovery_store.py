"""桌面恢复记录；只保存 MAS 队列位置，不读取脚本内部执行状态。"""

import json
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any


class RecoveryRecordError(RuntimeError):
    """记录缺失或损坏，不能据此执行电源动作。"""


def _file_version(path: Path) -> tuple[int, ...] | None:
    """文件 ID 可区分同名、同大小且修改时间相同的原子替换。"""
    try:
        info = path.stat()
    except OSError:
        return None
    if not info.st_ino:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class DesktopRecoveryStore:
    def __init__(self, root: Path) -> None:
        self.install_root = root.resolve()
        self.root = self.install_root / "data" / "desktop_recovery"
        self.reset_trial = self.root.parent / "recovery-backups" / "awaiting-ready.json"
        self._written_tasks: tuple[tuple[int, ...], str] | None = None

    def request_clean_restart(self, reason: str) -> bool:
        """同一未恢复故障只消费一次清理。已落盘的请求可在中断后接着执行。"""
        if (self.root / "clean-restart.json").is_file():
            return True
        if self.reset_trial.exists():
            return False
        self.write("clean-restart.json", {"reason": reason, "id": uuid.uuid4().hex})
        return True

    def supervisor_control(self) -> dict[str, Any]:
        control = self.control()
        if control["phase"] == "recovering" and control.pop("manual_resume", False):
            # 人工决定与阶段一起发布；由监督器消费，避免轮询恰好落在两次写入之间。
            self.reset_trial.unlink(missing_ok=True)
            self.write("control.json", control)
        return control

    def read(self, name: str) -> dict[str, Any]:
        path = self.root / name
        try:
            # 只复用本进程刚刚成功提交、仍是同一版本的清单，避免任务收尾时
            # 在分身里再次打开文件。每次都重新解析和校验，不共享可变的任务对象。
            cached = self._written_tasks if name == "tasks.json" else None
            if cached and _file_version(path) == cached[0]:
                value = json.loads(cached[1])
            else:
                if cached:
                    self._written_tasks = None
                value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("version") != 1:
                raise ValueError("恢复记录版本不匹配")
            return value
        except (OSError, ValueError) as exc:
            raise RecoveryRecordError(f"恢复记录不可用: {name}") from exc

    def write(self, name: str, value: dict[str, Any]) -> None:
        from app.utils.io import replace_staged, stage_write

        destination = self.root / name
        payload = json.dumps({**value, "version": 1}, ensure_ascii=False)
        cached = self._written_tasks if name == "tasks.json" else None
        if cached and payload == cached[1] and _file_version(destination) == cached[0]:
            return
        temporary = stage_write(destination, payload.encode("utf-8"))
        try:
            # 取替换前的文件身份，不能把其他进程随后写入的版本误认为本次内容。
            version = _file_version(temporary) if name == "tasks.json" else None
            replace_staged(temporary, destination)
            if name == "tasks.json":
                self._written_tasks = (version, payload) if version else None
        except BaseException:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise

    def control(self) -> dict[str, Any]:
        value = self.read("control.json")
        if (
            value.get("phase")
            not in {"idle", "recovering", "resuming", "paused", "reboot"}
            or type(value.get("reboot_used")) is not bool
        ):
            raise RecoveryRecordError("防重复重启标记损坏")
        return value

    def initialize(self) -> dict[str, Any]:
        if not (self.root / "control.json").exists():
            # 有历史恢复资料却没有安全标记时，不能当作首次启动重置重启次数。
            if self.root.exists() and any(self.root.iterdir()):
                raise RecoveryRecordError("缺少防重复重启标记，请人工检查恢复目录")
            self.write("control.json", {"phase": "idle", "reboot_used": False})
        return self.control()

    def tasks(self) -> dict[str, dict[str, Any]]:
        value = self.read("tasks.json").get("tasks")
        if not isinstance(value, dict):
            raise RecoveryRecordError("恢复队列清单损坏")
        for key, entry in value.items():
            try:
                uuid.UUID(key)
                uuid.UUID(entry["id"])
                if entry["mode"] not in {"AutoProxy", "CycleRun"}:
                    raise ValueError("不可恢复的任务类型")
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise RecoveryRecordError("恢复队列身份损坏") from exc
        return value

    def save_position(self, task_id: str, script_id: str) -> None:
        task_id = str(uuid.UUID(task_id))
        script_id = str(uuid.UUID(script_id))
        name = f"position-{task_id}.json"
        try:
            old = self.read(name)
            if old.get("task_id") == task_id:
                backup = f"position-{task_id}.previous.json"
                if old.get("script_id") == script_id:
                    # 重入同一项时备份也应指向当前项，保证主文件损坏时不回退一项。
                    try:
                        if self.read(backup) == old:
                            return
                    except RecoveryRecordError:
                        pass
                    self.write(backup, old)
                    return
                self.write(backup, old)
        except RecoveryRecordError:
            pass
        self.write(name, {"task_id": task_id, "script_id": script_id})

    def position(self, task_id: str) -> str | None:
        task_id = str(uuid.UUID(task_id))
        for suffix in (".json", ".previous.json"):
            try:
                entry = self.read(f"position-{task_id}{suffix}")
                if entry.get("task_id") == task_id:
                    return str(uuid.UUID(entry["script_id"]))
            except (RecoveryRecordError, ValueError, KeyError, TypeError):
                continue
        # 用户明确选择：没有有效检查点时从该队列开头运行。
        return None
