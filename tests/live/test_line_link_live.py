"""LINE との連携の関数(マイグレーション 0024)を、実際の PostgreSQL で確かめる(本体仕様書 §13.4.3)。

Azure の dev 用 DB が必要。既定では実行しない。0024 を流したあとに:

    uv run --env-file <.env> pytest -m azure tests/live/test_line_link_live.py

LINE の識別子は、本物と重ならないテスト用の文字列を使う。終わりに、作った行を消す。
"""

import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from mycompanion.config import PostgresConfig
from mycompanion.db.line_store import PgLineLinkStore
from mycompanion.db.postgres import Database, Scope

pytestmark = pytest.mark.azure


@pytest.fixture
async def env():
    db = Database(PostgresConfig.from_env())
    await db.open(min_size=1, max_size=2)
    users = [await db.resolve_user("test", f"line-test-{uuid.uuid4()}") for _ in range(2)]
    lines = [f"test-{uuid.uuid4().hex}" for _ in range(2)]
    yield db, PgLineLinkStore(db), users, lines
    async with db.pool.connection() as conn:
        await conn.execute("RESET ROLE")
        for line in lines:
            await conn.execute("DELETE FROM line_link_attempts WHERE line_user_hash = line_user_hash(%s)", (line,))
        for user_id in users:
            await conn.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
        await conn.execute("SET ROLE mycompanion_app")
    await db.close()


async def _issue(store: PgLineLinkStore, user_id: uuid.UUID, now: datetime, limit: int = 5) -> tuple[str, str]:
    code_hash = f"test-{uuid.uuid4().hex}"
    return code_hash, await store.issue(user_id, code_hash, "1", now, now + timedelta(minutes=10), limit)


async def test_link_flow_and_isolation(env):
    _, store, (user_a, user_b), (line_1, line_2) = env
    now = datetime.now(UTC)
    old, _ = await _issue(store, user_a, now)
    code, result = await _issue(store, user_a, now)
    assert result == "issued"
    assert await store.claim(line_1, old, now, 5) == "invalid"  # 発行し直すと、前のコードは使えない
    assert await store.confirm(line_1, now) == "expired"
    assert await store.claim(line_1, code, now, 5) == "claimed"
    assert await store.claim(line_2, code, now, 5) == "invalid"
    assert await store.resolve(line_1) is None
    assert await store.confirm(line_1, now + timedelta(minutes=11)) == "expired"
    assert await store.confirm(line_1, now) == "linked"
    assert await store.resolve(line_1) == user_a

    mine = await store.link(user_a)
    assert mine is not None and mine["channel_user_id"] == line_1 and mine["notice_version"] == "1"
    assert await store.link(user_b) is None
    assert (await _issue(store, user_a, now))[1] == "already_linked"
    code_b, _ = await _issue(store, user_b, now)
    assert await store.claim(line_1, code_b, now, 5) == "already_linked"

    assert not await store.unlink(user_b, now)  # ほかのユーザーの連携は、解除できない
    assert await store.resolve(line_1) == user_a
    assert await store.unlink(user_a, now)
    assert await store.resolve(line_1) is None


async def test_limits(env):
    _, store, (user_a, _), (line_1, line_2) = env
    now = datetime.now(UTC)
    assert [(await _issue(store, user_a, now, 2))[1] for _ in range(3)] == ["issued", "issued", "limit"]
    code, result = await _issue(store, user_a, now + timedelta(hours=1, seconds=1), 2)
    assert result == "issued"
    later = now + timedelta(hours=1, seconds=2)
    assert [await store.claim(line_1, "test-none", later, 2) for _ in range(3)] == ["invalid", "invalid", "locked"]
    assert await store.claim(line_1, code, later, 2) == "locked"
    assert await store.claim(line_2, code, later, 2) == "claimed"


async def test_app_role_cannot_write_links_directly(env):
    db, _, (user_a, _), (line_1, _) = env
    statements = [
        ("INSERT INTO channel_identities (channel, channel_user_id, user_id) VALUES ('line', %s, %s)", (line_1, user_a)),
        ("UPDATE link_codes SET claimed_by = 'x' WHERE user_id = %s", (user_a,)),
        ("SELECT * FROM line_link_attempts", ()),
    ]
    for sql, params in statements:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            async with db.scoped_transaction(Scope(user_a)) as conn:
                await conn.execute(sql, params)
