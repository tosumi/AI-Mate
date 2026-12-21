"""LINE との連携(リンクコード方式)のテスト(本体仕様書 §13.4.3、§15.1 の M12 の手順2)。

PostgreSQL の関数(0024)そのものは、`tests/live/test_line_link_live.py` で確かめる。
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from mycompanion.account.service import GUARDIAN, MEMORY, REQUIRED, AccountError, AccountOps
from mycompanion.account.store import InMemoryAccountStore
from mycompanion.api.app import AppDeps, create_app
from mycompanion.api.auth import Principal
from mycompanion.cli import main as cli
from mycompanion.config import EngineSettings
from mycompanion.engine.stores import InMemoryStores
from mycompanion.line.link import (
    CODE_ALPHABET,
    NOTICE_VERSION,
    InMemoryLineLinkStore,
    LineLinkOps,
    display_code,
    friend_url,
    new_code,
    parse_code,
)
from mycompanion.memory.store import InMemoryMemoryStore

USER_A, USER_B = uuid.uuid4(), uuid.uuid4()
LINE_1, LINE_2 = "U" + "1" * 32, "U" + "2" * 32
A, B = {"Authorization": "Bearer a"}, {"Authorization": "Bearer b"}
FRIEND = "https://line.me/R/ti/p/test"
WRONG = "2222-2222"


class Verifier:
    async def verify(self, token: str) -> Principal:
        return Principal(idp="entra_external_id", subject=token)


class Users:
    async def resolve_user(self, idp: str, subject: str) -> uuid.UUID:
        return {"a": USER_A, "b": USER_B}[subject]


def _ops(store: InMemoryLineLinkStore | None = None, url: str | None = FRIEND) -> LineLinkOps:
    return LineLinkOps(store or InMemoryLineLinkStore(), EngineSettings(), url)


async def _code(ops: LineLinkOps, user: uuid.UUID = USER_A) -> str:
    return (await ops.issue(user, NOTICE_VERSION))["code"]


# --- コードの形 ---


def test_code_avoids_confusing_characters_and_accepts_loose_input():
    assert not set("01OIL") & set(CODE_ALPHABET)
    code = new_code()
    assert len(code) == 8 and set(code) <= set(CODE_ALPHABET)
    assert parse_code(display_code(code)) == code
    assert parse_code(" ａｂｃｄ－２３４５ ") == "ABCD2345"  # 全角・小文字・区切り
    for text in ("こんにちは", "ABCD-234", "ABCD-23456", "ABCD-234O", ""):
        assert parse_code(text) is None


def test_friend_url_accepts_only_line():
    assert friend_url(f" {FRIEND} ") == FRIEND and friend_url("https://lin.ee/abc") == "https://lin.ee/abc"
    for raw in (None, "", "http://line.me/x", "https://line.me.example.com/", "javascript:alert(1)"):
        assert friend_url(raw) is None


# --- 発行・確認・解除 ---


async def test_link_needs_both_code_and_confirmation():
    store = InMemoryLineLinkStore()
    ops = _ops(store)
    code = await _code(ops)
    assert code.replace("-", "") not in str(store.codes)  # ハッシュだけを保存する
    assert await ops.confirm(LINE_1) == "expired"  # コードを送る前に、確認だけはできない
    assert await ops.claim(LINE_1, code) == "claimed"
    assert await ops.resolve(LINE_1) is None  # 確認のボタンを押すまで、連携しない
    assert await ops.confirm(LINE_1) == "linked"
    assert await ops.resolve(LINE_1) == USER_A
    status = await ops.status(USER_A)
    assert status["linked"] and LINE_1 not in str(status)  # LINE の識別子は、画面に返さない
    assert store.links[LINE_1]["notice_version"] == NOTICE_VERSION


async def test_code_works_only_once_and_only_for_the_account_that_sent_it():
    ops = _ops()
    code = await _code(ops)
    assert await ops.claim(LINE_1, code) == "claimed"
    assert await ops.claim(LINE_2, code) == "invalid"  # 先に送ったアカウントだけが使える
    assert await ops.confirm(LINE_2) == "expired"
    assert await ops.confirm(LINE_1) == "linked"
    await ops.unlink(USER_A)
    assert await ops.claim(LINE_1, code) == "invalid"  # 使い終わったコード


async def test_expired_and_replaced_codes_are_rejected():
    store = InMemoryLineLinkStore()
    ops = _ops(store)
    old = await _code(ops)
    new = await _code(ops)
    assert await ops.claim(LINE_1, old) == "invalid"  # 発行し直すと、前のコードは使えない
    assert await ops.claim(LINE_1, new) == "claimed"
    for item in store.codes.values():
        item["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
    assert await ops.confirm(LINE_1) == "expired"  # 確認が遅れたとき


async def test_failures_are_counted_per_line_account():
    store = InMemoryLineLinkStore()
    ops = _ops(store)
    code = await _code(ops)
    assert await ops.claim(LINE_1, "こんにちは") is None and store.attempts == []  # ふつうの発話は数えない
    for _ in range(5):
        assert await ops.claim(LINE_1, WRONG) == "invalid"
    assert await ops.claim(LINE_1, code) == "locked"  # 正しいコードでも、上限のあとは通さない
    assert await ops.claim(LINE_2, code) == "claimed"  # ほかのアカウントには影響しない
    assert [a["action"] for a in store.audit] == ["line_link_failed"] * 5
    store.attempts[:] = [(who, at - timedelta(hours=1)) for who, at in store.attempts]
    assert await ops.claim(LINE_1, WRONG) == "invalid"  # 1時間たてば、また試せる


async def test_one_line_account_per_user_and_one_user_per_line_account():
    ops = _ops()
    code_a, code_b = await _code(ops), await _code(ops, USER_B)
    await ops.claim(LINE_1, code_a)
    await ops.confirm(LINE_1)
    assert await ops.claim(LINE_1, code_b) == "already_linked"
    assert await ops.confirm(LINE_1) == "already_linked"
    with pytest.raises(AccountError) as err:
        await _code(ops)  # 連携中は、新しいコードを出さない
    assert err.value.code == "already_linked"
    assert await ops.resolve(LINE_1) == USER_A


async def test_unlink_from_web_and_from_line():
    ops = _ops()
    for from_line in (False, True):
        await ops.claim(LINE_1, await _code(ops))
        await ops.confirm(LINE_1)
        assert await (ops.unlink_from_line(LINE_1) if from_line else ops.unlink(USER_A))
        assert await ops.resolve(LINE_1) is None
    assert not await ops.unlink(USER_A) and not await ops.unlink_from_line(LINE_1)


async def test_unlink_also_cancels_a_waiting_code():
    ops = _ops()
    code = await _code(ops)
    await ops.claim(LINE_1, code)
    await ops.unlink(USER_A)
    assert await ops.confirm(LINE_1) == "expired"


async def test_purge_keeps_recent_records():
    store = InMemoryLineLinkStore()
    ops = _ops(store)
    await _code(ops)
    await ops.claim(LINE_1, WRONG)
    now = datetime.now(UTC)
    assert await store.purge(now - timedelta(hours=24)) == 0
    assert await store.purge(now + timedelta(hours=1)) == 2 and not store.attempts and not store.codes


# --- API ---


@pytest.fixture
def env():
    stores, links = InMemoryStores(), InMemoryLineLinkStore()
    account = AccountOps(InMemoryAccountStore(stores, InMemoryMemoryStore(), line_links=links))
    ops = _ops(links)
    deps = AppDeps(verifier=Verifier(), users=Users(), account=account, line_link=ops, require_consent=True)
    return TestClient(create_app(deps)), ops, deps


def _consent(client: TestClient, headers: dict) -> None:
    client.post("/v1/account/age", json={"adult": True}, headers=headers)
    client.post("/v1/account/consents", json={"types": [*REQUIRED, MEMORY]}, headers=headers)


def _issue(client: TestClient, headers: dict, version: str = NOTICE_VERSION):
    return client.post("/v1/line/link/code", json={"notice_version": version}, headers=headers)


def test_api_requires_sign_in_and_consent(env):
    client, _, _ = env
    assert client.get("/v1/line/link").status_code == 401
    assert client.post("/v1/line/link/code", json={"notice_version": "1"}).status_code == 401
    assert client.delete("/v1/line/link").status_code == 401
    denied = _issue(client, A)
    assert denied.status_code == 403 and denied.json()["code"] == "consent_required"
    # 18歳未満の扱いの人は、保護者の同意の確認も要る
    client.post("/v1/account/consents", json={"types": [*REQUIRED, MEMORY]}, headers=A)
    assert _issue(client, A).status_code == 403
    client.post("/v1/account/consents", json={"types": [GUARDIAN]}, headers=A)
    assert _issue(client, A).status_code == 200


def test_api_rejects_old_notice_and_too_many_codes(env):
    client, _, _ = env
    _consent(client, A)
    _consent(client, B)
    assert _issue(client, A, "0").status_code == 400
    assert [_issue(client, A).status_code for _ in range(6)] == [200] * 5 + [429]
    assert _issue(client, B).status_code == 200  # 上限は、ユーザーごと


async def test_api_link_export_unlink_and_delete_are_isolated_by_user(env):
    client, ops, _ = env
    for headers, line in ((A, LINE_1), (B, LINE_2)):
        _consent(client, headers)
        await ops.claim(line, _issue(client, headers).json()["code"])
        await ops.confirm(line)
    assert _issue(client, A).status_code == 409

    exported = client.get("/v1/account/export", headers=A).json()
    assert exported["line_link"]["channel_user_id"] == LINE_1 and exported["line_link"]["linked_at"]
    assert LINE_2 not in str(exported)

    assert client.delete("/v1/line/link", headers=A).json() == {"unlinked": True}
    assert client.get("/v1/account/export", headers=A).json()["line_link"] is None
    assert client.get("/v1/line/link", headers=B).json()["linked"]  # ほかのユーザーの連携は残る

    assert client.delete("/v1/account?confirm=delete", headers=B).status_code == 200
    assert await ops.resolve(LINE_2) is None


async def test_without_official_account_codes_are_not_issued_but_unlink_works(env):
    client, ops, deps = env
    _consent(client, A)
    await ops.claim(LINE_1, _issue(client, A).json()["code"])
    await ops.confirm(LINE_1)
    deps.line_link = LineLinkOps(ops._store, EngineSettings(), None)
    state = client.get("/v1/line/link", headers=A).json()
    assert not state["enabled"] and state["linked"]
    assert client.delete("/v1/line/link", headers=A).json() == {"unlinked": True}
    assert _issue(client, A).status_code == 503


# --- CLI ---


def test_cli_link_code(monkeypatch):
    state = {"enabled": True, "linked": False, "notice": {"version": "1", "items": ["説明の文"]}}
    calls = []

    def request(_config, method, path, **kwargs):
        calls.append((method, path, kwargs.get("json")))
        if method == "GET":
            return state
        if method == "DELETE":
            return {"unlinked": True}
        return {"code": "ABCD-2345", "expires_at": "2026-12-20T03:00:00+00:00", "add_friend_url": FRIEND}

    monkeypatch.setattr(cli, "_config", lambda _url: None)
    monkeypatch.setattr(cli, "_request", request)
    runner = CliRunner()

    stopped = runner.invoke(cli.app, ["link-code"], input="n\n")
    assert stopped.exit_code == 1 and "説明の文" in stopped.output and len(calls) == 1  # 断ったら、発行しない
    issued = runner.invoke(cli.app, ["link-code"], input="y\n")
    assert issued.exit_code == 0 and "ABCD-2345" in issued.output and FRIEND in issued.output
    assert calls[-1] == ("POST", "/v1/line/link/code", {"notice_version": "1"})

    assert "連携していません" in runner.invoke(cli.app, ["link-code", "--unlink"]).output
    state["linked"] = True
    assert "--unlink" in runner.invoke(cli.app, ["link-code"]).output
    assert "解除しました" in runner.invoke(cli.app, ["link-code", "--unlink", "--yes"]).output
    assert calls[-1][0] == "DELETE"
    state.update(linked=False, enabled=False)
    assert runner.invoke(cli.app, ["link-code"]).exit_code == 1
