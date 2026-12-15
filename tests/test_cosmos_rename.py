"""Cosmos DB の保存済みの文書の名前の書き換え(characterId → personaId。persona-terminology.md の P-Q2)。"""

from mycompanion.db.cosmos_rename import plan

NOW = 1_000_000.0
DAY = 24 * 60 * 60


def _item(**extra):
    return {"id": "1", "userId": "u", "characterId": "minato", "text": "t", "_ts": NOW - 10 * DAY, "_etag": "e", **extra}


def test_renames_and_keeps_the_remaining_ttl():
    action, body = plan(_item(ttl=30 * DAY), NOW, default_ttl=None)
    assert action == "update"
    assert body == {"id": "1", "userId": "u", "personaId": "minato", "text": "t", "ttl": 20 * DAY}


def test_uses_container_default_ttl_when_item_has_none():
    action, body = plan(_item(), NOW, default_ttl=90 * DAY)
    assert action == "update" and body["ttl"] == 80 * DAY


def test_no_ttl_anywhere_keeps_no_ttl():
    for default in (None, -1):
        action, body = plan(_item(), NOW, default_ttl=default)
        assert action == "update" and "ttl" not in body


def test_expired_item_is_deleted_not_extended():
    assert plan(_item(ttl=5 * DAY), NOW, default_ttl=None) == ("delete", None)


def test_already_renamed_item_is_skipped():
    item = _item()
    item["personaId"] = item.pop("characterId")
    assert plan(item, NOW, default_ttl=None) == ("skip", None)


def test_user_id_is_never_changed():
    _, body = plan(_item(ttl=30 * DAY), NOW, default_ttl=None)
    assert body["userId"] == "u"
