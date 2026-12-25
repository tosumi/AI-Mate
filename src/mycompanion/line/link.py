"""LINE との連携: リンクコードの発行・確認・解除(本体仕様書 §13.4.3、§15.1 の M12 の手順2)。

流れ:

1. Web か CLI で、サインインしたユーザーがコードを発行する(`issue`)。
2. LINE の公式アカウントとのトークにコードを送る(`claim`)。この時点では、まだ連携しない。
3. LINE 側に出た確認のボタンを押すと、連携する(`confirm`)。他人のコードで連携させる手口への対策。

- 2 と 3 は、LINE の Webhook(`webhook.py`)から呼ぶ。`line_user_id` は、署名を検証したイベントの送信元だけを渡すこと。
- コードはハッシュだけを保存する。失敗は、LINE のアカウントごとに数える。
- コード・LINE の識別子は、ログに出さない。
"""

from __future__ import annotations

import hashlib
import secrets
import unicodedata
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from mycompanion.account.service import AccountError
from mycompanion.config import EngineSettings
from mycompanion.line.inbox import LineInbox
from mycompanion.line.menu import LineMenu

# 混同しやすい文字(0 と O、1 と I と L)を除いた英数字
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_LENGTH = 8

# 連携の前に表示する説明。内容を変えたら、版を上げる(表示した版を、連携の記録に残す)
NOTICE_VERSION = "2"  # 2: LINE からの自動のサインインを足した(§13.4.8。版 1 で連携した人は、オフのまま)
NOTICE = (
    "LINE での会話は、LINEヤフー株式会社のサーバーを経由します。",
    "LINE の通知やロック画面に、会話の本文が表示されることがあります。",
    "連携は、いつでも解除できます。解除しても、これまでの会話と記憶は残ります。",
    ("LINE のメニューの「Web を開く」から、メールの確認なしで Web に入れます。あなたの LINE を開ける人は、"
    "Web の会話と記憶も見られます。「アカウント」の画面で、いつでもオフにできます。"),
    ("コードを、ほかの人に教えないでください。ほかの人から受け取ったコードも、LINE に送らないでください。"
    "その人のアカウントに連携されて、会話を見られるおそれがあります。"),
)
RECORD_RETENTION = timedelta(hours=24)  # 失敗の記録と、期限の切れたコードを残す時間

IssueResult = Literal["issued", "already_linked", "limit"]
ClaimResult = Literal["claimed", "invalid", "locked", "already_linked"]
ConfirmResult = Literal["linked", "expired", "already_linked"]


class LineLinkStore(Protocol):
    async def link(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        """本人の連携(channel_user_id / linked_at / notice_version)。なければ None。"""
        ...

    async def issue(
        self, user_id: uuid.UUID, code_hash: str, notice_version: str, now: datetime, expires_at: datetime, limit: int
    ) -> IssueResult: ...

    async def claim(self, line_user_id: str, code_hash: str, now: datetime, max_attempts: int) -> ClaimResult: ...

    async def confirm(self, line_user_id: str, now: datetime) -> ConfirmResult: ...

    async def resolve(self, line_user_id: str) -> uuid.UUID | None: ...

    async def unlink(self, user_id: uuid.UUID, now: datetime) -> bool: ...

    async def purge(self, before: datetime) -> int: ...


def new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def display_code(code: str) -> str:
    """読みやすいように、真ん中で区切る。"""
    return f"{code[:4]}-{code[4:]}"


def parse_code(text: str) -> str | None:
    """送られた文字が、コードの形なら、そろえた形で返す(全角・小文字・区切りの記号や空白を受け付ける)。"""
    folded = unicodedata.normalize("NFKC", text).upper()
    code = "".join(c for c in folded if c not in "-‐−ー– " and not c.isspace())
    return code if len(code) == CODE_LENGTH and all(c in CODE_ALPHABET for c in code) else None


def hash_code(code: str) -> str:
    return hashlib.sha256(f"line-link:{code}".encode()).hexdigest()


def friend_url(raw: str | None) -> str | None:
    """公式アカウントの友だち追加の URL(環境変数)。LINE の URL だけを受け付ける。"""
    url = (raw or "").strip()
    return url if url.startswith(("https://line.me/", "https://lin.ee/")) else None


class LineLinkOps:
    """`add_friend_url` がない(公式アカウントを用意していない)ときは、発行だけを止める。解除はできる。"""

    def __init__(
        self, store: LineLinkStore, settings: EngineSettings, add_friend_url: str | None = None,
        inbox: LineInbox | None = None, menu: LineMenu | None = None,
    ) -> None:  # fmt: skip
        self._store = store
        self._settings = settings
        self._add_friend_url = add_friend_url
        self._inbox = inbox
        self.menu = menu  # LINE の受け付けを動かしていなければ None

    # --- Web・CLI から(サインインした本人) ---

    async def status(self, user_id: uuid.UUID) -> dict[str, Any]:
        link = await self._store.link(user_id)
        push = link is not None and self._inbox is not None and (await self._inbox.state(user_id)).push_enabled
        return {
            "enabled": self._add_friend_url is not None,
            "linked": link is not None,
            "linked_at": link["linked_at"] if link else None,
            "push_enabled": push,  # 話しかけを LINE で受け取る(既定オフ)
            "add_friend_url": self._add_friend_url,
            "notice": {"version": NOTICE_VERSION, "items": list(NOTICE)},
        }

    async def issue(self, user_id: uuid.UUID, notice_version: str) -> dict[str, Any]:
        if self._add_friend_url is None:
            raise AccountError("not_available", "LINE との連携は、いまは使えません。")
        if notice_version != NOTICE_VERSION:
            raise AccountError("invalid_value", "説明が新しくなりました。画面を読み込み直して、もう一度お試しください。")
        now = datetime.now(UTC)
        expires_at = now + timedelta(minutes=self._settings.link_code_ttl_minutes)
        code = new_code()
        limit = self._settings.link_code_issue_limit_per_hour
        result = await self._store.issue(user_id, hash_code(code), notice_version, now, expires_at, limit)
        if result == "already_linked":
            raise AccountError("already_linked", "すでに LINE と連携しています。別の LINE に変えるときは、先に解除してください。")
        if result == "limit":
            raise AccountError("rate_limited", f"コードの発行は、1時間に{limit}回までです。少し待って、もう一度お試しください。")
        return {"code": display_code(code), "expires_at": expires_at.isoformat(), "add_friend_url": self._add_friend_url}

    async def set_push(self, user_id: uuid.UUID, enabled: bool) -> None:
        """話しかけを LINE で受け取るかを変える(連携しているときだけ。解除すると、オフに戻る)。"""
        if self._inbox is None or await self._store.link(user_id) is None:
            raise AccountError("invalid_value", "LINE と連携していません。")
        await self._inbox.set_push(user_id, enabled, datetime.now(UTC))

    async def unlink(self, user_id: uuid.UUID) -> bool:
        """連携を解除する。会話と記憶は残す。"""
        link = await self._store.link(user_id)
        unlinked = await self._store.unlink(user_id, datetime.now(UTC))
        if unlinked and link is not None and self.menu is not None:
            await self.menu.reset(str(link["channel_user_id"]))
        return unlinked

    # --- LINE から(署名を検証した Webhook の送信元) ---

    async def claim(self, line_user_id: str, text: str) -> ClaimResult | None:
        """送られた文字がコードなら確かめ、確認待ちにする。コードの形でなければ None(失敗に数えない)。"""
        code = parse_code(text)
        if code is None:
            return None
        return await self._store.claim(
            line_user_id, hash_code(code), datetime.now(UTC), self._settings.link_code_max_attempts
        )

    async def confirm(self, line_user_id: str) -> ConfirmResult:
        result = await self._store.confirm(line_user_id, datetime.now(UTC))
        if result == "linked" and self.menu is not None:
            await self.menu.reset(line_user_id)  # アカウントの削除などで、前の割り当てが残っていることがある
        return result

    async def resolve(self, line_user_id: str) -> uuid.UUID | None:
        """連携済みの LINE アカウントのユーザー。連携していなければ None。"""
        return await self._store.resolve(line_user_id)

    async def unlink_from_line(self, line_user_id: str) -> bool:
        user_id = await self._store.resolve(line_user_id)
        return user_id is not None and await self.unlink(user_id)


class InMemoryLineLinkStore:
    """テスト用。振る舞いは、マイグレーション 0024・0025 の関数と同じにする。"""

    def __init__(self) -> None:
        self.on_removed: list[Callable[[uuid.UUID], None]] = []  # 連携が消えたとき(受信箱を消すため)
        self.links: dict[str, dict[str, Any]] = {}  # LINE の識別子 → 連携
        self.codes: dict[str, dict[str, Any]] = {}  # コードのハッシュ → コード
        self.attempts: list[tuple[str, datetime]] = []
        self.audit: list[dict[str, Any]] = []

    async def link(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        for line_user_id, item in self.links.items():
            if item["user_id"] == user_id:
                return {
                    "channel_user_id": line_user_id,
                    "linked_at": item["linked_at"].isoformat(),
                    "notice_version": item["notice_version"],
                }
        return None

    def _expire(self, user_id: uuid.UUID, now: datetime) -> None:
        for code in self.codes.values():
            if code["user_id"] == user_id and code["used_at"] is None and code["expires_at"] > now:
                code["expires_at"] = now

    async def issue(
        self, user_id: uuid.UUID, code_hash: str, notice_version: str, now: datetime, expires_at: datetime, limit: int
    ) -> IssueResult:
        if await self.link(user_id):
            return "already_linked"
        recent = [c for c in self.codes.values()
                  if c["user_id"] == user_id and c["created_at"] > now - timedelta(hours=1)]  # fmt: skip
        if len(recent) >= limit:
            return "limit"
        self._expire(user_id, now)
        self.codes[code_hash] = {
            "user_id": user_id, "created_at": now, "expires_at": expires_at, "used_at": None,
            "notice_version": notice_version, "claimed_by": None, "claimed_at": None,
        }  # fmt: skip
        return "issued"

    async def claim(self, line_user_id: str, code_hash: str, now: datetime, max_attempts: int) -> ClaimResult:
        if line_user_id in self.links:
            return "already_linked"
        failed = [1 for who, at in self.attempts if who == line_user_id and at > now - timedelta(hours=1)]
        if len(failed) >= max_attempts:
            return "locked"
        code = self.codes.get(code_hash)
        if (
            code is not None and code["used_at"] is None and code["expires_at"] > now
            and code["claimed_by"] in (None, line_user_id)
        ):  # fmt: skip
            code.update(claimed_by=line_user_id, claimed_at=now)
            return "claimed"
        self.attempts.append((line_user_id, now))
        self.audit.append({"action": "line_link_failed", "ts": now})
        return "invalid"

    async def confirm(self, line_user_id: str, now: datetime) -> ConfirmResult:
        if line_user_id in self.links:
            return "already_linked"
        waiting = [c for c in self.codes.values()
                   if c["claimed_by"] == line_user_id and c["used_at"] is None and c["expires_at"] > now]  # fmt: skip
        if not waiting:
            return "expired"
        code = max(waiting, key=lambda c: c["claimed_at"])
        if await self.link(code["user_id"]):
            return "already_linked"
        self.links[line_user_id] = {
            "user_id": code["user_id"], "linked_at": now, "notice_version": code["notice_version"],
            "auto_signin": code["notice_version"] != "1",
        }  # fmt: skip
        code["used_at"] = now
        self.audit.append({"action": "line_linked", "target_user_id": code["user_id"], "ts": now})
        return "linked"

    async def resolve(self, line_user_id: str) -> uuid.UUID | None:
        item = self.links.get(line_user_id)
        return item["user_id"] if item else None

    async def unlink(self, user_id: uuid.UUID, now: datetime) -> bool:
        self._expire(user_id, now)
        mine = [k for k, v in self.links.items() if v["user_id"] == user_id]
        for key in mine:
            del self.links[key]
            self.audit.append({"action": "line_unlinked", "target_user_id": user_id, "ts": now})
        self._removed(user_id)
        return bool(mine)

    def _removed(self, user_id: uuid.UUID) -> None:
        for callback in self.on_removed:
            callback(user_id)

    async def purge(self, before: datetime) -> int:
        size = len(self.attempts) + len(self.codes)
        self.attempts[:] = [a for a in self.attempts if a[1] >= before]
        self.codes = {k: c for k, c in self.codes.items() if c["created_at"] >= before or c["expires_at"] >= before}
        return size - len(self.attempts) - len(self.codes)

    def delete_user(self, user_id: uuid.UUID) -> None:
        """アカウントの削除(データベースでは、users の外部キーで消える)。"""
        self.links = {k: v for k, v in self.links.items() if v["user_id"] != user_id}
        self.codes = {k: c for k, c in self.codes.items() if c["user_id"] != user_id}
        self._removed(user_id)
