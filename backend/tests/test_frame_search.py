import os
import sys
import unittest
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.frame_search import MAX_SEARCH_RESULTS, FrameSearchResult, search_frames
    from models import CameraSession, Frame, FrameObject, FrameText


NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
EXPIRY = NOW + timedelta(hours=1)


def captured(minutes_ago):
    return NOW - timedelta(minutes=minutes_ago)


def make_frame(id_, session, minutes_ago, text=None, *, expires_at=EXPIRY):
    return Frame(
        id=id_, session_id=session, captured_at=captured(minutes_ago).replace(tzinfo=None),
        ocr_text=text, expires_at=expires_at, image_path=f"private/{id_}.jpg", width=16, height=12,
    )


def make_object(frame_id, index, label):
    return FrameObject(
        frame_id=frame_id, detection_index=index, label=label, confidence=0.9,
        bounding_box=[0, 0, 8, 8], detector="yolo",
    )


class FrameSearchTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON").close()

        Frame.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        with self.sessions.begin() as db:
            db.add_all([
                CameraSession(id=session, started_at=captured(12).replace(tzinfo=None))
                for session in ("camera-a", "camera-b", "private-camera")
            ])
            db.flush()
            db.add_all([
                make_frame("old", "camera-a", 8, "ENTRÉE DU MUSÉE"),
                make_frame("middle", "camera-a", 6, "Exit 50%_today"),
                make_frame("new", "camera-a", 4, "Ticket office 50ABtoday"),
                make_frame("other", "camera-b", 2, "Entrée au parc"),
                make_frame("foreign", "private-camera", 1, "ENTRÉE PRIVATE"),
                make_frame("expired", "camera-a", 1, "Entrée", expires_at=NOW - timedelta(seconds=1)),
                make_frame("at-expiry", "camera-a", 1, "Entrée", expires_at=NOW),
                make_frame("unknown-expiry", "camera-a", 1, "Entrée", expires_at=None),
            ])
            db.flush()
            objects = {
                "old": ("Water Bottle", "Bottle", "Bottle", "BOTTLE", "Bench"),
                "middle": ("Chair", "POT_50%"),
                "new": ("Dog", "POTX50z"),
                "other": ("Bottle",),
                "foreign": ("Bottle",),
                "expired": ("Bottle",),
                "at-expiry": ("Bottle",),
                "unknown-expiry": ("Bottle",),
            }
            db.add_all([
                make_object(frame_id, index, label)
                for frame_id, labels in objects.items() for index, label in enumerate(labels)
            ])
            db.add(FrameText(
                frame_id="old", detection_index=0, text="Découverte", confidence=0.95,
                bounding_box=[[0, 0], [7, 0], [7, 7], [0, 7]], language="fr",
            ))

    def search(self, **filters):
        options = {"authorized_session_ids": {"camera-a"}, "clock": lambda: NOW}
        with self.sessions() as db:
            return search_frames(db, **(options | filters))

    def ids(self, **filters):
        return [row.frame_id for row in self.search(**filters)]

    def test_capture_range_is_inclusive_and_converts_timezone_offsets(self):
        offset = timezone(timedelta(hours=2))
        start = captured(8).astimezone(offset)
        results = self.search(start_at=start, end_at=captured(6))
        self.assertEqual([(row.frame_id, row.captured_at) for row in results], [
            ("middle", captured(6)), ("old", captured(8)),
        ])
        self.assertEqual(self.ids(start_at=captured(6), end_at=captured(6)), ["middle"])
        self.assertEqual(self.ids(start_at=captured(4)), ["new"])
        self.assertEqual(self.ids(end_at=captured(8)), ["old"])

    def test_ocr_only_matches_summary_and_preserves_accents_case_insensitively(self):
        self.assertEqual(self.search(ocr_query="  entrée DU musée  "), [FrameSearchResult(
            "old", "camera-a", captured(8), "ENTRÉE DU MUSÉE",
            ("Water Bottle", "Bottle", "Bench"), 16, 12,
        )])
        self.assertEqual(self.ids(ocr_query="eXiT"), ["middle"])
        self.assertEqual(self.search(ocr_query="Découverte"), [])

    def test_object_only_returns_matching_distinct_labels_without_duplicate_frames(self):
        self.assertEqual(self.search(object_label="bOtTlE"), [FrameSearchResult(
            "old", "camera-a", captured(8), "ENTRÉE DU MUSÉE", ("Water Bottle", "Bottle"), 16, 12,
        )])
        all_results = self.search(authorized_session_ids={"camera-a", "camera-b"}, object_label="bottle", limit=2)
        self.assertEqual([row.frame_id for row in all_results], ["other", "old"])
        self.assertEqual(all_results[1].object_labels, ("Water Bottle", "Bottle"))

    def test_object_label_match_is_case_insensitive_for_accented_letters(self):
        with self.sessions.begin() as db:
            db.add(make_object("middle", 2, "Étiquette"))
        self.assertEqual(self.ids(object_label="éTIQUETTE"), ["middle"])

    def test_combined_filters_all_apply(self):
        criteria = {
            "authorized_session_ids": {"camera-a", "camera-b"}, "session_id": "camera-a",
            "start_at": captured(9), "end_at": captured(5), "ocr_query": "ENTRÉE",
            "object_label": "bottle",
        }
        self.assertEqual(self.ids(**criteria), ["old"])
        self.assertEqual(self.ids(**(criteria | {"object_label": "chair"})), [])
        self.assertEqual(self.ids(**(criteria | {"start_at": captured(6)})), [])

    def test_results_are_newest_first_with_deterministic_ties(self):
        with self.sessions.begin() as db:
            db.add_all([make_frame("tie-a", "camera-a", 4), make_frame("tie-z", "camera-a", 4)])
            legacy = make_frame("no-time", "camera-a", 4)
            db.add(legacy)
            db.flush()
            legacy.captured_at = None
        self.assertEqual(self.ids(), ["tie-z", "tie-a", "new", "middle", "old", "no-time"])
        self.assertEqual(self.ids(limit=2), ["tie-z", "tie-a"])

    def test_expired_exact_expiry_and_unknown_expiry_are_excluded(self):
        self.assertEqual(self.ids(), ["new", "middle", "old"])
        self.assertEqual(self.ids(ocr_query="entrée", object_label="Bottle"), ["old"])

    def test_empty_results_and_frames_without_objects(self):
        self.assertEqual(self.search(ocr_query="missing text"), [])
        self.assertEqual(self.search(object_label="missing object"), [])
        with self.sessions.begin() as db:
            db.add(make_frame("no-objects", "camera-a", 1))
        self.assertEqual(self.search(limit=1)[0].object_labels, ())

    def test_scope_is_required_and_session_id_only_narrows_it(self):
        self.assertEqual(self.search(session_id="private-camera"), [])
        self.assertEqual(self.search(authorized_session_ids=set(), session_id="camera-a"), [])
        self.assertEqual(self.ids(authorized_session_ids={"camera-a", "camera-b"}, session_id="camera-b"), ["other"])
        self.assertEqual(self.ids(authorized_session_ids={"camera-a", "camera-b"}, ocr_query="entrée"), ["other", "old"])
        with self.sessions() as db:
            with self.assertRaises(TypeError):
                search_frames(db, session_id="camera-a")
        for scope in ("camera-a", None, [None], [""]):
            with self.subTest(scope=scope):
                with self.assertRaises(ValueError):
                    self.search(authorized_session_ids=scope)

    def test_invalid_range_or_naive_timestamps_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "start_at must be on or before end_at"):
            self.search(start_at=captured(2), end_at=captured(3))
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            self.search(start_at=NOW.replace(tzinfo=None))
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            self.search(end_at="2026-11-23")

    def test_invalid_limits_are_rejected_and_maximum_is_enforced(self):
        for limit in (-1, 0, MAX_SEARCH_RESULTS + 1, None, True, 1.5, "10"):
            with self.subTest(limit=limit):
                with self.assertRaisesRegex(ValueError, "Search limit"):
                    self.search(limit=limit)
        with self.sessions.begin() as db:
            db.add_all([make_frame(f"frame-{index}", "camera-a", 1) for index in range(MAX_SEARCH_RESULTS)])
        self.assertEqual(len(self.search(limit=MAX_SEARCH_RESULTS)), MAX_SEARCH_RESULTS)
        self.assertEqual(len(self.search()), 50)

    def test_queries_are_literal_and_do_not_treat_input_as_sql_or_wildcards(self):
        injection = "' OR 1=1 --"
        self.assertEqual(self.search(ocr_query=injection), [])
        self.assertEqual(self.search(object_label=injection), [])
        self.assertEqual(self.ids(ocr_query="50%_today"), ["middle"])
        self.assertEqual(self.ids(object_label="pot_50%"), ["middle"])
        with self.sessions.begin() as db:
            db.get(Frame, "middle").ocr_text = f"Printed literally: {injection}"
            db.add(make_object("middle", 2, injection))
        self.assertEqual(self.ids(ocr_query=injection, object_label=injection), ["middle"])

    def test_blank_queries_are_rejected(self):
        for field in ("ocr_query", "object_label"):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    self.search(**{field: " \t"})

    def test_search_exposes_only_public_metadata_and_preserves_stored_records(self):
        def snapshot():
            with self.sessions() as db:
                return (
                    db.execute(select(Frame.__table__).order_by(Frame.id)).all(),
                    db.execute(select(FrameText.__table__).order_by(FrameText.frame_id)).all(),
                    db.execute(select(FrameObject.__table__).order_by(
                        FrameObject.frame_id, FrameObject.detection_index,
                    )).all(),
                )

        before = snapshot()
        result, = self.search(ocr_query="musée", object_label="bottle")
        self.assertEqual(set(asdict(result)), {
            "frame_id", "session_id", "captured_at", "ocr_text", "object_labels", "width", "height",
        })
        self.assertEqual(snapshot(), before)

    def test_search_does_not_flush_pending_object_writes(self):
        with self.sessions() as db:
            pending = make_object("old", 6, "Pending object")
            db.add(pending)
            self.assertEqual(search_frames(
                db, authorized_session_ids={"camera-a"}, object_label="pending", clock=lambda: NOW,
            ), [])
            self.assertIn(pending, db.new)

    def test_postgresql_search_compiles_with_bound_filters_offline(self):
        db = Mock()
        db.no_autoflush = nullcontext()
        db.get_bind.return_value.dialect.name = "postgresql"
        db.execute.return_value = nullcontext([])
        search_frames(
            db, authorized_session_ids={"camera-a"}, start_at=captured(9), end_at=NOW,
            ocr_query="o'reilly_100%", object_label="Bottle", limit=3, clock=lambda: NOW,
        )

        compiled = db.execute.call_args.args[0].compile(dialect=postgresql.dialect())
        query = str(compiled)
        self.assertIn("ILIKE", query)
        self.assertIn("EXISTS", query)
        self.assertIn("LIMIT", query)
        self.assertNotIn("o'reilly", query)
        self.assertNotIn("image_path", query)
        self.assertIn("o'reilly/_100/%", compiled.params.values())
        self.assertIn("Bottle", compiled.params.values())
        self.assertIn(["camera-a"], compiled.params.values())


if __name__ == "__main__":
    unittest.main()
