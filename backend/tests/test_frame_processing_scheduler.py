import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from unittest.mock import Mock, call, patch

from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from backend.enrichment.frame_processing_scheduler import (
    FrameProcessingEvent, FrameProcessingScheduler, TransientProcessingError,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.enrichment.object_frame_processor import ObjectFrameImageError, process_stored_object_frame
    from backend.enrichment.ocr_frame_processor import process_stored_frame
    from models import Frame, FrameObject, FrameText
    from backend.enrichment.object_detection import ObjectDetection, YOLOModelLoadError
    from backend.enrichment.ocr_processing import OCRProcessingError, OCRResult


WAIT_TIMEOUT = 10
NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)


class FrameProcessingSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.event_ready = asyncio.Event()
        self.now = 0.0
        self.gates = []

    async def asyncTearDown(self):
        for gate in self.gates:
            gate.set()

    def record(self, event):
        self.events.append(event)
        self.event_ready.set()

    def scheduler(self, ocr=None, yolo=None, **overrides):
        options = {
            "queue_capacity": 2, "max_queue_age": 15, "max_retry_attempts": 2,
            "retry_backoff": 3, "clock": lambda: self.now, "on_event": self.record,
            "ocr_processor": ocr, "yolo_processor": yolo,
        }
        if ocr is not None:
            options["ocr_enabled"] = True
        if yolo is not None:
            options["yolo_enabled"] = True
        scheduler = FrameProcessingScheduler(**(options | overrides))
        scheduler.start()
        self.addAsyncCleanup(scheduler.shutdown)
        return scheduler

    def gate(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        self.gates.append(release)

        def wait_in_thread():
            loop.call_soon_threadsafe(started.set)
            if not release.wait(timeout=WAIT_TIMEOUT):
                raise AssertionError("Test did not release the processor")

        return wait_in_thread, started, release

    async def expect(self, kind, frame_id, stage=None, attempt=None):
        expected = FrameProcessingEvent(kind, frame_id, stage, attempt)
        async with asyncio.timeout(WAIT_TIMEOUT):
            while expected not in self.events:
                self.event_ready.clear()
                await self.event_ready.wait()

    async def test_both_processors_run_in_order_on_one_dedicated_thread(self):
        calls = []
        threads = []

        def record(stage, frame_id):
            calls.append((stage, frame_id))
            threads.append(current_thread())
            return 0

        scheduler = self.scheduler(partial(record, "ocr"), partial(record, "yolo"))
        scheduler.start()
        self.assertTrue(scheduler.offer("frame"))
        await self.expect("succeeded", "frame", "yolo", 1)
        await scheduler.shutdown()

        self.assertEqual(calls, [("ocr", "frame"), ("yolo", "frame")])
        self.assertIs(threads[0], threads[1])
        self.assertIsNot(threads[0], current_thread())
        self.assertTrue(threads[0].name.startswith("frame-processing"))
        self.assertFalse(threads[0].is_alive())

    async def test_ocr_success_is_preserved_when_yolo_fails(self):
        committed = []
        ocr = Mock(side_effect=committed.append)
        yolo = Mock(side_effect=RuntimeError("private failure"))
        scheduler = self.scheduler(ocr, yolo)

        self.assertTrue(scheduler.offer("frame"))
        await self.expect("failed", "frame", "yolo", 1)

        self.assertEqual(committed, ["frame"])
        self.assertIn(FrameProcessingEvent("succeeded", "frame", "ocr", 1), self.events)
        yolo.assert_called_once_with("frame")

    async def test_yolo_runs_and_succeeds_even_if_ocr_fails(self):
        ocr = Mock(side_effect=RuntimeError("OCR failed"))
        committed = []
        scheduler = self.scheduler(ocr, committed.append)

        self.assertTrue(scheduler.offer("frame"))
        await self.expect("succeeded", "frame", "yolo", 1)

        self.assertIn(FrameProcessingEvent("failed", "frame", "ocr", 1), self.events)
        self.assertEqual(committed, ["frame"])
        ocr.assert_called_once_with("frame")

    async def test_both_fail_without_retry_and_following_frame_is_processed(self):
        ocr = Mock(side_effect=[OCRProcessingError("Missing model files"), 0])
        yolo = Mock(side_effect=[YOLOModelLoadError("Missing local checkpoint"), 0])
        scheduler = self.scheduler(ocr, yolo)

        self.assertTrue(scheduler.offer("first"))
        self.assertTrue(scheduler.offer("second"))
        await self.expect("succeeded", "second", "yolo", 1)

        for stage, processor in (("ocr", ocr), ("yolo", yolo)):
            self.assertIn(FrameProcessingEvent("failed", "first", stage, 1), self.events)
            self.assertEqual(processor.call_args_list, [call("first"), call("second")])

    async def test_external_stop_already_set_rejects_first_offer(self):
        service_stop = asyncio.Event()
        service_stop.set()
        processor = Mock()
        clock = Mock(return_value=0)
        scheduler = self.scheduler(processor, stop_requested=service_stop.is_set, clock=clock)

        self.assertFalse(scheduler.offer("rejected"))
        self.assertEqual(self.events, [FrameProcessingEvent("admission_stopped", "rejected")])
        clock.assert_not_called()

        service_stop.clear()
        self.assertTrue(scheduler.offer("accepted"))
        await self.expect("succeeded", "accepted", "ocr", 1)
        processor.assert_called_once_with("accepted")

    async def test_external_stop_preserves_active_and_queued_work(self):
        service_stop = asyncio.Event()
        wait, started, release = self.gate()
        ocr = Mock(side_effect=lambda frame_id: wait() if frame_id == "active" else None)
        yolo = Mock()
        scheduler = self.scheduler(ocr, yolo, stop_requested=service_stop.is_set)

        self.assertTrue(scheduler.offer("active"))
        await asyncio.wait_for(started.wait(), WAIT_TIMEOUT)
        self.assertTrue(scheduler.offer("queued"))
        service_stop.set()
        self.assertFalse(scheduler.offer("late"))
        self.assertIn(FrameProcessingEvent("admission_stopped", "late"), self.events)

        release.set()
        await self.expect("succeeded", "queued", "yolo", 1)
        for processor in (ocr, yolo):
            self.assertEqual(processor.call_args_list, [call("active"), call("queued")])

    async def test_external_stop_check_failure_rejects_offer_without_interrupting_capture(self):
        stop_requested = Mock(side_effect=[
            RuntimeError("private path"), asyncio.CancelledError(), False,
        ])
        processor = Mock()
        scheduler = self.scheduler(processor, stop_requested=stop_requested)

        self.assertFalse(scheduler.offer("failed"))
        self.assertFalse(scheduler.offer("cancelled"))
        self.assertEqual(self.events, [
            FrameProcessingEvent("admission_check_failed", "failed"),
            FrameProcessingEvent("admission_check_failed", "cancelled"),
        ])
        self.assertTrue(scheduler.offer("accepted"))
        await self.expect("succeeded", "accepted", "ocr", 1)
        processor.assert_called_once_with("accepted")

    async def test_duplicate_queued_and_running_frame_is_admitted_once(self):
        wait, started, release = self.gate()
        ocr = Mock(side_effect=lambda _id: wait())
        yolo = Mock()
        scheduler = self.scheduler(ocr, yolo, stop_requested=asyncio.Event().is_set)
        self.assertTrue(scheduler.offer("frame"))
        self.assertFalse(scheduler.offer("frame"))
        await asyncio.wait_for(started.wait(), WAIT_TIMEOUT)
        self.assertFalse(scheduler.offer("frame"))
        release.set()
        await self.expect("succeeded", "frame", "yolo", 1)

        self.assertEqual(self.events.count(FrameProcessingEvent("duplicate", "frame")), 2)
        ocr.assert_called_once_with("frame")
        yolo.assert_called_once_with("frame")

    async def test_queue_full_rejects_incoming_frame_and_emits_event(self):
        wait, started, release = self.gate()
        processor = Mock(side_effect=lambda frame_id: wait() if frame_id == "active" else None)
        scheduler = self.scheduler(processor, queue_capacity=1, stop_requested=asyncio.Event().is_set)
        self.assertTrue(scheduler.offer("active"))
        await asyncio.wait_for(started.wait(), WAIT_TIMEOUT)
        self.assertTrue(scheduler.offer("waiting"))
        self.assertFalse(scheduler.offer("incoming"))
        self.assertIn(FrameProcessingEvent("queue_full", "incoming"), self.events)
        release.set()
        await self.expect("succeeded", "waiting", "ocr", 1)
        self.assertEqual(processor.call_args_list, [call("active"), call("waiting")])

    async def test_queue_age_expiration_skips_waiting_frame_at_cutoff(self):
        wait, started, release = self.gate()
        processor = Mock(side_effect=lambda _id: wait())
        scheduler = self.scheduler(processor, max_queue_age=4)
        self.assertTrue(scheduler.offer("active"))
        await asyncio.wait_for(started.wait(), WAIT_TIMEOUT)
        self.assertTrue(scheduler.offer("waiting"))
        self.now = 4
        release.set()
        await self.expect("queue_expired", "waiting")
        processor.assert_called_once_with("active")

    async def test_transient_failure_retries_only_the_failed_stage(self):
        backoffs = []

        async def wait_for_retry(stop, delay):
            self.assertFalse(stop.is_set())
            backoffs.append(delay)

        ocr = Mock(return_value=0)
        yolo = Mock(side_effect=[TransientProcessingError(), 0])
        scheduler = self.scheduler(ocr, yolo, wait_for_retry=wait_for_retry, retry_backoff=7)
        self.assertTrue(scheduler.offer("frame"))
        await self.expect("succeeded", "frame", "yolo", 2)

        self.assertEqual(backoffs, [7])
        self.assertIn(FrameProcessingEvent("retry_scheduled", "frame", "yolo", 1), self.events)
        ocr.assert_called_once_with("frame")
        self.assertEqual(yolo.call_args_list, [call("frame"), call("frame")])

    async def test_transient_retries_are_bounded_and_yolo_still_runs(self):
        backoffs = []

        async def wait_for_retry(_stop, delay):
            backoffs.append(delay)

        ocr = Mock(side_effect=TransientProcessingError)
        yolo = Mock()
        scheduler = self.scheduler(ocr, yolo, wait_for_retry=wait_for_retry)
        self.assertTrue(scheduler.offer("frame"))
        await self.expect("succeeded", "frame", "yolo", 1)

        self.assertEqual(backoffs, [3, 3])
        self.assertEqual(ocr.call_args_list, [call("frame")] * 3)
        self.assertIn(FrameProcessingEvent("retry_exhausted", "frame", "ocr", 3), self.events)
        yolo.assert_called_once_with("frame")

    async def test_invalid_images_and_metadata_are_permanent_failures(self):
        ocr = Mock(side_effect=ValueError("Invalid dimensions"))
        yolo = Mock(side_effect=ObjectFrameImageError("Invalid JPEG"))
        scheduler = self.scheduler(ocr, yolo)
        self.assertTrue(scheduler.offer("frame"))
        await self.expect("failed", "frame", "yolo", 1)
        ocr.assert_called_once_with("frame")
        yolo.assert_called_once_with("frame")
        self.assertNotIn("retry_scheduled", [event.kind for event in self.events])

    async def test_shutdown_discards_queue_and_waits_for_active_stage(self):
        service_stop = asyncio.Event()
        wait, started, release = self.gate()
        ocr = Mock(side_effect=lambda _id: wait())
        yolo = Mock()
        scheduler = self.scheduler(ocr, yolo, stop_requested=service_stop.is_set)
        self.assertTrue(scheduler.offer("active"))
        await asyncio.wait_for(started.wait(), WAIT_TIMEOUT)
        self.assertTrue(scheduler.offer("queued"))
        service_stop.set()
        self.assertFalse(scheduler.offer("before-shutdown"))
        self.assertIn(FrameProcessingEvent("admission_stopped", "before-shutdown"), self.events)
        stopping = asyncio.create_task(scheduler.shutdown())
        await self.expect("discarded", "queued")
        self.assertFalse(scheduler.offer("late"))
        self.assertIn(FrameProcessingEvent("closed", "late"), self.events)
        self.assertFalse(stopping.done())
        release.set()
        await asyncio.wait_for(stopping, WAIT_TIMEOUT)

        ocr.assert_called_once_with("active")
        yolo.assert_not_called()
        await self.expect("succeeded", "active", "ocr", 1)
        await self.expect("discarded", "active", "yolo")

    async def test_shutdown_interrupts_backoff_without_retrying(self):
        processor = Mock(side_effect=TransientProcessingError)
        scheduler = self.scheduler(processor, retry_backoff=3600)
        self.assertTrue(scheduler.offer("frame"))
        await self.expect("retry_scheduled", "frame", "ocr", 1)
        await asyncio.wait_for(scheduler.shutdown(), WAIT_TIMEOUT)
        processor.assert_called_once_with("frame")
        await self.expect("discarded", "frame", "ocr", 1)

    async def test_repeated_shutdown_is_idempotent_even_before_first_dequeue(self):
        processor = Mock()
        scheduler = self.scheduler(processor)
        self.assertTrue(scheduler.offer("queued"))
        await scheduler.shutdown()
        await asyncio.gather(scheduler.shutdown(), scheduler.shutdown())
        processor.assert_not_called()
        self.assertEqual(self.events.count(FrameProcessingEvent("discarded", "queued")), 1)
        with self.assertRaisesRegex(RuntimeError, "shut down"):
            scheduler.start()

    async def test_both_processors_are_disabled_by_default(self):
        ocr, yolo = Mock(), Mock()
        with patch("backend.enrichment.frame_processing_scheduler.ThreadPoolExecutor") as executor:
            scheduler = self.scheduler(ocr_processor=ocr, yolo_processor=yolo)
            self.assertFalse(scheduler.offer("frame"))
            await scheduler.shutdown()
        executor.assert_not_called()
        ocr.assert_not_called()
        yolo.assert_not_called()
        self.assertIn(FrameProcessingEvent("disabled", "frame"), self.events)

    async def test_only_enabled_yolo_runs(self):
        ocr, yolo = Mock(), Mock()
        scheduler = self.scheduler(yolo=yolo, ocr_processor=ocr)
        self.assertTrue(scheduler.offer("frame"))
        await self.expect("succeeded", "frame", "yolo", 1)
        ocr.assert_not_called()
        yolo.assert_called_once_with("frame")

    async def test_event_hook_failure_is_safe_and_does_not_block_processing(self):
        service_stop = asyncio.Event()
        service_stop.set()

        def report(event):
            self.record(event)
            if event.kind == "admission_stopped":
                raise asyncio.CancelledError()
            raise RuntimeError("private storage key and credentials")

        processor = Mock()
        scheduler = self.scheduler(processor, on_event=report, stop_requested=service_stop.is_set)
        with self.assertLogs("backend.enrichment.frame_processing_scheduler", level="WARNING") as logged:
            self.assertFalse(scheduler.offer("late"))
            service_stop.clear()
            self.assertTrue(scheduler.offer("frame"))
            await self.expect("succeeded", "frame", "ocr", 1)
        processor.assert_called_once_with("frame")
        self.assertEqual(len(logged.output), 3)
        self.assertTrue(all(message.endswith("Frame processing event hook failed") for message in logged.output))

    async def test_admission_performs_no_processor_database_or_image_access(self):
        processor = Mock()
        scheduler = self.scheduler(processor)
        unexpected_io = AssertionError("Admission must be free of I/O")
        with (
            patch.object(Session, "execute", side_effect=unexpected_io),
            patch.object(Path, "open", side_effect=unexpected_io),
            patch("builtins.open", side_effect=unexpected_io),
            patch.object(Image, "open", side_effect=unexpected_io),
        ):
            self.assertTrue(scheduler.offer("frame"))
            processor.assert_not_called()
        await self.expect("succeeded", "frame", "ocr", 1)

    def stored_frame(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        path = root / "frame.jpg"
        with Image.new("RGB", (16, 12), "red") as image:
            image.save(path, format="JPEG")
        engine = create_engine(URL.create("sqlite", database=str(root / "test.sqlite")))
        self.addCleanup(engine.dispose)
        Frame.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        with sessions.begin() as db:
            db.add(Frame(
                id="frame", captured_at=NOW.replace(tzinfo=None), expires_at=NOW + timedelta(seconds=10),
                width=16, height=12, image_path=path.name,
            ))
        return root, path, sessions

    async def test_frame_deleted_during_real_ocr_processing_is_never_retried(self):
        root, path, sessions = self.stored_frame()
        wait, started, release = self.gate()

        def recognize(_image):
            wait()
            return [OCRResult("Exit", 0.9, ((1, 1), (7, 1), (7, 6), (1, 6)))]

        processor = Mock(side_effect=partial(
            process_stored_frame, storage_root=root, session_factory=sessions,
            processor=Mock(recognize=recognize), clock=lambda: NOW,
        ))
        scheduler = self.scheduler(ocr=lambda frame_id: processor(frame_id=frame_id))
        self.assertTrue(scheduler.offer("frame"))
        await asyncio.wait_for(started.wait(), WAIT_TIMEOUT)
        with sessions.begin() as db:
            db.delete(db.get(Frame, "frame"))
        release.set()
        await self.expect("failed", "frame", "ocr", 1)
        await scheduler.shutdown()

        processor.assert_called_once_with(frame_id="frame")
        self.assertTrue(path.is_file())
        with sessions() as db:
            self.assertIsNone(db.get(Frame, "frame"))
            self.assertIsNone(db.scalar(select(FrameText)))

    async def test_frame_expired_during_real_yolo_processing_is_never_retried(self):
        root, path, sessions = self.stored_frame()
        wait, started, release = self.gate()
        now = NOW

        def detect(_image):
            wait()
            return [ObjectDetection("chair", 0.9, (1, 1, 7, 6))]

        processor = Mock(side_effect=partial(
            process_stored_object_frame, storage_root=root, session_factory=sessions,
            detector=Mock(detect=detect), clock=lambda: now,
        ))
        scheduler = self.scheduler(yolo=lambda frame_id: processor(frame_id=frame_id))
        self.assertTrue(scheduler.offer("frame"))
        await asyncio.wait_for(started.wait(), WAIT_TIMEOUT)
        now = NOW + timedelta(seconds=10)
        release.set()
        await self.expect("failed", "frame", "yolo", 1)
        await scheduler.shutdown()

        processor.assert_called_once_with(frame_id="frame")
        self.assertTrue(path.is_file())
        with sessions() as db:
            self.assertIsNotNone(db.get(Frame, "frame"))
            self.assertIsNone(db.scalar(select(FrameObject)))


if __name__ == "__main__":
    unittest.main()
