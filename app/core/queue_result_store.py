"""按运行 ID 保存最近 200 次队列的逐项结束快照，不存日志。"""

import sqlite3
from contextlib import closing
from pathlib import Path

from app.models.schema import TaskStatusOut

_PATH = Path("data/queue-results.sqlite3")
_CREATE_TABLE = "CREATE TABLE IF NOT EXISTS results (id TEXT UNIQUE, payload TEXT NOT NULL)"


def prepare_queue_result() -> sqlite3.Connection | None:
    """只预开本次队列的连接，不在运行期间持有事务或发布结果。"""
    try:
        # 连接由准备线程独占，完成后才交给保存线程，两个线程不会并发使用。
        db = sqlite3.connect(_PATH, check_same_thread=False)
    except (OSError, sqlite3.Error):
        return None
    try:
        db.execute(_CREATE_TABLE)
    except (OSError, sqlite3.Error):
        db.close()
        return None
    return db


def save_queue_result(
    result: TaskStatusOut, connection: sqlite3.Connection | None = None
) -> None:
    with closing(connection if connection is not None else sqlite3.connect(_PATH)) as db, db:
        payload = result.model_dump_json(exclude={"detail", "error"})
        if connection is None:
            db.execute(_CREATE_TABLE)
        db.execute("INSERT OR REPLACE INTO results VALUES (?, ?)", (result.taskId, payload))
        db.execute("DELETE FROM results WHERE rowid IN "
                   "(SELECT rowid FROM results ORDER BY rowid DESC LIMIT -1 OFFSET 200)")


def read_queue_result(task_id: str) -> TaskStatusOut | None:
    if not _PATH.is_file():
        return None
    with closing(sqlite3.connect(_PATH.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        # 第一条队列刚开始时，数据库文件可能已创建，表还未就绪。
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='results'"
        ).fetchone():
            return None
        row = db.execute("SELECT payload FROM results WHERE id = ?", (task_id,)).fetchone()
    return TaskStatusOut.model_validate_json(row[0]) if row else None
