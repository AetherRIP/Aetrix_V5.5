"""An open stream must not outlive the process that is stopping.

Uvicorn's graceful shutdown waits for every response, and a server-sent event
stream never finishes by itself.  Before the bus could be closed, a deploy asked
the API to stop, waited out its stop timeout and then SIGKILLed it — cutting the
stream (``ERR_HTTP2_PROTOCOL_ERROR`` in the browser) and every other in-flight
request with it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from app.api.v1 import messaging
from app.core.security import Principal
from app.services.messaging_bus import MessagingBus


class _NoEvents:
    """Counts the history reads so their cadence can be asserted."""

    reads = 0

    def __init__(self, _session: Any) -> None:
        pass

    def events_since(self, _principal: Principal, _last: Any) -> list[dict[str, Any]]:
        type(self).reads += 1
        return []


@contextmanager
def _session() -> Iterator[object]:
    yield object()


def _install(monkeypatch: Any) -> MessagingBus:
    bus = MessagingBus()
    monkeypatch.setattr(messaging, "messaging_bus", bus)
    monkeypatch.setattr(messaging, "session_scope", _session)
    monkeypatch.setattr(messaging, "MessagingService", _NoEvents)
    return bus


def _principal() -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        subject="test:stream",
        role="TEACHER",
    )


def test_heartbeats_do_not_become_one_database_read_per_second(monkeypatch: Any) -> None:
    _NoEvents.reads = 0
    bus = _install(monkeypatch)
    stream = messaging._event_stream(_principal())

    assert next(stream) == "retry: 3000\n\n"
    for _ in range(3):
        assert next(stream) == ": keep-alive\n\n"

    # Three seconds of silence is one history read, not three.
    assert _NoEvents.reads == 1

    bus.close()
    assert list(stream) == []


def test_a_stream_ends_when_shutdown_closes_the_bus(monkeypatch: Any) -> None:
    bus = _install(monkeypatch)
    stream = messaging._event_stream(_principal())

    assert next(stream) == "retry: 3000\n\n"
    bus.close()

    # No second heartbeat, no query, no parked generator: it returns now.
    assert list(stream) == []
    assert bus.closing is True
    assert bus.subscriber_count == 0


def test_closing_wakes_a_stream_parked_on_its_heartbeat(monkeypatch: Any) -> None:
    bus = _install(monkeypatch)
    stream = messaging._event_stream(_principal())

    assert next(stream) == "retry: 3000\n\n"
    # One second of silence produces the keep-alive that holds the connection.
    assert next(stream) == ": keep-alive\n\n"
    assert bus.subscriber_count == 1

    bus.close()

    assert list(stream) == []
    assert bus.subscriber_count == 0
