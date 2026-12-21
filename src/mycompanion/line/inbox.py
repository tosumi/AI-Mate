"""LINE の発話の受信箱と、選んでいる相手(本体仕様書 §15.1 の M12 の手順3。マイグレーション 0025)。

本文と返信トークンは、処理を終えたら消す。行は24時間残す(再送の重複と、送信取消の対象を見分けるため)。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True)
class Incoming:
    """LINE から届いた、1つの発話。"""

    webhook_event_id: str
    message_id: str
    event_ts: datetime
    text: str
    reply_token: str | None
    received_at: datetime


@dataclass(frozen=True)
class LineState:
    selected_persona_id: str | None = None
    blocked: bool = False
    previous_persona_id: str | None = None
    switched_at: datetime | None = None
    push_enabled: bool = False  # LINE で話しかけを受け取る
    last_message_at: datetime | None = None
    last_proactive_at: datetime | None = None


class LineInbox(Protocol):
    async def state(self, user_id: uuid.UUID) -> LineState: ...

    async def latest_persona(self, user_id: uuid.UUID) -> str | None:
        """(どのチャンネルでも)最後に話したペルソナ。"""
        ...

    async def select(self, user_id: uuid.UUID, persona_id: str, at: datetime) -> None:
        """相手を選ぶ。`at` より新しい切り替えが済んでいれば、何もしない(順序が入れ替わって届いたとき)。"""
        ...

    async def set_push(self, user_id: uuid.UUID, enabled: bool, now: datetime) -> None: ...

    async def touch(self, user_id: uuid.UUID, at: datetime) -> None:
        """ユーザーが LINE で話した時刻を残す。"""
        ...

    async def mark_proactive(self, user_id: uuid.UUID, at: datetime) -> None:
        """LINE で話しかけた時刻を残す。"""
        ...

    async def first_sticker(self, user_id: uuid.UUID, now: datetime) -> bool:
        """スタンプの案内を、まだ出していなければ True(1回だけ)。"""
        ...

    async def waiting(self, user_id: uuid.UUID, persona_id: str) -> tuple[datetime, datetime] | None:
        """未処理の発話の、最初と最後の受信の時刻。なければ None。"""
        ...

    async def set_blocked(self, user_id: uuid.UUID, blocked: bool, now: datetime) -> None: ...

    async def persona_of(self, user_id: uuid.UUID, webhook_event_id: str, message_id: str) -> str | None:
        """すでに受け取った発話なら、そのときの相手。"""
        ...

    async def save(self, user_id: uuid.UUID, persona_id: str, item: Incoming) -> bool:
        """受信箱に入れる。処理するものが残っていれば True。

        再送で、まだ処理していなければ、返信トークンを新しいものに替えて True。処理を始めていれば False。
        """
        ...

    async def claim(self, user_id: uuid.UUID, persona_id: str) -> list[Incoming]:
        """未処理の発話を、すべて「処理中」にして受け取る(発生の時刻の順)。"""
        ...

    async def finish(
        self, user_id: uuid.UUID, persona_id: str, event_ids: list[str], now: datetime,
        session_id: uuid.UUID | None = None, turn_no: int | None = None,
    ) -> None:  # fmt: skip
        """処理を終えた。本文と返信トークンを消し、応答したターンを残す。"""
        ...

    async def discard(self, user_id: uuid.UUID, persona_id: str, message_id: str) -> bool:
        """送信取消: まだ処理を始めていなければ、消して True。"""
        ...

    async def turn_of(self, user_id: uuid.UUID, persona_id: str, message_id: str) -> tuple[uuid.UUID, int] | None:
        """送信取消: その発話に応答したターン(セッションとターン番号)。"""
        ...


class InMemoryLineInbox:
    """テスト用。(user, persona) の分離も再現する。"""

    def __init__(self) -> None:
        self.states: dict[uuid.UUID, LineState] = {}
        self.latest: dict[uuid.UUID, str] = {}
        self.rows: dict[tuple[uuid.UUID, str], dict[str, Any]] = {}
        self.stickers: set[uuid.UUID] = set()

    def delete_user(self, user_id: uuid.UUID) -> None:
        """連携の解除(データベースでは、unlink_my_line が消す)。"""
        self.states.pop(user_id, None)
        self.stickers.discard(user_id)
        self.rows = {key: row for key, row in self.rows.items() if key[0] != user_id}

    async def state(self, user_id: uuid.UUID) -> LineState:
        return self.states.get(user_id, LineState())

    async def latest_persona(self, user_id: uuid.UUID) -> str | None:
        return self.latest.get(user_id)

    async def select(self, user_id: uuid.UUID, persona_id: str, at: datetime) -> None:
        state = await self.state(user_id)
        if state.selected_persona_id == persona_id or (state.switched_at is not None and state.switched_at > at):
            return
        self.states[user_id] = replace(
            state, selected_persona_id=persona_id, previous_persona_id=state.selected_persona_id, switched_at=at
        )

    async def set_push(self, user_id: uuid.UUID, enabled: bool, now: datetime) -> None:
        self.states[user_id] = replace(await self.state(user_id), push_enabled=enabled)

    async def touch(self, user_id: uuid.UUID, at: datetime) -> None:
        if user_id in self.states:
            self.states[user_id] = replace(self.states[user_id], last_message_at=at)

    async def mark_proactive(self, user_id: uuid.UUID, at: datetime) -> None:
        if user_id in self.states:
            self.states[user_id] = replace(self.states[user_id], last_proactive_at=at)

    async def first_sticker(self, user_id: uuid.UUID, now: datetime) -> bool:
        first = user_id not in self.stickers
        self.stickers.add(user_id)
        return first

    async def waiting(self, user_id: uuid.UUID, persona_id: str) -> tuple[datetime, datetime] | None:
        times = [r["item"].received_at for r in self._mine(user_id, persona_id).values() if r["status"] == "received"]
        return (min(times), max(times)) if times else None

    async def set_blocked(self, user_id: uuid.UUID, blocked: bool, now: datetime) -> None:
        self.states[user_id] = replace(await self.state(user_id), blocked=blocked)

    async def persona_of(self, user_id: uuid.UUID, webhook_event_id: str, message_id: str) -> str | None:
        for (owner, event_id), row in self.rows.items():
            if owner == user_id and (event_id == webhook_event_id or row["message_id"] == message_id):
                return row["persona_id"]
        return None

    async def save(self, user_id: uuid.UUID, persona_id: str, item: Incoming) -> bool:
        row = self.rows.get((user_id, item.webhook_event_id))
        if row is not None and (row["persona_id"] != persona_id or row["status"] != "received"):
            return False
        self.rows[(user_id, item.webhook_event_id)] = {
            "persona_id": persona_id, "message_id": item.message_id, "item": item, "status": "received", "turn": None,
        }  # fmt: skip
        return True

    def _mine(self, user_id: uuid.UUID, persona_id: str) -> dict[str, dict[str, Any]]:
        return {e: r for (u, e), r in self.rows.items() if u == user_id and r["persona_id"] == persona_id}

    async def claim(self, user_id: uuid.UUID, persona_id: str) -> list[Incoming]:
        rows = [r for r in self._mine(user_id, persona_id).values() if r["status"] == "received"]
        for row in rows:
            row["status"] = "processing"
        return sorted((r["item"] for r in rows), key=lambda i: (i.event_ts, i.webhook_event_id))

    async def finish(
        self, user_id: uuid.UUID, persona_id: str, event_ids: list[str], now: datetime,
        session_id: uuid.UUID | None = None, turn_no: int | None = None,
    ) -> None:  # fmt: skip
        mine = self._mine(user_id, persona_id)
        for event_id in event_ids:
            if event_id in mine:
                turn = (session_id, turn_no) if session_id is not None else None
                mine[event_id].update(status="done", item=None, turn=turn)  # 本文と返信トークンを消す

    async def discard(self, user_id: uuid.UUID, persona_id: str, message_id: str) -> bool:
        for event_id, row in self._mine(user_id, persona_id).items():
            if row["message_id"] == message_id and row["status"] == "received":
                del self.rows[(user_id, event_id)]
                return True
        return False

    async def turn_of(self, user_id: uuid.UUID, persona_id: str, message_id: str) -> tuple[uuid.UUID, int] | None:
        rows = self._mine(user_id, persona_id).values()
        return next((r["turn"] for r in rows if r["message_id"] == message_id), None)
