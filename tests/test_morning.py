import json
import urllib.error
from datetime import datetime, timedelta

import pytest

from gyakusan import auth, calendar_sync, db, gmail_sync, morning
from gyakusan.models import Task

NOW = datetime(2026, 12, 9, 7, 0)
HOOK = "https://discord.com/api/webhooks/1/secret-token"


@pytest.fixture(autouse=True)
def no_real_environment(monkeypatch):
    monkeypatch.delenv(morning.WEBHOOK_ENV, raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)


def ok_gmail():
    return gmail_sync.SyncResult(fetched=3)


def ok_calendar():
    return calendar_sync.SyncResult(imported=2)


def fail(error):
    def step():
        raise error
    return step


def run(tmp_path, **kw):
    kw.setdefault("gmail", ok_gmail)
    kw.setdefault("calendar", ok_calendar)
    kw.setdefault("post", lambda *a: pytest.fail("送信してはいけない"))
    return morning.run_morning(tmp_path / "t.db", tmp_path / "data" / "reports", now=NOW, **kw)


def saved(tmp_path):
    return (tmp_path / "data" / "reports" / "2026-12-09.txt").read_text(encoding="utf-8")


def test_report_is_printed_and_saved_after_both_syncs_in_order(tmp_path, capsys):
    db.init_db(tmp_path / "t.db")
    db.add_task(Task("株式会社サンプル", "ES", NOW + timedelta(days=1), 3), tmp_path / "t.db")
    calls = []

    def gmail():
        calls.append("gmail")
        return ok_gmail()

    def calendar():
        calls.append("calendar")
        return ok_calendar()

    assert run(tmp_path, gmail=gmail, calendar=calendar) == 0
    assert calls == ["gmail", "calendar"]
    text = saved(tmp_path)
    assert "朝レポート】2026/12/09" in text and "株式会社サンプル ES" in text
    assert "取得 3通" in text and "取り込み 2件" in text and "失敗した処理" not in text
    out = capsys.readouterr().out
    assert text.strip() in out
    assert "Discord送信: スキップ" in out and "すべて成功" in out


def test_webhook_receives_the_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(morning.WEBHOOK_ENV, HOOK)
    posts = []
    assert run(tmp_path, post=lambda *a: posts.append(a)) == 0
    [(url, payload)] = posts
    assert url == HOOK
    assert payload["content"].strip() == saved(tmp_path).strip()
    assert payload["allowed_mentions"] == {"parse": []}
    assert "Discord送信: 完了（1通）" in capsys.readouterr().out


def test_calendar_failure_does_not_stop_the_report_or_sending(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(morning.WEBHOOK_ENV, HOOK)
    posts = []
    code = run(tmp_path, calendar=fail(OSError("接続できません")),
               post=lambda url, payload: posts.append(payload["content"]))
    assert code == 1
    text = saved(tmp_path)
    assert text.rstrip().endswith("- Calendar同期: OSError: 接続できません")
    assert "取得 3通" in text and "接続できません" in posts[0]
    assert "終了: 1件の失敗" in capsys.readouterr().out


def test_gmail_failure_still_syncs_calendar(tmp_path):
    calls = []

    def calendar():
        calls.append(1)
        return ok_calendar()

    assert run(tmp_path, gmail=fail(auth.AuthError("再認証が必要です")), calendar=calendar) == 1
    assert calls == [1]
    assert "Gmail同期: 認証エラー: 再認証が必要です" in saved(tmp_path)


def test_llm_fallback_is_reported(tmp_path):
    result = gmail_sync.SyncResult(fetched=2, fallbacks=2, llm_errors=["HTTP 403"])
    assert run(tmp_path, gmail=lambda: result) == 1
    assert "LLM抽出: 2通は失敗し正規表現で抽出: HTTP 403" in saved(tmp_path)


def test_report_generation_failure_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(morning.report, "morning_report", lambda *a: 1 / 0)
    assert run(tmp_path) == 1
    assert "朝レポート生成: ZeroDivisionError" in saved(tmp_path)


def test_webhook_failure_is_recorded_without_leaking_url(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(morning.WEBHOOK_ENV, HOOK)

    def post(url, payload):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    assert run(tmp_path, post=post) == 1
    out = capsys.readouterr()
    assert "Discord送信: 1/1通目の送信に失敗（HTTP 404）" in saved(tmp_path)
    assert "secret-token" not in out.out + out.err + saved(tmp_path)


def test_invalid_webhook_url_is_not_echoed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(morning.WEBHOOK_ENV, "secret-token-without-scheme")
    assert run(tmp_path, post=morning.post_webhook) == 1
    assert "secret-token" not in capsys.readouterr().out + saved(tmp_path)


def test_split_message_respects_limit_and_keeps_text():
    text = "".join(f"- {i} " + "あ" * 90 + "\n" for i in range(60)) + "x" * 4500
    chunks = morning.split_message(text)
    assert len(chunks) > 2 and all(0 < len(c) <= 2000 for c in chunks)
    assert "".join(chunks) == text
    assert morning.split_message("短い") == ["短い"]


def test_post_webhook_sends_json(monkeypatch):
    seen = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(request, timeout):
        seen.append((request, timeout))
        return Response()

    monkeypatch.setattr(morning.urllib.request, "urlopen", urlopen)
    morning.post_webhook(HOOK, {"content": "本文"})
    [(request, timeout)] = seen
    assert request.get_method() == "POST" and timeout
    assert json.loads(request.data) == {"content": "本文"}
    assert not request.get_header("User-agent").startswith("Python")


def test_default_steps_use_noninteractive_auth_llm_choice_and_14_days(monkeypatch):
    seen = {}
    for module in (gmail_sync, calendar_sync):
        monkeypatch.setattr(module, "build_google_service",
                            lambda *a, **kw: seen.setdefault(a[0], kw) and "service")
    monkeypatch.setattr(gmail_sync, "sync_inbox",
                        lambda *a, **kw: seen.setdefault("llm", kw["llm_client"]))
    monkeypatch.setattr(calendar_sync, "sync_calendar",
                        lambda service, path, days: seen.setdefault("days", days))
    morning.default_gmail_sync(None, "c.json", "t.json")
    morning.default_calendar_sync(None, "c.json", "t.json")
    assert seen["gmail"] == seen["calendar"] == {"interactive": False}
    assert seen["llm"] is None and seen["days"] == 14

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    seen.pop("llm")
    morning.default_gmail_sync(None, "c.json", "t.json")
    assert seen["llm"] is not None


@pytest.mark.parametrize("scopes", [None, [auth.GMAIL_SCOPE]])
def test_noninteractive_auth_never_opens_browser(tmp_path, monkeypatch, scopes):
    pytest.importorskip("google.oauth2.credentials")
    monkeypatch.setattr(auth, "_authorize", lambda path: pytest.fail("ブラウザ認証を開始した"))
    secrets, token = tmp_path / "credentials.json", tmp_path / "token.json"
    secrets.write_text("{}")
    if scopes:
        token.write_text(json.dumps({"scopes": scopes}))
    with pytest.raises(auth.AuthError, match="再認証"):
        auth.load_credentials(secrets, token, interactive=False)


def test_command_without_token_reports_errors_and_exits(tmp_path, monkeypatch, capsys):
    """実際の同期関数のまま。認証できなくても固まらずレポートを残す。"""
    monkeypatch.setattr(auth, "_authorize", lambda path: pytest.fail("ブラウザ認証を開始した"))
    monkeypatch.setattr(morning, "REPORTS_DIR", tmp_path / "reports")
    assert morning.main(["--db", str(tmp_path / "t.db"),
                         "--credentials", str(tmp_path / "none.json"),
                         "--token", str(tmp_path / "none-token.json")]) == 1
    out = capsys.readouterr().out
    assert "Gmail同期:" in out and "Calendar同期:" in out and "終了: 2件の失敗" in out
    assert len(list((tmp_path / "reports").glob("*.txt"))) == 1
