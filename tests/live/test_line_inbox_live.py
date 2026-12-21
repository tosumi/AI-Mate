"""LINE の受信箱(マイグレーション 0025・0026)を、実際の PostgreSQL で確かめる(本体仕様書 §15.1 の M12 の手順3)。

Azure の dev 用 DB が必要。既定では実行しない。0026 を流したあとに:

    uv run --env-file <.env> pytest -m azure tests/live/test_line_inbox_live.py

テスト用のユーザーと、本物と重ならない識別子を使う。終わりに、作った行を消す。
"""

import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from mycompanion.config import PostgresConfig
from mycompanion.db.line_inbox import PgLineInbox, PgPushLedger
from mycompanion.db.line_store import PgLineLinkStore
from mycompanion.db.postgres import Database, Scope
from mycompanion.line.inbox import Incoming

pytestmark = pytest.mark.azure


@pytest.fixture
async def env():
    db = Database(PostgresConfig.from_env())
    await db.open(min_size=1, max_size=2)
    users = [await db.resolve_user("test", f"line-test-{uuid.uuid4()}") for _ in range(2)]
    yield db, PgLineInbox(db), users
    async with db.pool.connection() as conn:
        await conn.execute("RESET ROLE")
        for user_id in users:
            await conn.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
        await conn.execute("SET ROLE mycompanion_app")
    await db.close()


def _item(number: int, now: datetime, token: str = "rt", received: datetime | None = None) -> Incoming:
    return Incoming(f"ev{number}", f"m{number}", now + timedelta(seconds=number), f"発話{number}", token, received or now)


async def test_inbox_flow(env):
    db, inbox, (user, _) = env
    now = datetime.now(UTC)
    assert await inbox.save(user, "char_1", _item(2, now)) and await inbox.save(user, "char_1", _item(1, now))
    assert await inbox.save(user, "char_1", _item(1, now, "rt-new"))  # 再送: トークンを替える
    assert await inbox.persona_of(user, "ev1", "") == "char_1" and await inbox.persona_of(user, "", "m2") == "char_1"
    items = await inbox.claim(user, "char_1")
    assert [(i.text, i.reply_token) for i in items] == [("発話1", "rt-new"), ("発話2", "rt")]
    assert await inbox.claim(user, "char_1") == []  # 2回は受け取れない
    assert not await inbox.save(user, "char_1", _item(1, now))  # 処理を始めたあとの再送
    assert not await inbox.discard(user, "char_1", "m1")
    session = uuid.uuid4()
    await inbox.finish(user, "char_1", ["ev1", "ev2"], now, session, 3)
    assert await inbox.turn_of(user, "char_1", "m1") == (session, 3)
    async with db.scoped_transaction(Scope(user, "char_1")) as conn:
        rows = await (await conn.execute("SELECT text, reply_token, status FROM line_events")).fetchall()
    assert rows == [(None, None, "done")] * 2
    assert await inbox.save(user, "char_1", _item(3, now)) and await inbox.discard(user, "char_1", "m3")
    assert await inbox.claim(user, "char_1") == []


async def test_isolation_by_user_and_persona(env):
    db, inbox, (user_a, user_b) = env
    now = datetime.now(UTC)
    await inbox.save(user_a, "char_1", _item(1, now))
    assert await inbox.claim(user_a, "char_2") == [] and await inbox.claim(user_b, "char_1") == []
    assert await inbox.persona_of(user_b, "ev1", "m1") is None
    assert not await inbox.discard(user_b, "char_1", "m1") and not await inbox.discard(user_a, "char_2", "m1")
    assert await inbox.save(user_b, "char_1", _item(1, now))  # 同じ ID でも、ユーザーごとに別の行
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        async with db.scoped_transaction(Scope(user_a, "char_1")) as conn:
            await conn.execute("UPDATE line_events SET persona_id = 'char_2'")


async def test_state_and_default_partner(env):
    db, inbox, (user_a, user_b) = env
    now = datetime.now(UTC)
    assert (await inbox.state(user_a)).selected_persona_id is None and await inbox.latest_persona(user_a) is None
    for persona, minutes in (("char_1", 5), ("char_2", 1)):
        async with db.scoped_transaction(Scope(user_a, persona)) as conn:
            await conn.execute(
                "INSERT INTO sessions (user_id, persona_id, channel, last_activity_at) VALUES (%s, %s, 'web', %s)",
                (user_a, persona, now - timedelta(minutes=minutes)),
            )
    assert await inbox.latest_persona(user_a) == "char_2" and await inbox.latest_persona(user_b) is None
    await inbox.select(user_a, "char_2", now)
    await inbox.set_blocked(user_a, True, now)
    state = await inbox.state(user_a)
    assert state.selected_persona_id == "char_2" and state.blocked
    await inbox.set_blocked(user_a, False, now)
    assert not (await inbox.state(user_a)).blocked and (await inbox.state(user_b)).selected_persona_id is None


async def test_unlink_and_purge_clear_the_inbox(env):
    _, inbox, (user_a, user_b) = env
    db = inbox._db
    links = PgLineLinkStore(db)
    now = datetime.now(UTC)
    for user in (user_a, user_b):
        await inbox.save(user, "char_1", _item(1, now))
        await inbox.select(user, "char_1", now)
    await links.unlink(user_a, now)
    assert await inbox.persona_of(user_a, "ev1", "") is None and (await inbox.state(user_a)).selected_persona_id is None
    assert await inbox.persona_of(user_b, "ev1", "") == "char_1"
    old = now - timedelta(days=400)  # ほかの行を消さないよう、十分に古い時刻で確かめる
    await inbox.save(user_b, "char_1", _item(2, old, received=old))
    assert await links.purge(now - timedelta(days=399)) >= 1
    assert await inbox.persona_of(user_b, "ev2", "") is None and await inbox.persona_of(user_b, "ev1", "") == "char_1"


async def test_switching_push_setting_and_stickers(env):
    """相手の切り替え、話しかけの設定、スタンプの案内(0026)。"""
    _, inbox, (user, other) = env
    now = datetime.now(UTC)
    await inbox.select(user, "char_1", now)
    await inbox.select(user, "char_2", now + timedelta(seconds=2))
    await inbox.select(user, "char_1", now + timedelta(seconds=1))  # 古い切り替えが、あとから届いた
    state = await inbox.state(user)
    assert (state.selected_persona_id, state.previous_persona_id) == ("char_2", "char_1")
    assert state.switched_at == now + timedelta(seconds=2) and not state.push_enabled
    await inbox.set_push(user, True, now)
    await inbox.touch(user, now)
    await inbox.mark_proactive(user, now)
    state = await inbox.state(user)
    assert state.push_enabled and state.last_message_at == now and state.last_proactive_at == now
    await inbox.touch(other, now)  # 行がなければ、作らない
    assert (await inbox.state(other)).last_message_at is None
    assert await inbox.first_sticker(user, now) and not await inbox.first_sticker(user, now)
    assert await inbox.waiting(user, "char_1") is None
    await inbox.save(user, "char_1", _item(1, now))
    await inbox.save(user, "char_1", _item(2, now, received=now + timedelta(seconds=3)))
    assert await inbox.waiting(user, "char_1") == (now, now + timedelta(seconds=3))
    assert await inbox.waiting(user, "char_2") is None and await inbox.waiting(other, "char_1") is None


async def test_push_quota(env):
    """通数の枠(0026)。ほかの月の記録と混ざらないよう、遠い過去の月で確かめ、最後に消す。"""
    db, _, (user, other) = env
    ledger = PgPushLedger(db)
    now = datetime(2001, 1, 15, 3, 0, tzinfo=UTC)
    keys = [uuid.uuid4() for _ in range(6)]

    async def reserve(who, key, kind="reply", limit=3, known=0):
        return await ledger.reserve(who, key, kind, now, limit, known, 1)

    try:
        assert await reserve(user, keys[0], "proactive") == "ok"
        assert await reserve(user, keys[0], "proactive") == "duplicate"
        assert await reserve(user, keys[1], "proactive") == "daily"
        assert await reserve(other, keys[1], "proactive") == "ok"
        assert await reserve(user, keys[2], known=3) == "quota"  # LINE の側の数のほうが大きい
        assert await reserve(user, keys[2]) == "ok"
        assert await reserve(other, keys[3]) == "quota"  # 上限は、全員の合計
        await ledger.finish(other, keys[2], False)  # ほかの人の枠は、戻せない
        assert await reserve(other, keys[3]) == "quota"
        await ledger.finish(user, keys[2], False)
        assert await reserve(other, keys[3]) == "ok"
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            async with db.scoped_transaction(Scope(user)) as conn:
                await conn.execute("SELECT * FROM line_push_log")
    finally:
        async with db.pool.connection() as conn:
            await conn.execute("RESET ROLE")
            await conn.execute("DELETE FROM line_push_log WHERE retry_key = ANY(%s)", (keys,))
            await conn.execute("SET ROLE mycompanion_app")
