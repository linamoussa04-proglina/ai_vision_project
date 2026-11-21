"""Standalone frame-processing service. Run with python -m backend.run_frame_worker."""

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session


logger = logging.getLogger(__name__)


class ConfigurationError(ValueError):
    """A startup error whose message can be logged without exposing values."""


@dataclass(frozen=True)
class WorkerSettings:
    database_url: str = field(repr=False)
    livekit_url: str = field(repr=False)
    livekit_api_key: str = field(repr=False)
    livekit_api_secret: str = field(repr=False)
    storage_root: Path
    retention: timedelta
    max_session_duration: timedelta
    poll_interval: float
    token_ttl: timedelta


def _required(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name)
    if value is None or not value.strip():
        raise ConfigurationError(f"{name} is required")
    return value


def _positive_number(environ: Mapping[str, str], name: str) -> float:
    raw = _required(environ, name)
    try:
        number = float(raw)
    except ValueError:
        raise ConfigurationError(f"{name} must be a finite positive number") from None
    if not isfinite(number) or number <= 0:
        raise ConfigurationError(f"{name} must be a finite positive number")
    return number


def _duration(environ: Mapping[str, str], name: str, unit: timedelta) -> timedelta:
    try:
        duration = unit * _positive_number(environ, name)
    except OverflowError:
        raise ConfigurationError(f"{name} is outside the supported duration range") from None
    if not duration:
        raise ConfigurationError(f"{name} is too small to represent")
    return duration


def _storage_root(environ: Mapping[str, str]) -> Path:
    candidate = Path(_required(environ, "FRAME_STORAGE_ROOT"))
    if not candidate.is_absolute():
        raise ConfigurationError("FRAME_STORAGE_ROOT must be absolute")
    try:
        root = candidate.resolve(strict=True)
        exists = root.is_dir()
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError("FRAME_STORAGE_ROOT must be an existing directory") from None
    if not exists:
        raise ConfigurationError("FRAME_STORAGE_ROOT must be an existing directory")
    repo = Path(__file__).resolve().parents[1]
    client_roots = (repo / "web_dashboard", repo / "mobile_app")
    if (
        any(root.is_relative_to(client_root.resolve()) for client_root in client_roots)
        or any(part.casefold() in {"public", "static"} for part in root.parts)
    ):
        raise ConfigurationError("FRAME_STORAGE_ROOT must be outside client and public directories")
    return root


def load_settings(environ: Mapping[str, str]) -> WorkerSettings:
    database_url = _required(environ, "DATABASE_URL")
    try:
        url = make_url(database_url)
        if url.get_backend_name() not in {"postgresql", "sqlite"} or url.get_dialect().is_async:
            raise ValueError
        if not url.database or (
            url.get_backend_name() == "sqlite"
            and (url.database == ":memory:" or url.query.get("mode") == "memory" or url.host)
        ):
            raise ValueError
    except (ArgumentError, ValueError):
        raise ConfigurationError("DATABASE_URL must name a synchronous PostgreSQL or SQLite database") from None

    livekit_url = _required(environ, "LIVEKIT_URL")
    try:
        endpoint = urlsplit(livekit_url)
        if (
            endpoint.scheme not in {"ws", "wss"} or not endpoint.hostname
            or endpoint.port == 0 or endpoint.username is not None or endpoint.password is not None
            or endpoint.query or endpoint.fragment or any(char.isspace() for char in livekit_url)
        ):
            raise ValueError
    except ValueError:
        raise ConfigurationError("LIVEKIT_URL must be a WebSocket URL with a host and no credentials") from None

    return WorkerSettings(
        database_url=database_url,
        livekit_url=livekit_url,
        livekit_api_key=_required(environ, "LIVEKIT_API_KEY"),
        livekit_api_secret=_required(environ, "LIVEKIT_API_SECRET"),
        storage_root=_storage_root(environ),
        retention=_duration(environ, "FRAME_RETENTION_HOURS", timedelta(hours=1)),
        max_session_duration=_duration(environ, "FRAME_MAX_SESSION_SECONDS", timedelta(seconds=1)),
        poll_interval=_positive_number(environ, "FRAME_POLL_INTERVAL_SECONDS"),
        token_ttl=_duration(environ, "LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS", timedelta(seconds=1)),
    )


async def run_frame_service(
    *,
    settings: WorkerSettings,
    session_factory: Callable[[], Session],
    stop: asyncio.Event,
) -> None:
    from .frame_supervisor import supervise_sessions
    from .frame_worker import run_camera_session
    from .livekit_frame_adapter import LiveKitFrameAdapter
    from .worker_tokens import MAX_RECEIVER_TOKEN_TTL, create_receiver_token

    if not timedelta(seconds=1) <= settings.token_ttl <= MAX_RECEIVER_TOKEN_TTL:
        raise ConfigurationError("LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS must be between 1 and 300")

    async def worker(*, session_id: str, stop: asyncio.Event) -> None:
        if stop.is_set():
            return
        token = await asyncio.to_thread(
            create_receiver_token,
            session_id=session_id,
            session_factory=session_factory,
            api_key=settings.livekit_api_key,
            api_secret=settings.livekit_api_secret,
            ttl=settings.token_ttl,
        )
        if stop.is_set():
            return
        await run_camera_session(
            session_id=session_id,
            session_factory=session_factory,
            adapter=LiveKitFrameAdapter(url=settings.livekit_url, token=token),
            storage_root=settings.storage_root,
            retention=settings.retention,
            stop=stop,
        )

    await supervise_sessions(
        session_factory=session_factory,
        worker=worker,
        poll_interval=settings.poll_interval,
        max_session_duration=settings.max_session_duration,
        clock=lambda: datetime.now(timezone.utc),
        stop=stop,
    )


@contextmanager
def _shutdown_signals(stop: asyncio.Event):
    loop = asyncio.get_running_loop()
    previous_handlers = {}

    def request_stop(_signum, _frame):
        loop.call_soon_threadsafe(stop.set)

    try:
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            signum = getattr(signal, name, None)
            if signum is not None:
                try:
                    previous_handlers[signum] = signal.signal(signum, request_stop)
                except (OSError, ValueError):
                    continue
        yield
    finally:
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)


async def _serve(settings: WorkerSettings, session_factory: Callable[[], Session]) -> None:
    stop = asyncio.Event()
    with _shutdown_signals(stop):
        await run_frame_service(settings=settings, session_factory=session_factory, stop=stop)


def main() -> int:
    try:
        from . import config  # Load backend/.env, with process environment taking precedence.

        settings = load_settings(os.environ)
        # Existing database and model modules use top-level backend imports.
        backend_dir = str(Path(__file__).resolve().parent)
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        from database import SessionLocal, engine

        try:
            asyncio.run(_serve(settings, SessionLocal))
        finally:
            engine.dispose()
    except ConfigurationError as exc:
        logger.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception:
        logger.error("Frame worker service failed during startup or operation")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
