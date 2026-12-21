"""LINE の Webhook の受け付け(本体仕様書 §13.4.3、§15.1 の M12 の手順3)。

LINE は、2秒以内の応答を求める。ここでは、署名の検証、受信箱への保存、キューへの投入だけを行い、
応答の生成は `LineProcessor` が行う。

- `user_id` は、署名を検証したイベントの送信元を、連携の記録に照らして決める(イベントごとに。1つの Webhook に、
  別々のユーザーのイベントが混ざりうる)。
- 連携していない相手の発話は、保存せず、LLM にも送らない。案内だけを返す。
- 発話・LINE の識別子・返信トークンは、ログに出さない。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from mycompanion import telemetry
from mycompanion.jobs.types import Job
from mycompanion.line import messages as msg
from mycompanion.line.client import ChannelSecret, LineClient
from mycompanion.line.icons import icon_url
from mycompanion.line.inbox import Incoming, LineInbox
from mycompanion.line.link import LineLinkOps
from mycompanion.llm.client import Persona

logger = logging.getLogger(__name__)

TEXT_ONLY = "いまは、文字のメッセージだけを読めます。文字で送ってください。"
STICKER = "スタンプの内容は読めません。伝えたいことがあるときは、文字で送ってください。"
NO_PARTNER = "いま話せる相手がいません。"
PAGE = 12  # 相手の一覧で、1回に出す人数(残りの1つは「ほかの相手」のボタン)
CLAIMED = (
    "このコードで、LINE と連携しますか。\n自分で発行したコードのときだけ、「連携する」を押してください。"
    "ほかの人から受け取ったコードなら、「連携しない」を押してください。"
)
LINK_RESULT = {
    "invalid": "コードが違うか、期限が切れています。Web の「アカウント」の画面で、もう一度発行してください。",
    "locked": "コードの間違いが続いたため、いまは受け付けられません。1時間ほどたってから、もう一度お試しください。",
    "already_linked": "すでに連携しています。",
    "linked": (
        "LINE と連携しました。このトークで、ペルソナと話せます。\n"
        "解除するときは、「/解除」と送るか、Web の「アカウント」の画面を開いてください。"
    ),
    "expired": "コードの期限が切れました。Web の「アカウント」の画面で、もう一度発行してください。",
}
CANCELLED = "連携しませんでした。"
UNLINK_ASK = "LINE との連携を解除しますか。これまでの会話と記憶は残ります。"
UNLINKED = "連携を解除しました。会話と記憶は残っています。"
NOT_LINKED = "LINE とは連携していません。"
UNLINK_CANCELLED = "連携は、そのままです。"


def link_guide(web_url: str) -> str:
    where = f"\n{web_url}" if web_url else ""
    return (
        "FureAI ペルソナと話すには、連携が必要です。Web でサインインして、「アカウント」の画面で連携のコードを発行し、"
        f"このトークに送ってください。{where}"
    )


def valid_signature(secret: str, body: bytes, signature: str) -> bool:
    expected = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest())
    return hmac.compare_digest(expected, signature.encode("utf-8", errors="replace"))


def _event_time(event: dict[str, Any]) -> datetime:
    return datetime.fromtimestamp(int(event["timestamp"]) / 1000, UTC)


def _partner_command(text: str) -> str | None:
    """「/相手」なら空、「/相手 ハル」なら名前。コマンドでなければ None。"""
    head, _, rest = text.strip().replace("\u3000", " ").partition(" ")
    return rest.strip() if head == msg.PARTNER_COMMAND else None


class LineQueue(Protocol):
    async def send(self, jobs: Iterable[Job]) -> int: ...


class PersonaCatalog(Protocol):
    async def get_persona(self, persona_id: str) -> Persona | None: ...

    async def list_personas(self) -> list[Persona]: ...


@dataclass
class LineWebhook:
    secret: ChannelSecret
    client: LineClient
    link: LineLinkOps
    inbox: LineInbox
    queue: LineQueue
    personas: PersonaCatalog
    web_url: str = ""
    exempt: Callable[[uuid.UUID, datetime], Awaitable[bool]] | None = None  # 危機のあとの、無言を禁止する期間か
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    _tasks: set[asyncio.Task[Any]] = field(default_factory=set, init=False)

    async def available(self) -> bool:
        return await self.secret.get() is not None

    async def receive(self, body: bytes, signature: str) -> bool:
        """署名が正しければ、イベントを受け付けて True。正しくなければ、何もせず False。

        保存かキューで失敗したときは、例外にする(LINE の再送に任せる。重複は、受信箱が除く)。
        """
        secret = await self.secret.get()
        if secret is None or not valid_signature(secret, body, signature):
            telemetry.record_line_event("bad_signature")
            return False
        payload = json.loads(body)
        events = payload.get("events") if isinstance(payload, dict) else None
        failure: Exception | None = None
        for event in events if isinstance(events, list) else []:
            try:
                await self._event(event)
            except Exception as exc:  # noqa: BLE001 - 1件の失敗で、ほかのユーザーのイベントを落とさない
                logger.warning("LINE のイベントの受け付けに失敗しました: %s", type(exc).__name__)
                telemetry.record_line_event("failed")
                failure = exc
        if failure is not None:
            raise failure
        return True

    async def _event(self, event: Any) -> None:
        if not isinstance(event, dict) or event.get("mode") != "active":
            return  # standby: ほかのモジュールが応答する
        source = event.get("source") or {}
        line_user_id = source.get("userId")
        if source.get("type") != "user" or not isinstance(line_user_id, str) or not line_user_id:
            return  # グループには参加しない
        kind = str(event.get("type"))
        token = event.get("replyToken")
        user_id = await self.link.resolve(line_user_id)
        now = self.clock()
        if kind == "postback":
            data = str((event.get("postback") or {}).get("data", ""))
            if data.startswith((msg.PICK, msg.LIST)):
                if user_id is None:
                    self._spawn(self._reply(token, [msg.notice(link_guide(self.web_url))]))
                elif data.startswith(msg.LIST):
                    offset = data.removeprefix(msg.LIST)
                    self._spawn(self._list(user_id, token, int(offset) if offset.isdecimal() else 0))
                else:
                    await self._pick(user_id, data.removeprefix(msg.PICK), _event_time(event), token)
            else:
                self._spawn(self._postback(line_user_id, data, token))
        elif kind == "follow":
            if user_id is not None:
                await self.inbox.set_blocked(user_id, False, now)
            else:
                self._spawn(self._reply(token, [msg.notice(link_guide(self.web_url))]))
        elif kind == "unfollow":
            if user_id is not None:
                await self.inbox.set_blocked(user_id, True, now)
        elif kind == "unsend":
            if user_id is not None:
                await self._unsend(user_id, str((event.get("unsend") or {}).get("messageId", "")))
        elif kind == "message":
            message = event.get("message") or {}
            if user_id is None:
                self._spawn(self._unlinked(line_user_id, message, token))
            elif message.get("type") == "text":
                await self._text(user_id, event, message, token, now)
            elif message.get("type") == "sticker":
                self._spawn(self._sticker(user_id, token, now))
            else:
                self._spawn(self._reply(token, [msg.notice(TEXT_ONLY)]))
        else:
            return
        telemetry.record_line_event(kind)

    # --- 連携済みの相手 ---

    async def _text(
        self, user_id: uuid.UUID, event: dict[str, Any], message: dict[str, Any], token: str | None, now: datetime
    ) -> None:
        text = str(message.get("text", ""))
        if text.strip() == msg.UNLINK_COMMAND:
            ask = msg.confirm(UNLINK_ASK, "解除する", msg.CONFIRM_UNLINK, "解除しない", msg.CANCEL_UNLINK)
            self._spawn(self._reply(token, [ask]))
            return
        if (wanted := _partner_command(text)) is not None:
            same = [p for p in await self.personas.list_personas() if p.name == wanted]
            if len(same) == 1:
                await self._pick(user_id, same[0].persona_id, _event_time(event), token)
            else:
                self._spawn(self._list(user_id, token))
            return
        item = Incoming(
            webhook_event_id=str(event["webhookEventId"]), message_id=str(message["id"]),
            event_ts=_event_time(event), text=text,
            reply_token=token, received_at=now,
        )  # fmt: skip
        # 再送なら、はじめに受け取ったときの相手が処理する(あとで相手を切り替えていても)
        persona_id = await self.inbox.persona_of(user_id, item.webhook_event_id, item.message_id)
        persona_id = persona_id or await self._selected(user_id, item.event_ts, now)
        if persona_id is None:
            logger.warning("公開中のペルソナがないため、LINE の発話を処理できません")
            return
        if await self.inbox.save(user_id, persona_id, item):
            await self.queue.send([Job("line_turn", user_id=user_id, persona_id=persona_id)])
            telemetry.record_line_seconds("receive", max(0.0, (now - item.event_ts).total_seconds()))

    async def _pick(self, user_id: uuid.UUID, persona_id: str, at: datetime, token: str | None) -> None:
        """相手を切り替える。次の発話に間に合うよう、応答(200)の前に済ませる。"""
        persona = await self.personas.get_persona(persona_id)
        if persona is None:
            self._spawn(self._list(user_id, token))  # 公開をやめたペルソナなど
            return
        await self.inbox.select(user_id, persona_id, at)
        text = f"相手を「{persona.name}」に切り替えました。記憶は、ペルソナごとに分かれています。"
        self._spawn(self._reply(token, [msg.notice(text)]))

    async def _list(self, user_id: uuid.UUID, token: str | None, offset: int = 0) -> None:
        """相手を選ぶボタン。ボタンの出ない LINE(PC 版など)のために、文字での選び方も書く。"""
        personas = await self.personas.list_personas()
        if not personas:
            await self._reply(token, [msg.notice(NO_PARTNER)])
            return
        offset = offset if offset < len(personas) else 0
        page = personas[offset : offset + PAGE]
        choices = [msg.choice(p.name, msg.PICK + p.persona_id, icon_url(self.web_url, p)) for p in page]
        if len(personas) > PAGE:
            following = offset + PAGE if offset + PAGE < len(personas) else 0
            choices.append(msg.choice("ほかの相手", f"{msg.LIST}{following}"))
        selected = (await self.inbox.state(user_id)).selected_persona_id
        current = next((p.name for p in personas if p.persona_id == selected), None)
        lines = [f"いまの相手は「{current}」です。" if current else "まだ相手を選んでいません。", "だれと話しますか。"]
        lines += [f"・{p.name}" for p in page]
        lines.append(f"ボタンが出ないときは、「{msg.PARTNER_COMMAND} {page[0].name}」のように送ってください。")
        await self._reply(token, [msg.with_choices(msg.notice("\n".join(lines)), choices)])

    async def _sticker(self, user_id: uuid.UUID, token: str | None, now: datetime) -> None:
        """スタンプは既読だけ。最初の1回と、危機のあとの無言を禁止する期間は、案内を返す。"""
        first = await self.inbox.first_sticker(user_id, now)
        if first or (self.exempt is not None and await self.exempt(user_id, now)):
            await self._reply(token, [msg.notice(STICKER)])

    async def _selected(self, user_id: uuid.UUID, event_ts: datetime, now: datetime) -> str | None:
        """いま選んでいる相手。まだなら、最後に話したペルソナ(なければ、一覧の最初)を選んで、覚えておく。"""
        state = await self.inbox.state(user_id)
        selected, before = state.selected_persona_id, state.previous_persona_id
        late = before is not None and state.switched_at is not None and event_ts < state.switched_at
        if before and late and await self.personas.get_persona(before) is not None:
            return before  # 切り替えより前の発話が、あとから届いた
        if selected and await self.personas.get_persona(selected) is not None:
            return selected
        latest = await self.inbox.latest_persona(user_id)
        if latest is None or await self.personas.get_persona(latest) is None:
            latest = next((p.persona_id for p in await self.personas.list_personas()), None)
        if latest is not None:
            await self.inbox.select(user_id, latest, now)
        return latest

    async def _unsend(self, user_id: uuid.UUID, message_id: str) -> None:
        if not message_id:
            return
        persona_id = await self.inbox.persona_of(user_id, "", message_id)
        if persona_id is None or await self.inbox.discard(user_id, persona_id, message_id):
            return
        # 処理を始めていた: 同じキューの順番で、応答のあとに、記録を消す
        await self.queue.send([Job("line_unsend", user_id=user_id, persona_id=persona_id, subject=message_id)])

    # --- 連携と解除 ---

    async def _unlinked(self, line_user_id: str, message: dict[str, Any], token: str | None) -> None:
        """連携していない相手。本文は保存せず、LLM にも送らない。"""
        text = str(message.get("text", "")) if message.get("type") == "text" else ""
        result = await self.link.claim(line_user_id, text)
        if result == "claimed":
            await self._reply(token, [msg.confirm(CLAIMED, "連携する", msg.CONFIRM_LINK, "連携しない", msg.CANCEL_LINK)])
            return
        guide = msg.notice(LINK_RESULT[result] if result else link_guide(self.web_url))
        await self._reply(token, msg.with_crisis(text, [guide]))

    async def _postback(self, line_user_id: str, data: str, token: str | None) -> None:
        if data == msg.CONFIRM_LINK:
            text = LINK_RESULT[await self.link.confirm(line_user_id)]
        elif data == msg.CANCEL_LINK:
            text = CANCELLED
        elif data == msg.CONFIRM_UNLINK:
            text = UNLINKED if await self.link.unlink_from_line(line_user_id) else NOT_LINKED
        elif data == msg.CANCEL_UNLINK:
            text = UNLINK_CANCELLED
        else:
            return
        await self._reply(token, [msg.notice(text)])

    async def _reply(self, token: str | None, messages: list[dict[str, Any]]) -> None:
        if token:
            telemetry.record_line_event(f"notice_{await self.client.reply(token, messages)}")

    def _spawn(self, coroutine: Awaitable[None]) -> None:
        """2秒以内に 200 を返すため、LINE への送信を待たない。"""

        async def run() -> None:
            try:
                await coroutine
            except Exception as exc:  # noqa: BLE001
                logger.warning("LINE の案内に失敗しました: %s", type(exc).__name__)

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """送りかけの案内を待つ(終了時と、テストで使う)。"""
        while self._tasks:
            waiting = list(self._tasks)
            await asyncio.gather(*waiting)
            self._tasks.difference_update(waiting)  # 完了済みだけが残ると、gather は譲らずに戻る(空回りを防ぐ)
