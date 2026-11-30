import os
import sys
import unittest
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import Mock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames import authorized_frame_search
    from models import CameraSession, FamilyLink, Frame, FrameObject, User


NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
EXPIRY = NOW + timedelta(hours=1)


def make_frame(frame_id, session_id, minutes_ago, text="Entrée", *, expires_at=EXPIRY):
    return Frame(
        id=frame_id, session_id=session_id, ocr_text=text, expires_at=expires_at,
        captured_at=(NOW - timedelta(minutes=minutes_ago)).replace(tzinfo=None),
        image_path="private-root/sensitive-key.jpg", width=32, height=24,
    )


class AuthorizedFrameSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import the app only after test discovery, which installs the existing API fixture.
        with patch.dict(os.environ, {"DATABASE_URL": "sqlite://", "JWT_SECRET_KEY": "offline-test-key-" * 3}):
            cls.backend = import_module("main")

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
                User(id="owner", username="owner", role="camera_user"),
                User(id="other", username="other", role="camera_user"),
                User(id="family", username="family", role="family_member"),
            ])
            db.flush()
            db.add_all([
                CameraSession(id="session-a", user_id="owner", started_at=NOW.replace(tzinfo=None)),
                CameraSession(id="session-b", user_id="owner", started_at=NOW.replace(tzinfo=None)),
                CameraSession(id="session-x", user_id="other", started_at=NOW.replace(tzinfo=None)),
                FamilyLink(id="link", camera_user_id="owner", family_user_id="family", status="approved"),
            ])
            db.flush()
            db.add_all([
                make_frame("new", "session-a", 2, "ENTRÉE DU MUSÉE"),
                make_frame("old", "session-a", 7, "Exit"),
                make_frame("same-owner", "session-b", 1),
                make_frame("different-owner", "session-x", 1),
                make_frame("already-expired", "session-a", 1, expires_at=NOW - timedelta(seconds=1)),
                make_frame("expired-now", "session-a", 1, expires_at=NOW),
                make_frame("unknown-expiry", "session-a", 1, expires_at=None),
            ])
            db.flush()
            db.add_all([
                FrameObject(
                    frame_id=frame_id, detection_index=0, label=label, confidence=0.9,
                    bounding_box=[0, 0, 8, 8], detector="yolo",
                )
                for frame_id, label in (
                    ("new", "Bottle"), ("old", "Chair"), ("same-owner", "Bottle"),
                    ("different-owner", "Bottle"), ("already-expired", "Bottle"),
                    ("expired-now", "Bottle"), ("unknown-expiry", "Bottle"),
                )
            ])

    def search(self, **options):
        defaults = {
            "requester_id": "owner", "session_id": "session-a",
            "authorize_session": self.backend.viewable_session, "clock": lambda: NOW,
        }
        with self.sessions() as db:
            return authorized_frame_search.search_authorized_frames(db, **(defaults | options))

    def set_consent(self, status):
        with self.sessions.begin() as db:
            db.get(FamilyLink, "link").status = status

    def assert_session_not_found(self, **options):
        with self.assertRaises(HTTPException) as caught:
            self.search(**options)
        self.assertEqual((caught.exception.status_code, caught.exception.detail), (404, "Session not found"))
        self.assertIsNone(caught.exception.headers)

    def test_owner_gets_only_the_requested_session_in_newest_first_order(self):
        results = self.search()
        self.assertEqual([(item.frame_id, item.session_id) for item in results], [
            ("new", "session-a"), ("old", "session-a"),
        ])
        self.assertEqual([item.frame_id for item in self.search(session_id="session-b")], ["same-owner"])

    def test_approved_family_can_search_the_requested_session(self):
        results = self.search(requester_id="family", ocr_query="entrée")
        self.assertEqual([(item.frame_id, item.session_id) for item in results], [("new", "session-a")])

    def test_pending_family_access_is_denied(self):
        self.set_consent("pending")
        self.assert_session_not_found(requester_id="family")

    def test_revocation_denies_the_same_previously_authorized_requester(self):
        self.assertTrue(self.search(requester_id="family"))
        self.set_consent("revoked")
        self.assert_session_not_found(requester_id="family")

    def test_missing_and_unauthorized_sessions_have_identical_errors_and_skip_search(self):
        with patch.object(authorized_frame_search, "search_frames") as search:
            self.assert_session_not_found(session_id="missing")
            self.assert_session_not_found(session_id="session-x")
            self.assert_session_not_found(requester_id="other")
            self.assert_session_not_found(requester_id="family", session_id="session-x")
        search.assert_not_called()

    def test_authentication_error_from_existing_authorizer_is_preserved(self):
        with self.assertRaises(HTTPException) as caught:
            self.search(requester_id="missing-account")
        self.assertEqual((caught.exception.status_code, caught.exception.detail), (401, "Account no longer exists"))

    def test_injected_denials_are_normalized_without_leaking_details(self):
        for code in (403, 404):
            with self.subTest(code=code):
                authorize = Mock(side_effect=HTTPException(code, "private detail", headers={"X-Hint": "private"}))
                self.assert_session_not_found(authorize_session=authorize)

    def test_missing_or_mismatched_authorization_result_is_rejected(self):
        with patch.object(authorized_frame_search, "search_frames") as search:
            self.assert_session_not_found(authorize_session=Mock(return_value=None))
            self.assert_session_not_found(authorize_session=Mock(return_value=CameraSession(id="session-b")))
        search.assert_not_called()

    def test_search_uses_the_authorized_scope_in_the_same_session_and_transaction(self):
        with self.sessions() as db:
            authorize = Mock(wraps=self.backend.viewable_session)
            search_frames = authorized_frame_search.search_frames

            def search(search_db, **filters):
                authorize.assert_called_once_with("session-a", "family", db)
                self.assertIs(search_db, db)
                self.assertTrue(search_db.in_transaction())
                self.assertEqual(filters["authorized_session_ids"], {"session-a"})
                return search_frames(search_db, **filters)

            with patch.object(authorized_frame_search, "search_frames", side_effect=search) as query:
                results = authorized_frame_search.search_authorized_frames(
                    db, requester_id="family", session_id="session-a", authorize_session=authorize,
                    clock=lambda: NOW, limit=1,
                )
            query.assert_called_once()
            self.assertTrue(db.in_transaction())
        self.assertEqual([row.frame_id for row in results], ["new"])

    def test_ocr_object_and_timestamp_filters_are_forwarded(self):
        self.assertEqual([item.frame_id for item in self.search(ocr_query="entrée")], ["new"])
        result, = self.search(object_label="cHaIR")
        self.assertEqual((result.frame_id, result.object_labels), ("old", ("Chair",)))
        cutoff = NOW - timedelta(minutes=7)
        self.assertEqual([item.frame_id for item in self.search(start_at=cutoff, end_at=cutoff)], ["old"])
        self.assertEqual(self.search(ocr_query="exit", object_label="bottle"), [])

    def test_expiry_rules_exclude_expired_and_unknown_rows(self):
        self.assertEqual([item.frame_id for item in self.search(object_label="bottle")], ["new"])

    def test_live_evidence_excludes_old_frames_and_explicit_history_stays_available(self):
        self.assertEqual(self.search(active_frame_max_age=timedelta(seconds=10)), [])
        self.assertEqual(
            [item.frame_id for item in self.search(active_frame_max_age=timedelta(minutes=3))], ["new"],
        )
        self.assertEqual(
            [item.frame_id for item in self.search(
                active_frame_max_age=timedelta(minutes=6), question_at=NOW - timedelta(minutes=3),
            )],
            ["old"],
        )
        cutoff = NOW - timedelta(minutes=7)
        self.assertEqual(
            [item.frame_id for item in self.search(
                active_frame_max_age=timedelta(seconds=10), start_at=cutoff, end_at=cutoff,
            )],
            ["old"],
        )

    def test_results_contain_only_expected_metadata_and_a_protected_relative_url(self):
        result, = self.search(limit=1)
        self.assertEqual(asdict(result), {
            "frame_id": "new", "session_id": "session-a", "captured_at": NOW - timedelta(minutes=2),
            "ocr_text": "ENTRÉE DU MUSÉE", "object_labels": ("Bottle",), "width": 32, "height": 24,
            "image_url": "/api/frames/new/image",
        })
        url = urlsplit(result.image_url)
        self.assertEqual((url.scheme, url.netloc, url.query, url.fragment), ("", "", "", ""))

    def test_link_encodes_reserved_url_characters_in_the_frame_id(self):
        with self.sessions.begin() as db:
            db.add(make_frame("frame #1?", "session-a", 1))
        result, = self.search(limit=1)
        self.assertEqual(result.image_url, "/api/frames/frame%20%231%3F/image")

    def test_result_limit_and_validation_are_preserved(self):
        with self.sessions.begin() as db:
            db.add_all([make_frame(f"frame-{index}", "session-a", 3) for index in range(100)])
        self.assertEqual(len(self.search()), 50)
        self.assertEqual(len(self.search(limit=100)), 100)
        for limit in (0, 101):
            with self.subTest(limit=limit):
                with self.assertRaisesRegex(ValueError, "Search limit"):
                    self.search(limit=limit)


if __name__ == "__main__":
    unittest.main()
