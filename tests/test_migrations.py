"""マイグレーションの静的な検査。

実際の PostgreSQL での RLS の検証は、Azure の dev 用 DB に接続するテスト(azure マーカー)で行う。
ここでは、分離の対象から漏れたテーブルがないことを、SQL の文面から確認する。

テーブル・列・関数の名前の変更(`ALTER ... RENAME`)は、順にたどって、いまの名前で検査する。
分離に使う名前(列・設定・関数)は、コードの定数(`mycompanion.db.postgres`)と照らす。
名前を変えるとき(persona-terminology.md)も、このテストは書き換えずに、漏れを見つけられるようにしてある。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from mycompanion.db.migrate import checksum, list_migrations
from mycompanion.db.postgres import SCOPE_COLUMN, SCOPE_FUNCTION, SCOPE_SETTING

# 分離の列として使ったことのある名前(呼び方の統一の前と後)
SCOPE_COLUMN_NAMES = {"character_id", "persona_id"}

# (user_id, 分離の列) で分離しないことを意図しているテーブル(作ったときの名前。名前の変更は _Schema がたどる)
CHARACTER_SCOPE_EXEMPT = {
    "characters",  # ペルソナ定義(全ユーザー共通、読み取りのみ)
    "character_reviews",  # 公開前のレビューの記録(設計用。アプリのロールには読ませない)
    "persona_submissions",  # 0022: 運営者の提出(設計用。関数からだけ読み書きする)
}
# ユーザーのデータを持たず、個別の方針で保護しているテーブル
REFERENCE_TABLES = {
    "characters", "audit_logs", "personality_types", "quiz_bank", "character_reviews",
    "rating_snapshots",  # 0017: 人間評価の集計の保存(件数と平均だけ。関数からだけ読み書きする)
    "persona_submissions",  # 0022: 運営者のペルソナの提出(関数からだけ読み書きする。ユーザーのデータなし)
    "line_push_log",  # 0026: プッシュの通数の枠(どのペルソナかと、本文は持たない。関数からだけ読み書きする)
    "line_link_attempts",  # 0024: リンクコードの失敗の記録(LINE の識別子のハッシュと時刻だけ。関数からだけ読み書きする)
}  # fmt: skip
SCOPED_MARKER = "-- (user_id, character_id) で分離するテーブル"
USER_MARKER = "-- ユーザー単位で分離するテーブル"
# 0003 以降で追加した、ユーザー単位で分離するテーブル(個別の文で方針を付けている)
LATER_USER_TABLES = {
    "user_throttle", "rate_limits", "proactive_quota", "push_subscriptions",  # 0018・0020
    "line_sessions",  # 0027: LINE で入ったセッション(値のハッシュだけ。アプリのロールには権限を与えず、関数だけが使う)
    "line_state",  # 0025: LINE で選んでいる相手(ユーザーごとに1つ。会話の内容は持たない)
}  # fmt: skip
# 0009 以降で追加した、(user_id, character_id) で分離するテーブル
LATER_SCOPED_TABLES = {
    "companion_rule_counters",
    # 0011: トピック別の時系列記憶
    "topic_doc", "topic_doc_source", "topic_entry", "topic_doc_revision", "topic_archive",
    "topic_recall_events",  # 0012
    "response_reports",  # 0014
    "response_ratings",  # 0016
    "proactive_state",  # 0018
    "line_events",  # 0025: LINE の発話の受信箱
}  # fmt: skip


def _sql() -> str:
    return "\n".join(body.replace("\r\n", "\n") for _, body in list_migrations())


def _tables(sql: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in re.finditer(r"CREATE TABLE (\w+) \((.*?)\n\);", sql, re.DOTALL)}


def _policy_list(sql: str, marker: str) -> set[str]:
    block = sql[sql.index(marker) :]
    array = re.search(r"ARRAY ARRAY\[(.*?)\]", block, re.DOTALL).group(1)
    return set(re.findall(r"'(\w+)'", array))


def _columns(body: str) -> set[str]:
    """CREATE TABLE の中身から、列の名前を取り出す(制約の行は除く)。"""
    names = set()
    for line in body.splitlines():
        m = re.match(r"\s+(\w+)\s", line)
        if m and m.group(1).upper() not in {"PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "CONSTRAINT", "EXCLUDE"}:
            names.add(m.group(1))
    return names


@dataclass
class _Schema:
    """マイグレーションを順にたどった結果(テーブルの列、関数の本文、名前の変更)。"""

    columns: dict[str, set[str]] = field(default_factory=dict)
    functions: dict[str, str] = field(default_factory=dict)
    table_renames: dict[str, str] = field(default_factory=dict)  # 作ったときの名前 → いまの名前
    column_renames: dict[str, dict[str, str]] = field(default_factory=dict)  # いまのテーブル → {古い列: 新しい列}
    function_renames: dict[str, str] = field(default_factory=dict)

    def table(self, original: str) -> str:
        """作ったときのテーブルの名前を、いまの名前に直す。"""
        return self.table_renames.get(original, original)

    def effective(self, table: str, text: str) -> str:
        """方針の条件の文面を、名前の変更のあとの名前に直す(PostgreSQL は、名前の変更を方針に反映する)。"""
        for old, new in self.column_renames.get(table, {}).items():
            text = re.sub(rf"\b{old}\b", new, text)
        for old, new in self.function_renames.items():
            text = re.sub(rf"\b{old}\(", f"{new}(", text)
        return text


_STATEMENTS = re.compile(
    r"CREATE TABLE (?P<create>\w+) \((?P<body>.*?)\n\);"
    r"|ALTER TABLE (?:IF EXISTS )?(?P<t_old>\w+) RENAME TO (?P<t_new>\w+);"
    r"|ALTER TABLE (?:IF EXISTS )?(?P<c_table>\w+) RENAME COLUMN (?P<c_old>\w+) TO (?P<c_new>\w+);"
    r"|ALTER TABLE (?P<a_table>\w+)\s+(?P<a_body>ADD COLUMN .*?);"
    r"|CREATE (?:OR REPLACE )?FUNCTION (?P<f_name>\w+)\(.*?\$\$(?P<f_body>.*?)\$\$"
    r"|ALTER FUNCTION (?P<rf_old>\w+)\(\) RENAME TO (?P<rf_new>\w+);",
    re.DOTALL,
)


def _schema() -> _Schema:
    schema = _Schema()
    for m in _STATEMENTS.finditer(_sql()):
        if m.group("create"):
            schema.columns[m.group("create")] = _columns(m.group("body"))
        elif m.group("t_old"):
            old, new = m.group("t_old"), m.group("t_new")
            schema.columns[new] = schema.columns.pop(old)
            schema.column_renames[new] = schema.column_renames.pop(old, {})
            for original, current in list(schema.table_renames.items()):
                if current == old:
                    schema.table_renames[original] = new
            schema.table_renames.setdefault(old, new)
        elif m.group("c_table"):
            table, old, new = m.group("c_table"), m.group("c_old"), m.group("c_new")
            schema.columns[table].remove(old)
            schema.columns[table].add(new)
            schema.column_renames.setdefault(table, {})[old] = new
        elif m.group("a_table"):
            # 1つの文で、いくつも足すことがある(ALTER TABLE t ADD COLUMN a …, ADD COLUMN b …;)
            schema.columns.setdefault(m.group("a_table"), set()).update(re.findall(r"ADD COLUMN (\w+)", m.group("a_body")))
        elif m.group("f_name"):
            schema.functions[m.group("f_name")] = m.group("f_body")
        elif m.group("rf_old"):
            schema.functions[m.group("rf_new")] = schema.functions.pop(m.group("rf_old"))
            schema.function_renames[m.group("rf_old")] = m.group("rf_new")
    return schema


def _scoped_tables(sql: str, schema: _Schema) -> set[str]:
    """(user_id, 分離の列) で分離するテーブル(いまの名前)。"""
    return {schema.table(t) for t in _policy_list(sql, SCOPED_MARKER) | LATER_SCOPED_TABLES}


def _policy_texts(sql: str, schema: _Schema) -> dict[str, str]:
    """分離するテーブルごとの、方針の条件の文面(いまの名前に直したもの)。"""
    texts: dict[str, str] = {}
    block = sql[sql.index(SCOPED_MARKER) :]
    template = re.search(r"'USING \((.*?)\) '\s*'WITH CHECK \((.*?)\)'", block, re.DOTALL)
    for table in _policy_list(sql, SCOPED_MARKER):
        texts[schema.table(table)] = f"USING ({template.group(1)}) WITH CHECK ({template.group(2)})"
    for table in LATER_SCOPED_TABLES:
        policy = f"CREATE POLICY {table}_isolation ON {table} FOR ALL TO mycompanion_app"
        statement = sql[sql.index(policy) :].split(";", 1)[0]
        texts[schema.table(table)] = " ".join(statement.split())
    return {table: schema.effective(table, text) for table, text in texts.items()}


def test_migrations_are_ordered_and_named():
    names = [name for name, _ in list_migrations()]
    assert names and names == sorted(names)
    assert all(re.fullmatch(r"\d{4}_\w+\.sql", name) for name in names)


def test_checksum_ignores_line_endings():
    assert checksum("a\r\nb") == checksum("a\nb")


def test_every_character_scoped_table_has_isolation_policy():
    sql = _sql()
    schema = _schema()
    exempt = {schema.table(t) for t in CHARACTER_SCOPE_EXEMPT}
    with_scope = {name for name, cols in schema.columns.items() if SCOPE_COLUMN in cols}
    assert with_scope - exempt == _scoped_tables(sql, schema)


def test_every_table_has_rls():
    sql = _sql()
    schema = _schema()
    protected = (
        _policy_list(sql, SCOPED_MARKER) | _policy_list(sql, USER_MARKER) | REFERENCE_TABLES | LATER_USER_TABLES
        | LATER_SCOPED_TABLES
    )
    for table in LATER_USER_TABLES:
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in sql
        assert f"CREATE POLICY {table}_isolation ON {table} FOR ALL TO mycompanion_app" in sql
    assert set(schema.columns) == {schema.table(t) for t in protected}
    # どのテーブルも、行レベルセキュリティを有効にしている
    for table in REFERENCE_TABLES:
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in sql


def test_scope_column_name_is_the_same_everywhere():
    """分離の列は、どのテーブルでも、コードの定数と同じ名前(名前の変更の漏れがない)。"""
    schema = _schema()
    for table, cols in schema.columns.items():
        assert cols & SCOPE_COLUMN_NAMES <= {SCOPE_COLUMN}, f"{table} に古い名前の分離の列が残っている"
    # 分離するテーブルは、どれも user_id と分離の列を持つ
    for table in _scoped_tables(_sql(), schema):
        assert {"user_id", SCOPE_COLUMN} <= schema.columns[table], table


def test_scope_function_reads_the_scope_setting():
    """方針が呼ぶ関数は、コードが設定する名前(apply_scope)を読む。関数とコードの名前がずれると、だれの行も見えなくなる。"""
    schema = _schema()
    assert f"current_setting('{SCOPE_SETTING}', true)" in schema.functions[SCOPE_FUNCTION]
    assert "current_setting('app.user_id', true)" in schema.functions["app_user_id"]


def test_every_isolation_policy_checks_user_and_scope():
    """分離するテーブルの方針は、読み(USING)と書き(WITH CHECK)の両方で、ユーザーと分離の列を確かめる。"""
    sql = _sql()
    schema = _schema()
    condition = f"user_id = app_user_id() AND {SCOPE_COLUMN} = {SCOPE_FUNCTION}()"
    texts = _policy_texts(sql, schema)
    assert set(texts) == _scoped_tables(sql, schema)
    for table, text in texts.items():
        assert f"USING ({condition})" in text, table
        assert f"WITH CHECK ({condition})" in text, table


def test_app_role_cannot_bypass_rls():
    sql = _sql()
    assert "CREATE ROLE mycompanion_app NOLOGIN NOBYPASSRLS" in sql


def test_safety_state_is_minimal():
    # user_safety_state は最小限の列だけを持つ(§13.4.6)。列を増やす変更は、ここで止める
    columns = re.findall(r"^\s+(\w+)\s", _tables(_sql())["user_safety_state"], re.MULTILINE)
    assert columns == ["user_id", "last_crisis_signal_at", "exempt_until", "updated_at"]
