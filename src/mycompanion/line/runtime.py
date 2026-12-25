"""LINE の受け付けと処理を組み立てて、動かす(本体仕様書 §11.5.1、§15.1 の M12 の手順3)。

dev では、API と同じプロセスで、専用のキュー(line-events)を処理する。`MYCOMPANION_JOB_QUEUE` が inline なら、
Service Bus を使わず、プロセスの中で処理する(ローカルの開発用)。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime

from mycompanion import telemetry
from mycompanion.account.service import AccountOps
from mycompanion.config import ConfigError, EngineSettings
from mycompanion.db.line_inbox import PgLineInbox, PgPushLedger
from mycompanion.db.line_store import PgLineLinkStore
from mycompanion.db.postgres import Database
from mycompanion.db.stores import PgCosmosStores
from mycompanion.engine.engine import Engine
from mycompanion.jobs.queue import LINE_QUEUE_NAME, InlineJobQueue, ServiceBusJobQueue
from mycompanion.jobs.runner import JobResult
from mycompanion.jobs.types import Job
from mycompanion.line.client import ChannelSecret, LineClient, keyvault_secret
from mycompanion.line.link import LineLinkOps
from mycompanion.line.menu import LineMenu
from mycompanion.line.processor import LineProcessor
from mycompanion.line.push import LineProactive, LinePusher
from mycompanion.line.webhook import LineWebhook
from mycompanion.push.service import push_subject

logger = logging.getLogger(__name__)

CONCURRENCY = 4  # 並行して応答するユーザーの数
IDLE_SECONDS = 5.0  # 発話が途切れてから、次のユーザーに移るまで
STOP_SECONDS = 25.0  # 終了のとき、処理中の応答を待つ時間(Container Apps の猶予は30秒)


def line_proactive(
    channel_id: str, vault_uri: str, database: Database, stores: PgCosmosStores, settings: EngineSettings,
    web_origins: tuple[str, ...],
) -> tuple[LineProactive, Callable[[], Awaitable[None]]]:  # fmt: skip
    """ワーカーから、話しかけを LINE で送るためのもの。止めるための関数も返す。"""
    client = LineClient(channel_id, ChannelSecret(keyvault_secret(vault_uri)))
    pusher = LinePusher(client, PgPushLedger(database), settings)
    links, inbox = PgLineLinkStore(database), PgLineInbox(database)
    return LineProactive(inbox, links, pusher, stores, settings, push_subject(web_origins)), client.close


async def open_line(
    channel_id: str, vault_uri: str, database: Database, engine: Engine, stores: PgCosmosStores,
    account: AccountOps, settings: EngineSettings, web_origins: tuple[str, ...],
) -> tuple[LineWebhook, Callable[[], Awaitable[None]]]:  # fmt: skip
    """受け付けと、止めるための関数を返す。"""
    secret = ChannelSecret(keyvault_secret(vault_uri))
    client = LineClient(channel_id, secret)
    inbox, links = PgLineInbox(database), PgLineLinkStore(database)
    web_url = push_subject(web_origins)
    pusher = LinePusher(client, PgPushLedger(database), settings)
    menu = LineMenu(client)
    processor = LineProcessor(engine, inbox, links, client, stores, account.status, settings, pusher, web_url, menu)

    async def handle(job: Job, now: datetime) -> JobResult:
        started = time.perf_counter()
        result = await processor.handle(job, now)
        telemetry.record_job(job.kind, result.status, time.perf_counter() - started, result.counts)
        return result

    async def exempt(user_id: uuid.UUID, now: datetime) -> bool:
        until = (await stores.load_user_context(user_id)).exempt_until
        return until is not None and until > now

    stop = asyncio.Event()
    worker: asyncio.Task[None] | None = None
    queue: InlineJobQueue | ServiceBusJobQueue
    if (os.environ.get("MYCOMPANION_JOB_QUEUE") or "inline").strip() == "servicebus":
        from azure.identity.aio import DefaultAzureCredential

        namespace = os.environ.get("SERVICEBUS_FULLY_QUALIFIED_NAMESPACE", "").strip()
        if not namespace:
            raise ConfigError("Service Bus の設定が不足しています: SERVICEBUS_FULLY_QUALIFIED_NAMESPACE")
        queue = ServiceBusJobQueue(namespace, DefaultAzureCredential(), LINE_QUEUE_NAME, owns_credential=True)
        worker = asyncio.create_task(queue.serve(handle, CONCURRENCY, stop, IDLE_SECONDS))
    else:
        queue = InlineJobQueue(handle)
    await secret.get()  # 最初の Webhook を待たせないよう、先に読む(なければ、次の受信で読み直す)
    webhook = LineWebhook(
        secret, client, LineLinkOps(links, settings, menu=menu), inbox, queue, stores, web_url=web_url, exempt=exempt
    )

    async def close() -> None:
        await webhook.drain()
        stop.set()
        if worker is not None:
            await asyncio.wait([worker], timeout=STOP_SECONDS)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await queue.close()
        await client.close()

    logger.info("LINE の受け付けを始めました")
    return webhook, close
