from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

KINDS = ("ES", "aptitude", "ws_prep", "offer_reply", "interview", "other")
KIND_LABELS = {
    "ES": "ES",
    "aptitude": "適性検査",
    "ws_prep": "WS準備",
    "offer_reply": "オファー返答",
    "interview": "面接準備",
    "other": "その他",
}

# candidate: 受け箱で承認待ち / todo, doing: 計画対象 / done, rejected: 対象外
STATUSES = ("candidate", "todo", "doing", "done", "rejected")
ACTIVE_STATUSES = ("todo", "doing")

# 候補の出どころ。llm / regex: Gmail取り込み / manual: 手入力・貼り付け / unknown: v0.6より前の行
ORIGINS = ("llm", "regex", "manual", "unknown")


@dataclass
class Task:
    company: str
    kind: str
    deadline: datetime
    effort_hours: float
    status: str = "todo"
    source_url: str = ""
    id: int | None = None
    origin: str = "manual"

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown kind: {self.kind}")
        if self.status not in STATUSES:
            raise ValueError(f"unknown status: {self.status}")
        if self.origin not in ORIGINS:
            raise ValueError(f"unknown origin: {self.origin}")
        if self.effort_hours < 0:
            raise ValueError("effort_hours must be >= 0")

    @property
    def label(self) -> str:
        return f"{self.company} {KIND_LABELS[self.kind]}"
