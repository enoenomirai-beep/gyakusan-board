"""Gmail（読み取り専用）から締切候補を受け箱へ取り込む。

認証は auth（Calendar連携と共通）。Googleのライブラリは使うときだけ import する。
環境変数 GEMINI_API_KEY があればLLM（llm_extract）で判定し、失敗したメールは正規表現で抽出する。
実認証なしのデモ: python -m gyakusan.gmail_sync --dry-run
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path

from . import db
from .auth import AuthError, build_google_service
from .extract import (Candidate, LLMExtractor, dedupe_candidates, dedupe_key,
                      extract_candidate)
from .llm_extract import (API_KEY_ENV, LLMClient, LLMResult, client_from_env,
                          extract_with_llm)
from .models import KIND_LABELS, Task
from .templates import effort_for

DEFAULT_QUERY = "newer_than:30d {締切 締め切り 〆切 期限 必着 まで}"  # {} は OR
DEFAULT_MAX_RESULTS = 100
JST = timezone(timedelta(hours=9))
MESSAGE_URL = "https://mail.google.com/mail/u/0/#all/{}"
MAX_LLM_FAILURES = 3  # 呼び出しがこの回数続けて失敗したら、残りは正規表現だけにする


@dataclass
class SyncResult:
    fetched: int = 0
    added: list[tuple[int, Candidate]] = field(default_factory=list)  # (task id, 候補)
    duplicates: int = 0
    no_deadline: int = 0
    conflicts: list[tuple[int, int]] = field(default_factory=list)  # (新しい候補, 既存タスク)
    llm_judged: int = 0  # LLMの判定を使ったメール数
    fallbacks: int = 0  # LLMに失敗して正規表現で抽出したメール数
    llm_partial: int = 0  # LLMの候補の一部が壊れていたメール数
    low_confidence: int = 0  # 確信度が低くて除外した候補数
    llm_errors: list[str] = field(default_factory=list)  # 失敗理由（重複なし）


def build_service(credentials_path: str | Path, token_path: str | Path, **options):
    """OAuth認証してGmail APIクライアントを返す。初回はブラウザが開く。"""
    return build_google_service("gmail", "v1", credentials_path, token_path, **options)


def fetch_messages(service, query: str, max_results: int = DEFAULT_MAX_RESULTS) -> list[dict]:
    """検索に合うメールを最大 max_results 通、本文つき（format=full）で返す。"""
    messages = service.users().messages()
    ids: list[str] = []
    page_token = None
    while len(ids) < max_results:
        params = {"userId": "me", "q": query, "maxResults": min(500, max_results - len(ids))}
        if page_token:
            params["pageToken"] = page_token
        response = messages.list(**params).execute()
        ids += [m["id"] for m in response.get("messages", [])]
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return [messages.get(userId="me", id=i, format="full").execute() for i in ids[:max_results]]


def _header(part: dict, name: str) -> str:
    return next((h["value"] for h in part.get("headers", [])
                 if h["name"].lower() == name.lower()), "")


def _decode(part: dict) -> str:
    data = part["body"]["data"]
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    if b"\x1b$" in raw:  # ISO-2022-JP は7bitなので utf-8 より先に判定する
        return raw.decode("iso2022_jp_ext", errors="replace")
    declared = re.search(r'charset="?([\w\-]+)', _header(part, "Content-Type"), re.I)
    for charset in ("utf-8", declared[1] if declared else "cp932"):
        try:
            return raw.decode(charset)
        except (LookupError, UnicodeDecodeError):
            pass
    return raw.decode("utf-8", errors="replace")


def _strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style|head)\b.*?</\1\s*>", "", text)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)\s*>", "\n", text)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def message_body(message: dict) -> str:
    """text/plain を優先し、なければ text/html をテキスト化する。添付は読まない。"""
    found: dict[str, list[str]] = {"text/plain": [], "text/html": []}

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        if not part.get("filename") and mime in found and part.get("body", {}).get("data"):
            found[mime].append(_decode(part))
        for child in part.get("parts", []):
            walk(child)

    walk(message.get("payload", {}))
    plain = "\n".join(found["text/plain"])
    return plain if plain.strip() else _strip_html("\n".join(found["text/html"]))


def _received_at(message: dict) -> datetime | None:
    """受信日時（JST、タイムゾーンなし）。"""
    try:
        received = datetime.fromtimestamp(int(message["internalDate"]) / 1000, JST)
    except (KeyError, ValueError, OverflowError, OSError):
        return None
    return received.replace(tzinfo=None)


def message_candidate(message: dict, today: date,
                      llm: LLMExtractor | None = None) -> Candidate | None:
    """1通から正規表現で候補を作る。

    年の推定の基準日はメールの受信日（JST）。古いメールの「12/5締切」が
    1年先の締切にならないようにするため。受信日が取れなければ today。
    """
    payload = message.get("payload", {})
    sender = parseaddr(_header(payload, "From"))[0]  # 社名が差出人名にしかない場合用
    text = "\n".join([_header(payload, "Subject"), message_body(message), "", sender])
    received = _received_at(message)
    found = extract_candidate(text, llm=llm, today=received.date() if received else today)
    if found:
        found.source_url = MESSAGE_URL.format(message["id"])  # 受け箱から元メールを開く
    return found


def message_llm_candidates(message: dict, today: date, client: LLMClient) -> LLMResult:
    """1通をLLMで判定する。候補は0件以上。"""
    payload = message.get("payload", {})
    text = (f"差出人: {_header(payload, 'From')}\n件名: {_header(payload, 'Subject')}\n"
            f"本文:\n{message_body(message)}")
    result = extract_with_llm(text, _received_at(message) or today, client)
    for found in result:
        found.source_url = MESSAGE_URL.format(message["id"])
    return result


def sync_inbox(service, db_path: str | Path | None = None, query: str = DEFAULT_QUERY,
               max_results: int = DEFAULT_MAX_RESULTS, today: date | None = None,
               llm: LLMExtractor | None = None,
               llm_client: LLMClient | None = None) -> SyncResult:
    """メール取得→候補抽出→重複除外→承認待ち（status=candidate）で保存。

    llm_client を渡すとLLMで判定し、失敗したメールだけ正規表現にフォールバックする。
    環境変数は見ない（渡さなければ外部に送信しない）。
    既存タスクは変更しない。締切が変わった可能性は conflicts で知らせるだけ。
    """
    today = today or datetime.now(JST).date()
    db.init_db(db_path)
    messages = fetch_messages(service, query, max_results)
    # 古い順に処理し、締切変更では後から届いた方を「新しい候補」にする
    messages.sort(key=lambda m: int(m.get("internalDate", 0)))
    result = SyncResult(fetched=len(messages))

    candidates = []
    failures_in_a_row = 0
    for message in messages:
        found: list[Candidate] = []
        use_regex = True
        if llm_client is not None:
            judged = None
            if failures_in_a_row < MAX_LLM_FAILURES:
                judged = message_llm_candidates(message, today, llm_client)
                if judged.fatal:
                    failures_in_a_row = MAX_LLM_FAILURES
                else:
                    failures_in_a_row = failures_in_a_row + 1 if judged.call_failed else 0
                result.low_confidence += judged.low_confidence
                if judged.error and judged.error not in result.llm_errors:
                    result.llm_errors.append(judged.error)
            if judged is None or (judged.error and not judged):
                result.fallbacks += 1
            else:
                found, use_regex = list(judged), False
                for c in found:
                    c.origin = "llm"
                result.llm_judged += 1
                result.llm_partial += bool(judged.error)
        if use_regex:
            regex_found = message_candidate(message, today, llm)
            found = [regex_found] if regex_found else []
        candidates += found
        result.no_deadline += not found
    unique = dedupe_candidates(candidates)
    # 重複で正規表現側が残っても、LLMが同じ締切を抽出していれば llm 扱いにする
    llm_keys = {dedupe_key(c.company, c.kind, c.deadline, c.source_url)
                for c in candidates if c.origin == "llm"}
    for c in unique:
        if dedupe_key(c.company, c.kind, c.deadline, c.source_url) in llm_keys:
            c.origin = "llm"
    result.duplicates = len(candidates) - len(unique)

    templates = db.get_templates(db_path)
    for c in unique:
        task = Task(c.company, c.kind, c.deadline, effort_for(c.kind, templates),
                    status="candidate", source_url=c.source_url, origin=c.origin)
        if db.import_task(task, db_path) is None:
            result.duplicates += 1
            continue
        result.added.append((task.id, c))
        old = db.find_conflicting_task(c.company, c.kind, c.deadline, db_path, exclude_id=task.id,
                                       source_url=c.source_url)
        if old:
            result.conflicts.append((task.id, old.id))
    return result


# --- --dry-run 用のサンプル（架空の会社・メール） ---

DEMO_TODAY = date(2026, 12, 8)
_SAMPLES = [  # (id, 受信日, 件名, 本文)
    ("sample-1", 6, "【ES提出のご案内】サンプル商事株式会社",
     "サンプル商事株式会社 採用担当です。\n"
     "エントリーシートを12月13日(日) 23:59までに提出してください。"),
    ("sample-2", 7, "適性検査受検のお願い",
     "株式会社テックサンプルです。\n適性検査の受検期限\n12/13 17:00必着"),
    ("sample-3", 8, "【リマインド】ES締切が近づいています",
     "サンプル商事株式会社です。\nエントリーシートの締切は12月13日までです。"),
]


# --dry-run 用（架空）。(id, 受信日, 件名, 本文, モックLLMの応答)
_DEMO_SAMPLES = [
    ("demo-login", 6, "【サンプル証券】ログインのお知らせ",
     "2026/12/06 08:55 にログインがありました。\n心当たりがない場合は12/7までにご連絡ください。",
     []),
    ("demo-two", 7, "選考のご案内（サンプル商事株式会社）",
     "サンプル商事株式会社 採用担当です。\n"
     "エントリーシート提出締切: 12月13日(日) 23:59\n"
     "Webテスト受検期限: 12月15日(火) 17:00",
     [("ES", "12-13T23:59", "ES提出の締切"), ("aptitude", "12-15T17:00", "Webテストの受検期限")]),
    ("demo-reminder", 8, "【リマインド】ES締切が近づいています",
     "サンプル商事株式会社です。\nエントリーシートの締切は12月13日までです。",
     [("ES", "12-13T23:59", "ES提出の締切（時刻がないため23:59を補完）")]),
]


def demo_messages() -> list[dict]:
    return [make_message(i, subject, body, datetime(2026, 12, day, 9, 0))
            for i, day, subject, body, _ in _DEMO_SAMPLES]


def demo_llm_client(request: dict) -> str:
    """外部通信しないモック。デモ用サンプルに対して決め打ちの応答を返す。"""
    mail = request["contents"][-1]["parts"][0]["text"]
    for _, _, subject, _, deadlines in _DEMO_SAMPLES:
        if f"件名: {subject}\n" in mail:
            return json.dumps([
                {"company": "サンプル商事株式会社", "kind": kind, "deadline": deadline,
                 "is_deadline": True, "confidence": 0.95, "reason": reason}
                for kind, deadline, reason in deadlines], ensure_ascii=False)
    raise ValueError("モックはデモ用サンプル以外に応答できません")


class _Request:
    def __init__(self, response):
        self._response = response

    def execute(self):
        return self._response


class SampleService:
    """Gmail APIの users().messages().list/get だけを真似るオフライン用の代役。"""

    def __init__(self, messages: list[dict] | None = None):
        samples = sample_messages() if messages is None else messages
        self._messages = {m["id"]: m for m in samples}

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, userId, q="", maxResults=100, pageToken=None):
        ids = list(self._messages)[::-1]  # 実APIと同じく新しい順。q は無視する
        start = int(pageToken or 0)
        response = {"messages": [{"id": i} for i in ids[start:start + maxResults]]}
        if start + maxResults < len(ids):
            response["nextPageToken"] = str(start + maxResults)
        return _Request(response)

    def get(self, userId, id, format="full"):
        return _Request(self._messages[id])


def make_message(message_id: str, subject: str, body: str, received: datetime,
                 sender: str = "recruit@example.com", mime: str = "text/plain",
                 charset: str = "utf-8") -> dict:
    """Gmail APIの format=full と同じ形の辞書を作る（デモ・テスト用）。"""
    data = base64.urlsafe_b64encode(body.encode(charset)).decode().rstrip("=")
    return {
        "id": message_id,
        "internalDate": str(int(received.replace(tzinfo=JST).timestamp() * 1000)),
        "payload": {
            "mimeType": mime,
            "headers": [{"name": "Subject", "value": subject},
                        {"name": "From", "value": sender},
                        {"name": "Content-Type", "value": f"{mime}; charset={charset}"}],
            "body": {"data": data},
        },
    }


def sample_messages() -> list[dict]:
    return [make_message(i, subject, body, datetime(2026, 12, day, 9, 0))
            for i, day, subject, body in _SAMPLES]


def _print_result(result: SyncResult) -> None:
    print(f"取得 {result.fetched}通 / 追加 {len(result.added)}件 / "
          f"重複スキップ {result.duplicates}件 / 締切なし {result.no_deadline}通")
    if result.llm_judged or result.fallbacks:
        print(f"LLM判定 {result.llm_judged}通 / "
              f"正規表現にフォールバック {result.fallbacks}通")
        if result.low_confidence:
            print(f"  確信度が低いため除外した候補 {result.low_confidence}件")
        if result.llm_partial:
            print(f"  ※LLMの候補の一部を解釈できなかったメール {result.llm_partial}通"
                  "（漏れがないか確認してください）")
        for error in result.llm_errors[:3]:
            print(f"  LLMエラー: {error}")
    for task_id, c in result.added:
        note = "（年は推定）" if c.year_inferred else ""
        if c.confidence is not None:
            note += f" [LLM {c.confidence:.2f}] {c.reason}"
        elif result.llm_judged or result.fallbacks:
            note += " [正規表現]"
        print(f"  [承認待ち #{task_id}] {c.company} {KIND_LABELS[c.kind]} "
              f"締切 {c.deadline:%Y/%m/%d %H:%M}{note}")
    for new_id, old_id in result.conflicts:
        print(f"  ※締切変更の可能性: 候補 #{new_id} と既存 #{old_id}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gyakusan.gmail_sync",
        description="Gmailから締切候補を受け箱に取り込む")
    parser.add_argument("--dry-run", action="store_true",
                        help="実認証・API通信なし。サンプルメール3通とモックLLMで使い捨てDBに取り込むデモ")
    parser.add_argument("--no-llm", action="store_true",
                        help=f"正規表現のみで抽出する（既定は {API_KEY_ENV} があればLLM）")
    parser.add_argument("--db", help="DBの場所（省略時は通常のDB。--dry-runでは一時DB）")
    parser.add_argument("--query", default=DEFAULT_QUERY, help="Gmailの検索式")
    parser.add_argument("--max-results", type=int, default=DEFAULT_MAX_RESULTS)
    parser.add_argument("--credentials", default="credentials.json")
    parser.add_argument("--token", default="token.json")
    args = parser.parse_args(argv)

    if args.dry_run:
        # 通常のDBにサンプルを混ぜないよう、指定がなければ一時DBを使う
        with tempfile.TemporaryDirectory() as tmp:
            path = args.db or Path(tmp) / "demo.db"
            client = None if args.no_llm else demo_llm_client
            print(f"デモ（サンプルメール3通、基準日 {DEMO_TODAY}、"
                  f"DB: {args.db or '一時ファイル'}、"
                  f"抽出: {'正規表現' if args.no_llm else 'モックLLM'}）")
            service = SampleService(demo_messages())
            for run in (1, 2):
                print(f"\n--- {run}回目の同期 ---")
                _print_result(sync_inbox(service, path, args.query, args.max_results, DEMO_TODAY,
                                         llm_client=client))
        return 0

    if not Path(args.credentials).exists() and not Path(args.token).exists():
        print(f"{args.credentials} がありません。READMEの「Gmail連携」を参照してください"
              "（認証なしで試すには --dry-run）", file=sys.stderr)
        return 1
    try:
        service = build_service(args.credentials, args.token)
    except ImportError as e:
        print(f"Googleのライブラリがありません（{e.name}）。"
              "pip install -r requirements.txt を実行してください", file=sys.stderr)
        return 1
    except AuthError as e:
        print(e, file=sys.stderr)
        return 1
    client = None if args.no_llm else client_from_env()
    if client:
        print(f"LLM抽出: {client.model}（取得したメール本文をGemini APIに送信します。"
              "送らない場合は --no-llm）")
    elif not args.no_llm:
        print(f"{API_KEY_ENV} がないため正規表現で抽出します")
    result = sync_inbox(service, args.db, args.query, args.max_results, llm_client=client)
    _print_result(result)
    if result.fetched >= args.max_results:
        print(f"取得上限 {args.max_results}通に達しました。"
              "古いメールが漏れていれば --max-results を増やしてください")
    return 0


if __name__ == "__main__":
    sys.exit(main())
