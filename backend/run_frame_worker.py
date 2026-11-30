"""Camera frame service shared by the API and the standalone maintenance command."""

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from importlib import import_module
from math import isfinite
from pathlib import Path
from threading import TIMEOUT_MAX
from time import get_clock_info
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session

from backend.capture.frame_selection import DEFAULT_DUPLICATE_THRESHOLD, DEFAULT_MIN_SHARPNESS, require_opencv
from backend.capture.session_telemetry import SessionTelemetry


logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from backend.enrichment.frame_processing_scheduler import FrameProcessingScheduler


class _SchedulerFactory(Protocol):
    def __call__(self, *, stop_requested: Callable[[], bool]) -> "FrameProcessingScheduler": ...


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
    cleanup_interval: float
    cleanup_batch_size: int
    max_cleanup_interval: float
    max_cleanup_batch_size: int
    minimum_sharpness: float = DEFAULT_MIN_SHARPNESS
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD
    ocr_enabled: bool = False
    yolo_enabled: bool = False
    ocr_model_dir: Path | None = field(default=None, repr=False)
    yolo_checkpoint: Path | None = field(default=None, repr=False)
    ocr_preprocessing: str = "off"

    def __post_init__(self) -> None:
        if self.ocr_preprocessing not in ("off", "on"):
            raise ConfigurationError("FRAME_OCR_PREPROCESSING must be off or on")
        if not isfinite(self.minimum_sharpness) or self.minimum_sharpness < 0:
            raise ConfigurationError("FRAME_MIN_SHARPNESS must be finite and nonnegative")
        if not 0 <= self.duplicate_threshold <= 1:
            raise ConfigurationError("FRAME_DUPLICATE_THRESHOLD must be between 0 and 1")
        resolution = get_clock_info("monotonic").resolution
        if type(self.max_cleanup_interval) not in (int, float) or not resolution <= self.max_cleanup_interval <= TIMEOUT_MAX:
            raise ConfigurationError("FRAME_MAX_CLEANUP_INTERVAL_SECONDS is outside the supported timer range")
        if type(self.cleanup_interval) not in (int, float) or not resolution <= self.cleanup_interval <= self.max_cleanup_interval:
            raise ConfigurationError("FRAME_CLEANUP_INTERVAL_SECONDS is outside the configured interval range")
        if type(self.max_cleanup_batch_size) is not int or not 0 < self.max_cleanup_batch_size <= sys.maxsize:
            raise ConfigurationError("FRAME_MAX_CLEANUP_BATCH_SIZE is outside the supported integer range")
        if type(self.cleanup_batch_size) is not int or not 0 < self.cleanup_batch_size <= self.max_cleanup_batch_size:
            raise ConfigurationError("FRAME_CLEANUP_BATCH_SIZE is outside the configured batch size range")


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


def _integer(environ: Mapping[str, str], name: str) -> int:
    raw = _required(environ, name)
    try:
        return int(raw)
    except ValueError:
        raise ConfigurationError(f"{name} must be an integer") from None


def _enabled(environ: Mapping[str, str], name: str) -> bool:
    value = environ.get(name, "false").strip().lower()
    if value in {"true", "1"}:
        return True
    if value in {"false", "0"}:
        return False
    raise ConfigurationError(f"{name} must be true, false, 1, or 0")


def _selection_threshold(environ: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(environ.get(name, str(default)))
    except ValueError:
        raise ConfigurationError(f"{name} must be a number") from None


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

    ocr_enabled = _enabled(environ, "FRAME_OCR_ENABLED")
    yolo_enabled = _enabled(environ, "FRAME_YOLO_ENABLED")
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
        cleanup_interval=_positive_number(environ, "FRAME_CLEANUP_INTERVAL_SECONDS"),
        cleanup_batch_size=_integer(environ, "FRAME_CLEANUP_BATCH_SIZE"),
        max_cleanup_interval=_positive_number(environ, "FRAME_MAX_CLEANUP_INTERVAL_SECONDS"),
        max_cleanup_batch_size=_integer(environ, "FRAME_MAX_CLEANUP_BATCH_SIZE"),
        minimum_sharpness=_selection_threshold(environ, "FRAME_MIN_SHARPNESS", DEFAULT_MIN_SHARPNESS),
        duplicate_threshold=_selection_threshold(environ, "FRAME_DUPLICATE_THRESHOLD", DEFAULT_DUPLICATE_THRESHOLD),
        ocr_enabled=ocr_enabled,
        ocr_preprocessing=environ.get("FRAME_OCR_PREPROCESSING", "off").strip().lower(),
        yolo_enabled=yolo_enabled,
        ocr_model_dir=Path(_required(environ, "FRAME_OCR_MODEL_DIR")) if ocr_enabled else None,
        yolo_checkpoint=Path(_required(environ, "FRAME_YOLO_CHECKPOINT")) if yolo_enabled else None,
    )


def _local_model_asset(path: Path | None, message: str, *, directory: bool = False) -> Path:
    if path is not None and path.is_absolute() and not path.as_posix().startswith("//"):
        try:
            resolved = path.resolve(strict=True)
            if not resolved.as_posix().startswith("//"):
                exists = resolved.is_dir() if directory else resolved.is_file()
                if exists:
                    return resolved
        except (OSError, RuntimeError, ValueError):
            pass
    raise ConfigurationError(message)


def _build_processing_scheduler(
    *, settings: WorkerSettings, session_factory: Callable[[], Session], stop_requested: Callable[[], bool],
) -> "FrameProcessingScheduler":
    from backend.enrichment.frame_processing_scheduler import FrameProcessingScheduler

    ocr_model_dir = None
    yolo_checkpoint = None
    if settings.ocr_enabled:
        ocr_model_dir = _local_model_asset(
            settings.ocr_model_dir, "FRAME_OCR_MODEL_DIR must be an existing absolute local directory",
            directory=True,
        )
        for filename in ("craft_mlt_25k.pth", "latin_g2.pth"):
            _local_model_asset(ocr_model_dir / filename, f"FRAME_OCR_MODEL_DIR must contain {filename}")
    if settings.yolo_enabled:
        message = "FRAME_YOLO_CHECKPOINT must be an existing absolute local .pt file"
        yolo_checkpoint = _local_model_asset(settings.yolo_checkpoint, message)
        if yolo_checkpoint.suffix != ".pt":
            raise ConfigurationError(message)

    for package in ("torch", "torchvision"):
        try:
            import_module(package)
        except Exception:
            raise ConfigurationError(f"Frame enrichment requires an importable {package} CPU runtime") from None

    ocr_processor = None
    yolo_processor = None
    if ocr_model_dir is not None:
        from backend.enrichment.ocr_frame_processor import process_stored_frame
        from backend.enrichment.ocr_preprocessing import OCRPreprocessor
        from backend.enrichment.ocr_processing import OCRProcessor

        try:
            from easyocr import Reader
        except Exception:
            raise ConfigurationError("EasyOCR and its CPU runtime (Torch and torchvision) could not be imported") from None
        try:
            reader = Reader(["en", "fr"], gpu=False, download_enabled=False, model_storage_directory=str(ocr_model_dir))
        except Exception:
            raise ConfigurationError("EasyOCR could not initialize from FRAME_OCR_MODEL_DIR") from None
        ocr = OCRProcessor(reader=reader)
        preprocessor = OCRPreprocessor() if settings.ocr_preprocessing == "on" else None

        def ocr_processor(frame_id: str) -> int:
            return process_stored_frame(
                frame_id=frame_id, processor=ocr, session_factory=session_factory, storage_root=settings.storage_root,
                preprocessor=preprocessor,
            )

    if yolo_checkpoint is not None:
        from backend.enrichment.object_detection import YOLODetector, YOLOModelLoadError
        from backend.enrichment.object_frame_processor import process_stored_object_frame

        detector = YOLODetector(model_path=yolo_checkpoint)
        try:
            # Initialize eagerly so the existing local-only loader can fail before capture.
            detector._get_model()
        except YOLOModelLoadError as exc:
            raise ConfigurationError(str(exc)) from None
        def yolo_processor(frame_id: str) -> int:
            return process_stored_object_frame(
                frame_id=frame_id, detector=detector, session_factory=session_factory, storage_root=settings.storage_root,
            )

    return FrameProcessingScheduler(
        queue_capacity=8, max_queue_age=30, max_retry_attempts=1, retry_backoff=1,
        ocr_enabled=settings.ocr_enabled, yolo_enabled=settings.yolo_enabled,
        ocr_processor=ocr_processor, yolo_processor=yolo_processor,
        stop_requested=stop_requested,
    )


async def run_frame_service(
    *,
    settings: WorkerSettings,
    session_factory: Callable[[], Session],
    stop: asyncio.Event,
    scheduler_factory: _SchedulerFactory | None = None,
    ready: asyncio.Event | None = None,
    telemetry: SessionTelemetry | None = None,
) -> None:
    """Run capture and retention, optionally with a service-owned processing scheduler.

    The factory must wire stop_requested into the scheduler's admission check.
    The optional ready event signals successful initialization before capture.
    """
    from backend.frames.frame_cleanup_scheduler import schedule_frame_cleanup
    from backend.capture.face_redaction import FaceRedactor
    from backend.capture.frame_supervisor import supervise_sessions
    from backend.capture.frame_worker import run_camera_session
    try:
        from backend.capture.livekit_frame_adapter import LiveKitFrameAdapter
    except (ImportError, OSError):
        raise ConfigurationError("LiveKit RTC could not be loaded for camera capture") from None
    from backend.capture.worker_tokens import MAX_RECEIVER_TOKEN_TTL, create_receiver_token

    if not timedelta(seconds=1) <= settings.token_ttl <= MAX_RECEIVER_TOKEN_TTL:
        raise ConfigurationError("LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS must be between 1 and 300")
    try:
        require_opencv()
    except ImportError:
        raise ConfigurationError("OpenCV (cv2) could not be loaded for frame selection") from None
    try:
        # Load the bundled model before reporting readiness. Receivers use their own detectors.
        FaceRedactor.create_detector()
    except Exception:
        raise ConfigurationError("OpenCV could not load the bundled YuNet model for face redaction") from None

    service_stop = stop
    processing_scheduler = None

    async def worker(*, session_id: str, stop: asyncio.Event) -> None:
        if service_stop.is_set() or stop.is_set():
            return
        receiver = telemetry.begin(session_id) if telemetry is not None else None
        try:
            token = await asyncio.to_thread(
                create_receiver_token,
                session_id=session_id,
                session_factory=session_factory,
                api_key=settings.livekit_api_key,
                api_secret=settings.livekit_api_secret,
                ttl=settings.token_ttl,
            )
            if not service_stop.is_set() and not stop.is_set():
                await run_camera_session(
                    session_id=session_id,
                    session_factory=session_factory,
                    adapter=LiveKitFrameAdapter(url=settings.livekit_url, token=token),
                    storage_root=settings.storage_root,
                    retention=settings.retention,
                    stop=stop,
                    minimum_sharpness=settings.minimum_sharpness,
                    duplicate_threshold=settings.duplicate_threshold,
                    processing_scheduler=processing_scheduler,
                    telemetry=receiver,
                )
        except (Exception, asyncio.CancelledError):
            if receiver is not None:
                receiver.set_state("stopped" if stop.is_set() or service_stop.is_set() else "error")
            raise
        else:
            if receiver is not None:
                receiver.set_state("stopped" if stop.is_set() or service_stop.is_set() else "disconnected")

    def clock() -> datetime:
        return datetime.now(timezone.utc)

    failure = None

    async def run_task(name: str, operation: Awaitable[None]) -> None:
        nonlocal failure
        try:
            await operation
            if not stop.is_set():
                raise RuntimeError(f"{name} exited unexpectedly")
        except BaseException as exc:
            if failure is None:
                failure = exc
        finally:
            stop.set()

    async def run_lifecycle() -> None:
        nonlocal failure, processing_scheduler
        try:
            factory = scheduler_factory
            if factory is None and (settings.ocr_enabled or settings.yolo_enabled):
                factory = partial(_build_processing_scheduler, settings=settings, session_factory=session_factory)
            if factory is not None:
                processing_scheduler = factory(stop_requested=stop.is_set)
                processing_scheduler.start()
            if ready is not None:
                ready.set()
            await asyncio.gather(
                run_task("Frame supervisor", supervise_sessions(
                    session_factory=session_factory,
                    worker=worker,
                    poll_interval=settings.poll_interval,
                    max_session_duration=settings.max_session_duration,
                    clock=clock,
                    stop=stop,
                    telemetry=telemetry,
                )),
                run_task("Frame cleanup scheduler", schedule_frame_cleanup(
                    session_factory=session_factory,
                    storage_root=settings.storage_root,
                    cleanup_interval=settings.cleanup_interval,
                    batch_size=settings.cleanup_batch_size,
                    max_cleanup_interval=settings.max_cleanup_interval,
                    max_batch_size=settings.max_cleanup_batch_size,
                    clock=clock,
                    stop=stop,
                )),
            )
        except BaseException as exc:
            if failure is None:
                failure = exc
        finally:
            stop.set()
            if processing_scheduler is not None:
                try:
                    await processing_scheduler.shutdown()
                except BaseException as exc:
                    if failure is None:
                        failure = exc

    lifecycle = asyncio.create_task(run_lifecycle())
    cancellation = None
    while not lifecycle.done():
        try:
            await asyncio.shield(lifecycle)
        except asyncio.CancelledError as exc:
            stop.set()
            if cancellation is None:
                cancellation = exc
    if cancellation is not None:
        raise cancellation
    lifecycle.result()
    if failure is not None:
        raise failure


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
