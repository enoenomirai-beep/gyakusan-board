"""逆算ロジック。I/Oも現在時刻の参照もしない純粋関数だけを置く。

方針: 締切が遅いタスクから順に、締切日から今日へ向かって空き時間を埋める。
結果の最初の割当日が「遅くともこの日に着手」(start_by) になる。
空きに入りきらない時間は締切日に積み、その日を overload（過密）とする。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Iterable, Mapping

from .models import ACTIVE_STATUSES, Task

EPS = 1e-9
DEFAULT_CAPACITY = 8.0  # 予定がない日に就活作業へ使える時間


@dataclass
class TaskPlan:
    task: Task
    start_by: date
    allocation: dict[date, float]  # 空き時間内に割り当てられた分
    shortfall: float = 0.0         # 空き時間に入らなかった分


@dataclass
class Overload:
    day: date
    required: float
    free: float

    @property
    def shortage(self) -> float:
        return self.required - self.free


@dataclass
class Plan:
    task_plans: list[TaskPlan] = field(default_factory=list)
    daily_load: dict[date, float] = field(default_factory=dict)
    overload: list[Overload] = field(default_factory=list)


def plan(tasks: Iterable[Task], free_hours: Mapping[date, float], today: date,
         default_free: float = 0.0) -> Plan:
    """todo/doing のタスクを逆算する。free_hours にない日は default_free 時間。

    締切日に使える時間は締切時刻（0時からの時間数）を超えない。
    締切日が today より前のタスクは全量を不足として today に積む。
    """
    active = [t for t in tasks if t.status in ACTIVE_STATUSES]
    remaining_free: dict[date, float] = {}
    load: dict[date, float] = {}
    plans: list[TaskPlan] = []

    def capacity(day: date) -> float:
        return max(0.0, free_hours.get(day, default_free))

    # 同じ締切では小さいタスクから後ろの枠に置き、大きいタスクほど早く着手させる
    for task in sorted(active, key=lambda t: (-t.deadline.timestamp(), t.effort_hours)):
        need = task.effort_hours
        allocation: dict[date, float] = {}
        due = task.deadline.date()
        day = due
        while day >= today and need > EPS:
            available = remaining_free.setdefault(day, capacity(day))
            if day == due:
                available = min(available, task.deadline.hour + task.deadline.minute / 60)
            used = min(need, available)
            if used > EPS:
                allocation[day] = used
                remaining_free[day] -= used
                load[day] = load.get(day, 0.0) + used
                need -= used
            day -= timedelta(days=1)

        shortfall = need if need > EPS else 0.0
        if shortfall:
            stack_day = max(due, today)
            load[stack_day] = load.get(stack_day, 0.0) + shortfall
            start_by = today
        else:
            start_by = min(allocation, default=max(due, today))
        plans.append(TaskPlan(task, start_by, dict(sorted(allocation.items())), shortfall))

    plans.sort(key=lambda p: (p.start_by, p.task.deadline))
    # 締切時刻の制約で入らない場合は required <= free でも過密にする
    short_days = {max(p.task.deadline.date(), today) for p in plans if p.shortfall}
    overload = [
        Overload(day, required, capacity(day))
        for day, required in sorted(load.items())
        if required > capacity(day) + EPS or day in short_days
    ]
    return Plan(plans, dict(sorted(load.items())), overload)


def free_hours_from_events(events: Iterable[Mapping], start: date, end: date,
                           capacity: float = DEFAULT_CAPACITY) -> dict[date, float]:
    """start〜end（両端含む）の各日の空き = capacity - 予定の合計時間（重複は1回、下限0）。"""
    events = list(events)
    result: dict[date, float] = {}
    day = start
    while day <= end:
        day_start = datetime.combine(day, time.min)
        day_end = day_start + timedelta(days=1)
        spans = sorted(
            (max(e["start"], day_start), min(e["end"], day_end))
            for e in events
            if e["start"] < day_end and e["end"] > day_start
        )
        busy = timedelta()
        covered_until = day_start
        for span_start, span_end in spans:
            if span_end > covered_until:
                busy += span_end - max(span_start, covered_until)
                covered_until = span_end
        result[day] = max(0.0, capacity - busy.total_seconds() / 3600)
        day += timedelta(days=1)
    return result
