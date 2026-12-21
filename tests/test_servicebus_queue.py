"""Service Bus への送信の接続の使い回し(本体仕様書 §15.1 の M12)。接続は偽物で、Azure には出ない。"""

import asyncio
import uuid
from typing import Self

import pytest

from mycompanion.jobs import queue as queue_module
from mycompanion.jobs.queue import ServiceBusJobQueue
from mycompanion.jobs.types import Job


class FakeSender:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client
        self.sent: list[str] = []
        self.closed = False
        self.close_gate: asyncio.Event | None = None
        self.close_error: Exception | None = None

    async def __aenter__(self) -> Self:
        if self.client.open_error is not None:
            raise self.client.open_error
        return self

    async def create_message_batch(self) -> "FakeBatch":
        return FakeBatch()

    async def send_messages(self, batch: "FakeBatch") -> None:
        assert not self.closed
        self.client.active += 1
        self.client.most_active = max(self.client.most_active, self.client.active)
        await asyncio.sleep(0)
        self.client.active -= 1
        if self.client.send_error is not None:
            raise self.client.send_error
        self.sent += batch.sessions

    async def close(self) -> None:
        if self.close_gate is not None:
            await self.close_gate.wait()
        if self.close_error is not None:
            raise self.close_error
        self.closed = True


class FakeBatch:
    def __init__(self) -> None:
        self.sessions: list[str] = []

    def add_message(self, message) -> None:
        if len(self.sessions) >= 2:
            raise ValueError("full")
        self.sessions.append(message.session_id)


class FakeClient:
    def __init__(self) -> None:
        self.senders: list[FakeSender] = []
        self.open_error: Exception | None = None
        self.send_error: Exception | None = None
        self.active = self.most_active = 0
        self.closed = False

    def get_queue_sender(self, _name: str) -> FakeSender:
        self.senders.append(FakeSender(self))
        return self.senders[-1]

    async def close(self) -> None:
        assert all(s.closed or s.close_error for s in self.senders)
        self.closed = True


@pytest.fixture
def client() -> FakeClient:
    return FakeClient()


@pytest.fixture
def queue(client, monkeypatch) -> ServiceBusJobQueue:
    monkeypatch.setattr("azure.servicebus.aio.ServiceBusClient", lambda **_: client)
    return ServiceBusJobQueue("example.invalid", object(), "line-events")


def job() -> Job:
    return Job("ping", user_id=uuid.uuid4())


async def test_sender_is_reused_and_closed_at_the_end(queue, client):
    jobs = [job() for _ in range(3)]
    for item in jobs:
        assert await queue.send([item]) == 1
    assert len(client.senders) == 1 and not client.senders[0].closed
    assert client.senders[0].sent == [j.queue_session for j in jobs]
    await queue.close()
    assert client.senders[0].closed and client.closed


async def test_full_batch_is_split(queue, client):
    jobs = [job() for _ in range(5)]
    assert await queue.send(jobs) == 5
    assert client.senders[0].sent == [j.queue_session for j in jobs]


async def test_nothing_to_send_opens_nothing(queue, client):
    assert await queue.send([]) == 0
    assert client.senders == []
    await queue.close()


async def test_old_sender_is_replaced_without_waiting_for_its_close(queue, client, monkeypatch):
    await queue.send([job()])
    old = client.senders[0]
    old.close_gate = asyncio.Event()  # 閉じ終わらない
    monkeypatch.setattr(queue_module, "SENDER_MAX_AGE_SECONDS", 0.0)
    await asyncio.wait_for(queue.send([job()]), 1)
    assert len(client.senders) == 2 and len(client.senders[1].sent) == 1 and not old.closed
    old.close_gate.set()
    await queue.close()
    assert old.closed


async def test_failed_send_is_raised_and_the_next_send_uses_a_new_sender(queue, client):
    client.send_error = RuntimeError("切れた")
    with pytest.raises(RuntimeError):
        await queue.send([job()])
    client.send_error = None
    assert await queue.send([job()]) == 1
    assert len(client.senders) == 2
    await queue.close()


async def test_failed_open_is_raised_and_the_next_send_opens_again(queue, client):
    client.open_error = RuntimeError("つながらない")
    with pytest.raises(RuntimeError):
        await queue.send([job()])
    client.senders.clear()
    client.open_error = None
    assert await queue.send([job()]) == 1


async def test_sends_do_not_overlap_on_one_sender(queue, client):
    await asyncio.gather(*(queue.send([job()]) for _ in range(5)))
    assert len(client.senders) == 1 and len(client.senders[0].sent) == 5
    assert client.most_active == 1


async def test_close_error_does_not_stop_the_shutdown(queue, client):
    await queue.send([job()])
    client.senders[0].close_error = RuntimeError("閉じられない")
    await queue.close()
    assert client.closed
