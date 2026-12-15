"""保存済みの評価の集計(M11 の人間評価を含む)は、古い名前(character_id など)のまま。読むときに新しい名前に直す(persona-terminology.md §5)。"""


def test_saved_rating_snapshot_rows_with_old_names_are_read_with_new_names():
    from mycompanion.account.store import snapshot_row

    old = {"character_id": "minato", "character_version": 3, "overall": 4.5, "n": 10}
    assert snapshot_row(old) == {"persona_id": "minato", "persona_version": 3, "overall": 4.5, "n": 10}
    new = {"persona_id": "minato", "persona_version": 3}
    assert snapshot_row(new) == new


def test_old_api_path_is_gone():
    """古い API のパスは、受け付けない(persona-terminology.md の P-Q3。8段目)。"""
    from tests.test_api_relationship import AUTH, _client

    client = _client()
    assert client.get("/v1/characters", headers=AUTH).status_code == 404
    assert client.get("/v1/personas", headers=AUTH).status_code == 200
