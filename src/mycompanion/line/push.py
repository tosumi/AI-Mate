"""LINE のプッシュの通数と、話しかけの配信(本体仕様書 §15.1 の M12 の手順4)。

- 無料のプランは月200通。20通を、返信できなかったときのために残し、話しかけは180通で止める。
- 送る前に枠を取り、送れなかったら戻す。結果が分からないときは、送ったものとして数える。
- 使った数は、自前の記録と、LINE の API が返す利用数(概算)の、大きいほうを使う。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from mycompanion import telemetry
from mycompanion.config import EngineSettings
from mycompanion.line import messages as msg
from mycompanion.line.client import LineClient, SendResult
from mycompanion.line.icons import icon_url
from mycompanion.line.inbox import LineInbox
from mycompanion.line.link import LineLinkStore
from mycompanion.llm.client import Persona

logger = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")  # 稼働時間と、通数の月・日の区切り(LINE の側の区切りの時刻は、未確認)
PushKind = Literal["reply", "proactive"]
ReserveResult = Literal["ok", "quota", "daily", "duplicate"]


class PushLedger(Protocol):
    async def reserve(
        self, user_id: uuid.UUID, retry_key: uuid.UUID, kind: PushKind, now: datetime, limit: int, known: int,
        daily_limit: int,
    ) -> ReserveResult: ...  # fmt: skip

    async def finish(self, user_id: uuid.UUID, retry_key: uuid.UUID, sent: bool) -> None: ...


class PersonaLookup(Protocol):
    async def get_persona(self, persona_id: str) -> Persona | None: ...


def month_of(now: datetime) -> str:
    return now.astimezone(JST).strftime("%Y-%m")


def day_start(now: datetime) -> datetime:
    return datetime.combine(now.astimezone(JST).date(), time(), JST)


class InMemoryPushLedger:
    """テスト用。振る舞いは、マイグレーション 0026 の関数と同じにする。"""

    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, dict[str, Any]] = {}

    async def reserve(
        self, user_id: uuid.UUID, retry_key: uuid.UUID, kind: PushKind, now: datetime, limit: int, known: int,
        daily_limit: int,
    ) -> ReserveResult:  # fmt: skip
        if retry_key in self.rows:
            return "duplicate"
        live = [r for r in self.rows.values() if r["status"] != "failed"]
        today = [r for r in live if r["user_id"] == user_id and r["kind"] == "proactive" and r["at"] >= day_start(now)]
        if kind == "proactive" and len(today) >= daily_limit:
            return "daily"
        if max(sum(r["month"] == month_of(now) for r in live), known) >= limit:
            return "quota"
        self.rows[retry_key] = {
            "user_id": user_id, "kind": kind, "month": month_of(now), "at": now, "status": "reserved",
        }  # fmt: skip
        return "ok"

    async def finish(self, user_id: uuid.UUID, retry_key: uuid.UUID, sent: bool) -> None:
        row = self.rows.get(retry_key)
        if row is not None and row["user_id"] == user_id:
            row["status"] = "sent" if sent else "failed"


@dataclass
class LinePusher:
    """通数の枠を取ってから、プッシュする。"""

    client: LineClient
    ledger: PushLedger
    settings: EngineSettings

    async def send(
        self, user_id: uuid.UUID, line_user_id: str, messages: list[dict[str, Any]], retry_key: uuid.UUID,
        kind: PushKind, now: datetime,
    ) -> SendResult | Literal["daily", "duplicate"]:  # fmt: skip
        limit = self.settings.line_push_monthly_limit
        if kind == "proactive":
            limit -= self.settings.line_push_reserve
        known = await self.client.used_this_month()
        reserved = await self.ledger.reserve(
            user_id, retry_key, kind, now, limit, known or 0, self.settings.line_proactive_max_per_day
        )
        if reserved != "ok":
            return reserved
        result = await self.client.push(line_user_id, messages, retry_key)
        if result != "unknown":  # 分からないときは、枠を取ったままにする
            await self.ledger.finish(user_id, retry_key, result == "sent")
        return result


def minutes_left(now: datetime, hours: str) -> float:
    """稼働時間の終わりまでの分数。稼働時間の外なら 0。"""
    local = now.astimezone(JST)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    minute = (local - midnight) / timedelta(minutes=1)
    for start, end in parse_hours(hours):
        if start <= minute < end:
            return end - minute
    return 0.0


def parse_hours(hours: str) -> list[tuple[int, int]]:
    """「07:00-10:00,11:00-14:00」の形を、0時からの分数の組にする。"""

    def minutes(text: str) -> int:
        hour, minute = text.strip().split(":")
        return int(hour) * 60 + int(minute)

    spans = [tuple(minutes(part) for part in span.split("-")) for span in hours.split(",") if span.strip()]
    return [(start, end) for start, end in spans]


@dataclass
class LineProactive:
    """話しかけを LINE で送る。送らなかったときは理由を返し、呼び出し側が Web Push にする。"""

    inbox: LineInbox
    links: LineLinkStore
    pusher: LinePusher
    personas: PersonaLookup
    settings: EngineSettings
    web_url: str = ""

    async def deliver(
        self, user_id: uuid.UUID, persona: Persona, text: str, session_id: uuid.UUID, turn_no: int, now: datetime
    ) -> str:
        """`sent` と `unknown`(届いたか分からない)のときは、ほかの方法で送ってはいけない。"""
        outcome = await self._deliver(user_id, persona, text, session_id, turn_no, now)
        telemetry.record_line_event(f"proactive_{outcome}")
        return outcome

    async def _deliver(
        self, user_id: uuid.UUID, persona: Persona, text: str, session_id: uuid.UUID, turn_no: int, now: datetime
    ) -> str:
        link = await self.links.link(user_id)
        if link is None:
            return "not_linked"
        state = await self.inbox.state(user_id)
        if state.blocked:
            return "blocked"
        if not state.push_enabled:
            return "not_enabled"
        if minutes_left(now, self.settings.line_hours) < self.settings.line_proactive_min_left_minutes:
            return "closed"
        quiet = timedelta(minutes=self.settings.line_proactive_quiet_minutes)
        if state.last_message_at is not None and now - state.last_message_at < quiet:
            return "talking"
        if state.last_proactive_at is not None and (
            state.last_message_at is None or state.last_message_at < state.last_proactive_at
        ):
            return "unanswered"  # ほかのペルソナの分も含めて、返事のないあいだは重ねない

        message = msg.speech(text, persona.name, icon_url(self.web_url, persona))
        before = state.selected_persona_id
        if before and before != persona.persona_id and (old := await self.personas.get_persona(before)) is not None:
            back = msg.choice(f"{old.name}に戻す", msg.PICK + old.persona_id, icon_url(self.web_url, old))
            message = msg.with_choices(message, [back])
        outcome = await self.pusher.send(
            user_id, str(link["channel_user_id"]), [message], uuid.uuid5(session_id, str(turn_no)), "proactive", now
        )
        if outcome in ("sent", "unknown"):  # 返事が、話しかけたペルソナに届くようにする
            await self.inbox.select(user_id, persona.persona_id, now)
            await self.inbox.mark_proactive(user_id, now)
        return outcome
