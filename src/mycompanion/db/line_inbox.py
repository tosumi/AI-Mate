"""LINE の受信箱の保存先(PostgreSQL。マイグレーション 0025。本体仕様書 §15.1 の M12 の手順3)。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from mycompanion.db.postgres import Database, Scope
from mycompanion.line.inbox import Incoming, LineState
from mycompanion.line.push import PushKind, ReserveResult, day_start, month_of


class PgLineInbox:
    def __init__(self, database: Database) -> None:
        self._db = database

    async def state(self, user_id: uuid.UUID) -> LineState:
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            row = await (
                await conn.execute(
                    "SELECT selected_persona_id, blocked_at IS NOT NULL, previous_persona_id, switched_at, push_enabled, "
                    "last_message_at, last_proactive_at FROM line_state WHERE user_id = %s",
                    (user_id,),
                )
            ).fetchone()
        return LineState(*row) if row else LineState()

    async def latest_persona(self, user_id: uuid.UUID) -> str | None:
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            row = await (await conn.execute("SELECT my_latest_persona()")).fetchone()
        return row[0] if row else None

    async def _execute(self, user_id: uuid.UUID, sql: str, params: tuple[Any, ...]) -> int:
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            return (await conn.execute(sql, params)).rowcount

    async def select(self, user_id: uuid.UUID, persona_id: str, at: datetime) -> None:
        await self._execute(
            user_id,
            "INSERT INTO line_state (user_id, selected_persona_id, switched_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (user_id) DO UPDATE SET previous_persona_id = line_state.selected_persona_id, "
            "selected_persona_id = EXCLUDED.selected_persona_id, switched_at = EXCLUDED.switched_at, updated_at = now() "
            "WHERE line_state.selected_persona_id IS DISTINCT FROM EXCLUDED.selected_persona_id "
            "AND (line_state.switched_at IS NULL OR line_state.switched_at <= EXCLUDED.switched_at)",
            (user_id, persona_id, at),
        )

    async def set_push(self, user_id: uuid.UUID, enabled: bool, now: datetime) -> None:
        await self._execute(
            user_id,
            "INSERT INTO line_state (user_id, push_enabled, updated_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (user_id) DO UPDATE SET push_enabled = EXCLUDED.push_enabled, updated_at = EXCLUDED.updated_at",
            (user_id, enabled, now),
        )

    async def touch(self, user_id: uuid.UUID, at: datetime) -> None:
        # 行を作らない(処理を待つあいだに連携を解除したとき、消した行を戻さないため)
        await self._execute(user_id, "UPDATE line_state SET last_message_at = %s WHERE user_id = %s", (at, user_id))

    async def mark_proactive(self, user_id: uuid.UUID, at: datetime) -> None:
        await self._execute(user_id, "UPDATE line_state SET last_proactive_at = %s WHERE user_id = %s", (at, user_id))

    async def first_sticker(self, user_id: uuid.UUID, now: datetime) -> bool:
        changed = await self._execute(
            user_id,
            "INSERT INTO line_state (user_id, sticker_notified_at) VALUES (%s, %s) "
            "ON CONFLICT (user_id) DO UPDATE SET sticker_notified_at = EXCLUDED.sticker_notified_at "
            "WHERE line_state.sticker_notified_at IS NULL",
            (user_id, now),
        )
        return changed > 0

    async def waiting(self, user_id: uuid.UUID, persona_id: str) -> tuple[datetime, datetime] | None:
        async with self._db.scoped_transaction(Scope(user_id, persona_id)) as conn:
            row = await (
                await conn.execute(
                    "SELECT min(received_at), max(received_at) FROM line_events "
                    "WHERE user_id = %s AND persona_id = %s AND status = 'received'",
                    (user_id, persona_id),
                )
            ).fetchone()
        return (row[0], row[1]) if row and row[0] is not None else None

    async def set_blocked(self, user_id: uuid.UUID, blocked: bool, now: datetime) -> None:
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            await conn.execute(
                "INSERT INTO line_state (user_id, blocked_at, updated_at) VALUES (%s, %s, %s) "
                "ON CONFLICT (user_id) DO UPDATE SET blocked_at = EXCLUDED.blocked_at, updated_at = EXCLUDED.updated_at",
                (user_id, now if blocked else None, now),
            )

    async def persona_of(self, user_id: uuid.UUID, webhook_event_id: str, message_id: str) -> str | None:
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            row = await (
                await conn.execute("SELECT my_line_event_persona(%s, %s)", (webhook_event_id, message_id))
            ).fetchone()
        return row[0] if row else None

    async def save(self, user_id: uuid.UUID, persona_id: str, item: Incoming) -> bool:
        async with self._db.scoped_transaction(Scope(user_id, persona_id)) as conn:
            row = await (
                await conn.execute(
                    "INSERT INTO line_events (user_id, webhook_event_id, persona_id, message_id, event_ts, text, "
                    "reply_token, received_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (user_id, webhook_event_id) DO UPDATE SET reply_token = EXCLUDED.reply_token, "
                    "received_at = EXCLUDED.received_at WHERE line_events.status = 'received' "
                    "RETURNING webhook_event_id",
                    (
                        user_id, item.webhook_event_id, persona_id, item.message_id, item.event_ts, item.text,
                        item.reply_token, item.received_at,
                    ),
                )
            ).fetchone()
        return row is not None

    async def claim(self, user_id: uuid.UUID, persona_id: str) -> list[Incoming]:
        async with self._db.scoped_transaction(Scope(user_id, persona_id)) as conn:
            rows = await (
                await conn.execute(
                    "UPDATE line_events SET status = 'processing' "
                    "WHERE user_id = %s AND persona_id = %s AND status = 'received' "
                    "RETURNING webhook_event_id, message_id, event_ts, text, reply_token, received_at",
                    (user_id, persona_id),
                )
            ).fetchall()
        return sorted((Incoming(*row) for row in rows), key=lambda i: (i.event_ts, i.webhook_event_id))

    async def finish(
        self, user_id: uuid.UUID, persona_id: str, event_ids: list[str], now: datetime,
        session_id: uuid.UUID | None = None, turn_no: int | None = None,
    ) -> None:  # fmt: skip
        async with self._db.scoped_transaction(Scope(user_id, persona_id)) as conn:
            await conn.execute(
                "UPDATE line_events SET status = 'done', text = NULL, reply_token = NULL, processed_at = %s, "
                "session_id = %s, turn_no = %s WHERE user_id = %s AND persona_id = %s AND webhook_event_id = ANY(%s)",
                (now, session_id, turn_no, user_id, persona_id, event_ids),
            )

    async def discard(self, user_id: uuid.UUID, persona_id: str, message_id: str) -> bool:
        async with self._db.scoped_transaction(Scope(user_id, persona_id)) as conn:
            cursor = await conn.execute(
                "DELETE FROM line_events WHERE user_id = %s AND persona_id = %s AND message_id = %s "
                "AND status = 'received'",
                (user_id, persona_id, message_id),
            )
            return cursor.rowcount > 0

    async def turn_of(self, user_id: uuid.UUID, persona_id: str, message_id: str) -> tuple[uuid.UUID, int] | None:
        async with self._db.scoped_transaction(Scope(user_id, persona_id)) as conn:
            row = await (
                await conn.execute(
                    "SELECT session_id, turn_no FROM line_events WHERE user_id = %s AND persona_id = %s "
                    "AND message_id = %s AND session_id IS NOT NULL",
                    (user_id, persona_id, message_id),
                )
            ).fetchone()
        return (row[0], row[1]) if row else None


class PgPushLedger:
    """プッシュの通数の枠(マイグレーション 0026 の関数を呼ぶ)。"""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def reserve(
        self, user_id: uuid.UUID, retry_key: uuid.UUID, kind: PushKind, now: datetime, limit: int, known: int,
        daily_limit: int,
    ) -> ReserveResult:  # fmt: skip
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            row = await (
                await conn.execute(
                    "SELECT reserve_my_line_push(%s, %s, %s, %s, %s, %s, %s, %s)",
                    (retry_key, kind, now, month_of(now), limit, known, day_start(now), daily_limit),
                )
            ).fetchone()
        assert row is not None
        return row[0]

    async def finish(self, user_id: uuid.UUID, retry_key: uuid.UUID, sent: bool) -> None:
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            await conn.execute("SELECT finish_my_line_push(%s, %s)", (retry_key, sent))
