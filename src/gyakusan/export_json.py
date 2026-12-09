"""PC版 → スマホ版スペースへのデータ書き出し。

SQLiteの内容を、スマホ版スペースの一括インポートと同じ形式のJSONにする。
使い方:
    python -m gyakusan.export_json --out gyakusan_export.json
    python -m gyakusan.export_json --days 14   # 空き時間を何日分出すか
"""
from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

from .db import db_path, get_templates, list_events, list_tasks
from .planner import free_hours_from_events

# 承認待ち・却下はスマホへ送らない（確定した計画対象と完了だけ送る）
EXPORT_STATUSES = ("todo", "doing", "done")


def build_export(path=None, today: date | None = None, days: int = 14) -> dict:
    today = today or date.today()
    tasks = []
    for t in list_tasks(statuses=EXPORT_STATUSES, path=path):
        item = {
            "company": t.company,
            "kind": t.kind,
            "deadline": t.deadline.strftime("%Y-%m-%dT%H:%M"),
            "effortHours": t.effort_hours,
            "status": t.status,
        }
        if t.source_url:
            item["url"] = t.source_url
        tasks.append(item)

    end = today + timedelta(days=days - 1)
    free = free_hours_from_events(list_events(path=path), today, end)
    day_free = [
        {"date": d.isoformat(), "freeHours": free[d]}
        for d in sorted(free)
    ]

    return {
        "format": "gyakusan-export-v1",
        "exported_from": "pc",
        "tasks": tasks,
        "day_free": day_free,
        "templates": get_templates(path=path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="逆算ボードのデータをJSONに書き出す")
    parser.add_argument("--out", help="出力先ファイル（省略時は標準出力）")
    parser.add_argument("--db", help="DBファイルのパス（省略時は既定）")
    parser.add_argument("--days", type=int, default=14, help="空き時間を何日分出すか")
    args = parser.parse_args(argv)

    data = build_export(path=args.db or db_path(), days=args.days)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"書き出しました: {args.out}（タスク {len(data['tasks'])}件 / 空き時間 {len(data['day_free'])}日分）")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
