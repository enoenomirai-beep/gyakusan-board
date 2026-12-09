"""SQLiteの初期化とCRUD。日時はタイムゾーンなしのローカル時刻をISO形式で保存。"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from .extract import UNKNOWN_COMPANY, dedupe_key, normalize_company
from .models import ORIGINS, Task
from .templates import DEFAULT_TEMPLATES

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "gyakusan.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    kind TEXT NOT NULL,
    deadline TEXT NOT NULL,
    effort_hours REAL NOT NULL CHECK (effort_hours >= 0),
    status TEXT NOT NULL DEFAULT 'todo',
    source_url TEXT NOT NULL DEFAULT '',
    dedupe_key TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'unknown'
);
CREATE TABLE IF NOT EXISTS templates (
    kind TEXT PRIMARY KEY,
    effort_hours REAL NOT NULL CHECK (effort_hours >= 0)
);
CREATE TABLE IF NOT EXISTS calendar_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    external_id TEXT NOT NULL DEFAULT ''
);
"""

TASK_FIELDS = ("company", "kind", "deadline", "effort_hours", "status", "source_url", "origin")


def db_path() -> Path:
    return Path(os.environ.get("GYAKUSAN_DB") or DEFAULT_DB_PATH)


@contextmanager
def connect(path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """コミット（例外時はロールバック）して必ず閉じる接続。"""
    conn = sqlite3.connect(path or db_path())
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db(path: str | Path | None = None) -> None:
    Path(path or db_path()).parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.executemany(
            "INSERT OR IGNORE INTO templates (kind, effort_hours) VALUES (?, ?)",
            DEFAULT_TEMPLATES.items(),
        )


def _migrate(conn: sqlite3.Connection) -> None:
    """古いDBに足りない列を足す。既存の行と値は変えない。

    v0.5より前の予定は手入力なので source='manual' になる。

    dedupe_key は「取り込み時点の」キー。受け箱で内容を修正しても書き換えず、
    同じメールが再び候補にならないようにする。
    """
    event_columns = {r["name"] for r in conn.execute("PRAGMA table_info(calendar_events)")}
    for name, default in (("source", "manual"), ("external_id", "")):
        if name not in event_columns:
            conn.execute(f"ALTER TABLE calendar_events ADD COLUMN {name} "
                         f"TEXT NOT NULL DEFAULT '{default}'")
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "origin" not in columns:  # 既存の行は出どころが分からないので unknown
        conn.execute("ALTER TABLE tasks ADD COLUMN origin TEXT NOT NULL DEFAULT 'unknown'")
    if "dedupe_key" not in columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN dedupe_key TEXT NOT NULL DEFAULT ''")
    for row in conn.execute("SELECT * FROM tasks WHERE dedupe_key = ''").fetchall():
        conn.execute("UPDATE tasks SET dedupe_key = ? WHERE id = ?",
                     (_key(_to_task(row)), row["id"]))


def _key(task: Task) -> str:
    return dedupe_key(task.company, task.kind, task.deadline, task.source_url)


def _row_values(task: Task) -> tuple:
    return (task.company, task.kind, task.deadline.isoformat(timespec="minutes"),
            task.effort_hours, task.status, task.source_url, task.origin)


def _to_task(row: sqlite3.Row) -> Task:
    data = dict(row)
    data.pop("dedupe_key", None)  # 内部用。Taskには持たせない
    data["deadline"] = datetime.fromisoformat(data["deadline"])
    return Task(**data)


def _insert(conn: sqlite3.Connection, task: Task) -> int:
    cur = conn.execute(
        f"INSERT INTO tasks ({', '.join(TASK_FIELDS)}, dedupe_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (*_row_values(task), _key(task)),
    )
    task.id = cur.lastrowid
    return task.id


def add_task(task: Task, path=None) -> int:
    """重複を調べずに追加する（手動登録用）。"""
    with connect(path) as conn:
        return _insert(conn, task)


def import_task(task: Task, path=None) -> int | None:
    """取り込み用の追加。重複していれば何もせず None を返す。

    取り込み時のキーと現在の内容の両方を見る（却下・完了済みも重複扱い）。
    例外として、承認待ちの regex 候補と同じ締切をLLMも抽出した場合は origin を llm にする
    （正規表現由来の一括却下に巻き込まないため）。
    """
    key = _key(task)
    with connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")  # 確認と追加の間に他の書き込みを入れない
        same = [row for row in conn.execute("SELECT * FROM tasks")
                if row["dedupe_key"] == key or _key(_to_task(row)) == key]
        if not same:
            return _insert(conn, task)
        if task.origin == "llm":
            conn.executemany(
                "UPDATE tasks SET origin = 'llm' "
                "WHERE id = ? AND origin = 'regex' AND status = 'candidate'",
                [(row["id"],) for row in same])
        return None


def find_conflicting_task(company: str, kind: str, deadline: datetime, path=None,
                          exclude_id: int | None = None,
                          source_url: str = "") -> Task | None:
    """企業名×種別が同じで締切だけ違う既存タスク（締切変更の可能性）を返す。

    却下済みと企業名不明は対象外。複数あれば 進行中 > 承認待ち > 完了 の順、次に新しいもの。
    比較は分単位。何も書き換えない。
    source_url がGmailのメールなら、同じメール由来のタスク（段階的な締切）は対象外。
    """
    name = normalize_company(company)
    if name == normalize_company(UNKNOWN_COMPANY):
        return None
    minute = deadline.replace(second=0, microsecond=0)
    rank = {"todo": 0, "doing": 0, "candidate": 1, "done": 2}
    same_mail = source_url if source_url.startswith("https://mail.google.com/") else None
    matches = [t for t in list_tasks(tuple(rank), path)
               if t.source_url != same_mail
               and t.id != exclude_id and t.kind == kind
               and normalize_company(t.company) == name and t.deadline != minute]
    return min(matches, key=lambda t: (rank[t.status], -t.id), default=None)


def get_task(task_id: int, path=None) -> Task | None:
    with connect(path) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _to_task(row) if row else None


def list_tasks(statuses: tuple[str, ...] | None = None, path=None) -> list[Task]:
    sql, params = "SELECT * FROM tasks", ()
    if statuses:
        sql += f" WHERE status IN ({', '.join('?' * len(statuses))})"
        params = tuple(statuses)
    with connect(path) as conn:
        rows = conn.execute(sql + " ORDER BY deadline, id", params).fetchall()
    return [_to_task(r) for r in rows]


def update_task(task: Task, path=None) -> None:
    if task.id is None:
        raise ValueError("task.id is required")
    task.__post_init__()  # 変更後の値も検証
    assignments = ", ".join(f"{f} = ?" for f in TASK_FIELDS)
    with connect(path) as conn:
        conn.execute(f"UPDATE tasks SET {assignments} WHERE id = ?",
                     (*_row_values(task), task.id))


def bulk_reject_by_origin(origin: str, path=None) -> int:
    """指定した出どころの承認待ち（candidate）だけを rejected にして、件数を返す。"""
    if origin not in ORIGINS:
        raise ValueError(f"unknown origin: {origin}")
    with connect(path) as conn:
        return conn.execute(
            "UPDATE tasks SET status = 'rejected' WHERE origin = ? AND status = 'candidate'",
            (origin,)).rowcount


def delete_task(task_id: int, path=None) -> None:
    with connect(path) as conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))


def get_templates(path=None) -> dict[str, float]:
    with connect(path) as conn:
        rows = conn.execute("SELECT kind, effort_hours FROM templates").fetchall()
    return {r["kind"]: r["effort_hours"] for r in rows}


def set_template(kind: str, effort_hours: float, path=None) -> None:
    with connect(path) as conn:
        conn.execute(
            "INSERT INTO templates (kind, effort_hours) VALUES (?, ?) "
            "ON CONFLICT(kind) DO UPDATE SET effort_hours = excluded.effort_hours",
            (kind, effort_hours),
        )


def add_event(title: str, start: datetime, end: datetime, path=None) -> int:
    if end <= start:
        raise ValueError("end must be after start")
    with connect(path) as conn:
        cur = conn.execute(
            "INSERT INTO calendar_events (title, start, end) VALUES (?, ?, ?)",
            (title, start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes")),
        )
        return cur.lastrowid


def replace_google_events(events: list[dict], path=None) -> int:
    """source='google' の予定を events に入れ替え、消した件数を返す。手入力は残す。

    events の各要素は title / start / end / external_id を持つ。1トランザクションで行う。
    """
    rows = [(e["title"], e["start"].isoformat(timespec="minutes"),
             e["end"].isoformat(timespec="minutes"), e["external_id"]) for e in events]
    with connect(path) as conn:
        removed = conn.execute("DELETE FROM calendar_events WHERE source = 'google'").rowcount
        conn.executemany(
            "INSERT INTO calendar_events (title, start, end, source, external_id) "
            "VALUES (?, ?, ?, 'google', ?)", rows)
    return removed


def list_events(path=None) -> list[dict]:
    with connect(path) as conn:
        rows = conn.execute("SELECT * FROM calendar_events ORDER BY start, id").fetchall()
    return [{**dict(r), "start": datetime.fromisoformat(r["start"]),
             "end": datetime.fromisoformat(r["end"])} for r in rows]


def delete_event(event_id: int, path=None) -> None:
    with connect(path) as conn:
        conn.execute("DELETE FROM calendar_events WHERE id = ?", (event_id,))
