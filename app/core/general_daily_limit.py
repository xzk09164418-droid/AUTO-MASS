"""在运行前持久占用通用托管的每日次数，同一账号并发调度也只占一次名额。"""

import sqlite3
from contextlib import closing
from pathlib import Path


def reserve_daily_start(
    database: Path, script_id: str, user_id: str, day: str, limit: int
) -> bool:
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS general_daily_starts ("
            "script_id TEXT, user_id TEXT, day TEXT, starts INTEGER NOT NULL, "
            "PRIMARY KEY (script_id, user_id, day))"
        )
        db.execute(
            "DELETE FROM general_daily_starts WHERE day < date(?, '-7 days')", (day,)
        )
        result = db.execute(
            "INSERT INTO general_daily_starts (script_id, user_id, day, starts) "
            "VALUES (?, ?, ?, 1) ON CONFLICT(script_id, user_id, day) "
            "DO UPDATE SET starts = starts + 1 WHERE starts < ?",
            (script_id, user_id, day, limit),
        )
        return result.rowcount == 1
