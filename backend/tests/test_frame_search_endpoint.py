"""Exercise the production frame-search route with isolated SQLite and real JWTs."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from PIL import Image

from backend.tests import test_search_image_integration as search_fixture


class FrameSearchEndpointTests(search_fixture.SearchImageIntegrationTests):
    # Run the existing search-to-JPEG scenarios against the production routes.
    def make_test_app(self):
        app = self.backend.app

        def sqlite_session():
            with self.sessions() as db:
                yield db

        self.enterContext(patch.dict(app.dependency_overrides, {self.backend.get_db: sqlite_session}))
        return app

    def search(self, *, token=None, path=search_fixture.SEARCH_PATH, **params):
        return search_fixture.get(self.app, path, token=token, params=params)

    def test_timezone_offsets_and_inclusive_bounds_select_the_same_frame(self):
        captured = self.now - timedelta(minutes=1)
        positive_offset = timezone(timedelta(hours=5, minutes=30))
        negative_offset = timezone(-timedelta(hours=4))
        utc = captured.isoformat().replace("+00:00", "Z")
        token = self.token("owner")

        in_utc = self.search(token=token, start_at=utc, end_at=utc)
        with_offsets = self.search(
            token=token, start_at=captured.astimezone(positive_offset).isoformat(),
            end_at=captured.astimezone(negative_offset).isoformat(),
        )

        self.assertEqual(in_utc.status, 200)
        self.assertEqual(with_offsets.status, 200)
        self.assertEqual(with_offsets.json(), in_utc.json())
        frame, = in_utc.json()["frames"]
        self.assertEqual(frame["frame_id"], "latest")
        serialized = datetime.fromisoformat(frame["captured_at"])
        self.assertEqual(serialized.utcoffset(), timedelta(0))
        self.assertEqual(serialized, captured)

    def test_invalid_dates_have_standard_validation_responses(self):
        token = self.token("owner")
        cases = (
            {"start_at": "not-a-date"},
            {"end_at": "2026-11-23T09:00:00"},
            {"start_at": "1700000000"},
            {"end_at": "2026-02-30T09:00:00Z"},
            {"start_at": "2026-11-23T09:00:00+01:60"},
            {"end_at": "0001-01-01T00:00:00+01:00"},
            {"start_at": "2026-11-23T10:00:00+01:00", "end_at": "2026-11-23T08:59:59Z"},
        )
        for params in cases:
            with self.subTest(params=params):
                response = self.search(token=token, **params)
                self.assertEqual(response.status, 422)
                errors = response.json()["detail"]
                self.assertIsInstance(errors, list)
                self.assertEqual(errors[0]["loc"][0], "query")

    def test_blank_and_nul_text_filters_return_422(self):
        token = self.token("owner")
        for name in ("ocr_query", "object_label"):
            for value in ("", " \t ", "text\0query"):
                with self.subTest(name=name, value=value):
                    response = self.search(token=token, **{name: value})
                    self.assertEqual(response.status, 422)
                    self.assertEqual(response.json()["detail"][0]["loc"], ["query", name])

    def test_ocr_object_and_time_filters_are_trimmed_and_combined(self):
        captured = self.now - timedelta(minutes=1)
        with self.sessions.begin() as db:
            db.add_all([
                self.frame("ocr-only", ocr_text="ENTRÉE"),
                self.frame("object-only"),
                self.frame("earlier-match", ocr_text="ENTRÉE", captured_at=(captured - timedelta(minutes=2))),
            ])
            db.flush()
            db.add_all([
                search_fixture.FrameObject(
                    frame_id=frame_id, detection_index=0, label="Bottle", confidence=0.9,
                    bounding_box=[0, 0, 8, 8], detector="yolo",
                )
                for frame_id in ("object-only", "earlier-match")
            ])

        token = self.token("owner")
        response = self.search(
            token=token, start_at=captured.isoformat(), ocr_query=" entrée ", object_label="  bOTT ",
        )
        self.assertEqual(response.status, 200)
        frame, = response.json()["frames"]
        self.assertEqual((frame["frame_id"], frame["ocr_text"], frame["object_labels"]), ("latest", "ENTRÉE", ["Bottle"]))

        literal = self.search(token=token, ocr_query="%")
        self.assertEqual((literal.status, literal.json()), (200, {"frames": []}))

    def test_limit_requires_an_integer_query_value(self):
        token = self.token("owner")
        for value in ("", "1.0", "one"):
            with self.subTest(value=value):
                response = self.search(token=token, limit=value)
                self.assertEqual(response.status, 422)
                self.assertEqual(response.json()["detail"][0]["loc"], ["query", "limit"])

    def test_dashboard_highlights_keep_changes_and_group_similar_frames(self):
        from backend.tests.test_search_image_integration import SESSION_ID

        captured = (self.now - timedelta(minutes=1)).replace(tzinfo=None)
        with Image.new("RGB", (16, 12), "blue") as image:
            image.save(self.root / "changed.jpg", format="JPEG")
        with self.sessions.begin() as db:
            db.add_all([
                self.frame("similar", ocr_text="  entr\u00e9e  ", captured_at=captured - timedelta(seconds=1)),
                self.frame("scene-change", ocr_text="entr\u00e9e", image_path="changed.jpg",
                           captured_at=captured - timedelta(seconds=2)),
                self.frame("text-change", ocr_text="EXIT", image_path="changed.jpg",
                           captured_at=captured - timedelta(seconds=3)),
            ])
            db.flush()
            db.add_all([
                search_fixture.FrameObject(
                    frame_id=frame_id, detection_index=0, label="Bottle", confidence=0.9,
                    bounding_box=[0, 0, 8, 8], detector="yolo",
                )
                for frame_id in ("similar", "scene-change", "text-change")
            ])

        path = f"/api/sessions/{SESSION_ID}/frames"
        token = self.token("family")
        response = self.search(token=token, path=path, include_highlights="true")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers[b"cache-control"], b"private, no-store")
        frames = {frame["id"]: frame for frame in response.json()["frames"]}
        self.assertEqual(set(frames), {"latest", "similar", "scene-change", "text-change", "older"})
        self.assertEqual(frames["similar"]["highlight_id"], "latest")
        self.assertEqual(frames["scene-change"]["highlight_id"], "scene-change")
        self.assertEqual(frames["text-change"]["highlight_id"], "text-change")
        self.assertEqual(frames["latest"]["object_labels"], ["Bottle"])
        self.assertEqual(frames["text-change"]["ocr_snippet"], "EXIT")
        self.assertEqual(self.search(token=self.token("unrelated"), path=path, include_highlights="true").status, 404)

    def test_unknown_metadata_stays_null_and_sorts_last(self):
        with self.sessions.begin() as db:
            frame = db.get(search_fixture.Frame, "older")
            frame.captured_at = frame.width = frame.height = None

        response = self.search(token=self.token("owner"))
        self.assertEqual(response.status, 200)
        frames = response.json()["frames"]
        self.assertEqual([frame["frame_id"] for frame in frames], ["latest", "older"])
        legacy = frames[1]
        for field in ("captured_at", "ocr_text", "width", "height"):
            self.assertIsNone(legacy[field])
        self.assertEqual(legacy["object_labels"], [])

    def test_requester_id_in_query_cannot_override_jwt_subject(self):
        response = self.search(token=self.token("unrelated"), requester_id="owner")
        self.assertEqual((response.status, response.json()), (404, {"detail": "Session not found"}))

    def test_valid_jwt_for_missing_account_returns_401(self):
        token = self.token("deleted-user")
        for path in (search_fixture.SEARCH_PATH, "/api/sessions/missing/frames/search"):
            with self.subTest(path=path):
                response = self.search(token=token, path=path)
                self.assertEqual((response.status, response.json()), (401, {"detail": "Account no longer exists"}))

    def test_cache_control_on_success_auth_authorization_and_validation(self):
        owner = self.token("owner")
        cases = (
            (200, {"token": owner}),
            (401, {}),
            (401, {"token": "invalid-jwt"}),
            (404, {"token": self.token("unrelated")}),
            (404, {"token": owner, "path": "/api/sessions/missing/frames/search"}),
            (422, {"token": owner, "start_at": "2026-11-23T09:00:00"}),
        )
        for index, (status, options) in enumerate(cases):
            with self.subTest(status=status, case=index):
                response = self.search(**options)
                self.assertEqual(response.status, status)
                self.assertEqual(response.headers.get(b"cache-control"), b"private, no-store")
                if status == 401:
                    self.assertEqual(response.headers.get(b"www-authenticate"), b"Bearer")
