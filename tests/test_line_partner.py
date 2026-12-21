"""LINE での相手の切り替え、間、連投、スタンプ、話しかけと通数(本体仕様書 §14、§15.1 の M12 の手順4)。"""

import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from mycompanion.account.service import AccountError
from mycompanion.api.app import AppDeps, create_app
from mycompanion.api.auth import Principal
from mycompanion.config import EngineSettings
from mycompanion.line import messages as msg
from mycompanion.line import webhook as wh
from mycompanion.line.icons import icon_name, icon_url
from mycompanion.line.inbox import Incoming
from mycompanion.line.link import LineLinkOps
from mycompanion.line.pace import is_question, pause_seconds
from mycompanion.line.push import InMemoryPushLedger, minutes_left, parse_hours
from mycompanion.llm.client import Persona
from mycompanion.persona.io import liked_items
from mycompanion.state.catalog import items
from tests.test_line_webhook import LINE_A, LINE_B, START, USER_B, Line
from tests.test_memory import SETTINGS, USER_A

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
async def line():
    line = Line()
    await line.join()
    return line


def pick(line: Line, persona_id: str, **fields) -> dict:
    return line.event("postback", postback={"data": msg.PICK + persona_id}, **fields)


# --- 相手の切り替え ---


async def test_choose_a_partner_with_buttons(line):
    await line.deliver(line.say("やあ"))
    await line.deliver(line.event("postback", postback={"data": msg.LIST + "0"}))  # リッチメニュー
    (menu,) = line.api.sent("reply")[-1]["messages"]
    buttons = {b["action"]["label"]: b for b in menu["quickReply"]["items"]}
    assert set(buttons) == {"ミナト", "ソラ"} and "いまの相手は「ミナト」" in menu["text"] and "sender" not in menu
    assert buttons["ソラ"]["imageUrl"] == "https://web.example/line-icons/none-none.png"
    await line.deliver(line.event("postback", postback={"data": buttons["ソラ"]["action"]["data"]}))
    await line.deliver(line.say("こんにちは"))
    assert line.turns(persona="char_2") == ["こんにちは"] and line.turns(persona="char_1") == ["やあ"]
    assert line.api.sent("reply")[-1]["messages"][0]["sender"]["name"] == "ソラ"


async def test_choose_a_partner_by_text(line):
    await line.deliver(line.say("/相手 ソラ"))
    await line.deliver(line.say("こんにちは"))
    assert line.turns(persona="char_2") == ["こんにちは"]
    await line.deliver(line.say("/相手\u3000ミナト"))
    await line.deliver(line.say("やあ"))
    assert line.turns(persona="char_1") == ["やあ"]
    for text in ("/相手", "/相手 いない人"):
        await line.deliver(line.say(text))
        assert "だれと話しますか" in line.api.texts()[-1]
    await line.deliver(line.say("/相手の話をしたい"))  # コマンドではない
    assert line.turns(persona="char_1")[-1] == "/相手の話をしたい"


async def test_message_sent_before_the_switch_goes_to_the_previous_partner(line):
    await line.deliver(line.say("やあ"))
    early = line.say("切り替えの前の発話")
    switch = pick(line, "char_2")
    late = line.say("切り替えのあとの発話")
    await line.deliver(switch, late, early)  # 順序が入れ替わって届く
    assert line.turns(persona="char_1") == ["やあ", "切り替えの前の発話"]
    assert line.turns(persona="char_2") == ["切り替えのあとの発話"]


async def test_older_switch_does_not_override_a_newer_one(line):
    older, newer = pick(line, "char_1"), pick(line, "char_2")
    await line.deliver(newer, older)
    assert (await line.inbox.state(USER_A)).selected_persona_id == "char_2"


async def test_unknown_partner_and_stranger_cannot_switch(line):
    await line.deliver(pick(line, "gone"))
    assert (await line.inbox.state(USER_A)).selected_persona_id is None
    assert "だれと話しますか" in line.api.texts()[-1]
    await line.deliver(pick(line, "char_2", source={"type": "user", "userId": LINE_B}))
    assert "連携が必要" in line.api.texts()[-1] and set(line.inbox.states) <= {USER_A}


async def test_many_personas_are_paged(line):
    for number in range(20):
        line.env.stores.add_persona(Persona(persona_id=f"p{number:02}", name=f"ペルソナ{number:02}"))
    seen = []
    data = msg.LIST + "0"
    for _ in range(2):
        await line.deliver(line.event("postback", postback={"data": data}))
        choices = line.api.sent("reply")[-1]["messages"][0]["quickReply"]["items"]
        assert len(choices) <= msg.MAX_CHOICES
        seen += [c["action"]["label"] for c in choices[:-1]]
        data = choices[-1]["action"]["data"]
    assert len(seen) == len(set(seen)) == 22 and data == msg.LIST + "0"


# --- 連投と間 ---


async def test_waits_for_more_messages_before_answering(line):
    original = line.processor.sleep
    more = [line.say("二つ目"), line.say("三つ目")]

    async def sleep(seconds: float) -> None:
        await original(min(seconds, 1.0))
        if more:
            await line.post({**more.pop(0), "timestamp": int(line.now.timestamp() * 1000)})

    line.processor.sleep = sleep
    await line.deliver(line.say("一つ目"))
    assert line.turns() == ["一つ目\n二つ目\n三つ目"] and len(line.api.sent("reply")) == 1


async def test_batch_wait_has_an_upper_limit(line):
    async def arrive(number: int) -> None:
        item = Incoming(f"e{number}", f"m{number}", line.now, "まだ続く", None, line.now)
        await line.inbox.save(USER_A, "char_1", item)

    async def sleep(seconds: float) -> None:
        line.now += timedelta(seconds=min(seconds, 1.0))
        await arrive(len(line.inbox.rows))

    line.processor.sleep = sleep
    await arrive(0)
    started = line.now
    await line.processor._gather(USER_A, "char_1")
    assert (line.now - started).total_seconds() == SETTINGS.line_batch_max_seconds


async def test_pause_depends_on_personality(line):
    async def elapsed(text: str, persona: Persona) -> float:
        line.env.stores.add_persona(persona)
        await line.inbox.select(USER_A, persona.persona_id, line.now)
        before = line.now
        await line.deliver(line.say(text))
        return (line.now - before).total_seconds()

    quiet = Persona(persona_id="quiet", name="シズク", traits={"talkativeness": 0.1})
    chatty = Persona(persona_id="chatty", name="ハル", traits={"talkativeness": 0.95})
    slow, fast = await elapsed("猫を見た", quiet), await elapsed("猫を見た", chatty)
    assert fast < slow <= SETTINGS.line_pause_max_seconds
    batch_only = pytest.approx(SETTINGS.line_batch_wait_seconds, abs=0.1)
    assert await elapsed("猫は好き?", quiet) == batch_only  # 質問
    assert await elapsed("もう死にたい", quiet) == batch_only  # 危機


def test_pause_and_question_rules():
    assert pause_seconds(0.0, 1000, 20.0, 1.2) == 20.0 and pause_seconds(1.0, 0, 20.0) == 3.0
    for text in ("元気?", "元気\uff1f 私は元気", "行ってもいいですか。", "どうしたの"):
        assert is_question(text)
    assert not is_question("今日は疲れた。")


# --- スタンプ ---


async def test_sticker_is_explained_once_and_during_the_safety_period(line):
    sticker = {"message": {"id": "s", "type": "sticker"}}
    for _ in range(2):
        await line.deliver({**line.event(), **sticker})
    assert line.api.texts() == [wh.STICKER]

    async def exempt(user_id, now):
        return user_id == USER_A

    line.webhook.exempt = exempt
    await line.deliver({**line.event(), **sticker})
    assert line.api.texts() == [wh.STICKER] * 2 and not line.turns()


# --- 話しかけ ---

AT = datetime(2026, 12, 21, 3, 5, tzinfo=UTC)  # 日本時間の 12:05


async def speak(line: Line, persona_id: str = "char_2", now: datetime = AT, user=USER_A) -> str:
    persona = await line.env.stores.get_persona(persona_id)
    return await line.proactive.deliver(user, persona, "**猫**は元気?", uuid.uuid4(), 1, now)


@pytest.fixture
async def ready(line):
    """話しかけを受け取る設定で、1時間前までミナトと話していた。"""
    line.now = AT - timedelta(hours=1)
    await line.deliver(line.say("やあ"))
    await line.inbox.set_push(USER_A, True, line.now)
    return line


async def test_proactive_message_switches_the_partner_and_offers_to_go_back(ready):
    assert await speak(ready) == "sent"
    (push,) = ready.api.sent("push")
    (message,) = push["messages"]
    assert push["to"] == LINE_A and message["text"] == "猫は元気?" and message["sender"]["name"] == "ソラ"
    (back,) = message["quickReply"]["items"]
    assert back["action"]["label"] == "ミナトに戻す"
    ready.now = AT + timedelta(minutes=1)
    await ready.deliver(ready.say("元気だよ"))
    assert ready.turns(persona="char_2") == ["元気だよ"]
    ready.now += timedelta(minutes=1)
    await ready.deliver(ready.event("postback", postback={"data": back["action"]["data"]}))
    await ready.deliver(ready.say("ただいま"))
    assert ready.turns(persona="char_1") == ["やあ", "ただいま"]


async def test_same_partner_needs_no_button(ready):
    assert await speak(ready, "char_1") == "sent"
    assert "quickReply" not in ready.api.sent("push")[0]["messages"][0]


async def test_conditions_for_speaking_on_line(ready):
    assert await speak(ready, now=AT.replace(hour=7)) == "closed"  # 16時台: 稼働時間の外
    assert await speak(ready, now=AT.replace(hour=4, minute=31)) == "closed"  # 13:31: 終わりまで30分ない
    assert await speak(ready, now=AT - timedelta(minutes=40)) == "talking"
    await ready.inbox.set_blocked(USER_A, True, AT)
    assert await speak(ready) == "blocked"
    await ready.inbox.set_blocked(USER_A, False, AT)
    await ready.inbox.set_push(USER_A, False, AT)
    assert await speak(ready) == "not_enabled"  # 既定はオフ
    assert await speak(ready, user=USER_B) == "not_linked"
    assert not ready.api.sent("push") and not ready.ledger.rows


async def test_one_proactive_message_a_day_and_none_while_unanswered(ready):
    assert await speak(ready, "char_2") == "sent"
    assert await speak(ready, "char_1", AT + timedelta(hours=6)) == "unanswered"  # ほかのペルソナでも重ねない
    ready.now = AT + timedelta(hours=1)
    await ready.deliver(ready.say("返事"))
    assert await speak(ready, "char_1", AT + timedelta(hours=7)) == "daily"
    assert await speak(ready, "char_1", AT + timedelta(days=1)) == "sent"


@pytest.mark.parametrize("planned, outcome, switched", [
    ([429], "quota", False), ([400], "failed", False), ([httpx.ReadTimeout("x"), 500], "unknown", True),
])  # fmt: skip
async def test_failed_push_returns_its_quota(ready, planned, outcome, switched):
    ready.api.status["push"] = planned
    assert await speak(ready) == outcome
    (row,) = ready.ledger.rows.values()
    assert row["status"] == ("reserved" if outcome == "unknown" else "failed")
    assert ((await ready.inbox.state(USER_A)).selected_persona_id == "char_2") is switched


async def test_monthly_quota_keeps_a_reserve_for_replies(ready):
    ready.api.used_pushes = SETTINGS.line_push_monthly_limit - SETTINGS.line_push_reserve  # LINE の側の数え方で180通
    assert await speak(ready) == "quota" and not ready.api.sent("push")
    ready.api.used.add("rt-late")
    await ready.deliver({**ready.say("こんにちは"), "replyToken": "rt-late"})
    assert len(ready.api.sent("push")) == 1  # 返信の代わりには、予備を使える
    ready.api.used_pushes = SETTINGS.line_push_monthly_limit
    ready.api.used.add("rt-late2")
    await ready.deliver({**ready.say("まだいる"), "replyToken": "rt-late2"})
    assert len(ready.api.sent("push")) == 1 and ready.turns()[-1] == "まだいる"  # Web の会話には残る


async def test_ledger_counts_by_month_across_users():
    ledger = InMemoryPushLedger()
    now = datetime(2026, 12, 31, 14, 0, tzinfo=UTC)  # 日本時間の 23 時

    async def reserve(user, at, limit=2, known=0):
        return await ledger.reserve(user, uuid.uuid4(), "reply", at, limit, known, 1)

    assert [await reserve(u, now) for u in (USER_A, USER_B, USER_A)] == ["ok", "ok", "quota"]
    assert await reserve(USER_A, now + timedelta(hours=1)) == "ok"  # 日本時間で月が替わった
    key = uuid.uuid4()
    assert await ledger.reserve(USER_A, key, "reply", now + timedelta(hours=2), 9, 0, 1) == "ok"
    assert await ledger.reserve(USER_A, key, "reply", now + timedelta(hours=2), 9, 0, 1) == "duplicate"


# --- 設定 ---


async def test_push_setting_needs_a_link_and_resets_on_unlink(line):
    ops = LineLinkOps(line.links, SETTINGS, "https://line.me/R/ti/p/test", line.inbox)
    assert (await ops.status(USER_A))["push_enabled"] is False
    await ops.set_push(USER_A, True)
    assert (await ops.status(USER_A))["push_enabled"] is True
    with pytest.raises(AccountError):
        await ops.set_push(USER_B, True)
    await ops.unlink(USER_A)
    assert not (await line.inbox.state(USER_A)).push_enabled


async def test_push_setting_api(line):
    class Auth:
        async def verify(self, token):
            return Principal(idp="test", subject=token)

        async def resolve_user(self, idp, subject):
            return USER_A if subject == "a" else USER_B

    deps = AppDeps(verifier=Auth(), users=Auth(), line_link=LineLinkOps(line.links, SETTINGS, None, line.inbox))
    client = TestClient(create_app(deps))
    assert client.put("/v1/line/push", json={"enabled": True}).status_code == 401
    mine, other = ({"Authorization": f"Bearer {who}"} for who in "ab")
    assert client.put("/v1/line/push", json={"enabled": True}, headers=mine).json() == {"push_enabled": True}
    assert client.get("/v1/line/link", headers=mine).json()["push_enabled"] is True
    assert client.put("/v1/line/push", json={"enabled": True}, headers=other).status_code >= 400
    assert client.get("/v1/line/link", headers=other).json()["push_enabled"] is False


def test_hours_match_the_infrastructure():
    """話しかけてよい時間帯(config.py)と、API を起動しておく時間帯(Bicep)がずれていないこと。"""
    bicep = (ROOT / "infra" / "main.bicep").read_text(encoding="utf-8")
    found = re.findall(r"start: '(\d+) (\d+) \* \* \*', end: '(\d+) (\d+) \* \* \*'", bicep)
    expected = [(int(sh) * 60 + int(sm), int(eh) * 60 + int(em)) for sm, sh, em, eh in found]
    assert len(expected) == 3 and parse_hours(SETTINGS.line_hours) == expected
    assert minutes_left(AT, SETTINGS.line_hours) == 115 and minutes_left(START.replace(hour=12), SETTINGS.line_hours) == 0
    with pytest.raises(ValueError):
        EngineSettings(line_hours="朝から")


# --- アイコン ---


def test_every_combination_has_an_icon():
    folder = ROOT / "web" / "public" / "line-icons"
    colors, foods = ([i.id.split(".")[1] for i in items(c)] + ["none"] for c in ("color", "food"))
    assert {f"{c}-{f}.png" for c in colors for f in foods} == {p.name for p in folder.iterdir()}
    for path in folder.iterdir():
        data = path.read_bytes()
        assert data.startswith(b"\x89PNG") and data[16:20] == data[20:24] and len(data) < 1_000_000  # 正方形、1MB まで


def test_icon_comes_from_likes_only():
    liked = {"liked": {"color": {"id": "color.green"}, "food": {"id": "food.onigiri"}, "event": None}, "disliked": {}}
    persona = Persona(persona_id="secret-id", name="ココ", liked=liked_items(liked))
    assert icon_url("https://web.example/", persona) == "https://web.example/line-icons/green-onigiri.png"
    assert icon_url("", persona) == "" and icon_url("https://web.example", None) == ""
    assert icon_name(Persona(persona_id="x", name="x")) == "none-none.png"
    assert icon_name(Persona(persona_id="x", name="x", liked={"color": "color.../x", "food": "color.red"})) == "none-none.png"
    assert liked_items(None) == {}
