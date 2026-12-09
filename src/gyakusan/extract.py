"""メール本文から締切と企業名の候補を取り出す一次フィルタと、LLM差し替え口。"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable, Protocol

from .models import KINDS

# NFKC正規化後の文字列に適用する
DATE_RE = re.compile(
    r"(?<!\d)(?:"
    r"(?P<y>20\d{2})\s*(?:年\s*(?P<m1>\d{1,2})\s*月\s*(?P<d1>\d{1,2})\s*日"
    r"|(?P<sep>[/\-.])(?P<m2>\d{1,2})(?P=sep)(?P<d2>\d{1,2})(?!\d))"
    # 年なし: 「12月13日」「12/13」（- や . 区切りは範囲や版番号と紛らわしいので対象外）
    r"|(?P<m3>\d{1,2})\s*月\s*(?P<d3>\d{1,2})\s*日"
    r"|(?P<m4>\d{1,2})/(?P<d4>\d{1,2})(?![\d/]|\.\d))"
    r"(?:\s*\([月火水木金土日](?:・祝)?\))?"
    r"(?:\s*(?P<ampm>午前|午後|正午)?\s*(?P<h>\d{1,2})\s*(?::|時)\s*(?P<min>\d{2}|\d(?=分))?分?)?"
    r"(?:\s*(?P<noon>正午))?"
)
DEADLINE_WORDS = re.compile(r"締切|締め切り|〆切|期限|まで|期日|必着")
# 年なし日付の直前がこれなら、解釈できない年表記（1999年、令和8年など）の一部とみなす
_OTHER_YEAR_RE = re.compile(r"\d\s*年度?\s*の?\s*$")
UNKNOWN_COMPANY = "（企業名不明）"

_NAME = r"[A-Za-z0-9ァ-ヶー一-龠々&・.\-]+"
COMPANY_RE = re.compile(
    rf"(?:株式会社|合同会社|\(株\))[ \t]*{_NAME}|{_NAME}[ \t]*(?:株式会社|合同会社|\(株\))"
)
PLATFORM_NAMES = ("マイナビ", "リクナビ", "OfferBox", "i-plug")

KIND_PATTERNS = (  # 上から順に優先
    ("offer_reply", r"オファー"),
    ("aptitude", r"適性検査|適性テスト|Webテスト|WEBテスト|SPI|玉手箱"),
    ("ws_prep", r"ワークショップ|(?<![A-Za-z])WS(?![A-Za-z])|事前課題"),
    ("ES", r"エントリーシート|(?<![A-Za-z])ES(?![A-Za-z])"),
    ("interview", r"面接|面談"),
)
URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")


@dataclass
class DeadlineMatch:
    deadline: datetime
    matched_text: str
    has_keyword: bool  # 締切らしい語が近くにあるか
    year_inferred: bool = False  # 本文に年がなく、基準日から推定した


@dataclass
class Candidate:
    company: str
    kind: str
    deadline: datetime
    source_url: str = ""
    year_inferred: bool = False
    confidence: float | None = None  # LLM抽出のときだけ入る
    reason: str = ""
    origin: str = "regex"  # 取り込み時に gmail_sync がLLM由来を "llm" にする


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _infer_year(month: int, day: int, hour: int, minute: int,
                today: date) -> datetime | None:
    """基準日以降になる年を当てる（当年、過去なら翌年）。どちらも存在しない日付なら None。"""
    for year in (today.year, today.year + 1):
        try:
            deadline = datetime(year, month, day, hour, minute)
        except ValueError:
            continue
        if deadline.date() >= today:
            return deadline
    return None


def extract_deadlines(text: str, today: date | None = None) -> list[DeadlineMatch]:
    """日付を全部拾い、締切語が近いもの優先・日時の早い順で返す。

    時刻がなければ 23:59。24:00 は同日 23:59 扱い。存在しない日時は捨てる。
    年のない日付（12月13日、12/13）は基準日 today を渡したときだけ対象にし、
    year_inferred=True を立てる。today と同じ日は当年扱い。
    """
    if isinstance(today, datetime):
        today = today.date()
    text = _normalize(text)
    urls = [u.span() for u in URL_RE.finditer(text)]
    found: list[DeadlineMatch] = []
    for m in DATE_RE.finditer(text):
        inferred = m["y"] is None
        if inferred:
            if today is None or any(a <= m.start() < b for a, b in urls):
                continue
            prefix = text[max(0, m.start() - 8):m.start()]
            if _OTHER_YEAR_RE.search(prefix) or (m["m4"] and prefix.endswith(("/", ".", "_", "="))):
                continue
        hour, minute = 23, 59
        if m["noon"] or m["ampm"] == "正午":
            hour, minute = 12, 0
        elif m["h"] is not None:
            hour, minute = int(m["h"]), int(m["min"] or 0)
            if m["ampm"] == "午後" and hour < 12:
                hour += 12
            if hour == 24 and minute == 0:
                hour, minute = 23, 59
        month = int(m["m1"] or m["m2"] or m["m3"] or m["m4"])
        day = int(m["d1"] or m["d2"] or m["d3"] or m["d4"])
        try:
            if inferred:
                deadline = _infer_year(month, day, hour, minute, today)
            else:
                deadline = datetime(int(m["y"]), month, day, hour, minute)
        except ValueError:
            continue
        if deadline is None:
            continue

        # 同じ行の前後と、直前の行（「【提出締切】」見出し）を見る
        line_start = text.rfind("\n", 0, m.start()) + 1
        line_end = text.find("\n", m.end())
        line_end = len(text) if line_end < 0 else line_end
        previous = text[:line_start].rstrip().rsplit("\n", 1)[-1]
        before = text[max(line_start, m.start() - 30):m.start()]
        after = text[m.end():min(line_end, m.end() + 15)]
        has_keyword = bool(
            DEADLINE_WORDS.search(before) or DEADLINE_WORDS.search(after)
            or (not before.strip(" ・:【】■◆") and len(previous) <= 20
                and DEADLINE_WORDS.search(previous))
        )
        found.append(DeadlineMatch(deadline, m.group().strip(), has_keyword, inferred))
    return sorted(found, key=lambda d: (not d.has_keyword, d.deadline))


def extract_companies(text: str) -> list[str]:
    """法人格の付いた名前を出現順に返す（就活サイト運営は除く）。ひらがな社名は拾えない。"""
    names: list[str] = []
    for m in COMPANY_RE.finditer(_normalize(text)):
        name = m.group().strip(" \t・.-")
        if name not in names and not any(p in name for p in PLATFORM_NAMES):
            names.append(name)
    return names


def guess_kind(text: str) -> str:
    text = _normalize(text)
    for kind, pattern in KIND_PATTERNS:
        if re.search(pattern, text):
            return kind
    return "other"


class LLMExtractor(Protocol):
    """本文とregex結果を受け、company/kind/deadline(ISO)/source_url の一部または全部を返す。"""

    def extract(self, text: str, hint: Candidate) -> dict: ...


class MockLLMExtractor:
    """外部通信しないモック。regexの結果をそのまま返す。"""

    def extract(self, text: str, hint: Candidate) -> dict:
        return {"company": hint.company, "kind": hint.kind,
                "deadline": hint.deadline.isoformat(), "source_url": hint.source_url}


def extract_candidate(text: str, llm: LLMExtractor | None = None,
                      today: date | None = None) -> Candidate | None:
    """日付がなければ None（LLMは呼ばない）。LLMの不正な値はregexの結果を残す。

    today を渡すと年なし日付も対象になる。
    """
    deadlines = extract_deadlines(text, today)
    if not deadlines:
        return None
    companies = extract_companies(text)
    url = URL_RE.search(text)
    hint = Candidate(
        company=companies[0] if companies else UNKNOWN_COMPANY,
        kind=guess_kind(text),
        deadline=deadlines[0].deadline,
        source_url=url.group().rstrip(".,)") if url else "",
        year_inferred=deadlines[0].year_inferred,
    )
    data = (llm or MockLLMExtractor()).extract(text, hint)

    deadline = hint.deadline
    try:
        deadline = datetime.fromisoformat(data["deadline"]).replace(tzinfo=None)
    except (KeyError, TypeError, ValueError):
        pass
    return Candidate(
        company=data.get("company") or hint.company,
        kind=data.get("kind") if data.get("kind") in KINDS else hint.kind,
        deadline=deadline,
        source_url=data.get("source_url") or hint.source_url,
        # LLMが別の日時に直した場合は、regexの推定フラグを引き継がない
        year_inferred=hint.year_inferred and deadline == hint.deadline,
    )


def normalize_company(company: str) -> str:
    """比較用の表記ゆれ吸収（全角半角・空白・(株)・英字の大小）。前株と後株は区別する。"""
    name = "".join(_normalize(company).split())
    return name.replace("(株)", "株式会社").casefold()


def dedupe_key(company: str, kind: str, deadline: datetime, source_url: str = "") -> str:
    """企業名×種別×締切日時（分単位）のハッシュ。

    企業名不明の場合は別々の会社を同一視しないよう source_url も含める。
    """
    name = normalize_company(company)
    parts = [name, kind, deadline.isoformat(timespec="minutes")]
    if name == normalize_company(UNKNOWN_COMPANY):
        parts.append(source_url)
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def dedupe_candidates(candidates: Iterable[Candidate]) -> list[Candidate]:
    """同じ dedupe_key の候補は最初の1件だけ残す（順序は保つ）。"""
    unique: dict[str, Candidate] = {}
    for c in candidates:
        unique.setdefault(dedupe_key(c.company, c.kind, c.deadline, c.source_url), c)
    return list(unique.values())
