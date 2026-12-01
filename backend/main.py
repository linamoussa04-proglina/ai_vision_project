import asyncio
import logging
import os
import re
import sys
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
from itertools import islice
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import List, Literal

from fastapi import FastAPI, Depends, Form, HTTPException, File, Query, Request, UploadFile, status
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from livekit import api
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
import aiohttp
from anyio import AsyncFile
import time
from urllib.parse import urlparse

# Import our local modules (ensure database.py, models.py, auth.py are in the same folder)
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # Load backend/.env before importing modules that read configuration.
try:
    import database
except Exception:
    raise RuntimeError("Could not initialize the database. Check DATABASE_URL and its database driver.") from None

import models, auth
from backend.frames.authorized_frame_search import AuthorizedFrameSearchResult, search_authorized_frames
from database import engine, get_db
from backend.ai.ai_routes import create_ai_router
from backend.capture.session_telemetry import ReceiverStatus, SessionTelemetry
from backend.frames.frame_access import available_frame_path, open_private_jpeg
from backend.frames.frame_highlights import group_highlights
from backend.frames.frame_search import MAX_SEARCH_RESULTS
from backend.ai.voice_routes import create_voice_router
from backend.run_frame_worker import ConfigurationError, load_settings, run_frame_service

# Apply versioned migrations with python migrate.py before serving.

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    stop = asyncio.Event()
    ready = asyncio.Event()
    worker_task = None
    ready_task = None
    shutting_down = False

    def report_worker_exit(task: asyncio.Task[None]) -> None:
        failed = task.cancelled() or task.exception() is not None
        if not shutting_down or failed:
            logger.error("Camera frame worker stopped unexpectedly. Restart the API to resume capture.")

    try:
        try:
            settings = load_settings(os.environ)
            telemetry = SessionTelemetry(settings.max_session_duration)
            worker_task = asyncio.create_task(
                run_frame_service(
                    settings=settings, session_factory=database.SessionLocal, stop=stop, ready=ready,
                    telemetry=telemetry,
                ),
                name="camera-frame-worker",
            )
            ready_task = asyncio.create_task(ready.wait())
            await asyncio.wait((ready_task, worker_task), return_when=asyncio.FIRST_COMPLETED)
            if worker_task.done():
                if not worker_task.cancelled():
                    worker_task.result()
                raise ConfigurationError("Worker exited before the API finished starting")
        except ConfigurationError as exc:
            raise RuntimeError(f"Camera frame worker startup failed: {exc}") from None
        except Exception:
            raise RuntimeError(
                "Camera frame worker startup failed. Check worker settings and dependencies."
            ) from None

        application.state.frame_worker_task = worker_task
        application.state.session_telemetry = telemetry
        worker_task.add_done_callback(report_worker_exit)
        yield
    finally:
        shutting_down = True
        stop.set()
        if ready_task is not None:
            ready_task.cancel()
            await asyncio.gather(ready_task, return_exceptions=True)
        if worker_task is not None:
            await asyncio.gather(worker_task, return_exceptions=True)
        application.state.frame_worker_task = None
        application.state.session_telemetry = None


app = FastAPI(title="AI Vision Assistant API", lifespan=lifespan)


@app.get("/health")
async def health(request: Request):
    task = getattr(request.app.state, "frame_worker_task", None)
    if task is None or task.done():
        raise HTTPException(503, "Camera frame worker unavailable")
    return {"status": "ok"}

# Allow CORS for React Dashboard
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("DASHBOARD_ORIGINS", "http://localhost:5173").split(","), # In production, restrict this to your dashboard URL
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Private media only. Member 2 owns storage and migrations; see shared/api-contracts.md.
FRAME_STORAGE_ROOT = Path(os.environ.get("FRAME_STORAGE_ROOT", "stored_frames")).resolve()
LIVEKIT_URL = os.getenv("LIVEKIT_URL")
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET")


def require_livekit():
    if not all((LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET)):
        raise HTTPException(503, "LiveKit server configuration is missing")


def owned_session(session_id, user_id, db):
    session = db.query(models.CameraSession).filter(
        models.CameraSession.id == session_id,
        models.CameraSession.user_id == user_id,
    ).first()
    if session is None:
        raise HTTPException(404, "Session not found")
    if account(user_id, db).role != "camera_user":
        raise HTTPException(403, "Camera account required")
    return session


def utc(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def session_payload(session):
    return {"id": session.id, "user_id": session.user_id,
            "status": session.status, "livekit_room_name": session.livekit_room_name,
            "started_at": utc(session.started_at), "ended_at": utc(session.ended_at)}


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=72)

    @field_validator('username', mode='before')
    @classmethod
    def trim_username(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator('password')
    @classmethod
    def password_bytes(cls, value):
        if len(value.encode('utf-8')) > 72:
            raise ValueError('Password must be at most 72 UTF-8 bytes')
        return value


def account(user_id, db):
    user = db.get(models.User, user_id)
    if user is None:
        raise HTTPException(401, "Account no longer exists")
    return user


def can_view(camera_id, requester, db):
    user = account(requester, db)
    if camera_id == requester:
        return user.role == "camera_user"
    return user.role == "family_member" and db.query(models.FamilyLink).filter_by(
        camera_user_id=camera_id, family_user_id=requester, status="approved").with_for_update().first() is not None


def viewable_session(session_id, requester, db):
    session = db.query(models.CameraSession).filter_by(id=session_id).with_for_update().first()
    if session is None or not can_view(session.user_id, requester, db):
        raise HTTPException(404, "Session not found")
    return session


async def disconnect_viewers(session, db, user_filter=None, publisher=False):
    # Persist denial first. A failed server call is reported and can be retried.
    query = db.query(models.ViewerGrant).filter_by(session_id=session.id)
    if user_filter is not None:
        query = query.filter_by(user_id=user_filter)
    grants = query.all()
    for grant in grants:
        grant.revoked = True
    db.commit()
    if not grants and not publisher:
        return
    require_livekit()
    client = api.LiveKitAPI(LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET,
                           timeout=aiohttp.ClientTimeout(total=10))
    failures = False
    try:
        identities = [grant.identity for grant in grants] + ([session.user_id] if publisher else [])
        for identity in identities:
            try:
                await client.room.remove_participant(api.RoomParticipantIdentity(
                    room=session.livekit_room_name, identity=identity, revoke_token_ts=int(time.time()) + 1))
            except api.TwirpError as exc:
                if exc.code != "not_found":
                    failures = True
            except Exception:
                failures = True
        if failures:
            raise RuntimeError("Participant removal incomplete")
    except Exception:
        raise HTTPException(503, "Viewing denied; LiveKit disconnect failed. Retry this action.")
    finally:
        await client.aclose()


# --- AUTHENTICATION ---
@app.post("/api/register")
def register(user_data: "Registration", db: Session = Depends(get_db)):
    return _register(user_data, db, role="camera_user")


@app.post("/api/family/register")
def register_family(user_data: Registration, db: Session = Depends(get_db)):
    return _register(user_data, db, role="family_member")


def _register(user_data: Registration, db: Session, *, role: Literal["camera_user", "family_member"]):
    if db.query(models.User).filter(models.User.username == user_data.username).first():
        raise HTTPException(status_code=400, detail="Username already registered")
    
    new_user = models.User(
        id=f"user_{uuid.uuid4().hex}",
        username=user_data.username,
        hashed_password=auth.get_password_hash(user_data.password),
        role=role
    )
    db.add(new_user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, 'Username already registered')
    return {"message": "User created successfully"}

@app.post("/api/login")
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    return _login_result(_authenticate(form_data, db))


@app.post("/api/dashboard/login")
def dashboard_login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = _authenticate(form_data, db)
    if user.role != "family_member":
        raise HTTPException(403, "The family dashboard is for family member accounts. Use the mobile app with a camera account.")
    return _login_result(user)


@app.post("/api/mobile/login")
def mobile_login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = _authenticate(form_data, db)
    if user.role != "camera_user":
        raise HTTPException(403, "Use Set up family sharing in the mobile app or sign in on the family dashboard.")
    return _login_result(user)


def _authenticate(form_data: OAuth2PasswordRequestForm, db: Session):
    user = db.query(models.User).filter(models.User.username == form_data.username.strip()).first()
    if not user or not auth.verify_password(form_data.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Incorrect username or password")
    return user
    

def _login_result(user):
    access_token = auth.create_access_token(data={"sub": user.id, "role": user.role})
    return {
        "access_token": access_token, 
        "token_type": "bearer", 
        "user_id": user.id, 
        "role": user.role
    }

# --- SESSIONS (MOBILE) ---
@app.post("/api/sessions")
def create_session(user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if account(user_id, db).role != "camera_user":
        raise HTTPException(403, "Camera account required")
    session_id = f"sess_{uuid.uuid4().hex[:8]}"
    room_name = f"room_{session_id}"
    
    new_session = models.CameraSession(
        id=session_id,
        user_id=user_id,
        livekit_room_name=room_name,
        status="active"
    )
    db.add(new_session)
    db.commit()
    db.refresh(new_session)
    return session_payload(new_session)

@app.post("/api/sessions/{session_id}/token")
def get_publisher_token(session_id: str, user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    session = owned_session(session_id, user_id, db)
    if session.status != "active":
        raise HTTPException(409, "Session is stopped")
    require_livekit()

    token = api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET) \
        .with_identity(user_id) \
        .with_ttl(timedelta(minutes=5)) \
        .with_grants(api.VideoGrants(room_join=True, room=session.livekit_room_name, can_publish=True, can_subscribe=False, can_publish_data=False, can_publish_sources=["camera"])) \
        .to_jwt()
        
    return {"token": token, "url": LIVEKIT_URL, "room_name": session.livekit_room_name}

@app.post("/api/sessions/{session_id}/stop")
async def stop_session(session_id: str, user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    session = owned_session(session_id, user_id, db)
    if session.status != "stopped":
        session.status = "stopped"
        session.ended_at = datetime.utcnow()
        db.commit()
    await disconnect_viewers(session, db, publisher=True)
    return session_payload(session)


@app.get("/api/sessions/{session_id}/status")
def session_status(
    session_id: str, request: Request, user_id: str = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    session = viewable_session(session_id, user_id, db)
    now = datetime.now(timezone.utc)
    count = 0
    latest = None
    with available_session_frames(db, session.id, now) as frames:
        for count, frame in enumerate(frames, start=1):
            if count == 1:
                latest = frame.captured_at
    telemetry = getattr(request.app.state, "session_telemetry", None)
    receiver = ReceiverStatus()
    if session.status == "stopped":
        receiver = ReceiverStatus(receiver_state="stopped", streaming_active=False)
    elif telemetry is not None:
        receiver = telemetry.snapshot(session_id, started_at=session.started_at, now=now)
    return {**session_payload(session), **asdict(receiver), "saved_frame_count": count,
            "last_frame_at": utc(latest)}


# --- DASHBOARD & VIEWER ---
@app.get("/api/me/linked-users")
def get_linked_users(user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if account(user_id, db).role != "family_member":
        raise HTTPException(403, "Only family members can list linked camera users")
    links = db.query(models.FamilyLink).filter_by(family_user_id=user_id, status="approved").all()
    ids = [link.camera_user_id for link in links]
    users = db.query(models.User).filter(models.User.id.in_(ids), models.User.role == "camera_user").all()
    return [{"id": u.id, "display_name": u.username, "role": u.role,
             "has_active_session": db.query(models.CameraSession).filter_by(user_id=u.id, status="active").first() is not None} for u in users]

@app.get("/api/users/{user_id}/active-session")
def get_active_session(user_id: str, requester: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if not can_view(user_id, requester, db):
        raise HTTPException(403, "Camera user approval required")
    session = db.query(models.CameraSession).filter(
        models.CameraSession.user_id == user_id,
        models.CameraSession.status == "active"
    ).order_by(models.CameraSession.started_at.desc()).first()
    
    if not session:
        raise HTTPException(status_code=404, detail="No active session")
    return session_payload(session)

@app.post("/api/sessions/{session_id}/viewer-token")
def get_viewer_token(session_id: str, user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    session = viewable_session(session_id, user_id, db)
    if session.status != "active":
        raise HTTPException(409, "Session is stopped")
    require_livekit()

    # Strict cached-token revocation requires LiveKit Cloud's revocation cutoff.
    if not (urlparse(LIVEKIT_URL).hostname or "").endswith(".livekit.cloud"):
        raise HTTPException(503, "Family viewing requires LiveKit Cloud token revocation")
    identity = f"viewer_{uuid.uuid4().hex}"
    grant = models.ViewerGrant(id=uuid.uuid4().hex, session_id=session.id,
                               user_id=user_id, identity=identity)
    db.add(grant)
    token = api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET) \
        .with_identity(identity) \
        .with_ttl(timedelta(seconds=60)) \
        .with_grants(api.VideoGrants(room_join=True, room=session.livekit_room_name, can_subscribe=True, can_publish=False, can_publish_data=False)) \
        .to_jwt()
        
    db.commit()
    return {"token": token, "url": LIVEKIT_URL, "room_name": session.livekit_room_name}

def frame_path(frame, now):
    return available_frame_path(
        storage_root=FRAME_STORAGE_ROOT, storage_key=frame.image_path,
        expires_at=frame.expires_at, clock=lambda: now,
    )


@contextmanager
def available_session_frames(db, session_id, now):
    frame = models.Frame
    statement = select(
        frame.id, frame.session_id, frame.captured_at, frame.image_path,
        frame.expires_at, frame.width, frame.height,
    ).where(
        frame.session_id == session_id, frame.expires_at > now,
    ).order_by(frame.captured_at.desc().nulls_last(), frame.id.desc())
    with db.execute(statement.execution_options(yield_per=100)) as rows:
        yield (row for row in rows if frame_path(row, now) is not None)


class _OpenedFrameResponse(FileResponse):
    """Use Starlette's range handling with the same verified file throughout."""

    async def __call__(self, scope, receive, send):
        try:
            file, self.stat_result = open_private_jpeg(self.path)
        except (OSError, ValueError):
            raise HTTPException(404, "Image unavailable") from None
        with file:
            self.set_stat_headers(self.stat_result)
            self._file = AsyncFile(file)
            # Path-based sendfile would have the server reopen the path.
            extensions = dict(scope.get("extensions", {}))
            extensions.pop("http.response.pathsend", None)
            await super().__call__({**scope, "extensions": extensions}, receive, send)

    @asynccontextmanager
    async def _open_file(self):
        yield self._file


# No client frame-upload endpoint: the one production path belongs to Member 2's
# server-side LiveKit receiver. Do not silently accept manual picker uploads.
@app.get("/api/sessions/{session_id}/frames")
def get_frames(
    session_id: str, user_id: str = Depends(auth.get_current_user),
    db: Session = Depends(get_db), include_highlights: bool = False,
):
    viewable_session(session_id, user_id, db)
    now = datetime.now(timezone.utc)
    with available_session_frames(db, session_id, now) as frames:
        recent = list(islice(frames, 100))
    payload = [{
        "id": f.id, "session_id": f.session_id, "captured_at": utc(f.captured_at),
        "image_url": f"/api/frames/{f.id}/image",
        "width": f.width, "height": f.height,
    } for f in recent]
    if include_highlights and recent:
        ids = [frame.id for frame in recent]
        metadata = {frame_id: (None, []) for frame_id in ids}
        for frame_id, ocr in db.execute(
            select(models.Frame.id, models.Frame.ocr_text).where(models.Frame.id.in_(ids))
        ):
            metadata[frame_id] = (ocr, [])
        objects = models.FrameObject
        for frame_id, label in db.execute(
            select(objects.frame_id, objects.label).where(objects.frame_id.in_(ids))
            .order_by(objects.confidence.desc(), objects.detection_index)
        ):
            labels = metadata[frame_id][1]
            if label not in labels:
                labels.append(label)
        highlights = group_highlights(recent, lambda frame: frame_path(frame, now), metadata)
        for frame in payload:
            ocr, labels = metadata[frame["id"]]
            frame.update(
                highlight_id=highlights[frame["id"]],
                ocr_snippet=ocr[:240] if ocr else None,
                object_labels=labels[:8],
            )
    if include_highlights:
        return JSONResponse({"frames": payload}, headers={"Cache-Control": "private, no-store"})
    return {"frames": payload}


_FRAME_SEARCH_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
    r"(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class _FrameSearchQuery(BaseModel):
    start_at: datetime | None = None
    end_at: datetime | None = None
    ocr_query: str | None = None
    object_label: str | None = None
    limit: int = Field(default=50, ge=1, le=MAX_SEARCH_RESULTS)

    @field_validator("start_at", "end_at", mode="before")
    @classmethod
    def parse_timestamp(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or not _FRAME_SEARCH_TIMESTAMP.fullmatch(value):
            raise ValueError("Expected an RFC 3339 timestamp with an explicit timezone")
        try:
            return datetime.fromisoformat(value.upper()).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            raise ValueError("Invalid RFC 3339 timestamp") from None

    @field_validator("ocr_query", "object_label")
    @classmethod
    def trim_query(cls, value):
        if value is None:
            return None
        value = value.strip()
        if not value or "\0" in value:
            raise ValueError("Expected nonempty text without NUL characters")
        return value

    @field_validator("limit", mode="before")
    @classmethod
    def validate_integer(cls, value):
        if isinstance(value, str) and not re.fullmatch(r"[0-9]+", value):
            raise ValueError("Expected a whole number")
        return value

    @model_validator(mode="after")
    def check_date_range(self):
        if self.start_at is not None and self.end_at is not None and self.start_at > self.end_at:
            raise ValueError("start_at must be on or before end_at")
        return self


class _FrameSearchResponse(BaseModel):
    frames: list[AuthorizedFrameSearchResult]


class _PrivateFrameSearchRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def add_private_cache_header(request: Request):
            try:
                response = await handler(request)
            except StarletteHTTPException as exc:
                response = await http_exception_handler(request, exc)
            except RequestValidationError as exc:
                response = await request_validation_exception_handler(request, exc)
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return add_private_cache_header


def search_session_frames(
    session_id: str,
    filters: _FrameSearchQuery = Query(),
    user_id: str = Depends(auth.get_current_user),
    db: Session = Depends(get_db),
):
    requester = account(user_id, db)
    return {"frames": search_authorized_frames(
        db, requester_id=requester.id, session_id=session_id, authorize_session=viewable_session,
        **filters.model_dump(),
    )}


app.router.add_api_route(
    "/api/sessions/{session_id}/frames/search", search_session_frames, methods=["GET"],
    response_model=_FrameSearchResponse, route_class_override=_PrivateFrameSearchRoute,
)


@app.get("/api/frames/{frame_id}/image")
def frame_image(frame_id: str, user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    frame = db.query(models.Frame).filter(models.Frame.id == frame_id).first()
    if frame is None:
        raise HTTPException(404, "Frame not found")
    viewable_session(frame.session_id, user_id, db)
    path = frame_path(frame, datetime.now(timezone.utc))
    if path is None:
        raise HTTPException(404, "Image unavailable")
    return _OpenedFrameResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})

@app.get("/api/me")
def me(user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    user = account(user_id, db)
    return {"user_id": user.id, "username": user.username, "role": user.role}


class LinkRequest(BaseModel):
    camera_username: str


@app.post("/api/family-links")
def request_link(body: LinkRequest, user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    return _request_link(body.camera_username, account(user_id, db), db)


@app.post("/api/family/setup/pair")
def pair_family_account(
    camera_username: str = Form(), form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    return _request_link(camera_username, _authenticate(form_data, db), db)


def _request_link(camera_username: str, family_user: models.User, db: Session):
    if family_user.role != "family_member":
        raise HTTPException(403, "Family account required")
    camera = db.query(models.User).filter_by(username=camera_username.strip(), role="camera_user").first()
    if camera is None:
        raise HTTPException(404, "Camera account not found")
    link = db.query(models.FamilyLink).filter_by(camera_user_id=camera.id, family_user_id=family_user.id).first()
    if link is None:
        link = models.FamilyLink(id=uuid.uuid4().hex, camera_user_id=camera.id, family_user_id=family_user.id, status="pending")
        db.add(link)
    # Revoked consent cannot be re-enabled by the requester. Owner can approve again.
    db.commit()
    return link_payload(link, db)


def link_payload(link, db):
    return {"id": link.id, "camera_username": db.get(models.User, link.camera_user_id).username,
            "family_username": db.get(models.User, link.family_user_id).username, "status": link.status}


@app.get("/api/family-links")
def list_links(user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    account(user_id, db)
    links = db.query(models.FamilyLink).filter((models.FamilyLink.camera_user_id == user_id) | (models.FamilyLink.family_user_id == user_id)).all()
    return [link_payload(link, db) for link in links]


@app.post("/api/family-links/{link_id}/{action}")
async def change_link(link_id: str, action: str, user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    link = db.query(models.FamilyLink).filter_by(id=link_id).with_for_update().first()
    if link is None or link.camera_user_id != user_id:
        raise HTTPException(404, "Link not found")
    if action not in ("approve", "revoke"):
        raise HTTPException(404, "Unknown action")
    link.status = "approved" if action == "approve" else "revoked"
    link.updated_at = datetime.utcnow()
    db.commit()
    if action == "revoke":
        # Remove every issued identity for this family account, including retries.
        sessions = db.query(models.CameraSession).filter_by(user_id=user_id).all()
        for session in sessions:
            await disconnect_viewers(session, db, user_filter=link.family_user_id)
    return link_payload(link, db)

@app.post("/api/logout")
async def logout(user_id: str = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    account(user_id, db)
    sessions = db.query(models.CameraSession).join(models.ViewerGrant).filter(models.ViewerGrant.user_id == user_id).distinct().all()
    for session in sessions:
        await disconnect_viewers(session, db, user_filter=user_id)
    return {"status": "logged_out"}

# AI Assistant routes - Member 3

def create_ai_db_session():
    """Create a database session when an AI request needs one."""
    return database.SessionLocal()
app.include_router(
    create_ai_router(
        authorize_session=viewable_session,
        session_factory=create_ai_db_session,
        storage_root=FRAME_STORAGE_ROOT,
    )
)
app.include_router(
    create_voice_router(
        authorize_session=viewable_session,
        session_factory=create_ai_db_session,
        storage_root=FRAME_STORAGE_ROOT,
    )
)
