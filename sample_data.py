"""サンプル投入: 12/13に4件集中する例。使い方: python -m sample_data"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from gyakusan import db  # noqa: E402
from gyakusan.models import Task  # noqa: E402
from gyakusan.templates import effort_for  # noqa: E402

TASKS = [("サンプル商事株式会社", "ES"), ("株式会社テックサンプル", "ES"),
         ("サンプル銀行株式会社", "aptitude"), ("株式会社ミライ企画", "ws_prep")]

# (日, 予定名, 開始時, 終了時)。1日の作業枠8hから引くと 12/10-12 は各1h。
# 12/8, 9, 13 の予定はデモ用の仮定。
EVENTS = [
    (8, "授業", 9, 16),
    (9, "授業", 9, 12), (9, "塾シフト", 17, 21),  # 空き1h
    (10, "蕎麦屋シフト", 11, 15), (10, "塾シフト", 18, 21),
    (11, "蕎麦屋シフト", 11, 15), (11, "塾シフト", 18, 21),
    (12, "蕎麦屋シフト", 11, 15), (12, "塾シフト", 18, 21),
    (13, "蕎麦屋シフト", 10, 16),
]


def seed(path=None) -> bool:
    """タスクも予定も空のときだけ投入する。投入したら True。"""
    db.init_db(path)
    if db.list_tasks(path=path) or db.list_events(path=path):
        return False
    templates = db.get_templates(path)
    for company, kind in TASKS:
        db.add_task(Task(company, kind, datetime(2026, 12, 13, 23, 59),
                         effort_for(kind, templates)), path)
    for day, title, start, end in EVENTS:
        db.add_event(title, datetime(2026, 12, day, start), datetime(2026, 12, day, end), path)
    return True


if __name__ == "__main__":
    if seed():
        print(f"サンプルデータを投入しました: {db.db_path()}")
    else:
        print(f"既にデータがあるため何もしませんでした: {db.db_path()}")
