"""Process-local observations shared by the camera worker and session status API."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from typing import Literal


ReceiverState = Literal["unavailable", "waiting", "receiving", "disconnected", "error", "stopped", "expired"]
_FRAME_FRESHNESS_SECONDS = 10
_REJECTION_REASONS = frozenset(("blurry", "near_duplicate", "invalid_image", "redaction_failed"))


@dataclass(frozen=True)
class ReceiverStatus:
    receiver_state: ReceiverState = "unavailable"
    streaming_active: bool | None = None
    last_received_at: datetime | None = None
    last_frame_rejection: str | None = None


class ReceiverTelemetry:
    """Observations from one receiver attempt, read by synchronous API handlers."""

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._lock = Lock()
        self._status = ReceiverStatus(receiver_state="waiting")
        self._last_received = float("-inf")

    def snapshot(self) -> ReceiverStatus:
        with self._lock:
            if (
                self._status.streaming_active is True
                and self._clock() - self._last_received >= _FRAME_FRESHNESS_SECONDS
            ):
                return replace(self._status, receiver_state="unavailable", streaming_active=None)
            return self._status

    def set_state(self, state: ReceiverState, streaming_active: bool | None = None) -> None:
        with self._lock:
            self._status = replace(self._status, receiver_state=state, streaming_active=streaming_active)

    def received(self) -> None:
        with self._lock:
            self._last_received = self._clock()
            self._status = replace(
                self._status, receiver_state="receiving", streaming_active=True,
                last_received_at=datetime.now(timezone.utc),
            )

    def rejected(self, reason: str) -> None:
        if reason in _REJECTION_REASONS:
            with self._lock:
                self._status = replace(self._status, last_frame_rejection=reason)

    def saved(self) -> None:
        with self._lock:
            self._status = replace(self._status, last_frame_rejection=None)


class SessionTelemetry:
    """Bounded by the sessions currently tracked by the process supervisor."""

    def __init__(self, max_session_duration: timedelta, *, clock: Callable[[], float] = monotonic):
        self._max_session_duration = max_session_duration
        self._clock = clock
        self._lock = Lock()
        self._receivers: dict[str, ReceiverTelemetry] = {}

    def begin(self, session_id: str) -> ReceiverTelemetry:
        receiver = ReceiverTelemetry(self._clock)
        with self._lock:
            self._receivers[session_id] = receiver
        return receiver

    def discard(self, session_id: str) -> None:
        with self._lock:
            self._receivers.pop(session_id, None)

    def clear(self) -> None:
        with self._lock:
            self._receivers.clear()

    def snapshot(
        self, session_id: str, *, started_at: datetime | None, now: datetime,
    ) -> ReceiverStatus:
        if started_at is not None:
            if started_at.utcoffset() is None:
                started_at = started_at.replace(tzinfo=timezone.utc)
            if now - started_at >= self._max_session_duration:
                return ReceiverStatus(receiver_state="expired")
        with self._lock:
            receiver = self._receivers.get(session_id)
        return receiver.snapshot() if receiver is not None else ReceiverStatus()
