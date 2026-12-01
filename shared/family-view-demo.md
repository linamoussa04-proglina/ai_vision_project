See [app-improvements.md](app-improvements.md) for the latest app behavior,
registration, persistence, verification, and voice question integration. The setup and
consent details below remain relevant; use Settings and account on the direct
camera screen to find Family sharing and Sign out.

# Camera-to-family viewing demo

## Local setup (PowerShell)

Run from the repository root. The commands use a local SQLite database.
Production can use a separately provisioned PostgreSQL database.

Set the required [camera worker settings](../README.md#camera-worker) in
`backend/.env` or the process environment before starting the API. Run a single
API replica with one Uvicorn worker.

```powershell
cd backend
python -m pip install -r requirements.txt
$env:DATABASE_URL = 'sqlite:///./demo.db'
$env:JWT_SECRET_KEY = python -c "import secrets; print(secrets.token_urlsafe(48))"
$env:LIVEKIT_URL = Read-Host 'LiveKit Cloud project URL (wss://...livekit.cloud)'
$env:LIVEKIT_API_KEY = Read-Host 'LiveKit Cloud API key'
$secretInput = Read-Host 'LiveKit Cloud API secret' -AsSecureString
$env:LIVEKIT_API_SECRET = [System.Net.NetworkCredential]::new('', $secretInput).Password
$env:DASHBOARD_ORIGINS = 'http://localhost:5173'
python migrate.py
python seed_demo.py
python -m uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
```

The seed command asks for a camera username/password and a different family
username/password using hidden password entry. It refuses to change existing accounts.
Alternatively provide DEMO_CAMERA_USERNAME, DEMO_CAMERA_PASSWORD,
DEMO_FAMILY_USERNAME and DEMO_FAMILY_PASSWORD in the environment; do not commit them.
It assigns roles server-side and creates NO approved links. JWT_SECRET_KEY must be
at least 32 characters and must stay stable across backend restarts for existing
access tokens to remain valid. Backend configuration automatically loads backend/.env; process environment
values take precedence. PostgreSQL row locking protects consent and token
issuance. Capture still requires a single API process.

`migrate.py` records each applied revision and is safe to rerun. See the
[backend setup guide](../README.md#backend-setup) for the current migration list.

In another terminal, from `web_dashboard`:

```powershell
$env:VITE_USE_MOCK = 'false'
$env:VITE_API_BASE_URL = 'http://localhost:8000'
npm run dev -- --host localhost --port 5173
```

Vite process environment overrides the existing mock .env.local setting. No LiveKit
secret or database value belongs in VITE_* or Dart defines. The React auth token is
kept in sessionStorage and validated after reload; expiry returns to sign-in.

In another terminal, from `mobile_app`, for an Android emulator:

```powershell
flutter run --dart-define=USE_MOCK=false --dart-define=API_BASE_URL=http://10.0.2.2:8000
```

Use the debug build for local HTTP; release builds and physical deployments should
use an HTTPS backend reachable by the phone. A physical phone cannot use the emulator's
10.0.2.2 address. Allow the backend port through local firewall only as needed.
Both phone and browser need internet connectivity to the same LiveKit Cloud project.

## Manual demo

1. In Flutter, sign in with the seeded camera account. Choose Camera user when registering. Public registration now
   accepts camera_user or family_member and never creates approved links.
2. Open http://localhost:5173 and sign in with the seeded family account. Before
   approval there are no linked camera users or viewer tokens.
3. Enter the camera username under Family sharing and click Request access.
4. On Flutter home, open Family sharing, Refresh requests, then Approve sharing.
   Approval is the explicit camera-user consent for this family account. It remains
   in effect for subsequent sessions until revoked; sharing is initially off.
5. Return home and Start camera session. Grant camera permission. The app obtains
   its own session-scoped token and publishes the rear camera at at most 10 FPS,
   with microphone publishing disabled. Spoken questions remain a separate flow.
6. On the family dashboard click Refresh links and sessions, select the approved
   camera user, and wait for Connecting ? Waiting for camera ? LIVE. LIVE requires
   a subscribed video track, not just a room connection. If approval preceded
   session creation, polling discovers the new session automatically.
7. While streaming, tap the people icon in Flutter, then Revoke / retry for the
   family link. The backend denies new access immediately and removes every issued
   viewer identity for that account from LiveKit. The dashboard clears video on its
   next authorization check (within the polling interval). The publisher can continue.
8. Approve again if desired; on the dashboard Refresh links and sessions. Then use
   Stop camera and end session in Flutter. The backend removes viewers and publisher;
   future tokens for the stopped session are rejected. Repeated Stop is safe.
9. Sign out of the dashboard: its room unmounts immediately; the server also removes
   that user's issued viewer identities. A failed server removal is reported rather
   than presented as confirmed. Backend JWTs remain valid until their one-hour expiry;
   logout clears the client token and disconnects viewing, it is not global JWT revocation.
10. Test invalid passwords, expired JWTs, pending/revoked/unrelated accounts, switching
    camera users, interrupted connections, back gestures, backgrounding and stopping
    during connection on actual devices. Mock mode is visibly separate and cannot
    validate any of these LiveKit transport behaviors.

## Revocation constraints

The strict family-view path requires LiveKit Cloud. Self-hosted endpoints are rejected
for viewer-token issuance because participant removal there does not revoke cached
join tokens. On Cloud, RemoveParticipant uses an explicit revoke_token_ts cutoff,
including for issued tokens that have never connected. Viewer tokens have a 60-second
TTL, publisher tokens five minutes; Cloud refreshed tokens also respect the revocation
cutoff. API failures return 503 after persistent consent/session denial; use Revoke /
retry or Stop again to retry the server disconnect. Do not call a failed action a
confirmed remote disconnect. A server outage cannot guarantee immediate removal.

References: https://docs.livekit.io/frontends/reference/tokens-grants/ and
https://docs.livekit.io/reference/other/roomservice-api/ .

## Receiver and historical demo checks

Family video subscribes directly to LiveKit. The API-managed receiver saves
private JPEGs for the timeline, search, and AI evidence. Session status shows
recent camera receipt, receiver state, and available saved frames.
See the [current capture contract](api-contracts.md#current-capture-and-ai-pipeline).

For the original family-view change, nine isolated backend ASGI/SQLite tests passed (real password
hashing/JWT verification, consent, roles, permissions, migration repeatability,
LiveKit removal calls/cutoffs, stop/retry and media authorization). LiveKit server
calls are mocked, so those tests do not prove remote removal or token rejection.
Flutter widget test and pure-Dart session/mock checks passed. React TypeScript/Vite
build passed with a bundle-size advisory. Flutter analysis has only the pre-existing
print notice in the unused livekit_service.dart. Those historical checks used
mocked LiveKit and did not exercise a live camera or frame persistence.

Files changed for this flow: backend/{auth,database,models,main,migrate,seed_demo}.py,
backend/requirements.txt, backend/tests/test_streaming_contract.py;
web_dashboard/src/{App.tsx,api/client.ts,pages/FamilyDashboard.tsx,components/LiveKitVideo.tsx};
mobile_app/lib/{main.dart,api/api_client.dart,screens/login_screen.dart,
screens/home_screen.dart,screens/family_sharing_screen.dart,screens/live_camera_screen.dart};
mobile_app/test/widget_test.dart; README.md, shared/api-contracts.md and this guide.
