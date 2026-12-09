import io
import json
import subprocess
import sys
import urllib.error
from datetime import date, datetime

import pytest

from gyakusan import db, llm_extract
from gyakusan.extract import UNKNOWN_COMPANY, Candidate
from gyakusan.gmail_sync import (SampleService, demo_llm_client, demo_messages, main,
                                 make_message, sync_inbox)
from gyakusan.llm_extract import (GeminiClient, LLMError, build_request, client_from_env,
                                  extract_with_llm)

TODAY = date(2026, 12, 8)
RECEIVED = datetime(2026, 12, 8, 9, 0)


def item(deadline="2026-12-13T23:59", **kw):
    return {"company": "株式会社サンプル", "kind": "ES", "deadline": deadline,
            "is_deadline": True, "confidence": 0.9, "reason": "ES締切", **kw}


def reply(*items):
    return lambda request: json.dumps(list(items), ensure_ascii=False)


def run(client, received=RECEIVED):
    return extract_with_llm("本文 https://example.com/my。", received, client)


def test_multiple_candidates():
    found = run(reply(item(), item("2026-12-15T17:00", kind="aptitude")))
    assert found.error is None
    assert [(c.kind, c.deadline) for c in found] == [
        ("ES", datetime(2026, 12, 13, 23, 59)), ("aptitude", datetime(2026, 12, 15, 17, 0))]
    assert found[0] == Candidate("株式会社サンプル", "ES", datetime(2026, 12, 13, 23, 59),
                                 "https://example.com/my", False, 0.9, "ES締切")


def test_excludes_non_deadline_and_low_confidence():
    found = run(reply(item(is_deadline=False), item(confidence=0.59),
                      item(confidence=0.6, company=None, kind="??")))
    assert (found.error, found.low_confidence) == (None, 1)
    assert [(c.company, c.kind, c.confidence) for c in found] == [(UNKNOWN_COMPANY, "other", 0.6)]


@pytest.mark.parametrize("wrap", ["```json\n{}\n```", "```\n{}\n```", "結果です\n```JSON\n{}\n```\n"])
def test_code_fence(wrap):
    found = run(lambda r: wrap.replace("{}", json.dumps([item()])))
    assert (len(found), found.error) == (1, None)


def test_empty_array_is_not_an_error():
    found = run(reply())
    assert (found, found.error) == ([], None)


@pytest.mark.parametrize("raw", ["[{", "", "すみません", '{"a": 1}', None, "[1]", "[{}]"])
def test_broken_response_does_not_raise(raw):
    found = run(lambda r: raw)
    assert found == [] and found.error and not found.call_failed


@pytest.mark.parametrize("bad", [
    item("tomorrow"), item(None), item(confidence="high"), item(confidence=float("nan")),
    item(is_deadline="false"), item("13-01T00:00"),
])
def test_bad_item_keeps_the_good_ones(bad):
    found = run(reply(bad, item()))
    assert len(found) == 1 and found.error


def test_client_exception_is_reported():
    def boom(request):
        raise TimeoutError("timed out")

    found = run(boom)
    assert found == [] and found.call_failed and "timed out" in found.error


@pytest.mark.parametrize("value, expected, inferred", [
    ("11-28T23:59", datetime(2026, 11, 28, 23, 59), True),   # 受信日-10日 → 当年
    ("11-08T12:00", datetime(2026, 11, 8, 12, 0), True),     # -30日ちょうど
    ("11-07T12:00", datetime(2027, 11, 7, 12, 0), True),     # -31日
    ("10-09", datetime(2027, 10, 9, 23, 59), True),          # 受信日-60日 → 翌年
    ("--01-10T17:00", datetime(2027, 1, 10, 17, 0), True),
    ("2025-10-09T10:00", datetime(2025, 10, 9, 10, 0), False),  # 年があればそのまま
    ("2026-12-13", datetime(2026, 12, 13, 23, 59), False),
    ("2026-12-13T24:00:00", datetime(2026, 12, 13, 23, 59), False),
    ("2026-12-13T08:00:00Z", datetime(2026, 12, 13, 17, 0), False),
    ("2026-12-13T17:00:00+09:00", datetime(2026, 12, 13, 17, 0), False),
])
def test_deadline_and_year_rules(value, expected, inferred):
    found = run(reply(item(value)))
    assert [(c.deadline, c.year_inferred) for c in found] == [(expected, inferred)]


def test_year_end_recent_past_stays_in_previous_year():
    found = run(reply(item("12-28T23:59")), datetime(2027, 1, 5, 9, 0))
    assert found[0].deadline == datetime(2026, 12, 28, 23, 59)


def test_request_contains_prompt_examples_and_schema():
    body = build_request("件名: テスト", RECEIVED)
    assert "締切" in body["systemInstruction"]["parts"][0]["text"]
    assert [len(json.loads(c["parts"][0]["text"]))
            for c in body["contents"] if c["role"] == "model"] == [0, 1, 2]
    assert body["contents"][-1]["parts"][0]["text"] == "受信日時: 2026-12-08T09:00\n件名: テスト"
    assert body["generationConfig"]["responseSchema"]["type"] == "ARRAY"


def http_error(code, message="error", **extra):
    body = json.dumps({"error": {"message": message, **extra}}).encode()
    return urllib.error.HTTPError("url", code, "reason", {}, io.BytesIO(body))


def fake_urlopen(monkeypatch, *outcomes):
    calls, queue = [], list(outcomes)

    def urlopen(request, timeout):
        calls.append(request)
        outcome = queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return io.BytesIO(json.dumps(outcome).encode())

    monkeypatch.setattr(llm_extract.urllib.request, "urlopen", urlopen)
    return calls


OK = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "[]"}]}}]}


def test_gemini_client_request_and_retry(monkeypatch):
    waits = []
    calls = fake_urlopen(monkeypatch, http_error(429, details=[{"retryDelay": "7s"}]), OK)
    assert GeminiClient("secret", "models/m1", sleep=waits.append)({"x": 1}) == "[]"
    assert waits == [7.0]
    assert calls[0].full_url.endswith("/v1beta/models/m1:generateContent")
    assert "secret" not in calls[0].full_url
    assert calls[0].get_header("X-goog-api-key") == "secret"
    assert json.loads(calls[0].data) == {"x": 1}


@pytest.mark.parametrize("outcome, fatal", [
    (http_error(404, "model not found"), True),
    (http_error(400, "API key not valid."), True),
    (http_error(400, "bad request"), False),
    (urllib.error.URLError("offline"), False),
    ({"promptFeedback": {"blockReason": "SAFETY"}}, False),
    ({"candidates": [{"finishReason": "MAX_TOKENS"}]}, False),
])
def test_gemini_client_errors(monkeypatch, outcome, fatal):
    fake_urlopen(monkeypatch, outcome)
    with pytest.raises(LLMError) as caught:
        GeminiClient("secret", sleep=lambda s: None)({})
    assert caught.value.fatal is fatal and "secret" not in str(caught.value)


def test_client_from_env(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GYAKUSAN_LLM_MODEL", raising=False)
    assert client_from_env() is None
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert client_from_env().model == "gemini-flash-lite-latest"
    monkeypatch.setenv("GYAKUSAN_LLM_MODEL", "other-model")
    assert client_from_env().model == "other-model"


def test_sync_with_llm_drops_noise_and_takes_two(tmp_path):
    path = tmp_path / "t.db"
    service = SampleService(demo_messages())
    first = sync_inbox(service, path, today=TODAY, llm_client=demo_llm_client)
    assert (first.llm_judged, first.fallbacks, first.no_deadline, first.duplicates) == (3, 0, 1, 1)
    saved = db.list_tasks(path=path)
    assert [(t.kind, t.deadline, t.status) for t in saved] == [
        ("ES", datetime(2026, 12, 13, 23, 59), "candidate"),
        ("aptitude", datetime(2026, 12, 15, 17, 0), "candidate")]
    assert all(t.source_url.endswith("#all/demo-two") for t in saved)
    assert sync_inbox(service, path, today=TODAY, llm_client=demo_llm_client).added == []


def test_staged_deadlines_in_one_mail_are_not_a_conflict(tmp_path):
    service = SampleService([make_message("a", "予約", "本文", RECEIVED)])
    client = reply(item(kind="interview"), item("2026-12-20T23:59", kind="interview"))
    result = sync_inbox(service, tmp_path / "t.db", today=TODAY, llm_client=client)
    assert (len(result.added), result.conflicts) == (2, [])


def mails(n):
    return SampleService([make_message(str(i), "ご案内", "株式会社サンプル ES締切 12/13", RECEIVED)
                          for i in range(n)])


@pytest.mark.parametrize("error, calls_expected", [
    (LLMError("unavailable"), 3), (LLMError("bad key", fatal=True), 1)])
def test_failure_falls_back_and_stops_calling(tmp_path, error, calls_expected):
    calls = []

    def failing(request):
        calls.append(request)
        raise error

    result = sync_inbox(mails(5), tmp_path / "t.db", today=TODAY, llm_client=failing)
    assert (len(calls), result.fallbacks, result.llm_judged) == (calls_expected, 5, 0)
    assert len(result.added) == 1 and result.added[0][1].confidence is None
    assert len(result.llm_errors) == 1


def test_broken_json_falls_back(tmp_path):
    result = sync_inbox(mails(4), tmp_path / "t.db", today=TODAY, llm_client=lambda r: "{{")
    assert (result.fallbacks, len(result.added)) == (4, 1)


def test_cli_dry_run_uses_mock_even_with_key(monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(llm_extract.urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("通信してはいけない"))
    assert main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "モックLLM" in out and "追加 2件" in out and "フォールバック 0通" in out
    assert main(["--dry-run", "--no-llm"]) == 0
    assert "LLM判定" not in capsys.readouterr().out


@pytest.mark.parametrize("key, flags, uses_llm", [
    ("k", [], True), ("k", ["--no-llm"], False), ("", [], False)])
def test_cli_selects_extractor(tmp_path, monkeypatch, key, flags, uses_llm):
    from gyakusan import gmail_sync

    seen = []
    token = tmp_path / "token.json"
    token.write_text("{}")
    monkeypatch.setenv("GEMINI_API_KEY", key)
    monkeypatch.setattr(gmail_sync, "build_service", lambda *a: SampleService([]))
    real_sync = gmail_sync.sync_inbox
    monkeypatch.setattr(gmail_sync, "sync_inbox", lambda *a, **kw: (
        seen.append(kw["llm_client"]), real_sync(*a, **kw))[1])
    assert main(["--token", str(token), "--db", str(tmp_path / "t.db"), *flags]) == 0
    assert (seen[0] is not None) is uses_llm


def test_import_needs_only_standard_library():
    code = ("import sys; sys.path.insert(0, 'src'); import gyakusan.llm_extract; "
            "assert not [m for m in sys.modules if m.split('.')[0] in "
            "('google', 'googleapiclient', 'requests')]")
    subprocess.run([sys.executable, "-c", code], check=True)
