"""逆算ボード Streamlit UI。起動: streamlit run app.py

streamlit は関数内で import する（未インストールでもこのファイルは import 可能）。
"""
from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from gyakusan import db, report  # noqa: E402
from gyakusan.extract import extract_candidate  # noqa: E402
from gyakusan.models import KIND_LABELS, KINDS, STATUSES, Task  # noqa: E402
from gyakusan.planner import DEFAULT_CAPACITY  # noqa: E402
from gyakusan.templates import effort_for  # noqa: E402

HEATMAP_DAYS = 14


def event_time(e) -> str:
    """予定の時間帯の表示。0時〜翌0時（Googleの終日予定など）は「終日」。"""
    if e["start"].time() == time.min and e["end"] - e["start"] == timedelta(days=1):
        return "終日"
    return f"{e['start']:%H:%M}-{e['end']:%H:%M}"


def show_dashboard(st, current, now):
    st.subheader("過密警告")
    warnings = report.upcoming_overload(current, now)
    for o in warnings:
        detail = f"（{o.shortage:g}h超過）" if o.shortage > 0 else "（締切時刻までに不足）"
        st.error(f"{o.day:%m/%d}: 必要 {o.required:g}h / 空き {o.free:g}h {detail}")
    if not warnings:
        st.success(f"{report.ALERT_DAYS}日以内の過密はありません")

    for title, items in (
        ("期限切れ（未完了）", report.overdue(current, now)),
        ("今日始めるもの", report.start_today(current, now)),
        ("72時間以内の締切", report.due_within(current, now)),
    ):
        if not items and title.startswith("期限切れ"):
            continue
        st.subheader(title)
        if items:
            st.table([{
                "タスク": p.task.label,
                "締切": f"{p.task.deadline:%m/%d %H:%M}",
                "着手日": f"{p.start_by:%m/%d}",
                "所要h": p.task.effort_hours,
                "不足h": p.shortfall,
            } for p in items])
        else:
            st.caption("なし")

    offers = [p.task for p in current.task_plans
              if p.task.kind == "offer_reply" and p.task.deadline >= now]
    if offers:
        st.subheader("オファー期限")
        for t in sorted(offers, key=lambda t: t.deadline):
            st.metric(t.company, f"あと{(t.deadline.date() - now.date()).days}日")

    with st.expander("朝レポート（テキスト）"):
        st.code(report.morning_report(current, now), language=None)


def show_inbox(st, today):
    st.caption("メール本文を貼り付けて抽出します。承認するまで計画には含まれません。")
    with st.form("extract", clear_on_submit=True):
        body = st.text_area("メール本文", height=160)
        url = st.text_input("元メールのURL（任意）")
        if st.form_submit_button("抽出"):
            found = extract_candidate(body, today=today)
            if found is None:
                st.warning("締切日が見つかりませんでした")
            else:
                added = db.import_task(Task(
                    found.company, found.kind, found.deadline,
                    effort_for(found.kind, db.get_templates()),
                    status="candidate", source_url=url.strip() or found.source_url))
                if added is None:
                    st.info("同じ締切が登録済みのため追加しませんでした")
                elif found.year_inferred:
                    st.warning(f"年は推定です: {found.deadline:%Y/%m/%d}。承認前に確認してください")

    candidates = db.list_tasks(("candidate",))
    regex_count = sum(t.origin == "regex" for t in candidates)
    st.caption(f"正規表現由来の承認待ち: {regex_count}件（LLM由来・手入力・出どころ不明は対象外。"
               "却下後はタスク一覧で状態を戻せます）")
    if st.button("正規表現由来の候補を一括却下", disabled=not regex_count):
        db.bulk_reject_by_origin("regex")
        st.rerun()
    unknown_count = sum(t.origin == "unknown" for t in candidates)
    st.caption(f"出どころ不明（v0.6より前に取り込んだ分）の承認待ち: {unknown_count}件。"
               "正規表現時代のノイズと初期のLLM候補が混ざっています。一括却下したあと、"
               "LLMで再同期すると本物の締切は（表記が同じものは重複扱いで戻りませんが）"
               "多くが再登録されます。戻したいものはタスク一覧で状態を戻せます。")
    if st.button("出どころ不明の候補を一括却下", disabled=not unknown_count):
        db.bulk_reject_by_origin("unknown")
        st.rerun()
    if not candidates:
        st.info("承認待ちの候補はありません")
    for t in candidates:
        with st.form(f"candidate-{t.id}"):
            st.markdown(f"**候補 #{t.id}**")
            old = db.find_conflicting_task(t.company, t.kind, t.deadline, exclude_id=t.id,
                                           source_url=t.source_url)
            if old:
                st.warning(f"締切変更の可能性: #{old.id} の締切は {old.deadline:%Y/%m/%d %H:%M}"
                           "（自動では上書きしません）")
            if t.source_url.startswith(("http://", "https://")):
                st.link_button("元リンクを開く", t.source_url)
            company = st.text_input("企業名", t.company)
            kind = st.selectbox("種別", KINDS, KINDS.index(t.kind), format_func=KIND_LABELS.get)
            day = st.date_input("締切日", t.deadline.date())
            at = st.time_input("締切時刻", t.deadline.time(), step=60)
            effort = st.number_input("所要時間h（0なら種別テンプレ）", 0.0, 100.0, 0.0, 0.5)
            left, right = st.columns(2)
            approve = left.form_submit_button("承認（修正を反映）", type="primary")
            reject = right.form_submit_button("却下")
        if approve and not company.strip():
            st.error("企業名を入力してください")
        elif approve:
            t.company, t.kind = company.strip(), kind
            t.deadline = datetime.combine(day, at)
            t.effort_hours = effort or effort_for(kind, db.get_templates())
            t.status = "todo"
            db.update_task(t)
            st.rerun()
        elif reject:
            t.status = "rejected"
            db.update_task(t)
            st.rerun()


def show_heatmap(st, current, free, today):
    import pandas as pd

    days = [today + timedelta(days=i) for i in range(HEATMAP_DAYS)]
    over = {o.day for o in current.overload}
    rows = []
    for d in days:
        need = current.daily_load.get(d, 0.0)
        state = "過密" if d in over else "満杯" if need and need >= free[d] else "余裕"
        rows.append({"日付": f"{d:%m/%d (%a)}", "空きh": free[d], "必要h": need, "状態": state})
    colors = {"過密": "#f4a6a6", "満杯": "#ffe3a3", "余裕": ""}

    def paint(row):
        color = colors[row["状態"]]
        return [f"background-color: {color}; color: black" if color else ""] * len(row)

    styled = pd.DataFrame(rows).style.apply(paint, axis=1).format({"空きh": "{:g}", "必要h": "{:g}"})
    st.dataframe(styled, hide_index=True)

    selected = st.selectbox("内訳を表示する日", days, format_func=lambda d: f"{d:%m/%d}")
    items = [f"{p.task.label}: {p.allocation[selected]:g}h"
             for p in current.task_plans if selected in p.allocation]
    items += [f"{p.task.label}: 不足 {p.shortfall:g}h" for p in current.task_plans
              if p.shortfall and max(p.task.deadline.date(), today) == selected]
    items += [f"予定: {e['title']} {event_time(e)}"
              for e in db.list_events() if e["start"].date() == selected]
    for item in items or ["予定・作業なし"]:
        st.text(item)


def show_tasks(st):
    tasks = db.list_tasks()
    st.subheader("タスク一覧")
    for t in tasks:
        info, control = st.columns([3, 1])
        info.text(f"{t.label}\n締切 {t.deadline:%Y/%m/%d %H:%M} / {t.effort_hours:g}h")
        # キーに現在値を含め、他のタブでの変更後に古い選択値で上書きしないようにする
        status = control.selectbox("状態", STATUSES, STATUSES.index(t.status),
                                   key=f"status-{t.id}-{t.status}", label_visibility="collapsed")
        if status != t.status:
            t.status = status
            db.update_task(t)
            st.rerun()

    with st.expander("タスクを手動追加"):
        with st.form("add-task", clear_on_submit=True):
            company = st.text_input("企業名")
            kind = st.selectbox("種別", KINDS, format_func=KIND_LABELS.get)
            day = st.date_input("締切日")
            at = st.time_input("締切時刻", time(23, 59), step=60)
            if st.form_submit_button("追加") and company.strip():
                db.add_task(Task(company.strip(), kind, datetime.combine(day, at),
                                 effort_for(kind, db.get_templates())))
                st.rerun()

    with st.expander("予定（シフト・授業）"):
        for e in db.list_events():
            info, control = st.columns([4, 1])
            info.text(f"{e['start']:%m/%d} {event_time(e)} {e['title']}")
            if e["source"] == "google":  # ここで消しても次の同期で戻るので削除ボタンを出さない
                control.caption("Google")
            elif control.button("削除", key=f"del-event-{e['id']}"):
                db.delete_event(e["id"])
                st.rerun()
        with st.form("add-event", clear_on_submit=True):
            title = st.text_input("予定名")
            day = st.date_input("日付")
            start = st.time_input("開始", time(18, 0))
            end = st.time_input("終了", time(21, 0))
            if st.form_submit_button("予定を追加"):
                if title.strip() and end > start:
                    db.add_event(title.strip(), datetime.combine(day, start),
                                 datetime.combine(day, end))
                    st.rerun()
                else:
                    st.error("予定名を入力し、終了は開始より後にしてください")

    with st.expander("所要時間テンプレ（新しいタスクに適用）"):
        with st.form("templates"):
            current = db.get_templates()
            values = {k: st.number_input(KIND_LABELS[k], 0.0, 100.0, float(effort_for(k, current)), 0.5)
                      for k in KINDS}
            if st.form_submit_button("保存"):
                for kind, hours in values.items():
                    db.set_template(kind, hours)
                st.success("保存しました")


def main():
    import streamlit as st

    st.set_page_config(page_title="逆算ボード")
    st.title("逆算ボード")
    db.init_db()

    if not db.list_tasks() and not db.list_events():
        st.info("データがありません")
        if st.button("サンプルデータを投入"):
            from sample_data import seed
            seed()
            st.rerun()

    today = st.sidebar.date_input("基準日", date.today())
    capacity = st.sidebar.number_input("1日の作業枠h（予定を引く前）", 0.0, 24.0, DEFAULT_CAPACITY, 0.5)
    # 基準日を変えた場合はその日の 07:00（朝レポート時刻）として扱う
    now = datetime.now() if today == date.today() else datetime.combine(today, time(7, 0))

    dashboard, inbox, heatmap, task_list = st.tabs(
        ["ダッシュボード", "受け箱", "負荷ヒートマップ", "タスク一覧"])
    # 書き込みのあるタブを先に実行し、表示タブに最新の内容を反映する
    with inbox:
        show_inbox(st, now.date())
    with task_list:
        show_tasks(st)
    current, free = report.build_plan(now, capacity)
    with dashboard:
        show_dashboard(st, current, now)
    with heatmap:
        show_heatmap(st, current, free, now.date())


if __name__ == "__main__":
    main()
