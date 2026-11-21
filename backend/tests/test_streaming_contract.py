"""Isolated API tests: in-memory SQLite, no production DB or LiveKit connection."""
import os
import secrets
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
import asyncio
import base64
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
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

class Response:
    def __init__(self, messages):
        self.status_code = next(m["status"] for m in messages if m["type"] == "http.response.start")
        self.body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    def json(self):
        return json.loads(self.body)

class LocalASGIClient:
    def __init__(self, app): self.app = app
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
            await self.app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                            "http_version": "1.1", "method": method, "scheme": "http",
                            "path": path, "raw_path": path.encode(), "query_string": b"",
                            "root_path": "", "headers": request_headers, "client": ("test", 123),
                            "server": ("test", 80)}, receive, send)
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
        with tempfile.TemporaryDirectory() as directory:
            main.FRAME_STORAGE_ROOT = Path(directory).resolve()
            image = Path(directory) / "private.jpg"
            image.write_bytes(b"test JPEG placeholder")
            with Session() as db:
                db.add(models.Frame(id="frame", session_id=session["id"], image_path=str(image)))
                db.commit()
            self.assertEqual(self.client.get("/api/frames/frame/image").status_code, 200)
            main.app.dependency_overrides[main.auth.get_current_user] = lambda: "other"
            for suffix in ("status", "frames"):
                self.assertEqual(self.client.get(f"/api/sessions/{session['id']}/{suffix}").status_code, 404)
            for suffix in ("token", "viewer-token", "stop"):
                self.assertEqual(self.client.post(f"/api/sessions/{session['id']}/{suffix}").status_code, 404)
            self.assertEqual(self.client.get("/api/frames/frame/image").status_code, 404)
            main.app.dependency_overrides[main.auth.get_current_user] = lambda: "owner"
            with Session() as db:
                db.query(models.Frame).filter_by(id="frame").first().image_path = str(Path(directory).parent / "outside.jpg")
                db.commit()
            self.assertEqual(self.client.get("/api/frames/frame/image").status_code, 404)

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
            response = self.client.post('/api/register', {'username': f'  new_{role}  ', 'password': password, 'role': role})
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
        with Session() as db:
            self.assertEqual(db.query(models.User).count(), 4)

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
        from sqlalchemy import inspect, text

        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                isolated = create_engine("sqlite://")
                self.addCleanup(isolated.dispose)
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
                self.assertCountEqual(revisions, ["001_existing_baseline", "002_family_consent", "003_frame_metadata"])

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
