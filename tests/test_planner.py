from datetime import date, datetime

from gyakusan import db, report
from gyakusan.models import Task
from gyakusan.planner import free_hours_from_events, plan
from sample_data import seed

TODAY = date(2026, 12, 8)


def task(hours, day=13, kind="ES", **kw):
    kw.setdefault("deadline", datetime(2026, 12, day, 23, 59))
    return Task("A社", kind, effort_hours=hours, **kw)


def d(day):
    return date(2026, 12, day)


def test_start_by_is_counted_back_from_deadline():
    result = plan([task(3)], {d(11): 1, d(12): 1, d(13): 1}, TODAY)
    assert result.task_plans[0].start_by == d(11)
    assert result.daily_load == {d(11): 1, d(12): 1, d(13): 1}
    assert result.overload == []


def test_tasks_share_free_hours():
    result = plan([task(2), task(2)], {d(11): 2, d(13): 2}, TODAY)
    assert sorted(p.start_by for p in result.task_plans) == [d(11), d(13)]
    assert result.overload == []


def test_earlier_deadline_keeps_its_slot():
    result = plan([task(2, day=10), task(2, day=12)], {d(10): 2, d(12): 2}, TODAY)
    assert not result.overload
    assert [p.start_by for p in result.task_plans] == [d(10), d(12)]


def test_larger_task_starts_earlier_for_same_deadline():
    result = plan([task(1), task(3)], {d(10): 3, d(13): 1}, TODAY)
    assert [(p.task.effort_hours, p.start_by) for p in result.task_plans] == [(3, d(10)), (1, d(13))]


def test_overload_detected_when_free_time_is_short():
    tasks = [task(3), task(3), task(1.5, kind="aptitude"), task(1, kind="ws_prep")]
    result = plan(tasks, {d(10): 1, d(11): 1, d(12): 1}, TODAY)
    assert sum(p.shortfall for p in result.task_plans) == 5.5
    assert [(o.day, o.required, o.free) for o in result.overload] == [(d(13), 5.5, 0)]
    assert sum(result.daily_load.values()) == 8.5


def test_deadline_time_limits_the_deadline_day():
    early = task(2, deadline=datetime(2026, 12, 9, 0, 0))
    result = plan([early], {d(8): 0, d(9): 8}, TODAY)
    assert result.task_plans[0].shortfall == 2
    assert [o.day for o in result.overload] == [d(9)]


def test_overdue_and_inactive_tasks():
    result = plan([task(1, day=7), task(5, status="done"), task(5, status="candidate")],
                  {}, TODAY, default_free=8)
    assert len(result.task_plans) == 1
    assert result.task_plans[0].shortfall == 1
    assert result.overload[0].day == TODAY


def test_free_hours_merges_overlaps_and_splits_midnight():
    def at(day, hour):
        return datetime(2026, 12, day, hour)

    events = [{"start": at(10, 10), "end": at(10, 14)},
              {"start": at(10, 12), "end": at(10, 15)},
              {"start": at(10, 23), "end": at(11, 2)}]
    assert free_hours_from_events(events, d(10), d(11), 8) == {d(10): 2, d(11): 6}


def test_sample_data_warns_five_days_ahead(tmp_path):
    path = tmp_path / "test.db"
    assert seed(path) is True
    assert seed(path) is False
    free = free_hours_from_events(db.list_events(path), TODAY, d(13))
    assert [free[d(n)] for n in (10, 11, 12)] == [1, 1, 1]
    result = plan(db.list_tasks(path=path), free, TODAY)
    assert [o.day for o in result.overload] == [d(13)]
    text = report.morning_report(result, datetime(2026, 12, 8, 7))
    assert "12/13: 必要" in text
    assert "今日始めるもの\n- " in text


def test_db_crud(tmp_path):
    path = tmp_path / "test.db"
    db.init_db(path)
    item = task(3)
    db.add_task(item, path)
    item.status = "done"
    db.update_task(item, path)
    assert db.get_task(item.id, path) == item
    db.set_template("ES", 4, path)
    db.init_db(path)  # 再初期化で上書きしない
    assert db.get_templates(path)["ES"] == 4
    db.delete_task(item.id, path)
    assert db.list_tasks(path=path) == []
