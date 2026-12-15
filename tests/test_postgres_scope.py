"""行レベルセキュリティのスコープの設定(apply_scope。本体仕様書 §13.4.6)。"""

import uuid

from mycompanion.db.postgres import SCOPE_SETTING, Scope, apply_scope


class _RecordingConnection:
    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []

    async def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))


async def test_apply_scope_sets_user_and_scope_for_this_transaction_only():
    conn = _RecordingConnection()
    user = uuid.uuid4()
    await apply_scope(conn, Scope(user, "char_1"))
    settings = {params[0] if "%s, %s" in sql else sql.split("'")[1]: params[-1] for sql, params in conn.calls}
    # 方針が読む名前(SCOPE_SETTING)に設定する。どれもトランザクションの終わりで消える(第3引数 true)
    assert settings == {"app.user_id": str(user), SCOPE_SETTING: "char_1"}
    assert all(sql.rstrip(")").endswith("true") for sql, _ in conn.calls)


async def test_apply_scope_without_persona_matches_no_scoped_rows():
    conn = _RecordingConnection()
    await apply_scope(conn, Scope(uuid.uuid4(), None))
    # 空の文字列は、関数で NULL になり、どの行にも一致しない
    assert conn.calls[-1][1][-1] == ""
