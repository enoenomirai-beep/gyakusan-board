"""種別ごとの標準所要時間（時間）。DBのtemplatesテーブルの初期値。"""

DEFAULT_TEMPLATES: dict[str, float] = {
    "ES": 3.0,
    "aptitude": 1.5,
    "ws_prep": 1.0,
    "offer_reply": 0.5,
    "interview": 2.0,
    "other": 1.0,
}


def effort_for(kind: str, overrides: dict[str, float] | None = None) -> float:
    table = {**DEFAULT_TEMPLATES, **(overrides or {})}
    return table.get(kind, table["other"])
