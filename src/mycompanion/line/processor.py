"""LINE の発話の処理: 受信箱 → エンジン → 返信(本体仕様書 §15.1 の M12 の手順3)。

- キューは `user_id` ごとに順に処理するので、同じユーザーの発話が、並行して処理されることはない。
- 最後の発話から2.5秒(最長8秒)待ち、届いた発話をまとめて1ターンにする(返信トークンは、いちばん新しいもの)。
- 性格による間を、生成の時間を含めて20秒までおく。危機と質問への返事には、間をおかない。
- 受信から45秒を過ぎたか、返信トークンが無効なら、プッシュで送る。プッシュもできなければ、応答は Web の会話に残る。
- 返信の結果が分からないときは、プッシュしない(二重送信を避ける)。
- 処理の途中でプロセスが止まった発話は、やり直さない(同じ発話に2回応答しないため)。受信箱の行は、24時間で消える。
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from mycompanion import telemetry
from mycompanion.channel.types import Capabilities, TurnInput
from mycompanion.config import EngineSettings
from mycompanion.engine.engine import Engine, EngineError, traits_of
from mycompanion.jobs.runner import JobResult
from mycompanion.jobs.types import Job
from mycompanion.line import messages as msg
from mycompanion.line.client import LineClient
from mycompanion.line.icons import icon_url
from mycompanion.line.inbox import Incoming, LineInbox
from mycompanion.line.link import LineLinkStore
from mycompanion.line.menu import LineMenu
from mycompanion.line.pace import is_question, pause_seconds
from mycompanion.line.push import LinePusher
from mycompanion.llm.client import Persona

logger = logging.getLogger(__name__)

CONSENT_NEEDED = "会話を続けるには、Web で、年齢の質問と必須の同意が必要です。"
TURN_FAILED = "いま応答を作れませんでした。少し待ってから、もう一度送ってください。"
CAPABILITIES = Capabilities(max_len=msg.MAX_UNITS)

# user_id → 同意の状況(missing / memory / romantic_expression)
ConsentLookup = Callable[[uuid.UUID], Awaitable[dict[str, Any]]]


class PersonaLookup(Protocol):
    async def get_persona(self, persona_id: str) -> Persona | None: ...


@dataclass
class LineProcessor:
    engine: Engine
    inbox: LineInbox
    links: LineLinkStore
    client: LineClient
    personas: PersonaLookup
    consent: ConsentLookup
    settings: EngineSettings
    pusher: LinePusher
    web_url: str = ""
    menu: LineMenu | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    async def handle(self, job: Job, now: datetime) -> JobResult:
        """キューから呼ぶ。失敗しても例外にしない(メッセージは完了にする)。"""
        if job.user_id is None or job.persona_id is None:
            return JobResult("skipped")
        try:
            if job.kind == "line_turn":
                return JobResult("done", {"turns": await self._turns(job.user_id, job.persona_id)})
            if job.kind == "line_unsend" and job.subject:
                return JobResult("done", {"unsent": int(await self._unsend(job.user_id, job.persona_id, job.subject))})
            return JobResult("skipped")
        except Exception as exc:  # noqa: BLE001 - 種類だけを記録する
            logger.warning("LINE の処理に失敗しました: %s", type(exc).__name__)
            return JobResult("failed")

    async def _turns(self, user_id: uuid.UUID, persona_id: str) -> int:
        await self._gather(user_id, persona_id)
        items = await self.inbox.claim(user_id, persona_id)
        if items:
            await self.inbox.touch(user_id, max(item.received_at for item in items))
        groups = group(items, self.settings.max_input_chars)
        for batch in groups:
            turn: tuple[uuid.UUID, int] | None = None
            try:
                turn = await self._turn(user_id, persona_id, batch)
            except Exception as exc:  # noqa: BLE001 - 次のまとまりは処理する
                logger.warning("LINE のターンの処理に失敗しました: %s", type(exc).__name__)
            # 失敗しても、本文と返信トークンは消す
            ids = [item.webhook_event_id for item in batch]
            await self.inbox.finish(user_id, persona_id, ids, self.clock(), *(turn or (None, None)))
        return len(groups)

    async def _gather(self, user_id: uuid.UUID, persona_id: str) -> None:
        """連投をまとめるために待つ。"""
        wait, longest = self.settings.line_batch_wait_seconds, self.settings.line_batch_max_seconds
        while (span := await self.inbox.waiting(user_id, persona_id)) is not None:
            now = self.clock()
            left = min(wait - (now - span[1]).total_seconds(), longest - (now - span[0]).total_seconds())
            if left <= 0:
                return
            await self.sleep(left)

    async def _turn(self, user_id: uuid.UUID, persona_id: str, batch: list[Incoming]) -> tuple[uuid.UUID, int] | None:
        link = await self.links.link(user_id)
        if link is None:
            return None  # 受け取ったあとに、連携を解除した
        line_user_id = str(link["channel_user_id"])
        persona = await self.personas.get_persona(persona_id)
        consent = await self.consent(user_id)
        turn: tuple[uuid.UUID, int] | None = None
        spoke = False  # ペルソナが返事をしたか(案内だけのときは False)
        retry_key = uuid.uuid4()

        async def on_event(kind: str, _data: dict[str, Any]) -> None:
            if kind == "typing":  # 応答すると決まってから出す(無言のときは出さない)
                await self.client.loading(line_user_id)

        text = "\n".join(item.text for item in batch)
        if consent["missing"]:
            replies = msg.with_crisis(text, [msg.notice(CONSENT_NEEDED)])
        else:
            try:
                result = await self.engine.handle_turn(
                    user_id,
                    TurnInput(channel="line", persona_id=persona_id, text=text, capabilities=CAPABILITIES),
                    filter_mode="on",  # 下書きと見比べる表示は、LINE では使わない
                    use_memory=bool(consent["memory"]), romance_allowed=consent["romantic_expression"], events=on_event,
                )  # fmt: skip
                actions = result.output.actions
                name = persona.name if persona else ""
                replies = msg.from_actions(actions, name, icon_url(self.web_url, persona))
                spoke = any(a.type not in ("system_notice", "silence") for a in actions)
                calm = all(a.type != "system_notice" for a in actions)  # 危機の案内などを待たせない
                if persona is not None and replies and calm and not is_question(text):
                    await self._pause(persona, batch, sum(len(a.text) for a in actions if a.type != "silence"))
                if result.turn_no > 0:  # 0: 制限中の案内だけ(記録なし)
                    turn = (result.session_id, result.turn_no)
                    retry_key = uuid.uuid5(result.session_id, str(result.turn_no))
            except EngineError as exc:
                replies = msg.with_crisis(text, [msg.notice(exc.message)])
            except Exception as exc:  # noqa: BLE001 - 中身は出さず、種類だけを記録する
                logger.warning("LINE のターンで失敗しました: %s", type(exc).__name__)
                replies = msg.with_crisis(text, [msg.notice(TURN_FAILED)])
        if not replies:
            telemetry.record_line_event("silence")
            return turn
        try:
            sent = await self._send(user_id, line_user_id, batch, replies, retry_key)
            if sent and spoke and self.menu is not None:
                await self.menu.close(line_user_id, str(link["linked_at"]))  # 最初の返事のあとは、メニューを閉じておく
        except Exception as exc:  # noqa: BLE001 - 送れなくても、応答したターンは残す(送信取消で消せるように)
            logger.warning("LINE への送信に失敗しました: %s", type(exc).__name__)
        return turn

    async def _pause(self, persona: Persona, batch: list[Incoming], reply_chars: int) -> None:
        """性格による間。受信からの時間で決めるので、生成に時間がかかったときは、足さない。"""
        target = pause_seconds(
            traits_of(persona).talkativeness, reply_chars, self.settings.line_pause_max_seconds, random.uniform(0.8, 1.2)
        )
        waited = (self.clock() - max(item.received_at for item in batch)).total_seconds()
        if target > waited:
            await self.sleep(target - waited)

    async def _send(
        self, user_id: uuid.UUID, line_user_id: str, batch: list[Incoming], replies: list[dict[str, Any]], retry_key: uuid.UUID
    ) -> bool:
        latest = max(batch, key=lambda item: item.received_at)
        waited = (self.clock() - latest.received_at).total_seconds()
        outcome: str = "invalid_token"
        if latest.reply_token and waited < self.settings.line_reply_deadline_seconds:
            outcome = await self.client.reply(latest.reply_token, replies)
            telemetry.record_line_event(f"reply_{outcome}")
        if outcome == "invalid_token":
            outcome = await self.pusher.send(user_id, line_user_id, replies, retry_key, "reply", self.clock())
            telemetry.record_line_event(f"push_{outcome}")
        if outcome == "sent":
            telemetry.record_line_seconds("reply", (self.clock() - latest.received_at).total_seconds())
        return outcome == "sent"

    async def _unsend(self, user_id: uuid.UUID, persona_id: str, message_id: str) -> bool:
        """送信取消: 応答したターン(会話・感情の推定)と、そこから作った短期記憶を消す。"""
        turn = await self.inbox.turn_of(user_id, persona_id, message_id)
        if turn is None or self.engine.memory is None:
            return False
        return await self.engine.memory.forget_turn(user_id, persona_id, *turn, self.clock())


def group(items: list[Incoming], limit: int) -> list[list[Incoming]]:
    """発生の順に、1ターンの入力の上限に収まるところまで、まとめる。"""
    groups: list[list[Incoming]] = []
    size = 0
    for item in items:
        if groups and size + 1 + len(item.text) <= limit:
            groups[-1].append(item)
            size += 1 + len(item.text)
        else:
            groups.append([item])
            size = len(item.text)
    return groups
