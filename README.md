# AI Vision Assistant

Flutter camera app, React family dashboard, and FastAPI API. Family viewing always
requires a request and explicit camera-user approval. LiveKit credentials stay on
the server. See [the API contracts](shared/api-contracts.md) and
[the implementation and verification guide](shared/app-improvements.md).

## Run locally (PowerShell)

From the project root, configure `backend/.env` with `DATABASE_URL`, a stable
`JWT_SECRET_KEY` of at least 32 characters, `LIVEKIT_URL`, `LIVEKIT_API_KEY`,
`LIVEKIT_API_SECRET`, and `DASHBOARD_ORIGINS=http://localhost:5173`.
The backend loads this file automatically; process environment takes precedence.
Use your existing database. For a new local demo, `sqlite:///./demo.db` works.
Family viewing needs LiveKit Cloud for token revocation.

```powershell
cd backend
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe migrate.py
.\.venv\Scripts\python.exe -m uvicorn main:app --host 0.0.0.0 --port 8000
```

If `.venv` does not exist, first run `python -m venv .venv`. Migrations are
idempotent; this update adds no schema revision and does not reseed accounts.
`python seed_demo.py` remains optional for new demo accounts and refuses to
replace existing accounts.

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
speech recognition, language detection, question endpoints, AI answers, and frame
receiver/storage are absent from this checkout. Their absence is reported as an
error; no answers or saved frames are fabricated. See the implementation guide.
