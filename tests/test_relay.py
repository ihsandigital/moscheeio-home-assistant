"""The relay websocket: how long it waits before it connects again."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiohttp
import pytest

from custom_components.moscheeio.relay import RelayClient

REFUSED = {"type": "join_error", "code": "device_unassigned"}
JOINED = {"type": "joined"}
LOST = "the connection is lost"


class FakeSocket:
    """One connection: plays its answers, then closes."""

    def __init__(self, answers: list[Any]) -> None:
        self.answers = list(answers)
        self.closed = False

    async def __aenter__(self) -> FakeSocket:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.closed = True

    async def send_str(self, _data: str) -> None:
        return None

    async def close(self) -> None:
        self.closed = True

    async def receive(self, timeout: float | None = None) -> aiohttp.WSMessage:
        if self.closed or not self.answers:
            return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)
        answer = self.answers.pop(0)
        if answer == LOST:
            raise TimeoutError
        return aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps(answer), None)


class FakeSession:
    """Gives out one scripted connection after the other."""

    def __init__(self, connections: list[list[Any] | Exception]) -> None:
        self.connections = list(connections)

    def ws_connect(self, _url: str, **_: object) -> FakeSocket:
        connection = self.connections.pop(0)
        if isinstance(connection, Exception):
            raise connection
        return FakeSocket(connection)


async def waits_for(connections: list[list[Any] | Exception]) -> list[float]:
    """The wait after each of these connections, in seconds."""
    client = RelayClient(
        FakeSession(connections),  # type: ignore[arg-type]
        lambda: "wss://relay.test",
        lambda: "token",
        lambda _message: None,
        lambda _joined: None,
    )
    waits: list[float] = []
    done = asyncio.Event()

    async def pause(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == len(connections):
            done.set()
            await asyncio.Event().wait()

    client._pause = pause  # type: ignore[method-assign]
    client.start(asyncio.get_running_loop().create_task)
    await asyncio.wait_for(done.wait(), timeout=5)
    await client.stop()
    return waits


async def test_refusals_wait_longer_each_time() -> None:
    """A Home Assistant that was removed doesn't ask every 2 seconds for good."""
    assert await waits_for([[REFUSED]] * 8) == [2, 4, 8, 16, 32, 60, 60, 60]


async def test_accepted_connection_starts_over() -> None:
    """After a connection that worked, the next attempt comes after 2 seconds."""
    waits = await waits_for([[REFUSED]] * 6 + [[JOINED], [JOINED, LOST], [REFUSED]])
    assert waits == [2, 4, 8, 16, 32, 60, 2, 2, 4]


async def test_unreachable_relay_waits_longer_each_time() -> None:
    """No connection at all behaves as before."""
    down = aiohttp.ClientConnectionError("down")
    assert await waits_for([down] * 7) == [2, 4, 8, 16, 32, 60, 60]


async def test_a_refusal_is_logged_once_per_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The log names every reason, but not every attempt."""
    other = {"type": "join_error", "code": "device_unauthorized"}
    with caplog.at_level(logging.DEBUG, "custom_components.moscheeio.relay"):
        await waits_for([[REFUSED]] * 3 + [[other]] * 2 + [[JOINED], [other]])
    warnings = [r.args[0] for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [
        "device_unassigned",
        "device_unauthorized",
        "device_unauthorized",
    ]
