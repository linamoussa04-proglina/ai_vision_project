"""Isolated API tests: in-memory SQLite, no production DB or LiveKit connection."""
import os
import secrets
import stat
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
import asyncio
import base64
import builtins
from contextlib import chdir, contextmanager
from datetime import datetime, timedelta, timezone
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
database = types.ModuleType("database")
database.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
database.Base = declarative_base()
Session = sessionmaker(bind=database.engine)
def get_db():
    with Session() as db:
        yield db
database.get_db = get_db
sys.modules["database"] = database
os.environ["JWT_SECRET_KEY"] = secrets.token_urlsafe(48)
import main
import models


@contextmanager
def observe_image_open(image, *, before_open=None):
    opened = []
    attempts = []

    def observe(original):
        def open_file(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)) and Path(file) in (image, Path(image.name)):
                attempts.append(file)
                if before_open is not None:
                    before_open()
                handle = original(file, *args, **kwargs)
                opened.append(handle)
                return handle
            return original(file, *args, **kwargs)
        return open_file

    with (
        patch.object(builtins, "open", observe(builtins.open)),
        patch.object(io, "open", observe(io.open)),
        patch.object(os, "open", observe(os.open)),
    ):
        yield attempts, opened


class Response:
    def __init__(self, messages):
        start = next(m for m in messages if m["type"] == "http.response.start")
        self.status_code = start["status"]
        self.headers = dict(start.get("headers", ()))
        self.body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    def json(self):
        return json.loads(self.body)

class LocalASGIClient:
    def __init__(self, app, *, raise_app_exceptions=True):
        self.app = app
        self.raise_app_exceptions = raise_app_exceptions
    def close(self): pass
    def get(self, path, headers=None): return self.request("GET", path, headers=headers)
    def post(self, path, body=None, headers=None, form=False):
        return self.request("POST", path, body, headers, form)
    def request(self, method, path, body=None, headers=None, form=False):
        content = (urlencode(body).encode() if form else json.dumps(body).encode()) if body is not None else b""
        request_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        if body is not None:
            request_headers.append((b"content-type", b"application/x-www-form-urlencoded" if form else b"application/json"))
        async def run():
            messages = []
            received = False
            async def receive():
                nonlocal received
                if not received:
                    received = True
                    return {"type": "http.request", "body": content, "more_body": False}
                await asyncio.Event().wait()
            async def send(message): messages.append(message)
            scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                            "http_version": "1.1", "method": method, "scheme": "http",
                            "path": path, "raw_path": path.encode(), "query_string": b"",
                            "root_path": "", "headers": request_headers, "client": ("test", 123),
                            "server": ("test", 80)}
            try:
                await self.app(scope, receive, send)
            except Exception:
                if self.raise_app_exceptions or not messages:
                    raise
            return Response(messages)
        return asyncio.run(run())

class StreamingContract(unittest.TestCase):
    def setUp(self):
        models.User.metadata.drop_all(database.engine)
        models.User.metadata.create_all(database.engine)
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: "owner"
        with Session() as db:
            db.add_all([models.User(id="owner", username="camera", role="camera_user"),
                        models.User(id="other", username="other", role="camera_user")])
            db.commit()
        self.removed = []
        async def remove(request): self.removed.append(request)
        self.service = types.SimpleNamespace(room=types.SimpleNamespace(remove_participant=AsyncMock(side_effect=remove)), aclose=AsyncMock())
        self.server_patch = patch.object(main.api, "LiveKitAPI", return_value=self.service)
        self.server_patch.start()
        self.client = LocalASGIClient(main.app)
        main.LIVEKIT_URL = "wss://test.livekit.cloud"
        main.LIVEKIT_API_KEY = secrets.token_hex(16)
        main.LIVEKIT_API_SECRET = secrets.token_urlsafe(48)

    def tearDown(self):
        main.app.dependency_overrides.clear()
        self.client.close()
        self.server_patch.stop()

    def create(self):
        res = self.client.post("/api/sessions")
        self.assertEqual(res.status_code, 200)
        return res.json()

    def private_media(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root = directory / "private"
        root.mkdir()
        self.enterContext(patch.object(main, "FRAME_STORAGE_ROOT", root))
        with Image.new("RGB", (8, 6), "red") as image, io.BytesIO() as output:
            image.save(output, format="JPEG")
            jpeg = output.getvalue()
        return root, jpeg

    def frame_fixture(self, session_id, root, jpeg, number=1, *, present=True, **overrides):
        frame_id = f"{number:032x}"
        key = f"{frame_id}.jpg"
        if present:
            (root / key).write_bytes(jpeg)
        options = {
            "id": frame_id, "session_id": session_id, "image_path": key,
            "captured_at": datetime.now(timezone.utc).replace(tzinfo=None),
            "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
            "width": 8, "height": 6,
        }
        return models.Frame(**(options | overrides))

    def seed_frames(self, *frames):
        with Session(expire_on_commit=False) as db:
            db.add_all(frames)
            db.commit()

    def test_dashboard_login_accepts_only_family_members(self):
        password = "test-password"
        with Session.begin() as db:
            db.get(models.User, "owner").hashed_password = main.auth.get_password_hash(password)
            db.add(models.User(
                id="family", username="family", role="family_member",
                hashed_password=main.auth.get_password_hash(password),
            ))

        camera = {"username": "camera", "password": password}
        rejected = self.client.post("/api/dashboard/login", camera, form=True)
        self.assertEqual(rejected.status_code, 403)
        self.assertNotIn("access_token", rejected.json())
        self.assertEqual(self.client.post("/api/login", camera, form=True).json()["role"], "camera_user")
        self.assertEqual(self.client.get("/api/me/linked-users").status_code, 403)
        self.assertEqual(self.client.post(
            "/api/dashboard/login", {"username": "camera", "password": "wrong"}, form=True,
        ).status_code, 401)

        family = self.client.post(
            "/api/dashboard/login", {"username": "family", "password": password}, form=True,
        )
        self.assertEqual(family.status_code, 200)
        self.assertEqual(family.json()["role"], "family_member")
        self.assertTrue(family.json()["access_token"])

    def test_create_token_stop_contract(self):
        session = self.create()
        self.assertIsNotNone(session["started_at"])
        token = self.client.post(f"/api/sessions/{session['id']}/token").json()
        self.assertEqual(token["room_name"], session["livekit_room_name"])
        payload = token["token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        self.assertEqual(claims["video"]["room"], session["livekit_room_name"])
        self.assertEqual(claims["video"]["canPublishSources"], ["camera"])
        self.assertFalse(claims["video"]["canPublishData"])
        self.assertLessEqual(claims["exp"] - claims["nbf"], 300)
        path = f"/api/sessions/{session['id']}/stop"
        first = self.client.post(path).json()
        second = self.client.post(path).json()
        self.assertEqual(first["ended_at"], second["ended_at"])
        self.assertEqual(first["status"], "stopped")
        self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/token").status_code, 409)

    def test_status_no_fabricated_receiver(self):
        session = self.create()
        status = self.client.get(f"/api/sessions/{session['id']}/status").json()
        self.assertIsNone(status["streaming_active"])
        self.assertEqual(status["receiver_state"], "unavailable")
        self.assertEqual(status["saved_frame_count"], 0)
        self.assertIsNone(status["last_frame_at"])
        self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/frames").status_code, 405)
        self.assertEqual(self.client.get("/stored_frames/private.jpg").status_code, 404)

    def test_ownership_and_private_media(self):
        session = self.create()
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session["id"], root, jpeg)
        self.seed_frames(frame)
        image_url = f"/api/frames/{frame.id}/image"
        with chdir(root):
            self.assertEqual(self.client.get(image_url).status_code, 200)
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: "other"
        for suffix in ("status", "frames"):
            self.assertEqual(self.client.get(f"/api/sessions/{session['id']}/{suffix}").status_code, 404)
        for suffix in ("token", "viewer-token", "stop"):
            self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/{suffix}").status_code, 404)
        self.assertEqual(self.client.get(image_url).status_code, 404)
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: "owner"
        outside = root.parent / "outside.jpg"
        outside.write_bytes(jpeg)
        with Session.begin() as db:
            db.get(models.Frame, frame.id).image_path = str(outside)
        self.assertEqual(self.client.get(image_url).status_code, 404)

    def test_worker_key_resolves_independently_of_working_directory(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session_id, root, jpeg)
        self.seed_frames(frame)

        response = self.client.get(f"/api/frames/{frame.id}/image")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.body, jpeg)
        self.assertEqual(response.headers[b"content-type"], b"image/jpeg")
        self.assertEqual(response.headers[b"cache-control"], b"private, no-store")

    def test_frame_list_returns_stored_dimensions_and_api_url(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session_id, root, jpeg)
        self.seed_frames(frame)

        response = self.client.get(f"/api/sessions/{session_id}/frames")
        self.assertEqual(response.status_code, 200)
        listed, = response.json()["frames"]
        self.assertEqual((listed["width"], listed["height"]), (8, 6))
        self.assertEqual(listed["image_url"], f"/api/frames/{frame.id}/image")
        self.assertNotIn(str(root), response.body.decode())

    def test_expired_boundary_and_unknown_expiry_images_are_unavailable(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        now = datetime.now(timezone.utc)
        with chdir(root), patch.object(main, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            for number, expiry in enumerate((now - timedelta(seconds=1), now, None), start=1):
                with self.subTest(expires_at=expiry):
                    frame = self.frame_fixture(session_id, root, jpeg, number, expires_at=expiry)
                    self.seed_frames(frame)
                    response = self.client.get(f"/api/frames/{frame.id}/image")
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(response.json(), {"detail": "Image unavailable"})

    def test_missing_image_returns_generic_404(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session_id, root, jpeg, present=False)
        self.seed_frames(frame)
        response = self.client.get(f"/api/frames/{frame.id}/image")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Image unavailable"})

    def test_absolute_and_traversal_keys_are_rejected_even_inside_root(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session_id, root, jpeg)
        image = root / frame.image_path
        self.seed_frames(frame)
        (root / "nested").mkdir()
        with chdir(root):
            for key in (str(image), f"nested/../{image.name}"):
                with self.subTest(storage_key=key):
                    with Session.begin() as db:
                        db.get(models.Frame, frame.id).image_path = key
                    response = self.client.get(f"/api/frames/{frame.id}/image")
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(response.json(), {"detail": "Image unavailable"})

    def test_image_endpoint_rejects_symlink_escape(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session_id, root, jpeg, present=False)
        self.seed_frames(frame)
        outside = root.parent / "outside.jpg"
        outside.write_bytes(jpeg)
        link = root / frame.image_path
        try:
            link.symlink_to(outside)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            resolve, lstat = type(link).resolve, type(link).lstat
            # Exercise both resolvers when Windows denies symlink creation.
            self.enterContext(patch.object(
                type(link), "resolve", autospec=True,
                side_effect=lambda path, *args, **kwargs: (
                    outside if path.absolute() == link else resolve(path, *args, **kwargs)
                ),
            ))
            self.enterContext(patch.object(
                type(link), "lstat", autospec=True,
                side_effect=lambda path: (
                    types.SimpleNamespace(st_mode=stat.S_IFLNK) if path.absolute() == link else lstat(path)
                ),
            ))
        with chdir(root):
            response = self.client.get(f"/api/frames/{frame.id}/image")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Image unavailable"})

    def test_frame_routes_enforce_family_consent(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session_id, root, jpeg)
        self.seed_frames(frame)
        with Session.begin() as db:
            db.add(models.User(id="family", username="family", role="family_member"))
            db.add(models.FamilyLink(id="link", camera_user_id="owner", family_user_id="family"))
        main.app.dependency_overrides.pop(main.auth.get_current_user)
        headers = {"Authorization": f"Bearer {main.auth.create_access_token({'sub': 'family'})}"}
        urls = (
            f"/api/sessions/{session_id}/frames", f"/api/sessions/{session_id}/status",
            f"/api/frames/{frame.id}/image",
        )
        with chdir(root):
            for consent, status in (("pending", 404), ("approved", 200), ("revoked", 404)):
                with Session.begin() as db:
                    db.get(models.FamilyLink, "link").status = consent
                for url in urls:
                    with self.subTest(consent=consent, url=url):
                        response = self.client.get(url, headers=headers)
                        self.assertEqual(response.status_code, status)
                        if status == 200 and url.endswith("/image"):
                            self.assertEqual(response.body, jpeg)

    def test_frame_routes_reject_missing_and_invalid_bearer_tokens(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session_id, root, jpeg)
        self.seed_frames(frame)
        main.app.dependency_overrides.pop(main.auth.get_current_user)
        for url in (
            f"/api/sessions/{session_id}/frames", f"/api/sessions/{session_id}/status",
            f"/api/frames/{frame.id}/image",
        ):
            for headers in (None, {"Authorization": "Bearer invalid.jwt.token"}):
                with self.subTest(url=url, headers=headers):
                    self.assertEqual(self.client.get(url, headers=headers).status_code, 401)

    def test_frame_list_limits_to_100_after_filtering_unavailable_frames(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        now = datetime.now(timezone.utc)
        available = [
            self.frame_fixture(session_id, root, jpeg, number, captured_at=now - timedelta(seconds=number))
            for number in range(1, 102)
        ]
        unavailable = (
            self.frame_fixture(session_id, root, jpeg, 102, captured_at=now, expires_at=now - timedelta(seconds=1)),
            self.frame_fixture(session_id, root, jpeg, 103, captured_at=now, expires_at=None),
            self.frame_fixture(session_id, root, jpeg, 104, captured_at=now, present=False),
        )
        self.seed_frames(*available, *unavailable)
        response = self.client.get(f"/api/sessions/{session_id}/frames")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([frame["id"] for frame in response.json()["frames"]], [row.id for row in available[:100]])

    def test_status_counts_only_available_frames_and_uses_latest_available_capture(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        now = datetime.now(timezone.utc)
        latest = now - timedelta(minutes=1)
        self.seed_frames(
            self.frame_fixture(session_id, root, jpeg, 1, captured_at=latest),
            self.frame_fixture(session_id, root, jpeg, 2, captured_at=now, present=False),
            self.frame_fixture(session_id, root, jpeg, 3, captured_at=now, expires_at=now - timedelta(seconds=1)),
            self.frame_fixture(session_id, root, jpeg, 4, captured_at=now, expires_at=None),
            self.frame_fixture(session_id, root, jpeg, 5, captured_at=now, image_path="../outside.jpg"),
        )
        response = self.client.get(f"/api/sessions/{session_id}/status")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["saved_frame_count"], 1)
        self.assertEqual(payload["last_frame_at"], latest.isoformat())

    def test_image_removed_immediately_before_open_returns_generic_404(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session_id, root, jpeg)
        self.seed_frames(frame)
        image = root / frame.image_path
        client = LocalASGIClient(main.app, raise_app_exceptions=False)
        with chdir(root), observe_image_open(image, before_open=lambda: image.unlink(missing_ok=True)) as (attempts, _):
            response = client.get(f"/api/frames/{frame.id}/image")
        self.assertTrue(attempts, "The file must disappear at open time, after availability checking")
        self.assertFalse(image.exists())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Image unavailable"})

    def test_image_response_closes_opened_file_handles(self):
        session_id = self.create()["id"]
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session_id, root, jpeg)
        self.seed_frames(frame)
        with chdir(root), observe_image_open(root / frame.image_path) as (_, opened):
            response = self.client.get(f"/api/frames/{frame.id}/image")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.body, jpeg)
        self.assertTrue(opened)
        for handle in opened:
            if isinstance(handle, int):
                with self.assertRaises(OSError):
                    os.fstat(handle)
            else:
                self.assertTrue(handle.closed)

    def test_auth_required_and_missing_config(self):
        session = self.create()
        main.LIVEKIT_API_SECRET = None
        self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/token").status_code, 503)
        main.app.dependency_overrides.clear()
        self.assertEqual(self.client.get(f"/api/sessions/{session['id']}/status").status_code, 401)

    def test_login_registration_and_expiry(self):
        main.app.dependency_overrides.clear()
        password = secrets.token_urlsafe(16)
        result = self.client.post('/api/register', {'username': 'newuser', 'password': password})
        self.assertEqual(result.status_code, 200)
        result = self.client.post('/api/login', {'username': 'newuser', 'password': password}, form=True)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['role'], 'camera_user')
        headers = {'Authorization': 'Bearer ' + result.json()['access_token']}
        self.assertEqual(self.client.get('/api/me', headers).status_code, 200)
        self.assertEqual(self.client.post('/api/login', {'username': 'newuser', 'password': secrets.token_hex(8)}, form=True).status_code, 401)
        from jose import jwt
        expired = jwt.encode({'sub': result.json()['user_id'], 'exp': 1}, main.auth.SECRET_KEY, algorithm='HS256')
        self.assertEqual(self.client.get('/api/me', {'Authorization': 'Bearer ' + expired}).status_code, 401)

    def test_registration_contract_validation_and_no_implicit_consent(self):
        main.app.dependency_overrides.clear()
        password = 'a-valid-password'
        for role in ('camera_user', 'family_member'):
            path = '/api/register' if role == 'camera_user' else '/api/family/register'
            response = self.client.post(path, {'username': f'  new_{role}  ', 'password': password})
            self.assertEqual(response.status_code, 200)
            response = self.client.post('/api/login', {'username': f' new_{role} ', 'password': password}, form=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['role'], role)
            headers = {'Authorization': 'Bearer ' + response.json()['access_token']}
            self.assertEqual(self.client.get('/api/family-links', headers).json(), [])
            if role == 'family_member':
                self.assertEqual(self.client.post('/api/sessions', headers=headers).status_code, 403)
                self.assertEqual(self.client.get('/api/users/owner/active-session', headers).status_code, 403)
        with Session() as db:
            user = db.query(models.User).filter_by(username='new_camera_user').one()
            self.assertNotEqual(user.hashed_password, password)
            self.assertTrue(main.auth.verify_password(password, user.hashed_password))
            self.assertEqual(db.query(models.FamilyLink).count(), 0)
        duplicate = self.client.post('/api/register', {'username': 'new_camera_user', 'password': password})
        self.assertIn(duplicate.status_code, (400, 409))
        for fields in ({'role': 'admin'}, {'password': 'short'}, {'username': 'bad user'},
                       {'password': '\u00e9' * 37}, {'username': ' '}, {'username': 'a' * 81}):
            response = self.client.post('/api/register', {'username': 'invalid', 'password': password, **fields})
            self.assertEqual(response.status_code, 422, fields)
        for path, role in (('/api/register', 'family_member'), ('/api/family/register', 'camera_user')):
            response = self.client.post(path, {'username': 'wrong_role', 'password': password, 'role': role})
            self.assertEqual(response.status_code, 422)
        with Session() as db:
            self.assertEqual(db.query(models.User).count(), 4)

    def test_dashboard_request_and_mobile_owner_approval_with_real_account_tokens(self):
        main.app.dependency_overrides.clear()
        from backend.ai import ai_routes, voice_routes

        # Keep the API and both question routers on the same isolated database.
        main.app.dependency_overrides.update({
            ai_routes.get_db: get_db,
            voice_routes.get_db: get_db,
        })
        self.enterContext(patch.object(main.database, 'SessionLocal', Session, create=True))
        password = 'a-valid-password'

        def register(path, username):
            response = self.client.post(path, {'username': username, 'password': password})
            self.assertEqual(response.status_code, 200)
            return {'username': username, 'password': password}

        def sign_in(path, credentials):
            response = self.client.post(path, credentials, form=True)
            self.assertEqual(response.status_code, 200)
            return response.json(), {'Authorization': 'Bearer ' + response.json()['access_token']}

        camera = register('/api/register', 'new_camera')
        other = register('/api/register', 'other_camera')
        family = register('/api/family/register', 'new_family')
        unpaired = register('/api/family/register', 'unpaired')
        camera_identity, camera_auth = sign_in('/api/mobile/login', camera)
        _, other_auth = sign_in('/api/mobile/login', other)
        _, unpaired_auth = sign_in('/api/dashboard/login', unpaired)
        mobile_denial = self.client.post('/api/mobile/login', family, form=True)
        self.assertEqual(mobile_denial.status_code, 403)
        self.assertNotIn('access_token', mobile_denial.json())

        session = self.client.post('/api/sessions', headers=camera_auth).json()
        other_session = self.client.post('/api/sessions', headers=other_auth).json()
        session_url = f"/api/sessions/{session['id']}"
        other_url = f"/api/sessions/{other_session['id']}"
        root, jpeg = self.private_media()
        frame = self.frame_fixture(session['id'], root, jpeg)
        other_frame = self.frame_fixture(other_session['id'], root, jpeg, number=2)
        frame_url = f'/api/frames/{frame.id}/image'
        other_frame_url = f'/api/frames/{other_frame.id}/image'
        self.seed_frames(frame, other_frame)

        pair_path = '/api/family/setup/pair'
        pair_request = {**family, 'camera_username': camera['username']}
        self.assertEqual(self.client.post(
            pair_path, {**camera, 'camera_username': other['username']}, form=True,
        ).status_code, 403)
        self.assertEqual(self.client.post(pair_path, {**pair_request, 'password': 'wrong'}, form=True).status_code, 401)
        family_identity, family_auth = sign_in('/api/dashboard/login', family)
        requested = self.client.post(
            '/api/family-links', {'camera_username': camera['username']}, headers=family_auth,
        )
        self.assertEqual(requested.status_code, 200)
        link = requested.json()
        self.assertEqual(link['status'], 'pending')
        self.assertNotIn('access_token', link)

        # The compatibility pairing route still resolves to the same request.
        paired = self.client.post(pair_path, pair_request, form=True)
        self.assertEqual(paired.status_code, 200)
        self.assertEqual(paired.json(), link)
        self.assertEqual(self.client.get('/api/family-links', headers=camera_auth).json(), [link])
        self.assertEqual(self.client.get('/api/family-links', headers=family_auth).json(), [link])
        self.assertEqual(self.client.get(frame_url, headers=family_auth).status_code, 404)
        self.assertEqual(self.client.post(session_url + '/viewer-token', headers=family_auth).status_code, 404)
        approve = f"/api/family-links/{link['id']}/approve"
        self.assertEqual(self.client.post(approve, headers=family_auth).status_code, 404)
        self.assertEqual(self.client.post(approve, headers=camera_auth).json()['status'], 'approved')
        self.assertEqual(self.client.get('/api/family-links', headers=family_auth).json()[0]['status'], 'approved')
        self.assertEqual(self.client.get(
            '/api/me/linked-users', headers=family_auth,
        ).json()[0]['id'], camera_identity['user_id'])
        active_url = f"/api/users/{camera_identity['user_id']}/active-session"
        self.assertEqual(self.client.get(active_url, headers=family_auth).json()['id'], session['id'])
        self.assertEqual(self.client.get(active_url, headers=unpaired_auth).status_code, 403)
        self.assertEqual(self.client.get('/api/me/linked-users', headers=unpaired_auth).json(), [])
        self.assertEqual(self.client.get(session_url + '/frames', headers=family_auth).json()['frames'][0]['id'], frame.id)
        self.assertEqual(self.client.get(frame_url, headers=family_auth).body, jpeg)
        self.assertEqual(self.client.post('/api/sessions', headers=family_auth).status_code, 403)
        self.assertEqual(self.client.post(session_url + '/token', headers=family_auth).status_code, 404)

        with Session.begin() as db:
            db.add(models.CameraSession(id='legacy', user_id=family_identity['user_id'], status='active'))
        self.assertEqual(self.client.post('/api/sessions/legacy/token', headers=family_auth).status_code, 403)
        self.assertEqual(self.client.post('/api/sessions/legacy/stop', headers=family_auth).status_code, 403)

        from jose import jwt
        publisher = self.client.post(session_url + '/token', headers=camera_auth)
        viewer = self.client.post(session_url + '/viewer-token', headers=family_auth)
        self.assertEqual((publisher.status_code, viewer.status_code), (200, 200))
        publisher_claims, viewer_claims = (
            jwt.decode(response.json()['token'], main.LIVEKIT_API_SECRET,
                       algorithms=['HS256'], issuer=main.LIVEKIT_API_KEY)['video']
            for response in (publisher, viewer)
        )
        self.assertTrue(publisher_claims['canPublish'])
        self.assertFalse(viewer_claims['canPublish'])
        self.assertTrue(viewer_claims['canSubscribe'])
        self.assertEqual(publisher_claims['room'], session['livekit_room_name'])
        self.assertEqual(viewer_claims['room'], session['livekit_room_name'])
        self.assertEqual(self.client.post(other_url + '/token', headers=camera_auth).status_code, 404)

        for auth_headers, url, image_url in (
            (family_auth, other_url, other_frame_url),
            (unpaired_auth, session_url, frame_url),
            (other_auth, session_url, frame_url),
        ):
            self.assertEqual(self.client.get(url + '/status', headers=auth_headers).status_code, 404)
            self.assertEqual(self.client.get(url + '/frames', headers=auth_headers).status_code, 404)
            self.assertEqual(self.client.get(image_url, headers=auth_headers).status_code, 404)
            self.assertEqual(self.client.post(url + '/viewer-token', headers=auth_headers).status_code, 404)
            self.assertEqual(self.client.get(url + '/questions', headers=auth_headers).status_code, 404)
            self.assertEqual(self.client.post(
                url + '/questions/text', {'question': 'What is there?'}, headers=auth_headers,
            ).status_code, 404)
            audio = self.client.post(url + '/questions/audio', headers=auth_headers)
            self.assertEqual(audio.status_code, 404, audio.json())

    def test_family_consent_and_server_disconnect(self):
        with Session() as db:
            db.add(models.User(id='family', username='family', role='family_member'))
            db.commit()
        session = self.create()
        path = f"/api/sessions/{session['id']}/viewer-token"
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: 'family'
        self.assertEqual(self.client.post(path).status_code, 404)
        link = self.client.post('/api/family-links', {'camera_username': 'camera'}).json()
        self.assertEqual(link['status'], 'pending')
        self.assertEqual(self.client.post(path).status_code, 404)
        self.assertEqual(self.client.get('/api/me/linked-users').json(), [])
        self.assertEqual(self.client.post(f"/api/family-links/{link['id']}/approve").status_code, 404)
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: 'owner'
        self.assertEqual(self.client.post(f"/api/family-links/{link['id']}/approve").status_code, 200)
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: 'family'
        token = self.client.post(path).json()['token']
        payload = token.split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        self.assertFalse(claims['video']['canPublish'])
        self.assertFalse(claims['video']['canPublishData'])
        self.assertTrue(claims['video']['canSubscribe'])
        self.assertEqual(claims['video']['room'], session['livekit_room_name'])
        self.assertEqual(len(self.client.get('/api/me/linked-users').json()), 1)
        self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/token").status_code, 404)
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: 'owner'
        self.assertEqual(self.client.post(f"/api/family-links/{link['id']}/revoke").status_code, 200)
        self.assertTrue(any(r.identity == claims['sub'] and r.revoke_token_ts > 0 for r in self.removed))
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: 'family'
        self.assertEqual(self.client.post(path).status_code, 404)
        self.assertEqual(self.client.get('/api/me/linked-users').json(), [])
        self.assertEqual(self.client.get(f"/api/users/owner/active-session").status_code, 403)

    def test_stop_removes_existing_viewer_and_failure_can_retry(self):
        session = self.create()
        response = self.client.post(f"/api/sessions/{session['id']}/viewer-token")
        self.assertEqual(response.status_code, 200)
        self.service.room.remove_participant.side_effect = RuntimeError('simulated server outage')
        path = f"/api/sessions/{session['id']}/stop"
        self.assertEqual(self.client.post(path).status_code, 503)
        self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/viewer-token").status_code, 409)
        self.service.room.remove_participant.side_effect = None
        self.assertEqual(self.client.post(path).status_code, 200)
        self.assertTrue(self.service.room.remove_participant.await_count >= 2)


    def test_migrations_are_versioned_and_repeatable(self):
        import migrate
        from sqlalchemy import event, inspect, text

        def enforce_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON").close()

        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                isolated = create_engine("sqlite://")
                self.addCleanup(isolated.dispose)
                event.listen(isolated, "connect", enforce_foreign_keys)
                if legacy:
                    with isolated.begin() as connection:
                        connection.execute(text(
                            "CREATE TABLE frames (id VARCHAR PRIMARY KEY, "
                            "session_id VARCHAR REFERENCES camera_sessions(id), "
                            "captured_at DATETIME, image_path VARCHAR, ocr_text TEXT)"
                        ))
                    with patch.object(migrate, "REVISIONS", migrate.REVISIONS[:2]):
                        migrate.upgrade(isolated)

                migrate.upgrade(isolated)
                migrate.upgrade(isolated)

                schema = inspect(isolated)
                self.assertIn("family_links", schema.get_table_names())
                columns = {column["name"]: column for column in schema.get_columns("frames")}
                for name in ("width", "height", "expires_at"):
                    self.assertTrue(columns[name]["nullable"], name)
                indexes = {index["name"]: index["column_names"] for index in schema.get_indexes("frames")}
                self.assertEqual(indexes["ix_frames_session_id_captured_at"], ["session_id", "captured_at"])
                with isolated.connect() as connection:
                    revisions = connection.execute(text("SELECT version FROM schema_revisions")).scalars().all()
                self.assertCountEqual(revisions, [
                    "001_existing_baseline", "002_family_consent", "003_frame_metadata", "004_frame_text",
                    "005_frame_objects", "006_ai_questions",
                ])

    def test_family_denied_for_stopped_session_and_logout_removes_viewer(self):
        session = self.create()
        with Session() as db:
            db.add(models.User(id='family', username='family', role='family_member'))
            db.add(models.FamilyLink(id='link', camera_user_id='owner', family_user_id='family', status='approved'))
            db.commit()
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: 'family'
        self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/viewer-token").status_code, 200)
        self.assertEqual(self.client.post('/api/logout').status_code, 200)
        self.assertEqual(len(self.removed), 1)
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: 'owner'
        self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/stop").status_code, 200)
        main.app.dependency_overrides[main.auth.get_current_user] = lambda: 'family'
        self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/viewer-token").status_code, 409)


if __name__ == "__main__":
    unittest.main()
