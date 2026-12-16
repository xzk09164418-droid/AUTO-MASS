"""通用脚本的历史正文可提前暂存，结果在原有统计阶段才对查询可见。"""

import asyncio
import json
import os
import threading
from contextlib import suppress
from pathlib import Path

from app.utils.io import atomic_write, finish_write, replace_staged, stage_write

_publish_lock = threading.Lock()


def _encode(text: str) -> bytes:
    # 保留旧版 Path.write_text 的换行和编码。
    return text.replace("\n", os.linesep).encode("utf-8")


class GeneralLogBody:
    def __init__(self, path: Path, lines: list[str]) -> None:
        self.path = path.with_suffix(".log")
        self.lines = tuple(lines)
        self.temporary: Path | None = None
        self.writing = asyncio.create_task(finish_write(self._stage))

    def _stage(self) -> None:
        """与进程清理重叠；提前写入失败时，收尾仍按原路径重试。"""
        with suppress(OSError, UnicodeError):
            self.temporary = stage_write(self.path, _encode("".join(self.lines)))

    def discard(self) -> None:
        if self.temporary is not None:
            with suppress(OSError):
                self.temporary.unlink(missing_ok=True)
            self.temporary = None


def publish_general_log(
    path: Path,
    lines: tuple[str, ...],
    result: dict[str, str],
    prepared: GeneralLogBody | None,
) -> None:
    log = path.with_suffix(".log")
    summary = _encode(json.dumps(result, ensure_ascii=False, indent=4))
    statistics = path.with_suffix(".json")
    # 并发任务可能使用相同的用户、名称和秒级时间戳。避免两次提交交叉配对。
    with _publish_lock:
        # 先备好统计，避免磁盘写满后只更新了正文。历史查询按 JSON 索引，
        # 因此最后再发布统计文件。
        pending = stage_write(statistics, summary)
        try:
            if (
                prepared is not None
                and prepared.path == log
                and prepared.lines == lines
                and prepared.temporary is not None
                and prepared.temporary.is_file()
            ):
                replace_staged(prepared.temporary, log)
                prepared.temporary = None
            else:
                atomic_write(log, _encode("".join(lines)), skip_unchanged=True)
            replace_staged(pending, statistics)
        except BaseException:
            with suppress(OSError):
                pending.unlink(missing_ok=True)
            raise
