"""LINE の受け付けから返信まで(本体仕様書 §14 の LINE の自動テスト、§15.1 の M12 の手順3)。

LINE の API は、偽のサーバー(httpx.MockTransport)に置き換える。PostgreSQL の側は、
`tests/live/test_line_inbox_live.py` で確かめる。
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from mycompanion.api.app import LINE_WEBHOOK_MAX_BYTES, AppDeps, create_app
from mycompanion.channel.types import BackchannelAction, MessageAction, SilenceAction, SystemNoticeAction
from mycompanion.jobs.queue import InlineJobQueue
from mycompanion.jobs.types import Job, JobFormatError
from mycompanion.line import messages as msg
from mycompanion.line import webhook as wh
from mycompanion.line.client import ChannelSecret, LineClient
from mycompanion.line.inbox import Incoming, InMemoryLineInbox
from mycompanion.line.link import NOTICE_VERSION, InMemoryLineLinkStore, LineLinkOps
from mycompanion.line.menu import CLOSED_NAME, LineMenu
from mycompanion.line.processor import CONSENT_NEEDED, TURN_FAILED, LineProcessor, group
from mycompanion.line.push import InMemoryPushLedger, LineProactive, LinePusher
from mycompanion.line.webhook import LineWebhook, valid_signature
from mycompanion.safety.resources import crisis_notice
from tests.test_memory import SETTINGS, USER_A, Env

USER_B = uuid.uuid4()
LINE_A, LINE_B, STRANGER = ("U" + c * 32 for c in "abc")
SECRET = "test-channel-secret"
START = datetime(2026, 12, 21, 3, 0, tzinfo=UTC)
CONSENTED = {"missing": [], "memory": True, "romantic_expression": False}


class FakeLine:
    """LINE の API の代わり。返信トークンは1回だけ使える。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, dict]] = []
        self.used: set[str] = set()
        self.status: dict[str, list[int | Exception]] = {}  # 経路の末尾 → 次から返す結果
        self.used_pushes = 0  # LINE の側で数えている通数
        self.closed_id: str | None = "rm-closed"  # 登録してある「閉じた状態」のメニュー
        self.menus: dict[str, str] = {}  # LINE の識別子 → 割り当てたメニュー
        self.menu_calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/oauth2/v3/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.calls.append(("token", form, {}))
            return httpx.Response(200, json={"access_token": "at", "expires_in": 900, "token_type": "Bearer"})
        assert request.headers["authorization"] == "Bearer at"
        if path.endswith("/quota/consumption"):
            return httpx.Response(200, json={"totalUsage": self.used_pushes})
        if "/richmenu" in path:
            return self._menu(request.method, path)
        name = path.rsplit("/", 1)[-1] if not path.endswith("loading/start") else "loading"
        body = json.loads(request.content)
        self.calls.append((name, body, dict(request.headers)))
        planned = self.status.get(name) or []
        if planned:
            outcome = planned.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return httpx.Response(outcome, json={"message": "planned"})
        if name == "reply":
            if body["replyToken"] in self.used:
                return httpx.Response(400, json={"message": "Invalid reply token"})
            self.used.add(body["replyToken"])
        return httpx.Response(202 if name == "loading" else 200, json={})

    def _menu(self, method: str, path: str) -> httpx.Response:
        self.menu_calls.append(method)
        if path.endswith("/richmenu/list"):
            listed = [{"richMenuId": "rm-open", "name": "mycompanion-main"}]
            listed += [{"richMenuId": self.closed_id, "name": CLOSED_NAME}] if self.closed_id else []
            return httpx.Response(200, json={"richmenus": listed})
        user, _, menu_id = path.removeprefix("/v2/bot/user/").partition("/richmenu")
        if method == "GET":
            return httpx.Response(200, json={"richMenuId": self.menus[user]}) if user in self.menus else httpx.Response(404)
        if method == "DELETE":
            self.menus.pop(user, None)
        elif menu_id != f"/{self.closed_id}":
            return httpx.Response(404, json={"message": "Not found"})
        else:
            self.menus[user] = menu_id[1:]
        return httpx.Response(200, json={})

    def messaging(self) -> list[str]:
        """メッセージに関わる呼び出し(トークンの取得と、メニューの割り当てを除く)。"""
        return [name for name, _, _ in self.calls if name != "token"]

    def sent(self, name: str) -> list[dict]:
        return [body for kind, body, _ in self.calls if kind == name]

    def texts(self, name: str = "reply") -> list[str]:
        return [m.get("text") or m["altText"] for body in self.sent(name) for m in body["messages"]]


class Line:
    """Webhook → 受信箱 → キュー → エンジン → 偽の LINE、をつないだもの。"""

    def __init__(self) -> None:
        self.env = Env()
        self.api = FakeLine()
        self.now = START
        self.consent = {USER_A: dict(CONSENTED), USER_B: dict(CONSENTED)}
        self.links = InMemoryLineLinkStore()
        self.inbox = InMemoryLineInbox()
        self.links.on_removed.append(self.inbox.delete_user)
        self.link = LineLinkOps(self.links, SETTINGS, "https://line.me/R/ti/p/test")
        secret = ChannelSecret(self._secret)
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.api))
        self.client = LineClient("1234567890", secret, http)
        self.menu = self.link.menu = LineMenu(self.client)

        async def consent(user_id: uuid.UUID) -> dict:
            return self.consent[user_id]

        async def sleep(seconds: float) -> None:
            self.now += timedelta(seconds=max(seconds, 0.001))  # 待つ代わりに、時計を進める
            await asyncio.sleep(0)

        self.ledger = InMemoryPushLedger()
        pusher = LinePusher(self.client, self.ledger, SETTINGS)
        self.processor = LineProcessor(
            self.env.engine, self.inbox, self.links, self.client, self.env.stores, consent, SETTINGS, pusher,
            menu=self.menu, clock=lambda: self.now, sleep=sleep,
        )  # fmt: skip
        self.proactive = LineProactive(self.inbox, self.links, pusher, self.env.stores, SETTINGS)
        self.queue = InlineJobQueue(self.processor.handle)
        self.webhook = LineWebhook(
            secret, self.client, self.link, self.inbox, self.queue, self.env.stores,
            web_url="https://web.example", clock=lambda: self.now,
        )  # fmt: skip
        self._count = 0

    @staticmethod
    async def _secret() -> str:
        return SECRET

    async def join(self, user: uuid.UUID = USER_A, line: str = LINE_A) -> None:
        code = (await self.link.issue(user, NOTICE_VERSION))["code"]
        assert await self.link.claim(line, code) == "claimed" and await self.link.confirm(line) == "linked"

    def event(self, kind: str = "message", line: str = LINE_A, **fields) -> dict:
        self._count += 1
        event = {
            "type": kind, "mode": "active", "timestamp": int(self.now.timestamp() * 1000) + self._count,
            "source": {"type": "user", "userId": line}, "webhookEventId": f"ev{self._count}",
            "deliveryContext": {"isRedelivery": False}, "replyToken": f"rt{self._count}",
        }  # fmt: skip
        return {**event, **fields}

    def say(self, text: str, line: str = LINE_A, **fields) -> dict:
        event = self.event(line=line, **fields)
        return {**event, "message": {"id": f"m-{event['webhookEventId']}", "type": "text", "text": text}}

    async def post(self, *events: dict) -> None:
        """1つの Webhook で届ける(処理は待たない)。"""
        body = json.dumps({"destination": "x", "events": list(events)}).encode()
        assert await self.webhook.receive(body, sign(body))

    async def settle(self) -> None:
        await self.webhook.drain()
        await self.queue.close()

    async def deliver(self, *events: dict) -> None:
        await self.post(*events)
        await self.settle()

    def turns(self, user: uuid.UUID = USER_A, persona: str = "char_1") -> list[str]:
        return [t.user_input for t in self.env.stores.turns.get((user, persona), [])]


def sign(body: bytes, secret: str = SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


@pytest.fixture
def line():
    return Line()


# --- 署名と入口 ---


def test_signature():
    body = b'{"events":[]}'
    assert valid_signature(SECRET, body, sign(body))
    for bad in ("", "あ", sign(body, "other"), sign(body + b" ")):
        assert not valid_signature(SECRET, body, bad)


class _NoAuth:
    async def verify(self, token):
        raise AssertionError("Webhook は、サインインのトークンを使わない")

    async def resolve_user(self, idp, subject):
        raise AssertionError


def test_endpoint_rejects_bad_signature_and_large_body(line):
    deps = AppDeps(verifier=_NoAuth(), users=_NoAuth(), line_webhook=line.webhook)
    client = TestClient(create_app(deps))
    body = b'{"destination":"x","events":[]}'  # 管理画面の「検証」も、空のイベントを送る
    assert client.post("/v1/line/webhook", content=body, headers={"X-Line-Signature": sign(body)}).status_code == 200
    assert client.post("/v1/line/webhook", content=body, headers={"x-line-signature": "x"}).status_code == 401
    assert client.post("/v1/line/webhook", content=body).status_code == 401
    assert client.post("/v1/line/webhook", content=b"x" * (LINE_WEBHOOK_MAX_BYTES + 1)).status_code == 413
    deps.line_webhook = None
    assert client.post("/v1/line/webhook", content=body, headers={"x-line-signature": sign(body)}).status_code == 503


async def test_bad_signature_is_not_processed(line):
    await line.join()
    body = json.dumps({"events": [line.say("こんにちは")]}).encode()
    assert not await line.webhook.receive(body, sign(body, "other"))
    await line.settle()
    assert not line.inbox.rows and not line.turns() and not line.api.messaging()


async def test_secret_is_read_again_until_it_exists():
    values: list = [RuntimeError("down"), None, f" {SECRET}\n", "never"]

    async def load():
        value = values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    secret = ChannelSecret(load)
    assert [await secret.get() for _ in range(4)] == [None, None, SECRET, SECRET]


# --- 会話 ---


async def test_message_gets_a_reply_with_the_persona_name(line):
    await line.join()
    await line.deliver(line.say("今日は猫と遊んだよ"))
    assert line.turns() == ["今日は猫と遊んだよ"]
    (reply,) = line.api.sent("reply")
    assert reply["replyToken"] == "rt1" and reply["messages"][0]["sender"] == {"name": "ミナト"}
    assert [name for name, _, _ in line.api.calls] == ["token", "loading", "reply"]  # 入力中の表示 → 返信。プッシュなし
    assert line.api.calls[0][1] == {
        "grant_type": "client_credentials", "client_id": "1234567890", "client_secret": SECRET,
    }  # fmt: skip
    (row,) = line.inbox.rows.values()
    assert row["status"] == "done" and row["item"] is None  # 本文と返信トークンは残さない
    assert line.env.stores.turns[(USER_A, "char_1")][0].filter_mode == "on"


async def test_redelivered_event_is_answered_only_once(line):
    await line.join()
    event = line.say("こんにちは")
    await line.deliver(event, event)
    await line.deliver({**event, "deliveryContext": {"isRedelivery": True}, "replyToken": "rt-new"})
    assert line.turns() == ["こんにちは"] and len(line.api.sent("reply")) == 1


async def test_waiting_messages_become_one_turn_in_event_order(line):
    await line.join()
    first, second = line.say("今日は疲れた"), line.say("でも楽しかった")
    await line.deliver(second, first)  # 順序が入れ替わって届く
    assert line.turns() == ["今日は疲れた\nでも楽しかった"]
    assert len(line.api.sent("reply")) == 1


async def test_failed_queue_is_recovered_by_redelivery(line):
    await line.join()
    event = line.say("こんにちは")
    body = json.dumps({"events": [event]}).encode()
    working = line.webhook.queue

    class Down:
        async def send(self, jobs):
            raise ConnectionError

    line.webhook.queue = Down()
    with pytest.raises(ConnectionError):  # 200 を返さず、LINE の再送に任せる
        await line.webhook.receive(body, sign(body))
    line.webhook.queue = working
    await line.deliver({**event, "replyToken": "rt-new"})
    assert line.turns() == ["こんにちは"]
    assert [r["replyToken"] for r in line.api.sent("reply")] == ["rt-new"]


async def test_users_in_one_webhook_are_kept_apart(line):
    await line.join()
    await line.join(USER_B, LINE_B)
    await line.inbox.select(USER_B, "char_2", line.now)
    await line.deliver(line.say("Aの秘密の話"), line.say("Bの話", LINE_B))
    assert line.turns(USER_A) == ["Aの秘密の話"] and line.turns(USER_B, "char_2") == ["Bの話"]
    assert not line.turns(USER_A, "char_2") and not line.turns(USER_B)
    by_token = {r["replyToken"]: r["messages"][0]["sender"]["name"] for r in line.api.sent("reply")}
    assert by_token == {"rt1": "ミナト", "rt2": "ソラ"}


async def test_one_broken_event_does_not_drop_the_others(line):
    await line.join()
    await line.join(USER_B, LINE_B)
    broken = line.say("壊れたイベント")
    del broken["webhookEventId"]
    body = json.dumps({"events": [broken, line.say("Bの話", LINE_B)]}).encode()
    with pytest.raises(KeyError):
        await line.webhook.receive(body, sign(body))
    await line.settle()
    assert line.turns(USER_B) == ["Bの話"] and not line.turns(USER_A)


async def test_default_partner_is_the_last_one_talked_to(line):
    await line.join()
    line.inbox.latest[USER_A] = "char_2"
    await line.deliver(line.say("こんにちは"))
    assert line.turns(persona="char_2") == ["こんにちは"]
    line.inbox.latest[USER_A] = "char_1"  # Web で別の相手と話しても、LINE の相手は変わらない
    await line.deliver(line.say("またね"))
    assert line.turns(persona="char_2") == ["こんにちは", "またね"]
    await line.inbox.select(USER_A, "gone", line.now)  # 公開をやめたペルソナ
    await line.deliver(line.say("あれ"))
    assert line.turns(persona="char_1") == ["あれ"]


async def test_crisis_notice_is_a_separate_bubble_without_persona_name(line):
    await line.join()
    await line.deliver(line.say("もう死にたい"))
    (reply,) = line.api.sent("reply")
    notices = [m for m in reply["messages"] if "0120-061-338" in m["text"]]
    assert len(notices) == 1 and "sender" not in notices[0]
    assert any("sender" in m for m in reply["messages"])


async def test_missing_consent_stops_the_conversation(line):
    await line.join()
    line.consent[USER_A]["missing"] = ["emotion_inference"]
    await line.deliver(line.say("こんにちは"))
    assert not line.turns() and line.api.texts() == [CONSENT_NEEDED]


async def test_crisis_is_answered_even_when_the_engine_cannot(line):
    """同意が足りないときも、応答を作れないときも、相談窓口を案内する。"""
    await line.join()
    line.consent[USER_A]["missing"] = ["emotion_inference"]
    await line.deliver(line.say("もう死にたい"))
    line.consent[USER_A]["missing"] = []

    async def broken(*args, **kwargs):
        raise RuntimeError

    line.env.engine.handle_turn = broken
    await line.deliver(line.say("もう死にたい"))
    for reply, after in zip(line.api.sent("reply"), (CONSENT_NEEDED, TURN_FAILED), strict=True):
        first, second = reply["messages"]
        assert first == msg.notice(crisis_notice(under_18=True)) and second == msg.notice(after)
    assert not line.turns() and not line.env.llm.draft_calls  # LLM には送らない


async def test_errors_are_explained_and_text_is_cleared(line):
    await line.join()
    await line.deliver(line.say("あ" * (SETTINGS.max_input_chars + 1)))
    assert "長すぎます" in line.api.texts()[0]

    async def broken(*args, **kwargs):
        raise RuntimeError("secret detail")

    line.env.engine.handle_turn = broken
    await line.deliver(line.say("こんにちは"))
    assert line.api.texts()[1] == TURN_FAILED
    assert all(row["item"] is None for row in line.inbox.rows.values())


async def test_message_waiting_when_unlinked_is_dropped(line):
    await line.join()
    job = Job("line_turn", user_id=USER_A, persona_id="char_1")
    item = Incoming("ev", "m", line.now, "こんにちは", "rt", line.now)
    await line.inbox.save(USER_A, "char_1", item)
    await line.link.unlink(USER_A)
    assert (await line.processor.handle(job, line.now)).counts == {"turns": 0}
    assert not line.inbox.rows and not line.turns()


# --- 返信とプッシュの使い分け ---


async def test_late_or_rejected_reply_becomes_a_push(line):
    await line.join()
    line.api.used.add("rt1")  # 期限切れ、使用済み
    await line.deliver(line.say("こんにちは"))
    (push,) = line.api.sent("push")
    assert push["to"] == LINE_A and push["messages"] == line.api.sent("reply")[0]["messages"]
    (headers,) = [h for kind, _, h in line.api.calls if kind == "push"]
    uuid.UUID(headers["x-line-retry-key"])

    await line.post(line.say("まだいる?"))
    line.now += timedelta(seconds=SETTINGS.line_reply_deadline_seconds)  # 処理を待つあいだに、締め切りを過ぎた
    await line.settle()
    assert len(line.api.sent("reply")) == 1 and len(line.api.sent("push")) == 2


@pytest.mark.parametrize("outcome", [500, 503, 403, httpx.ReadTimeout("slow")])
async def test_unclear_reply_is_never_pushed(line, outcome):
    await line.join()
    line.api.status["reply"] = [outcome]
    await line.deliver(line.say("こんにちは"))
    assert len(line.api.sent("reply")) == 1 and not line.api.sent("push")
    assert line.turns() == ["こんにちは"]  # Web の会話には残る


@pytest.mark.parametrize(
    "planned, result, count",
    [([500, 409], "sent", 2), ([httpx.ReadTimeout("slow")], "sent", 2), ([429], "quota", 1), ([400], "failed", 1),
     ([500, 500], "unknown", 2)],
)  # fmt: skip
async def test_push_retries_with_the_same_key(line, planned, result, count):
    line.api.status["push"] = list(planned)
    assert await line.client.push(LINE_A, [msg.notice("x")], uuid.uuid4()) == result
    keys = [h["x-line-retry-key"] for kind, _, h in line.api.calls if kind == "push"]
    assert len(keys) == count and len(set(keys)) == 1


async def test_access_token_is_reused_and_renewed_after_401(line):
    for _ in range(2):
        await line.client.push(LINE_A, [msg.notice("x")], uuid.uuid4())
    assert len(line.api.sent("token")) == 1
    line.api.status["push"] = [401]
    assert await line.client.push(LINE_A, [msg.notice("x")], uuid.uuid4()) == "failed"
    assert await line.client.push(LINE_A, [msg.notice("x")], uuid.uuid4()) == "sent"
    assert len(line.api.sent("token")) == 2


# --- 連携と解除 ---


async def test_linking_by_code_and_confirm_button(line):
    code = (await line.link.issue(USER_A, NOTICE_VERSION))["code"]
    await line.deliver(line.say(code))
    (ask,) = line.api.sent("reply")[0]["messages"]
    buttons = ask["template"]["actions"]
    assert [b["data"] for b in buttons] == [msg.CONFIRM_LINK, msg.CANCEL_LINK]
    assert [b["label"] for b in buttons] == ["連携する", "連携しない"] and "「連携しない」" in ask["template"]["text"]
    assert await line.link.resolve(LINE_A) is None  # ボタンを押すまで、連携しない
    await line.deliver(line.event("postback", postback={"data": msg.CANCEL_LINK}))
    assert await line.link.resolve(LINE_A) is None
    await line.deliver(line.event("postback", postback={"data": msg.CONFIRM_LINK}))
    assert await line.link.resolve(LINE_A) == USER_A
    assert line.api.texts()[-1] == wh.LINK_RESULT["linked"]
    assert not line.inbox.rows and not line.turns()  # コードは、発話として扱わない


async def test_stranger_is_guided_without_saving_or_llm(line):
    await line.deliver(line.say("わたしの秘密の話", STRANGER), line.event("follow", STRANGER))
    assert len(line.api.texts()) == 2 and all("連携が必要" in t and "https://web.example" in t for t in line.api.texts())
    await line.deliver(line.say("2222-2222", STRANGER))
    assert line.api.texts()[-1] == wh.LINK_RESULT["invalid"]
    await line.deliver(line.say("死にたい", STRANGER))
    first, second = line.api.sent("reply")[-1]["messages"]
    assert "0120-061-338" in first["text"] and "連携が必要" in second["text"]
    assert not line.inbox.rows and not line.env.stores.turns and not line.env.llm.draft_calls


async def test_unlink_from_line_asks_first_and_clears_the_inbox(line):
    await line.join()
    await line.deliver(line.say("こんにちは"))
    await line.deliver(line.say(" /解除 "))
    assert line.api.texts()[-1] == wh.UNLINK_ASK and await line.link.resolve(LINE_A) == USER_A
    (ask,) = line.api.sent("reply")[-1]["messages"]
    assert [b["label"] for b in ask["template"]["actions"]] == ["解除する", "解除しない"]
    await line.deliver(line.event("postback", postback={"data": msg.CANCEL_UNLINK}))
    assert line.api.texts()[-1] == wh.UNLINK_CANCELLED and await line.link.resolve(LINE_A) == USER_A
    await line.deliver(line.event("postback", postback={"data": msg.CONFIRM_UNLINK}))
    assert await line.link.resolve(LINE_A) is None
    assert not line.inbox.rows and not line.inbox.states
    assert line.turns() == ["こんにちは"]  # 会話は残す


# --- メニューの開閉 ---


async def test_menu_closes_after_the_first_reply_and_reopens_on_unlink(line):
    await line.join()
    assert LINE_A not in line.api.menus
    await line.deliver(line.event("postback", postback={"data": msg.LIST + "0"}))
    await line.deliver(line.event("postback", postback={"data": msg.PICK + "char_1"}))
    assert LINE_A not in line.api.menus  # 相手を選ぶだけでは、閉じない
    await line.deliver(line.say("こんにちは"))
    assert line.api.menus == {LINE_A: "rm-closed"}
    count = len(line.api.menu_calls)
    await line.deliver(line.say("元気?"))
    assert len(line.api.menu_calls) == count  # 済んだあとは、問い合わせない
    await line.link.unlink(USER_A)  # Web からの解除
    assert not line.api.menus
    await line.join()
    await line.deliver(line.say("また来たよ"))
    assert line.api.menus == {LINE_A: "rm-closed"}  # 連携し直しても、最初の返事のあとに閉じる
    await line.deliver(line.event("postback", postback={"data": msg.CONFIRM_UNLINK}))
    assert not line.api.menus


async def test_linking_resets_a_leftover_menu(line):
    line.api.menus[LINE_A] = "rm-closed"  # アカウントを削除して、登録し直した人
    await line.join()
    assert not line.api.menus


async def test_menu_stays_open_without_a_persona_reply(line):
    await line.join()
    line.consent[USER_A]["missing"] = ["terms"]
    await line.deliver(line.say("こんにちは"))
    assert line.api.texts() == [CONSENT_NEEDED] and not line.api.menus  # 案内だけ
    line.consent[USER_A]["missing"] = []
    line.api.status["reply"] = [500]
    await line.deliver(line.say("こんにちは"))
    assert not line.api.menus  # 届いたか分からない


async def test_menu_failure_does_not_affect_the_conversation(line):
    await line.join()
    line.api.closed_id = None  # まだ登録していない
    await line.deliver(line.say("こんにちは"))
    line.api.closed_id = "rm-closed"
    await line.deliver(line.say("元気?"))
    assert line.api.menus == {LINE_A: "rm-closed"} and len(line.api.sent("reply")) == 2
    line.api.closed_id = "rm-new"  # 登録し直した。新しい人への割り当ては、1回失敗してから、探し直す
    await line.join(USER_B, LINE_B)
    await line.deliver(line.say("はじめまして", LINE_B))
    assert LINE_B not in line.api.menus
    await line.deliver(line.say("よろしく", LINE_B))
    assert line.api.menus[LINE_B] == "rm-new" and len(line.api.sent("reply")) == 4


# --- 文字以外、ブロック、送信取消 ---


async def test_other_events(line):
    await line.join()
    for kind in ("image", "audio", "video", "location", "file"):
        await line.deliver({**line.event(), "message": {"id": "m", "type": kind}})
    assert line.api.texts() == [wh.TEXT_ONLY] * 5
    before = len(line.api.calls)
    group_source = {"type": "group", "groupId": "C1", "userId": LINE_A}
    await line.deliver(
        line.say("グループの発話", source=group_source),
        line.say("ほかのモジュールが応答する", mode="standby"),
        line.event("postback", postback={"data": "unknown"}), line.event("videoPlayComplete"),
    )  # fmt: skip
    assert len(line.api.calls) == before and not line.turns()


async def test_block_and_unblock(line):
    await line.join()
    await line.deliver(line.event("unfollow"))
    assert (await line.inbox.state(USER_A)).blocked and await line.link.resolve(LINE_A) == USER_A
    await line.deliver(line.event("follow"))
    assert not (await line.inbox.state(USER_A)).blocked and not line.api.messaging()


async def test_unsend_before_processing(line):
    await line.join()
    item = Incoming("ev", "m1", line.now, "取り消す発話", "rt", line.now)
    await line.inbox.save(USER_A, "char_1", item)
    await line.deliver(line.event("unsend", unsend={"messageId": "m1"}))
    assert not line.inbox.rows
    assert (await line.processor.handle(Job("line_turn", user_id=USER_A, persona_id="char_1"), line.now)).counts == {"turns": 0}


async def test_unsend_removes_the_turn_emotions_and_short_memories(line):
    await line.join()
    await line.join(USER_B, LINE_B)
    gone, kept = line.say("取り消す発話"), line.say("残す発話")
    await line.deliver(gone)
    await line.deliver(kept)
    turn = line.env.stores.turns[(USER_A, "char_1")][0]
    memory = await line.env.add("取り消す発話の記憶", "short", source_event_ids=[turn.turn_id])
    other = await line.env.add("別の記憶", "short", source_event_ids=["another"])
    unsend = {"messageId": gone["message"]["id"]}
    await line.deliver(line.event("unsend", LINE_B, unsend=unsend))  # ほかのユーザーからは、消せない
    assert line.turns() == ["取り消す発話", "残す発話"]
    await line.deliver(line.event("unsend", unsend=unsend))
    assert line.turns() == ["残す発話"]
    assert len(line.env.stores.emotions[(USER_A, "char_1")]) == 1
    left = {m.memory_id for m in await line.env.mstore.list(USER_A, "char_1")}
    assert other.memory_id in left and memory.memory_id not in left


# --- 文面、まとめ方、キュー、記録 ---


def test_message_format():
    assert msg.plain("## 見出し\n**太字** と `code`\n- 一つ\n* 二つ") == "見出し\n太字 と code\n・一つ\n・二つ"
    assert msg.plain("3 * 4 * 5 = 60") == "3 * 4 * 5 = 60"
    actions = [
        SilenceAction(), BackchannelAction(text="うん"), MessageAction(text="  "), MessageAction(text="**やあ**"),
        SystemNoticeAction(kind="crisis_resources", text="**そのまま**"),
    ]  # fmt: skip
    assert msg.from_actions(actions, "ミ" * 30) == [
        {"type": "text", "text": "うん", "sender": {"name": "ミ" * 20}},
        {"type": "text", "text": "やあ", "sender": {"name": "ミ" * 20}},
        {"type": "text", "text": "**そのまま**"},
    ]
    assert msg.from_actions([SilenceAction()], "ミナト") == []
    assert len(msg.from_actions([MessageAction(text="a")] * 9, "x")) == 5
    assert "sender" not in msg.speech("a", "LINE公式")  # API が受け付けない名前
    clipped = msg.notice("a" + "😀" * 3000)["text"]
    assert len(clipped.encode("utf-16-le")) // 2 <= 5000 and clipped.endswith("😀")
    assert len(wh.CLAIMED) <= 240 and len(wh.UNLINK_ASK) <= 240  # 確認のテンプレートの上限


def test_grouping_respects_the_input_limit():
    items = [Incoming(str(i), str(i), START, "あ" * n, None, START) for i, n in enumerate((4, 5, 1, 20, 3))]
    assert [[len(i.text) for i in g] for g in group(items, 10)] == [[4, 5], [1], [20], [3]]
    assert group([], 10) == []


def test_line_jobs_carry_only_ids():
    job = Job("line_turn", user_id=USER_A, persona_id="char_1")
    assert Job.from_json(job.to_json()) == job and job.queue_session == str(USER_A)
    assert set(json.loads(job.to_json())) == {"v", "kind", "user_id", "persona_id"}
    for bad in ({"kind": "line_turn"}, {"kind": "line_unsend", "user_id": USER_A, "persona_id": "c"}):
        with pytest.raises(JobFormatError):
            Job(**bad)


async def test_inline_queue_runs_one_user_at_a_time():
    running: dict[str, int] = {}
    peak: dict[str, int] = {}
    total = 0

    async def handler(job, now):
        nonlocal total
        key = job.queue_session
        running[key] = running.get(key, 0) + 1
        peak[key] = max(peak.get(key, 0), running[key])
        total = max(total, sum(running.values()))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        running[key] -= 1

    queue = InlineJobQueue(handler)
    await queue.send([Job("line_turn", user_id=u, persona_id="c") for u in (USER_A, USER_A, USER_B)])
    await queue.close()
    assert set(peak.values()) == {1} and total == 2


async def test_logs_have_no_text_tokens_or_ids(line, caplog):
    caplog.set_level(logging.DEBUG, logger="mycompanion")
    await line.join()
    line.api.status = {"reply": [400], "loading": [500]}
    await line.deliver(line.say("ひみつの合言葉はアオサギ"))
    await line.deliver(line.say("ひみつの合言葉はアオサギ", STRANGER))
    logged = caplog.text
    assert "HTTP 400" in logged
    for secret in ("アオサギ", LINE_A, STRANGER, str(USER_A), SECRET, "rt1"):
        assert secret not in logged
