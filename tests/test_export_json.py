import sys
from datetime import date, datetime
sys.path.insert(0, "src")
from gyakusan.db import add_task, init_db
from gyakusan.export_json import build_export
from gyakusan.models import Task

def test_export_shape(tmp_path):
    db = tmp_path / "t.db"
    init_db(db)
    add_task(Task("A社", "ES", datetime(2026, 12, 13, 23, 59), 3.0, status="todo"), path=db)
    add_task(Task("B社", "ES", datetime(2026, 12, 13, 23, 59), 3.0, status="candidate"), path=db)
    data = build_export(path=db, today=date(2026, 12, 8), days=7)
    assert data["format"] == "gyakusan-export-v1"
    # candidate は送らない
    assert [t["company"] for t in data["tasks"]] == ["A社"]
    assert data["tasks"][0]["deadline"] == "2026-12-13T23:59"
    assert data["tasks"][0]["effortHours"] == 3.0
    assert len(data["day_free"]) == 7
    assert "ES" in data["templates"]
