"""LINE で入ったセッションの関数(マイグレーション 0027)を、実際の PostgreSQL で確かめる(本体仕様書 §13.4.8)。

Azure の dev 用 DB が必要。既定では実行しない。0027 を流したあとに:

    uv run --env-file <.env> pytest -m azure tests/live/test_line_signin_live.py

LINE の識別子は、本物と重ならないテスト用の文字列を使う。終わりに、作った行を消す。
"""

import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from mycompanion.db.line_store import PgLineLinkStore, PgLineSessionStore
from mycompanion.db.postgres import Database, Scope
from tests.live.test_line_link_live import env  # noqa: F401 - 同じ準備と片付けを使う

pytestmark = pytest.mark.azure
IDLE, LONGEST = 1800, 43200


async def _join(links: PgLineLinkStore, user_id: uuid.UUID, line: str, notice: str, now: datetime) -> None:
    code_hash = f"test-{uuid.uuid4().hex}"
    assert await links.issue(user_id, code_hash, notice, now, now + timedelta(minutes=10), 5) == "issued"
    assert await links.claim(line, code_hash, now, 5) == "claimed" and await links.confirm(line, now) == "linked"


async def test_session_lifecycle(env):  # noqa: F811
    db, links, (user_a, user_b), (line_1, line_2) = env
    store, now = PgLineSessionStore(db), datetime.now(UTC)
    tokens = [f"test-{uuid.uuid4().hex}" for _ in range(4)]
    assert await store.create(line_1, tokens[0], now) == "not_linked"
    await _join(links, user_a, line_1, "2", now)
    await _join(links, user_b, line_2, "1", now)
    assert await store.auto_signin(user_a) and not await store.auto_signin(user_b)  # 版 1 の説明なら、オフ
    assert await store.create(line_2, tokens[0], now) == "off"

    assert await store.create(line_1, tokens[0], now) == "created"
    assert await store.resolve(tokens[0], now + timedelta(minutes=29), IDLE, LONGEST) == user_a
    assert await store.resolve(tokens[0], now + timedelta(minutes=58), IDLE, LONGEST) == user_a  # 使うと延びる
    assert await store.resolve(tokens[0], now + timedelta(minutes=89), IDLE, LONGEST) is None
    assert await store.resolve(tokens[0], now + timedelta(hours=12), 10**6, LONGEST) is None
    assert await store.resolve("test-none", now, IDLE, LONGEST) is None

    assert await store.create(line_1, tokens[1], now) == "created"
    await store.delete(tokens[1])
    assert await store.resolve(tokens[1], now, IDLE, LONGEST) is None
    assert await store.set_auto_signin(user_a, False, "", now)
    assert await store.resolve(tokens[0], now, IDLE, LONGEST) is None
    assert await store.set_auto_signin(user_a, True, "2", now)
    assert await store.resolve(tokens[0], now, IDLE, LONGEST) is None  # オフにしたときに、消えている

    assert await store.create(line_1, tokens[2], now) == "created"
    assert await links.unlink(user_a, now) and await store.resolve(tokens[2], now, IDLE, LONGEST) is None
    assert not await store.set_auto_signin(user_a, True, "2", now)
    await _join(links, user_a, line_1, "2", now)
    assert await store.resolve(tokens[2], now, IDLE, LONGEST) is None  # 連携し直しても、戻らない


async def test_app_role_cannot_touch_sessions_directly(env):  # noqa: F811
    db: Database = env[0]
    for sql in ("SELECT * FROM line_sessions", "DELETE FROM line_sessions", "UPDATE channel_identities SET auto_signin = true"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            async with db.scoped_transaction(Scope(env[2][0])) as conn:
                await conn.execute(sql)
