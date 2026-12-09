"""朝レポートのテキスト生成。"""
from __future__ import annotations

from datetime import datetime, timedelta

from . import db
from .planner import DEFAULT_CAPACITY, Plan, TaskPlan, free_hours_from_events, plan as make_plan

ALERT_DAYS = 5  # 何日先までの過密を警告するか
PLAN_DAYS = 14  # 空き時間を最低何日分計算するか


def build_plan(now: datetime, capacity: float = DEFAULT_CAPACITY,
               path=None) -> tuple[Plan, dict]:
    """現在のDBから (Plan, 日別空き時間) を作る。"""
    today = now.date()
    tasks = db.list_tasks(path=path)
    last = max([t.deadline.date() for t in tasks] + [today + timedelta(days=PLAN_DAYS - 1)])
    free = free_hours_from_events(db.list_events(path), today, last, capacity)
    return make_plan(tasks, free, today, default_free=capacity), free


def start_today(plan: Plan, now: datetime) -> list[TaskPlan]:
    return [p for p in plan.task_plans if p.start_by <= now.date() and p.task.deadline >= now]


def due_within(plan: Plan, now: datetime, hours: int = 72) -> list[TaskPlan]:
    limit = now + timedelta(hours=hours)
    return sorted((p for p in plan.task_plans if now <= p.task.deadline <= limit),
                  key=lambda p: p.task.deadline)


def overdue(plan: Plan, now: datetime) -> list[TaskPlan]:
    return [p for p in plan.task_plans if p.task.deadline < now]


def upcoming_overload(plan: Plan, now: datetime, days: int = ALERT_DAYS):
    limit = now.date() + timedelta(days=days)
    return [o for o in plan.overload if now.date() <= o.day <= limit]


def _line(p: TaskPlan) -> str:
    text = f"- {p.task.label}（締切 {p.task.deadline:%m/%d %H:%M} / {p.task.effort_hours:g}h）"
    if p.shortfall:
        text += f" ※{p.shortfall:g}h不足"
    return text


def morning_report(plan: Plan, now: datetime) -> str:
    """plan は now.date() を today として作ったものを渡す。"""
    sections = [
        ("今日始めるもの", [_line(p) for p in start_today(plan, now)]),
        ("72時間以内の締切", [_line(p) for p in due_within(plan, now)]),
        (f"過密警告（{ALERT_DAYS}日以内）", [
            f"- {o.day:%m/%d}: 必要 {o.required:g}h / 空き {o.free:g}h（{o.shortage:g}h超過）"
            if o.shortage > 0 else f"- {o.day:%m/%d}: 締切時刻までに作業時間が足りません"
            for o in upcoming_overload(plan, now)
        ]),
        ("オファー返答期限", [
            f"- {p.task.company}: {p.task.deadline:%m/%d %H:%M}"
            f"（あと{(p.task.deadline.date() - now.date()).days}日）"
            for p in sorted(plan.task_plans, key=lambda p: p.task.deadline)
            if p.task.kind == "offer_reply" and p.task.deadline >= now
        ]),
    ]
    late = [_line(p) for p in overdue(plan, now)]
    if late:
        sections.insert(0, ("期限切れ（未完了）", late))

    out = [f"【逆算ボード 朝レポート】{now:%Y/%m/%d}"]
    for title, lines in sections:
        out += ["", f"■ {title}", *(lines or ["- なし"])]
    return "\n".join(out)
