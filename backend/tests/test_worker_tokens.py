import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.capture.worker_tokens import create_receiver_token
    from models import CameraSession, User


class WorkerTokenTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        CameraSession.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        self.api_key = "test-key"
        self.api_secret = "receiver-token-test-signing-secret-only"
        with self.sessions.begin() as db:
            db.add(User(id="owner", role="camera_user"))
            db.add(CameraSession(
                id="session", user_id="owner", status="active",
                livekit_room_name="assigned-camera-room",
            ))

    def issue(self, **overrides):
        options = {
            "session_id": "session",
            "session_factory": self.sessions,
            "api_key": self.api_key,
            "api_secret": self.api_secret,
            "ttl": timedelta(seconds=60),
        }
        return create_receiver_token(**(options | overrides))

    def claims(self, token):
        return jwt.decode(
            token, self.api_secret, algorithms=["HS256"], issuer=self.api_key,
            options={"require": ["exp", "nbf", "sub"]},
        )

    def update_session(self, **values):
        with self.sessions.begin() as db:
            session = db.get(CameraSession, "session")
            for name, value in values.items():
                setattr(session, name, value)

    def test_active_session_produces_signed_short_lived_token(self):
        claims = self.claims(self.issue())
        # LiveKit reads the clock separately for nbf and exp.
        self.assertIn(claims["exp"] - claims["nbf"], (60, 61))

    def test_token_is_scoped_to_the_assigned_room(self):
        self.assertEqual(self.claims(self.issue())["video"]["room"], "assigned-camera-room")

    def test_token_permissions_are_subscribe_only(self):
        self.assertEqual(self.claims(self.issue())["video"], {
            "room": "assigned-camera-room",
            "roomJoin": True,
            "canSubscribe": True,
            "canPublish": False,
            "canPublishData": False,
        })

    def test_receiver_identity_is_unique(self):
        first = self.claims(self.issue())["sub"]
        second = self.claims(self.issue())["sub"]
        self.assertRegex(first, "^receiver_[0-9a-f]{32}$")
        self.assertRegex(second, "^receiver_[0-9a-f]{32}$")
        self.assertNotEqual(first, second)

    def test_inactive_session_is_rejected(self):
        self.update_session(status="stopped")
        with self.assertRaisesRegex(ValueError, "must be active"):
            self.issue()

    def test_missing_session_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "session not found"):
            self.issue(session_id="unknown")

    def test_missing_room_is_rejected(self):
        for room in (None, "", "   "):
            with self.subTest(room=room):
                self.update_session(livekit_room_name=room)
                with self.assertRaisesRegex(ValueError, "no assigned LiveKit room"):
                    self.issue()

    def test_missing_camera_owner_is_rejected(self):
        self.update_session(user_id=None)
        with self.assertRaisesRegex(ValueError, "no valid camera owner"):
            self.issue()

    def test_non_camera_owner_is_rejected(self):
        with self.sessions.begin() as db:
            db.get(User, "owner").role = "family_member"
        with self.assertRaisesRegex(ValueError, "no valid camera owner"):
            self.issue()

    def test_missing_credentials_do_not_fall_back_to_environment(self):
        with patch.dict(os.environ, {"LIVEKIT_API_KEY": "test-fallback-key", "LIVEKIT_API_SECRET": self.api_secret}):
            for field in ("api_key", "api_secret"):
                for value in (None, "", "   "):
                    with self.subTest(field=field, value=value):
                        with self.assertRaisesRegex(ValueError, "server credentials are required"):
                            self.issue(**{field: value})

    def test_invalid_ttl_is_rejected(self):
        for ttl in (timedelta(0), timedelta(seconds=-1), timedelta(milliseconds=999), timedelta(seconds=301)):
            with self.subTest(ttl=ttl):
                with self.assertRaisesRegex(ValueError, "TTL must be between"):
                    self.issue(ttl=ttl)
