"""Exercise authenticated frame search and the production JPEG handler over ASGI."""

import asyncio
import json
import os
import secrets
import sys
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode, urlsplit
from unittest.mock import patch

from fastapi import Depends, FastAPI, Query
from PIL import Image
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.authorized_frame_search import search_authorized_frames
    from backend.frames.frame_search import MAX_SEARCH_RESULTS
    from models import CameraSession, FamilyLink, Frame, FrameObject, User


SESSION_ID = "owner-session"
SEARCH_PATH = f"/api/sessions/{SESSION_ID}/frames/search"
IMAGE_PATH = "/api/frames/latest/image"


@dataclass(frozen=True)
class ASGIResponse:
    status: int
    headers: dict[bytes, bytes]
    body: bytes

    def json(self):
        return json.loads(self.body)


def get(app, path, *, token=None, params=None):
    """Drive a local GET through ASGI with no HTTP client dependency."""
    async def request():
        messages = []
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()

        async def send(message):
            messages.append(message)

        headers = [] if token is None else [(b"authorization", f"Bearer {token}".encode("ascii"))]
        await app({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "scheme": "http", "method": "GET", "root_path": "",
            "path": path, "raw_path": path.encode("ascii"),
            "query_string": urlencode(params or {}).encode("ascii"), "headers": headers,
            "client": ("test", 123), "server": ("test", 80),
        }, receive, send)
        start = next(message for message in messages if message["type"] == "http.response.start")
        body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
        return ASGIResponse(start["status"], dict(start["headers"]), body)

    return asyncio.run(request())


class SearchImageIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Defer the import so the existing API fixtures can initialize on discovery.
        with patch.dict(os.environ, {"DATABASE_URL": "sqlite://", "JWT_SECRET_KEY": secrets.token_urlsafe(48)}):
            cls.backend = import_module("main")

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = directory / "private-frames"
        self.root.mkdir()
        self.jpeg_path = self.root / "opaque-storage-key.jpg"
        with Image.new("RGB", (16, 12), "red") as image:
            image.save(self.jpeg_path, format="JPEG")
        self.jpeg = self.jpeg_path.read_bytes()

        engine = create_engine(
            URL.create("sqlite", database=str(directory / "test.sqlite")),
            connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON").close()

        Frame.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        self.now = datetime.now(timezone.utc)
        with self.sessions.begin() as db:
            db.add_all([
                User(id="owner", username="camera-owner", role="camera_user"),
                User(id="family", username="family", role="family_member"),
                User(id="unrelated", username="unrelated", role="camera_user"),
            ])
            db.flush()
            db.add_all([
                CameraSession(id=SESSION_ID, user_id="owner", started_at=self.now.replace(tzinfo=None)),
                CameraSession(id="other-session", user_id="unrelated", started_at=self.now.replace(tzinfo=None)),
                FamilyLink(id="family-link", camera_user_id="owner", family_user_id="family", status="approved"),
            ])
            db.flush()
            db.add_all([
                self.frame("latest", ocr_text="ENTRÉE"),
                self.frame("older", captured_at=(self.now - timedelta(minutes=2)).replace(tzinfo=None)),
                self.frame("elsewhere", session_id="other-session", ocr_text="ENTRÉE"),
                self.frame("expired", expires_at=self.now),
                self.frame("unknown-expiry", expires_at=None),
            ])
            db.flush()
            db.add(FrameObject(
                frame_id="latest", detection_index=0, label="Bottle", confidence=0.9,
                bounding_box=[0, 0, 8, 8], detector="yolo",
            ))

        self.enterContext(patch.object(self.backend, "FRAME_STORAGE_ROOT", self.root))
        self.enterContext(patch.object(self.backend.auth, "SECRET_KEY", secrets.token_urlsafe(48)))
        self.app = self.make_test_app()

    def frame(self, frame_id, **overrides):
        fields = {
            "id": frame_id, "session_id": SESSION_ID, "image_path": self.jpeg_path.name,
            "width": 16, "height": 12, "expires_at": self.now + timedelta(hours=1),
            "captured_at": (self.now - timedelta(minutes=1)).replace(tzinfo=None),
        }
        return Frame(**(fields | overrides))

    def make_test_app(self):
        app = FastAPI()
        backend = self.backend

        def sqlite_session():
            with self.sessions() as db:
                yield db

        app.dependency_overrides[backend.get_db] = sqlite_session
        app.add_api_route("/api/frames/{frame_id}/image", backend.frame_image, methods=["GET"])

        @app.get("/api/sessions/{session_id}/frames/search")
        def search(
            session_id: str,
            requester_id: str = Depends(backend.auth.get_current_user),
            db: Session = Depends(backend.get_db),
            ocr_query: str | None = None,
            object_label: str | None = None,
            limit: int = Query(50, ge=1, le=MAX_SEARCH_RESULTS),
        ):
            return {"frames": search_authorized_frames(
                db, requester_id=requester_id, session_id=session_id, authorize_session=backend.viewable_session,
                ocr_query=ocr_query, object_label=object_label, limit=limit,
            )}

        return app

    def token(self, user_id):
        return self.backend.auth.create_access_token({"sub": user_id})

    def set_consent(self, status):
        with self.sessions.begin() as db:
            db.get(FamilyLink, "family-link").status = status

    def search_one(self, token, **filters):
        response = get(self.app, SEARCH_PATH, token=token, params=filters)
        self.assertEqual(response.status, 200)
        frame, = response.json()["frames"]
        return frame

    def assert_jpeg(self, response):
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers[b"content-type"], b"image/jpeg")
        self.assertEqual(response.headers[b"cache-control"], b"private, no-store")
        self.assertEqual(response.body, self.jpeg)

    def test_owner_search_and_protected_jpeg_retrieval(self):
        token = self.token("owner")
        frame = self.search_one(token, ocr_query="entrée")
        self.assertEqual((frame["frame_id"], frame["session_id"]), ("latest", SESSION_ID))
        self.assert_jpeg(get(self.app, frame["image_url"], token=token))

    def test_approved_family_search_and_protected_jpeg_retrieval(self):
        token = self.token("family")
        frame = self.search_one(token, object_label="bOtTlE")
        self.assertEqual(frame["object_labels"], ["Bottle"])
        self.assert_jpeg(get(self.app, frame["image_url"], token=token))

    def test_pending_and_revoked_family_are_denied_search_and_jpeg(self):
        token = self.token("family")
        for consent in ("pending", "revoked"):
            with self.subTest(consent=consent):
                self.set_consent(consent)
                for path in (SEARCH_PATH, IMAGE_PATH):
                    denied = get(self.app, path, token=token)
                    self.assertEqual(denied.status, 404)
                    self.assertEqual(denied.json(), {"detail": "Session not found"})

    def test_missing_session_and_unrelated_user_have_identical_search_responses(self):
        token = self.token("unrelated")
        missing = get(self.app, "/api/sessions/missing/frames/search", token=token)
        unauthorized = get(self.app, SEARCH_PATH, token=token)
        self.assertEqual(missing.status, 404)
        self.assertEqual(unauthorized.status, 404)
        self.assertEqual(missing.json(), {"detail": "Session not found"})
        self.assertEqual(unauthorized.body, missing.body)
        self.assertEqual(get(self.app, IMAGE_PATH, token=token).status, 404)

    def test_missing_and_invalid_bearer_tokens_are_rejected_by_both_routes(self):
        with patch.object(self.backend.auth, "SECRET_KEY", secrets.token_urlsafe(48)):
            wrong_signature = self.token("owner")
        for path in (SEARCH_PATH, IMAGE_PATH):
            for token in (None, "invalid.jwt.token", wrong_signature):
                with self.subTest(path=path, token_present=token is not None):
                    response = get(self.app, path, token=token)
                    self.assertEqual(response.status, 401)
                    self.assertEqual(response.headers[b"www-authenticate"], b"Bearer")

    def test_revoking_consent_after_search_blocks_retrieval_with_the_same_token(self):
        token = self.token("family")
        frame = self.search_one(token, limit=1)
        self.assert_jpeg(get(self.app, frame["image_url"], token=token))
        self.set_consent("revoked")
        self.assertEqual(get(self.app, frame["image_url"], token=token).status, 404)
        self.assertEqual(get(self.app, SEARCH_PATH, token=token).status, 404)
        self.assert_jpeg(get(self.app, frame["image_url"], token=self.token("owner")))

    def test_expired_and_unknown_expiry_frames_are_excluded_and_cannot_be_retrieved(self):
        token = self.token("owner")
        response = get(self.app, SEARCH_PATH, token=token)
        self.assertEqual(response.status, 200)
        self.assertEqual([frame["frame_id"] for frame in response.json()["frames"]], ["latest", "older"])
        for frame_id in ("expired", "unknown-expiry"):
            with self.subTest(frame_id=frame_id):
                denied = get(self.app, f"/api/frames/{frame_id}/image", token=token)
                self.assertEqual((denied.status, denied.json()), (404, {"detail": "Image unavailable"}))

    def test_deleted_frame_returns_404_even_if_jpeg_still_exists(self):
        token = self.token("owner")
        frame = self.search_one(token, limit=1)
        with self.sessions.begin() as db:
            db.delete(db.get(Frame, frame["frame_id"]))
        response = get(self.app, frame["image_url"], token=token)
        self.assertEqual((response.status, response.json()), (404, {"detail": "Frame not found"}))
        self.assertTrue(self.jpeg_path.is_file())

    def test_missing_jpeg_returns_404_even_if_frame_row_still_exists(self):
        token = self.token("owner")
        frame = self.search_one(token, limit=1)
        self.jpeg_path.unlink()
        response = get(self.app, frame["image_url"], token=token)
        self.assertEqual((response.status, response.json()), (404, {"detail": "Image unavailable"}))
        with self.sessions() as db:
            self.assertIsNotNone(db.get(Frame, frame["frame_id"]))

    def test_search_returns_only_metadata_and_a_relative_protected_reference(self):
        token = self.token("owner")
        response = get(self.app, SEARCH_PATH, token=token, params={"limit": 1})
        self.assertEqual(response.status, 200)
        frame, = response.json()["frames"]
        self.assertEqual(set(frame), {
            "frame_id", "session_id", "captured_at", "ocr_text", "object_labels", "width", "height", "image_url",
        })
        self.assertEqual(frame["image_url"], IMAGE_PATH)
        url = urlsplit(frame["image_url"])
        self.assertEqual((url.scheme, url.netloc, url.query, url.fragment), ("", "", "", ""))
        returned_text = [value for value in frame.values() if isinstance(value, str)] + frame["object_labels"]
        for private_value in (token, str(self.root), self.jpeg_path.name):
            for value in returned_text:
                self.assertNotIn(private_value, value)
        self.assertEqual(get(self.app, frame["image_url"]).status, 401)

    def test_http_search_preserves_result_limit_and_maximum(self):
        token = self.token("owner")
        with self.sessions.begin() as db:
            db.add_all([self.frame(
                f"additional-{index}", captured_at=(self.now - timedelta(minutes=3)).replace(tzinfo=None),
            ) for index in range(MAX_SEARCH_RESULTS)])
        self.assertEqual(self.search_one(token, limit=1)["frame_id"], "latest")
        for limit, expected in ((None, 50), (MAX_SEARCH_RESULTS, MAX_SEARCH_RESULTS)):
            with self.subTest(limit=limit):
                response = get(self.app, SEARCH_PATH, token=token, params={} if limit is None else {"limit": limit})
                self.assertEqual(response.status, 200)
                self.assertEqual(len(response.json()["frames"]), expected)
        for limit in (0, MAX_SEARCH_RESULTS + 1):
            with self.subTest(limit=limit):
                self.assertEqual(get(self.app, SEARCH_PATH, token=token, params={"limit": limit}).status, 422)


if __name__ == "__main__":
    unittest.main()
