"""LINE から Web を開いたときのサインイン(本体仕様書 §13.4.8)。LINE の API は、偽のサーバーに置き換える。

PostgreSQL の関数(0027)そのものは、`tests/live/test_line_signin_live.py` で確かめる。
"""

import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from mycompanion.account.service import AccountOps
from mycompanion.account.store import InMemoryAccountStore
from mycompanion.api.app import AppDeps, create_app
from mycompanion.engine.stores import InMemoryStores
from mycompanion.line.client import ChannelSecret
from mycompanion.line.link import InMemoryLineLinkStore, LineLinkOps
from mycompanion.line.signin import ATTEMPTS_PER_MINUTE, InMemoryLineSessionStore, LineSignin
from mycompanion.memory.store import InMemoryMemoryStore
from tests.test_line_link import FRIEND, LINE_1, LINE_2, USER_A, A, Users, Verifier, _code
from tests.test_memory import SETTINGS

CHANNEL = "2000000001"
WEB = "https://web.example"
BODY = {"code": "code-1", "code_verifier": "v" * 43, "nonce": "n" * 32, "redirect_uri": f"{WEB}/chat"}


class FakeLogin:
    """LINE ログインの代わり。コードは1回だけ使える。"""

    def __init__(self) -> None:
        self.codes = {"code-1": LINE_1, "code-2": LINE_1, "code-3": LINE_1, "other": LINE_2}
        self.claims: dict = {}  # ID トークンの中身の上書き
        self.forms: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.forms.append(form)
        if request.url.path == "/oauth2/v2.1/token":
            line_user = self.codes.pop(form["code"], None)
            if line_user is None or form["client_secret"] != "secret":
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"id_token": line_user, "access_token": "must-not-leak"})
        assert request.url.path == "/oauth2/v2.1/verify"
        claims = {"sub": form["id_token"], "aud": form["client_id"], "nonce": form["nonce"], **self.claims}
        return httpx.Response(200, json=claims)


class Setup:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 26, 3, 0, tzinfo=UTC)
        self.line = FakeLogin()
        self.links = InMemoryLineLinkStore()
        self.link = LineLinkOps(self.links, SETTINGS, FRIEND)
        self.store = InMemoryLineSessionStore(self.links)

        async def secret() -> str:
            return "secret"

        self.signin = LineSignin(
            CHANNEL, ChannelSecret(secret), self.store, SETTINGS, (WEB,),
            httpx.AsyncClient(transport=httpx.MockTransport(self.line)), clock=lambda: self.now,
        )  # fmt: skip
        account = AccountOps(InMemoryAccountStore(InMemoryStores(), InMemoryMemoryStore(), self.links))
        self.deps = AppDeps(
            verifier=Verifier(), users=Users(), account=account, line_link=self.link, line_signin=self.signin
        )
        self.http = TestClient(create_app(self.deps))

    async def join(self) -> None:
        assert await self.link.claim(LINE_1, await _code(self.link)) == "claimed"
        assert await self.link.confirm(LINE_1) == "linked"

    def login(self, **changes) -> httpx.Response:
        return self.http.post("/v1/line/signin", json={**BODY, **changes})

    def me(self, headers: dict) -> httpx.Response:
        return self.http.get("/v1/me", headers=headers)


def _auth(response: httpx.Response) -> dict:
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


@pytest.fixture
def env():
    return Setup()


async def test_linked_user_signs_in_without_leaking_tokens(env):
    await env.join()
    assert env.http.get("/v1/line/signin").json() == {"channel_id": CHANNEL}
    response = env.login()
    headers = _auth(response)
    assert env.me(headers).json() == {"user_id": str(USER_A)}
    assert set(response.json()) == {"token", "idle_seconds", "max_seconds"}
    assert LINE_1 not in response.text and "must-not-leak" not in response.text
    assert response.json()["token"] not in str(env.store.sessions)  # ハッシュだけを保存する
    exchange, verify = env.line.forms
    assert exchange["code_verifier"] == BODY["code_verifier"] and exchange["redirect_uri"] == BODY["redirect_uri"]
    assert verify["client_id"] == CHANNEL and verify["nonce"] == BODY["nonce"]


async def test_unlinked_or_disabled_line_account_cannot_sign_in(env):
    response = env.login()
    assert response.status_code == 403 and "連携していません" in response.json()["message"] and not env.store.sessions
    await env.join()
    assert env.login(code="other").status_code == 403  # ほかの人の LINE
    await env.signin.set_auto_signin(USER_A, False, "")
    response = env.login(code="code-2")
    assert response.status_code == 403 and "オフ" in response.json()["message"] and not env.store.sessions


async def test_bad_code_nonce_audience_and_redirect_are_refused(env):
    await env.join()
    _auth(env.login())
    assert env.login().status_code == 403  # 使ったコード
    for claims in ({"aud": "other"}, {"nonce": "x" * 32}, {"sub": None}):
        env.line.codes["again"] = LINE_1
        env.line.claims = claims
        assert env.login(code="again").status_code == 403, claims
    count = len(env.line.forms)
    assert env.login(code="code-2", redirect_uri="https://evil.example/chat").status_code == 403
    assert env.login(code="code-2", code_verifier="short").status_code == 422
    assert len(env.line.forms) == count and len(env.store.sessions) == 1  # LINE にも聞かない


async def test_session_expires_by_idle_and_by_age(env):
    await env.join()
    headers = _auth(env.login())
    for _ in range(3):  # 使っていれば続く
        env.now += timedelta(minutes=29)
        assert env.me(headers).status_code == 200
    env.now += timedelta(minutes=30)
    assert env.me(headers).status_code == 401
    headers = _auth(env.login(code="code-2"))
    for _ in range(35):
        env.now += timedelta(minutes=20)
        assert env.me(headers).status_code == 200
    env.now += timedelta(minutes=20)  # 発行から12時間
    assert env.me(headers).status_code == 401


async def test_unlink_signout_and_setting_end_the_session(env):
    await env.join()
    first, second = _auth(env.login()), _auth(env.login(code="code-2"))
    assert env.http.delete("/v1/line/signin", headers=first).status_code == 200
    assert env.me(first).status_code == 401 and env.me(second).status_code == 200  # ほかの端末は、そのまま
    body = {"enabled": False, "notice_version": "2"}
    assert env.http.put("/v1/line/signin", headers=A, json=body).json() == {"auto_signin": False}
    assert env.me(second).status_code == 401
    assert env.http.put("/v1/line/signin", headers=A, json={**body, "enabled": True}).status_code == 200
    third = _auth(env.login(code="code-3"))
    assert env.http.delete("/v1/line/link", headers=third).json() == {"unlinked": True}
    assert env.me(third).status_code == 401
    await env.join()
    assert env.me(third).status_code == 401  # 連携し直しても、前のセッションは戻らない


async def test_irreversible_operations_need_email_signin(env):
    await env.join()
    headers = _auth(env.login())
    blocked = [
        ("DELETE", "/v1/account?confirm=delete", None), ("GET", "/v1/account/export", None),
        ("POST", "/v1/account/age", {"adult": True}), ("POST", "/v1/account/consents", {"types": ["memory"]}),
        ("DELETE", "/v1/account/consents/memory", None), ("PUT", "/v1/settings", {"is_under_18": False}),
    ]  # fmt: skip
    for method, path, body in blocked:
        response = env.http.request(method, path, headers=headers, json=body)
        assert (response.status_code, response.json()["code"]) == (403, "email_signin_required"), path
    assert env.http.get("/v1/account/consents", headers=headers).status_code == 200  # 見るだけは、できる
    assert env.http.get("/v1/account/export", headers=A).status_code == 200  # メールなら、できる


async def test_existing_links_stay_off_until_the_new_notice_is_shown(env):
    await env.join()
    env.links.links[LINE_1].update(notice_version="1", auto_signin=False)  # 版 1 の説明で連携した人
    state = env.http.get("/v1/line/link", headers=A).json()
    assert state["linked"] and state["auto_signin"] is False and state["notice"]["version"] == "2"
    assert env.http.put("/v1/line/signin", headers=A, json={"enabled": True, "notice_version": "1"}).status_code == 400
    assert env.http.put("/v1/line/signin", headers=A, json={"enabled": True, "notice_version": "2"}).status_code == 200
    assert env.http.get("/v1/line/link", headers=A).json()["auto_signin"] is True


async def test_new_link_after_version_1_notice_stays_off(env):
    now = datetime.now(UTC)
    await env.links.issue(USER_A, "h", "1", now, now + timedelta(minutes=10), 5)
    await env.links.claim(LINE_1, "h", now, 5)
    assert await env.links.confirm(LINE_1, now) == "linked" and not await env.signin.auto_signin(USER_A)


async def test_attempts_are_limited(env):
    for _ in range(ATTEMPTS_PER_MINUTE):
        assert env.login(code="wrong").status_code == 403
    assert env.login(code="wrong").status_code == 429


async def test_works_as_before_without_the_login_channel(env):
    env.deps.line_signin = None
    await env.join()
    assert env.http.get("/v1/line/signin").json() == {"channel_id": None}
    assert env.login().status_code == 503
    assert env.me({"Authorization": f"Bearer line_{uuid.uuid4().hex}"}).status_code == 401
    assert "auto_signin" not in env.http.get("/v1/line/link", headers=A).json()
