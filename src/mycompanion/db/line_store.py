"""LINE との連携の保存先(PostgreSQL。マイグレーション 0024 の関数を呼ぶ。本体仕様書 §13.4.3)。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from mycompanion.db.postgres import Database, Scope
from mycompanion.line.link import ClaimResult, ConfirmResult, IssueResult
from mycompanion.line.signin import CreateResult


class PgLineLinkStore:
    def __init__(self, database: Database) -> None:
        self._db = database

    async def _unscoped(self, sql: str, params: tuple[Any, ...]) -> Any:
        """user_id が分かる前の処理(専用の関数だけを呼ぶ)。"""
        async with self._db.pool.connection() as conn:
            row = await (await conn.execute(sql, params)).fetchone()
        return row[0] if row else None

    async def link(self, user_id: uuid.UUID) -> dict[str, Any] | None:
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            row = await (
                await conn.execute(
                    "SELECT channel_user_id, linked_at, notice_version FROM channel_identities "
                    "WHERE channel = 'line' AND user_id = %s",
                    (user_id,),
                )
            ).fetchone()
        if row is None:
            return None
        return {"channel_user_id": row[0], "linked_at": row[1].isoformat(), "notice_version": row[2]}

    async def issue(
        self, user_id: uuid.UUID, code_hash: str, notice_version: str, now: datetime, expires_at: datetime, limit: int
    ) -> IssueResult:
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            row = await (
                await conn.execute(
                    "SELECT issue_my_line_code(%s, %s, %s, %s, %s)", (code_hash, notice_version, now, expires_at, limit)
                )
            ).fetchone()
        assert row is not None
        return row[0]

    async def claim(self, line_user_id: str, code_hash: str, now: datetime, max_attempts: int) -> ClaimResult:
        return await self._unscoped(
            "SELECT claim_line_code(%s, %s, %s, %s)", (line_user_id, code_hash, now, max_attempts)
        )

    async def confirm(self, line_user_id: str, now: datetime) -> ConfirmResult:
        return await self._unscoped("SELECT confirm_line_link(%s, %s)", (line_user_id, now))

    async def resolve(self, line_user_id: str) -> uuid.UUID | None:
        return await self._unscoped("SELECT resolve_line_user(%s)", (line_user_id,))

    async def unlink(self, user_id: uuid.UUID, now: datetime) -> bool:
        async with self._db.scoped_transaction(Scope(user_id)) as conn:
            row = await (await conn.execute("SELECT unlink_my_line(%s)", (now,))).fetchone()
        return bool(row and row[0])

    async def purge(self, before: datetime) -> int:
        return int(await self._unscoped("SELECT purge_line_link_records(%s)", (before,)) or 0)


class PgLineSessionStore:
    """LINE で入ったセッション(マイグレーション 0027 の関数を呼ぶ。§13.4.8)。"""

    def __init__(self, database: Database) -> None:
        self._db = database

    async def _one(self, sql: str, params: tuple[Any, ...], user_id: uuid.UUID | None = None) -> Any:
        if user_id is not None:
            async with self._db.scoped_transaction(Scope(user_id)) as conn:
                row = await (await conn.execute(sql, params)).fetchone()
        else:  # user_id が分かる前の処理
            async with self._db.pool.connection() as conn:
                row = await (await conn.execute(sql, params)).fetchone()
        return row[0] if row else None

    async def auto_signin(self, user_id: uuid.UUID) -> bool:
        return bool(await self._one("SELECT my_line_auto_signin()", (), user_id))

    async def set_auto_signin(self, user_id: uuid.UUID, enabled: bool, notice_version: str, now: datetime) -> bool:
        sql = "SELECT set_my_line_auto_signin(%s, %s, %s)"
        return bool(await self._one(sql, (enabled, notice_version, now), user_id))

    async def create(self, line_user_id: str, token_hash: str, now: datetime) -> CreateResult:
        return await self._one("SELECT create_line_session(%s, %s, %s)", (line_user_id, token_hash, now))

    async def resolve(self, token_hash: str, now: datetime, idle: int, longest: int) -> uuid.UUID | None:
        return await self._one("SELECT resolve_line_session(%s, %s, %s, %s)", (token_hash, now, idle, longest))

    async def delete(self, token_hash: str) -> None:
        await self._one("SELECT delete_line_session(%s)", (token_hash,))
