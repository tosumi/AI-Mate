"""Cosmos DB のデータアクセス層のテスト(分離の強制。本体仕様書 §13.4.6)。"""

import uuid
from pathlib import Path

import pytest

from mycompanion.config import EngineSettings
from mycompanion.db.cosmos import CONTAINERS, SCOPE_FIELD, USER_FIELD, EventStore, ScopeError, ttl_seconds


class FakeContainer:
    """メモリ上の模擬コンテナ。クエリは、分離の項目(USER_FIELD・SCOPE_FIELD)と id の等値条件だけを解釈する。"""

    def __init__(self):
        self.items: dict[tuple[str, str], dict] = {}

    async def upsert_item(self, body):
        self.items[(body[USER_FIELD], body["id"])] = dict(body)
        return body

    def query_items(self, query, *, parameters, partition_key):
        params = {p["name"]: p["value"] for p in parameters}

        async def gen():
            for (uid, _), item in list(self.items.items()):
                if uid != partition_key:
                    continue
                if "@scopeId" in query:
                    # クエリが、定数の名前の項目で絞っていること(名前を変えたときの書き換えの漏れを見つける)
                    assert f"c.{SCOPE_FIELD} = @scopeId" in query
                    if item.get(SCOPE_FIELD) != params["@scopeId"]:
                        continue
                if "@id" in query and item["id"] != params["@id"]:
                    continue
                yield dict(item)

        return gen()

    async def delete_item(self, item, partition_key):
        del self.items[(partition_key, item)]


USER_A, USER_B = uuid.uuid4(), uuid.uuid4()


async def _collect(aiter):
    return [item async for item in aiter]


async def test_put_forces_scope_fields_and_ttl():
    store = EventStore(FakeContainer(), ttl_seconds=60)
    saved = await store.put(USER_A, "char_1", {USER_FIELD: str(USER_B), SCOPE_FIELD: "char_x", "text": "t"})
    assert saved[USER_FIELD] == str(USER_A) and saved[SCOPE_FIELD] == "char_1"
    assert saved["ttl"] == 60 and saved["id"]


def test_every_container_has_a_retention_period():
    """どのコンテナの項目も、期限で消える(既定: 会話 30日、感情の推定 90日、安全とセキュリティの記録 90日)。"""
    day = 24 * 60 * 60
    assert {name: ttl_seconds(name, EngineSettings()) // day for name in CONTAINERS} == {
        "turns": 30,
        "emotion_events": 90,
        "security_events": 90,
    }
    assert ttl_seconds("emotion_events", EngineSettings(emotion_events_retention_days=7)) == 7 * day


def test_existing_emotion_events_expire_at_the_same_period():
    """期限のない今までの記録は、コンテナの既定の TTL(IaC)で消える。設定の既定値とそろえる。"""
    bicep = (Path(__file__).parents[1] / "infra" / "main.bicep").read_text(encoding="utf-8")
    assert f"var emotionEventsTtlSeconds = {ttl_seconds('emotion_events', EngineSettings())}" in bicep


async def test_query_is_isolated_by_user_and_persona():
    store = EventStore(FakeContainer())
    await store.put(USER_A, "char_1", {"id": "1"})
    await store.put(USER_A, "char_2", {"id": "2"})
    await store.put(USER_B, "char_1", {"id": "3"})
    assert [i["id"] for i in await _collect(store.query(USER_A, "char_1"))] == ["1"]
    assert [i["id"] for i in await _collect(store.query(USER_A, "char_2"))] == ["2"]
    assert [i["id"] for i in await _collect(store.query(USER_B, "char_1"))] == ["3"]


@pytest.mark.parametrize("user_id, persona_id", [(None, "char_1"), (USER_A, ""), (USER_A, None)])
async def test_scope_is_mandatory(user_id, persona_id):
    store = EventStore(FakeContainer())
    with pytest.raises(ScopeError):
        await store.put(user_id, persona_id, {})
    with pytest.raises(ScopeError):
        await _collect(store.query(user_id, persona_id))
    with pytest.raises(ScopeError):
        await store.delete(user_id, persona_id, "1")


async def test_delete_cannot_cross_persona():
    container = FakeContainer()
    store = EventStore(container)
    await store.put(USER_A, "char_1", {"id": "1"})
    # 同じユーザーの別のペルソナからは削除できない
    assert await store.delete(USER_A, "char_2", "1") is False
    assert len(container.items) == 1
    assert await store.delete(USER_A, "char_1", "1") is True
    assert container.items == {}


async def test_account_deletion_removes_only_that_user():
    container = FakeContainer()
    store = EventStore(container)
    await store.put(USER_A, "char_1", {"id": "1"})
    await store.put(USER_A, "char_2", {"id": "2"})
    await store.put(USER_B, "char_1", {"id": "3"})
    assert await store.delete_all_for_user(USER_A) == 2
    assert await store.delete_all_for_user(USER_A) == 0  # 冪等
    assert [k[1] for k in container.items] == ["3"]


def test_scope_field_names():
    """分離の項目の名前(パーティションキーは userId。もう1つは、呼び方の統一で characterId から personaId に変えた)。"""
    assert USER_FIELD == "userId"
    assert SCOPE_FIELD == "personaId"


async def test_query_without_scope_field_is_never_returned():
    """分離の項目がない文書(名前を変えたあとに残った古い文書など)は、どのスコープでも返さない。"""
    container = FakeContainer()
    store = EventStore(container)
    await store.put(USER_A, "char_1", {"id": "1"})
    del container.items[(str(USER_A), "1")][SCOPE_FIELD]
    assert await _collect(store.query(USER_A, "char_1")) == []
