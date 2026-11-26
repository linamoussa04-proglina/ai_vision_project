# AI Vision Assistant

Flutter camera app, React family dashboard, and FastAPI API. Family viewing always
requires a request and explicit camera-user approval. LiveKit credentials stay on
the server. See [the API contracts](shared/api-contracts.md) and
[the implementation and verification guide](shared/app-improvements.md).
See [AI Assistant setup and verification](backend/AI_ASSISTANT.md) for voice and text questions.

## Run locally (PowerShell)

### Backend setup

Use Python 3.12. From the repository root, create a virtual environment and
install the backend dependencies.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
```

Copy `backend/.env.exemple` to `backend/.env` for a new setup and fill in your
local values. The API and worker load this file automatically. Process
environment variables take precedence. Keep the filled-in file private.

- **Database.** Set `DATABASE_URL` to the same database for migrations, the API,
  and the worker. For PostgreSQL, use
  `postgresql+psycopg2://USER:PASSWORD@HOST:5432/DB_NAME` with your own values.
  For a local SQLite demo, use a file-backed URL such as
  `sqlite:///<absolute-file-path>` with forward slashes. An absolute path keeps
  both processes on the same database when they start in different directories.
- **API.** Set a stable `JWT_SECRET_KEY` of at least 32 characters and configure
  `DASHBOARD_ORIGINS` for the dashboard. Its local default is
  `http://localhost:5173`.
- **LiveKit.** Set `LIVEKIT_URL` to your project's `wss://` or `ws://` endpoint,
  and provide the matching server-side `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET`.
  The worker uses them to sign receiver tokens. Family viewing needs LiveKit
  Cloud for token revocation.
- **Private JPEG storage.** Set `FRAME_STORAGE_ROOT` to the same existing,
  absolute private directory for the API and worker. Keep it outside the
  dashboard, mobile app, and any public or static directory. It is required by
  the worker. The API alone falls back to `stored_frames` relative to its
  working directory.

From the repository root, change to `backend/`, apply the migrations, and
start the API.

```powershell
cd backend
..\.venv\Scripts\python.exe migrate.py
..\.venv\Scripts\python.exe -m uvicorn main:app --host 0.0.0.0 --port 8000
```

The migration command records applied revisions and can be rerun. It applies
`001_existing_baseline` for users, sessions, and frames, `002_family_consent`
for links and viewer grants, `003_frame_metadata` for dimensions, expiry, and
the session/capture index, `004_frame_text` for OCR detections, and
`005_frame_objects` for object detections, and `006_ai_questions` for saved
questions and answers.
`python seed_demo.py` remains optional for new demo accounts and refuses to
replace existing accounts.

### Camera worker

Start the worker in a separate terminal from the repository root. It subscribes
to camera tracks in eligible active sessions, selects informative frames, saves
private JPEGs and frame metadata, and runs retention cleanup. The API provides
authenticated frame search and protected JPEG retrieval.

Before encoding a saved JPEG, the worker runs the bundled
[OpenCV Zoo YuNet detector](https://github.com/opencv/opencv_zoo/tree/47534e27c9851bb1128ccc0102f1145e27f23f98/models/face_detection_yunet)
locally and blurs detected faces. A redaction error skips that frame. OCR,
YOLO, dashboard images, and AI evidence all read the resulting JPEG. This
applies to new saved frames. Previously saved JPEGs and the direct LiveKit
stream can still show faces. The detector can miss faces.

```powershell
.\.venv\Scripts\python.exe -m backend.run_frame_worker
```

| Setting | Required value or default |
| --- | --- |
| `FRAME_RETENTION_HOURS` | Required, positive hours before a frame expires |
| `FRAME_MAX_SESSION_SECONDS` | Required, positive maximum session age for capture |
| `FRAME_POLL_INTERVAL_SECONDS` | Required, positive session polling interval |
| `LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS` | Required, token lifetime from 1 to 300 seconds |
| `FRAME_CLEANUP_INTERVAL_SECONDS` | Required, positive cleanup interval within the configured maximum |
| `FRAME_CLEANUP_BATCH_SIZE` | Required, positive integer frame limit per cleanup batch |
| `FRAME_MAX_CLEANUP_INTERVAL_SECONDS` | Required, upper bound on the cleanup interval |
| `FRAME_MAX_CLEANUP_BATCH_SIZE` | Required, positive integer upper bound on cleanup batch size |
| `FRAME_MIN_SHARPNESS` | Defaults to `100` |
| `FRAME_DUPLICATE_THRESHOLD` | Defaults to `0.95` |

Required worker settings have no built-in defaults. Background enrichment is
off by default, and OCR and YOLO can be enabled independently.

| Setting | Required value or default |
| --- | --- |
| `FRAME_OCR_ENABLED` | Defaults to `false` |
| `FRAME_OCR_MODEL_DIR` | Required with OCR enabled. Existing absolute local directory containing `craft_mlt_25k.pth` and `latin_g2.pth`. |
| `FRAME_YOLO_ENABLED` | Defaults to `false` |
| `FRAME_YOLO_CHECKPOINT` | Required with YOLO enabled. Existing absolute local path to a trusted `.pt` detection checkpoint. |

The default backend installation excludes EasyOCR, Ultralytics, Torch,
torchvision, and model weights. Real inference requires separately approved
dependencies and trusted local weights. With enrichment enabled, the worker
validates and initializes the selected models before capture. Startup uses local
assets with automatic downloads and package installation disabled.

### Dashboard and mobile app

In a second terminal:

```powershell
cd web_dashboard
$env:VITE_USE_MOCK = 'false'
$env:VITE_API_BASE_URL = 'http://localhost:8000'
npm.cmd install
npm.cmd run dev -- --host localhost --port 5173
```

In a third terminal, for an Android emulator:

```powershell
cd mobile_app
flutter pub get
flutter run --dart-define=USE_MOCK=false --dart-define=API_BASE_URL=http://192.168.10.234:8000
```

Use HTTPS for deployed builds and a backend URL reachable from physical phones.
The Android emulator's `10.0.2.2` address maps to the host. Explicit mock mode is
available for previews, but registration never pretends to create a mock account.

Create either account role on either platform. Camera accounts sign in on mobile;
family accounts use the dashboard and request access under Family sharing. On the
camera screen, open Settings and account > Family sharing to approve or revoke.

The app automatically starts the camera on entry when permission is already
granted. Otherwise use Start Live Session. Stop and microphone are on that screen.
The Settings and account menu also contains Sign out. Session tokens survive
mobile restart (secure storage) and dashboard refresh (sessionStorage). Tokens
retain the existing one-hour lifetime; this backend has no refresh tokens.

The voice UI records in place and uses the existing question API contract, but
speech recognition, language detection, question endpoints, and AI answers are
absent from this checkout. Their absence is reported as an error. See the
implementation guide. The backend's secure AI evidence reader and adapter are
available for authorized frames. A live Gemini question route still needs
integration.

## Offline backend verification

From the repository root, use the backend environment created above. The suite
uses isolated SQLite fixtures and fake external services.

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s backend/tests -v
```

Leave `RUN_REAL_MODEL_SMOKE` unset for the default run. The two optional
real-model smoke tests are skipped unless it is set to `1`. They require
separately approved dependencies and local assets.

Offline tests cover capture and frame selection, JPEG storage, enrichment with
fake inference, authenticated search and retrieval, and authorized AI evidence
handoff. Live LiveKit capture, PostgreSQL runtime behavior, and real OCR/YOLO
inference remain unverified.
