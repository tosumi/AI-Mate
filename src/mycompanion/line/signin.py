"""LINE から Web を開いたときのサインイン(LINE ログイン。本体仕様書 §13.4.8)。

- Web が LINE の認可の画面から受け取ったコードを、チャネルシークレットで ID トークンに替え、LINE の検証の API で確かめる。
- LINE の識別子が連携の記録にあり、自動のサインインがオンの人だけに、短いセッションを発行する。なければ、何も保存しない。
- セッションはランダムな値で、保存するのはハッシュだけ。連携を解除すると、すぐに無効になる。
- LINE のトークン・コード・識別子・セッションの値は、保存せず、ログにも出さない。
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx

from mycompanion import telemetry
from mycompanion.account.service import AccountError
from mycompanion.config import EngineSettings
from mycompanion.line.client import API, ChannelSecret
from mycompanion.line.link import NOTICE_VERSION, InMemoryLineLinkStore
from mycompanion.ratelimit import SlidingWindowLimiter

logger = logging.getLogger(__name__)

LOGIN_SECRET_NAME = "line-login-channel-secret"  # Key Vault の秘密の名前
TOKEN_PREFIX = "line_"  # Entra のトークン(JWT)と見分けるための目印
RETURN_PATH = "/chat"  # LINE から戻る画面(LINE の側にも、同じ URL を登録する)
ATTEMPTS_PER_MINUTE = 60  # コードの交換の上限(全体で。プロセスごと)
_EVERYONE = uuid.UUID(int=0)

CreateResult = Literal["created", "not_linked", "off"]
FAILED = "LINE でサインインできませんでした。メールでサインインしてください。"
MESSAGES = {
    "not_linked": "この LINE は、まだ連携していません。メールでサインインして、「アカウント」の画面で連携してください。",
    "off": "「LINE から自動でサインインする」がオフです。メールでサインインして、「アカウント」の画面でオンにできます。",
}


class LineSessionStore(Protocol):
    async def auto_signin(self, user_id: uuid.UUID) -> bool: ...

    async def set_auto_signin(self, user_id: uuid.UUID, enabled: bool, notice_version: str, now: datetime) -> bool:
        """連携していなければ False。オフにすると、入っているセッションも消す。"""
        ...

    async def create(self, line_user_id: str, token_hash: str, now: datetime) -> CreateResult: ...

    async def resolve(self, token_hash: str, now: datetime, idle: int, longest: int) -> uuid.UUID | None: ...

    async def delete(self, token_hash: str) -> None: ...


def is_line_token(token: str) -> bool:
    return token.startswith(TOKEN_PREFIX)


def _hash(token: str) -> str:
    return hashlib.sha256(f"line-session:{token}".encode()).hexdigest()


class LineSignin:
    def __init__(
        self, channel_id: str, secret: ChannelSecret, store: LineSessionStore, settings: EngineSettings,
        web_origins: tuple[str, ...], http: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:  # fmt: skip
        self.channel_id = channel_id
        self._secret = secret
        self._store = store
        self._idle = settings.line_session_idle_minutes * 60
        self._longest = settings.line_session_max_hours * 3600
        self._redirects = {f"{origin.rstrip('/')}{RETURN_PATH}" for origin in web_origins}
        self._http = http or httpx.AsyncClient(timeout=10.0)
        self._clock = clock
        self._limiter = SlidingWindowLimiter(ATTEMPTS_PER_MINUTE, 60.0)

    # --- 入る・確かめる・出る ---

    async def signin(self, code: str, verifier: str, nonce: str, redirect_uri: str) -> dict[str, Any]:
        """認可コードから、セッションを発行する。だめなら AccountError(理由の詳細は返さない)。"""
        if redirect_uri not in self._redirects:
            raise AccountError("signin_failed", FAILED)
        if not self._limiter.allow(_EVERYONE):
            telemetry.record_line_event("signin_limited")
            raise AccountError("rate_limited", "混み合っています。少し待つか、メールでサインインしてください。")
        line_user_id = await self._line_user(code, verifier, nonce, redirect_uri)
        if line_user_id is None:
            telemetry.record_line_event("signin_failed")
            raise AccountError("signin_failed", FAILED)
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        result = await self._store.create(line_user_id, _hash(token), self._clock())
        telemetry.record_line_event(f"signin_{result}")
        if result != "created":
            raise AccountError("signin_failed", MESSAGES[result])
        return {"token": token, "idle_seconds": self._idle, "max_seconds": self._longest}

    async def resolve(self, token: str) -> uuid.UUID | None:
        return await self._store.resolve(_hash(token), self._clock(), self._idle, self._longest)

    async def signout(self, token: str) -> None:
        await self._store.delete(_hash(token))

    async def _line_user(self, code: str, verifier: str, nonce: str, redirect_uri: str) -> str | None:
        secret = await self._secret.get()
        if secret is None:
            return None
        try:
            exchanged = await self._http.post(
                f"{API}/oauth2/v2.1/token",
                data={
                    "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                    "client_id": self.channel_id, "client_secret": secret, "code_verifier": verifier,
                },
            )  # fmt: skip
            if exchanged.status_code != 200:
                logger.warning("LINE ログインのコードを替えられませんでした: HTTP %d", exchanged.status_code)
                return None
            verified = await self._http.post(
                f"{API}/oauth2/v2.1/verify",
                data={"id_token": exchanged.json()["id_token"], "client_id": self.channel_id, "nonce": nonce},
            )
            if verified.status_code != 200:
                logger.warning("LINE ログインの ID トークンを確かめられませんでした: HTTP %d", verified.status_code)
                return None
            claims = verified.json()
        except Exception as exc:  # noqa: BLE001 - 種類だけを記録する
            logger.warning("LINE ログインに失敗しました: %s", type(exc).__name__)
            return None
        # LINE の側でも確かめているが、宛先と nonce は、こちらでも照らす
        if str(claims.get("aud")) != self.channel_id or claims.get("nonce") != nonce:
            logger.warning("LINE ログインの ID トークンの宛先か nonce が違います")
            return None
        subject = claims.get("sub")
        return subject if isinstance(subject, str) and subject else None

    # --- 設定(アカウントの画面) ---

    async def auto_signin(self, user_id: uuid.UUID) -> bool:
        return await self._store.auto_signin(user_id)

    async def set_auto_signin(self, user_id: uuid.UUID, enabled: bool, notice_version: str) -> None:
        if enabled and notice_version != NOTICE_VERSION:
            raise AccountError("invalid_value", "説明が新しくなりました。画面を読み込み直して、もう一度お試しください。")
        if not await self._store.set_auto_signin(user_id, enabled, notice_version, self._clock()):
            raise AccountError("invalid_value", "LINE と連携していません。")

    async def close(self) -> None:
        await self._http.aclose()


class InMemoryLineSessionStore:
    """テスト用。振る舞いは、マイグレーション 0027 の関数と同じにする。"""

    def __init__(self, links: InMemoryLineLinkStore) -> None:
        self._links = links
        self.sessions: dict[str, dict[str, Any]] = {}
        links.on_removed.append(self._forget)

    def _forget(self, user_id: uuid.UUID) -> None:
        self.sessions = {k: s for k, s in self.sessions.items() if s["user_id"] != user_id}

    async def auto_signin(self, user_id: uuid.UUID) -> bool:
        return any(v["user_id"] == user_id and v["auto_signin"] for v in self._links.links.values())

    async def set_auto_signin(self, user_id: uuid.UUID, enabled: bool, notice_version: str, now: datetime) -> bool:
        for link in self._links.links.values():
            if link["user_id"] == user_id:
                link["auto_signin"] = enabled
                if enabled:
                    link["notice_version"] = notice_version
                else:
                    self._forget(user_id)
                return True
        return False

    async def create(self, line_user_id: str, token_hash: str, now: datetime) -> CreateResult:
        link = self._links.links.get(line_user_id)
        if link is None:
            return "not_linked"
        if not link["auto_signin"]:
            return "off"
        self.sessions[token_hash] = {"user_id": link["user_id"], "created_at": now, "last_used_at": now}
        return "created"

    async def resolve(self, token_hash: str, now: datetime, idle: int, longest: int) -> uuid.UUID | None:
        session = self.sessions.get(token_hash)
        if (
            session is None or session["last_used_at"] <= now - timedelta(seconds=idle)
            or session["created_at"] <= now - timedelta(seconds=longest)
        ):  # fmt: skip
            return None
        if session["last_used_at"] < now - timedelta(minutes=1):
            session["last_used_at"] = now
        return session["user_id"]

    async def delete(self, token_hash: str) -> None:
        self.sessions.pop(token_hash, None)
