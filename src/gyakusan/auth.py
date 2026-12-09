"""Gmail連携とCalendar連携で共通のOAuth認証。token.json は1つを両方で使う。

Googleのライブラリは関数の中でだけ import する。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
SCOPES = [GMAIL_SCOPE, CALENDAR_SCOPE]  # どちらのコマンドで認証しても両方を要求する


class AuthError(Exception):
    """認証できない理由（利用者向けのメッセージ）。"""


def _scope_set(scopes) -> set[str]:
    if isinstance(scopes, str):
        return set(scopes.split())
    return set(scopes or [])


def token_has_scopes(token_path: str | Path, scopes: list[str] = SCOPES) -> bool:
    """token.json に記録されたスコープが足りているか。読めない場合は False。

    Credentials.from_authorized_user_file に scopes を渡すとファイルの値が
    上書きされて不足が分からないので、ファイルを直接読む。
    """
    try:
        info = json.loads(Path(token_path).read_text(encoding="utf-8"))
        return set(scopes) <= _scope_set(info.get("scopes"))
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def _authorize(credentials_path: Path):
    """ブラウザで認可して、全スコープを持つ Credentials を返す。"""
    from google_auth_oauthlib.flow import InstalledAppFlow
    from oauthlib.oauth2 import OAuth2Error

    if not credentials_path.exists():
        raise AuthError(
            f"再認証が必要ですが {credentials_path} がありません"
            "（token.json がないか、失効したか、カレンダーの権限がありません）。"
            "READMEの「Gmail連携」を参照してください")
    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
    partial = ("必要な権限がすべて許可されませんでした。もう一度実行し、"
               "Gmailとカレンダーの両方にチェックを入れて許可してください")
    try:
        creds = flow.run_local_server(port=0)
    except Warning as e:  # oauthlib は許可されたスコープが要求と違うと Warning を送出する
        raise AuthError(partial) from e
    except OAuth2Error as e:  # 許可画面でキャンセルした場合など
        raise AuthError(f"認証に失敗しました: {e.error}") from e
    granted = getattr(creds, "granted_scopes", None)
    if granted and not set(SCOPES) <= _scope_set(granted):
        raise AuthError(partial)
    return creds


def _save_token(token_path: Path, creds) -> None:
    # トークンは秘密情報なので本人だけ読めるようにする（Windowsでは権限指定は効かない）
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.chmod(token_path, 0o600)  # 既存ファイルの権限も絞ってから書く
        f.write(creds.to_json())


def load_credentials(credentials_path: str | Path, token_path: str | Path,
                     interactive: bool = True):
    """保存済みトークンを使う。なければ（スコープ不足・失効を含む）再認証して保存する。

    interactive=False（自動実行）ではブラウザを開かず、AuthError にする。
    """
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token_path = Path(token_path)
    creds = None
    if token_has_scopes(token_path):
        try:
            creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        except ValueError:  # 必須項目が欠けたトークン。再認証する
            creds = None
    if creds and not creds.valid and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:  # 失効・取り消し。再認証する
            creds = None
    if not creds or not creds.valid:
        if not interactive:
            raise AuthError(
                "再認証が必要です（token.json がないか、失効したか、権限が足りません）。"
                "手動で python -m gyakusan.gmail_sync を実行して認証してください")
        creds = _authorize(Path(credentials_path))
    _save_token(token_path, creds)  # 認可に失敗した場合は元のファイルを変えない
    return creds


def build_google_service(api: str, version: str, credentials_path: str | Path,
                         token_path: str | Path, interactive: bool = True):
    """認証してGoogle APIクライアントを返す。interactive なら初回はブラウザが開く。"""
    from googleapiclient.discovery import build

    creds = load_credentials(credentials_path, token_path, interactive)
    return build(api, version, credentials=creds)
