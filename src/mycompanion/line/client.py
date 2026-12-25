"""LINE の Messaging API への送信(本体仕様書 §15.1 の M12 の手順3)。

- アクセストークンは、ステートレスのもの(15分)を、チャネル ID とチャネルシークレットから作る。保存しない。
- 返信には、再試行キーを付けられない。結果が分からないとき(時間切れ・5xx)は `unknown` を返し、
  呼び出し側は、プッシュに切り替えない(二重送信を避ける)。
- プッシュは、再試行キーを付けて、1回だけ再試行する。
- 応答の本文・トークン・LINE の識別子は、ログに出さない。
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import httpx

logger = logging.getLogger(__name__)

API = "https://api.line.me"
CHANNEL_SECRET_NAME = "line-channel-secret"  # Key Vault の秘密の名前
TOKEN_MARGIN_SECONDS = 120  # 期限より、これだけ早く作り直す
LOADING_SECONDS = 60  # メッセージが届くと、自動で消える

SendResult = Literal["sent", "invalid_token", "quota", "failed", "unknown"]
SecretLoader = Callable[[], Awaitable[str | None]]


class LineTokenError(Exception):
    """アクセストークンを用意できない(メッセージは、まだ送っていない)。"""


class ChannelSecret:
    """チャネルシークレット。一度読んだら、プロセスの中に持つ(読めなければ、次の回に読み直す)。"""

    def __init__(self, load: SecretLoader) -> None:
        self._load = load
        self._value: str | None = None

    async def get(self) -> str | None:
        if self._value is None:
            try:
                self._value = (await self._load() or "").strip() or None
            except Exception as exc:  # noqa: BLE001 - 種類だけを記録する
                logger.warning("LINE のチャネルシークレットを読めませんでした: %s", type(exc).__name__)
        return self._value


class LineClient:
    def __init__(self, channel_id: str, secret: ChannelSecret, http: httpx.AsyncClient | None = None) -> None:
        self._channel_id = channel_id
        self._secret = secret
        self._http = http or httpx.AsyncClient(timeout=10.0)
        self._token = ""
        self._token_until = 0.0

    async def access_token(self) -> str:
        if self._token and time.monotonic() < self._token_until:
            return self._token
        secret = await self._secret.get()
        if secret is None:
            raise LineTokenError("LINE のチャネルシークレットがありません")
        try:
            response = await self._http.post(
                f"{API}/oauth2/v3/token",
                data={"grant_type": "client_credentials", "client_id": self._channel_id, "client_secret": secret},
            )
        except httpx.HTTPError as exc:
            raise LineTokenError(f"LINE のトークンを作れませんでした: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise LineTokenError(f"LINE のトークンを作れませんでした: HTTP {response.status_code}")
        body = response.json()
        self._token = body["access_token"]
        self._token_until = time.monotonic() + max(0, int(body["expires_in"]) - TOKEN_MARGIN_SECONDS)
        return self._token

    async def _post(self, path: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> httpx.Response:
        token = await self.access_token()
        response = await self._http.post(
            f"{API}{path}", json=body, headers={"Authorization": f"Bearer {token}", **(headers or {})}
        )
        if response.status_code == 401:
            self._token = ""  # 次の回に作り直す
        return response

    async def call(self, method: str, path: str) -> httpx.Response:
        """本文のない呼び出し(リッチメニューの割り当てなど)。"""
        token = await self.access_token()
        response = await self._http.request(method, f"{API}{path}", headers={"Authorization": f"Bearer {token}"})
        if response.status_code == 401:
            self._token = ""  # 次の回に作り直す
        return response

    async def reply(self, reply_token: str, messages: list[dict[str, Any]]) -> SendResult:
        try:
            response = await self._post("/v2/bot/message/reply", {"replyToken": reply_token, "messages": messages})
        except LineTokenError as exc:
            logger.warning("%s", exc)
            return "failed"
        except httpx.HTTPError as exc:
            logger.warning("LINE の返信の結果が分かりません: %s", type(exc).__name__)
            return "unknown"
        if response.status_code == 200:
            return "sent"
        if response.status_code == 400 and _message(response) == "Invalid reply token":
            return "invalid_token"
        logger.warning("LINE の返信に失敗しました: HTTP %d", response.status_code)
        return "unknown" if response.status_code >= 500 else "failed"

    async def push(self, line_user_id: str, messages: list[dict[str, Any]], retry_key: uuid.UUID) -> SendResult:
        reached = False  # LINE まで届いたかもしれないか
        for _ in range(2):
            try:
                response = await self._post(
                    "/v2/bot/message/push", {"to": line_user_id, "messages": messages},
                    {"X-Line-Retry-Key": str(retry_key)},
                )  # fmt: skip
            except LineTokenError as exc:
                logger.warning("%s", exc)
                continue
            except httpx.HTTPError as exc:
                reached = True
                logger.warning("LINE のプッシュに失敗しました: %s", type(exc).__name__)
                continue
            if response.status_code in (200, 409):  # 409: 同じ再試行キーで、すでに受理されている
                return "sent"
            logger.warning("LINE のプッシュに失敗しました: HTTP %d", response.status_code)
            if response.status_code == 429:
                return "quota"
            if response.status_code < 500:
                return "failed"
            reached = True
        return "unknown" if reached else "failed"

    async def used_this_month(self) -> int | None:
        """LINE の側で数えている、当月のプッシュの数(概算)。分からなければ None。"""
        try:
            token = await self.access_token()
            response = await self._http.get(
                f"{API}/v2/bot/message/quota/consumption", headers={"Authorization": f"Bearer {token}"}
            )
            return int(response.json()["totalUsage"]) if response.status_code == 200 else None
        except Exception as exc:  # noqa: BLE001 - 自前の記録だけで判断する
            logger.warning("LINE の利用数を読めませんでした: %s", type(exc).__name__)
            return None

    async def loading(self, line_user_id: str) -> None:
        """入力中の表示。失敗しても、会話には影響させない。"""
        try:
            body = {"chatId": line_user_id, "loadingSeconds": LOADING_SECONDS}
            response = await self._post("/v2/bot/chat/loading/start", body)
            if response.status_code != 202:
                logger.warning("LINE の入力中の表示に失敗しました: HTTP %d", response.status_code)
        except Exception as exc:  # noqa: BLE001
            logger.warning("LINE の入力中の表示に失敗しました: %s", type(exc).__name__)

    async def close(self) -> None:
        await self._http.aclose()


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    return str(body.get("message", "")) if isinstance(body, dict) else ""


def keyvault_secret(vault_uri: str, name: str = CHANNEL_SECRET_NAME) -> SecretLoader:
    """Key Vault から、チャネルシークレットを読む関数(マネージド ID。なければ None)。"""

    async def load() -> str | None:
        from azure.core.exceptions import ResourceNotFoundError
        from azure.identity.aio import DefaultAzureCredential
        from azure.keyvault.secrets.aio import SecretClient

        async with DefaultAzureCredential() as credential, SecretClient(vault_uri, credential) as client:
            try:
                return (await client.get_secret(name)).value
            except ResourceNotFoundError:
                return None

    return load
