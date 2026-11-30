# Current authentication and app updates

See [app-improvements.md](app-improvements.md) for the current registration,
secure session restoration and direct camera controls. See [AI question endpoints](#ai-question-endpoints)
for the current voice and text contracts.
`POST /api/register` creates camera accounts and `POST /api/family/register`
creates family accounts. Both accept JSON `username` and `password`. The server
assigns the role and rejects extra fields. Passwords use bcrypt.
`POST /api/mobile/login` accepts camera credentials, and
`POST /api/dashboard/login` accepts family credentials. Mobile family setup
posts form fields `username`, `password`, and `camera_username` to
`POST /api/family/setup/pair`. This uses the existing consent request and
returns its status without issuing a session token. Approval is required for
viewing access.

## AI question endpoints

All AI question requests require the existing Bearer token. Camera owners and
family members with current approval may ask about a session. Polling requires
both ownership of the question and current access to the session.

| Endpoint | Request | Successful response |
| --- | --- | --- |
| `POST /api/sessions/{session_id}/questions/audio` | Multipart `audio` with AAC in an M4A container, optional `language` | `202` and the question object with `status: "pending"` |
| `GET /api/questions/{question_id}` | Bearer token | `200` with `{"question": {...}, "answer": {...}}` |
| `GET /api/sessions/{session_id}/questions` | Bearer token and current session access | `200` with `{"questions": [{"question": {...}, "answer": {...}}]}` |
| `POST /api/ask-text` | JSON `session_id`, `question_text`, optional `language` | `200` with saved `question` and `answer` objects. Flutter uses this route |
| `POST /api/sessions/{session_id}/questions/text` | JSON `question`, optional `language` | `200` with `{"question": "...", "answer": "..."}` |

The language values are `en`, `fr`, and `auto` (default). Audio uploads
accept up to 5,000,000 bytes and accept Flutter's generic multipart file MIME
after checking the M4A container. Text questions allow up to 500 characters.

- The question object contains `id`, `session_id`, `question_text`,
  `language`, `status`, `asked_at` (UTC ISO 8601), and `error_message`.
- The answer object contains `question_id`, `answer_text`, `language`,
  `status`, `is_uncertain`, `audio_url`, and `evidence`. The current
  prototype returns `audio_url: null` and `evidence: []`.
- Audio states are `pending`, `processing`, `completed`, and `failed`.
  A localized uncertainty response is `completed` with `is_uncertain: true`.
  Answer text is null while pending or when processing fails. `auto` resolves to
  `en` or `fr` after successful transcription. A failed transcription can
  leave `language: "auto"`.
- Session history returns the camera owner's 100 most recent saved questions,
  newest first. Approved family viewers lose access when approval is revoked.
- The server responds with `401` for invalid authentication, `404` for
  inaccessible sessions or questions, `413` for oversized uploads, `415`
  for unsupported media, and a sanitized `502` when text-answer generation
  fails at the provider.

# Current family login/viewing implementation

See [family-view-demo.md](family-view-demo.md) for the latest implementation and checks.
The raw receiver/storage contract below remains unchanged in ownership and scope.
The original streaming-only check record at the end is historical.

# Streaming and raw-frame integration

## Ownership and inspected sources

Member 1 owns mobile_app and web_dashboard. Member 2 owns the image pipeline,
private image storage, PostgreSQL schema/migrations and frame metadata.
Member 3 owns FastAPI, server credentials, access control and receiver deployment.
Sources: AI_Vision_Assistant_Complete_Project_Guide.docx (sections 4, 15.1-15.5),
AI_Vision_Assistant_Team_Architecture_Guide.pdf, and
Database_and_RAG_Architecture_Team_Document (1).docx. Their broader AI instructions
are project context, not authorization to implement AI in this task.
No AGENTS.md or existing shared contract was present in this checkout.

The complete guide chooses 10 FPS video, one sampled JPEG per second and proposes
24-hour image retention. Those are the handoff defaults, subject to team approval.
No receiver/image_pipeline exists in this checkout. No receiver, storage pipeline,
raw-frame migration, OCR or AI implementation was added. Family-consent migrations
are separate and documented in family-view-demo.md.

## Implemented HTTP contracts

All routes below require the existing Bearer login token. IDs alone grant no access.
Family authorization is now implemented: linked-users returns approved camera users
(and a camera owner's own account). See [family-view-demo.md](family-view-demo.md)
for login, approval, revocation, migrations and exact demo steps. The former all-users
viewer shortcut is not used. A pending or revoked request grants no access.

POST /api/sessions returns:
```json
{"id":"sess_123","user_id":"user_123","status":"active","livekit_room_name":"room_sess_123","started_at":"2026-11-02T10:00:00+00:00","ended_at":null}
```
Flutter also accepts the legacy minimal create response (id, room, status), without
inventing a start timestamp. Creating an active session does not prove video is live.

POST /api/sessions/{id}/token accepts an empty JSON object, checks ownership and
active state, and returns token, url, room_name. The token lasts five minutes and
permits only camera publishing into the stored session room (no microphone/data).
Flutter verifies room_name before connecting. Spoken-question audio remains HTTPS.
POST /api/sessions/{id}/viewer-token checks approved consent and active session, then
returns the same shape with subscribe-only grants and a 60-second TTL (LiveKit Cloud required).
Grants/TTL reference: https://docs.livekit.io/reference/python/livekit/api/access_token.html

POST /api/sessions/{id}/stop is idempotent and returns the full stopped session.
It preserves the first ended_at timestamp. Flutter retries this on user request if
network failure prevents confirmation; it always attempts local teardown first.

GET /api/sessions/{id}/status returns the full session plus:
```json
{"streaming_active":null,"receiver_state":"unavailable","saved_frame_count":0,"last_frame_at":null}
```
Current backend counts existing metadata rows and reports unavailable honestly.
It cannot attest that legacy manual-upload rows have valid files. No new frames
are written by this patch. Member 2/3 must change these fields to verified receiver
telemetry: streaming_active boolean from publisher track state, receiver_state
waiting/receiving/error/unavailable, count of committed non-expired files+rows,
and last_frame_at UTC from the last successfully committed sample. Never update
saved counters when a frame is merely received. UI polls every three seconds and
labels frames stale after ten seconds. Failed status polling must not imply live.

GET /api/sessions/{id}/frames returns {"frames":[...]} (latest 100, newest first).
The dashboard can set `include_highlights=true` to also receive each frame's
`highlight_id` (the representative frame ID), `ocr_snippet`, and `object_labels`.
Each frame: id, session_id, captured_at UTC, image_url, width, height. Dimensions
are currently null for legacy rows; Member 2 supplies actual dimensions after migration.
No fabricated quality/OCR values. Extra existing processing fields remain optional.
GET /api/frames/{id}/image authenticates the owner or approved family viewer and serves a private JPEG only
inside FRAME_STORAGE_ROOT. React fetches with the same Bearer token and uses a
revoked-on-unmount blob URL. There is no public /stored_frames mount and no POST
frames endpoint. Do not restore the picker as a production path.

## Required receiver-to-storage contract (Member 2 + Member 3)

Implement in the single existing/planned image pipeline, not another HTTP upload
path from Flutter. Backend starts exactly one receiver task per created session
(or uses an idempotent session-ID registry). Subscribe only to that session room's
owner camera track, using a backend-only subscribe token. Reconcile worker tasks
on backend restart. Cancel and await receiver tasks on stop, room exit, or expiry.
The worker decodes video and invokes this agreed raw-storage boundary:

```python
async def save_raw_frame(*, session_id: str, captured_at: datetime,
                         jpeg_bytes: bytes, width: int, height: int
                         ) -> SavedRawFrame:
    # Return only after file AND metadata commit; raise on failure.
    ...
# SavedRawFrame: id, session_id, captured_at, storage_reference,
# width, height, expires_at (UTC timestamps)
```

Validate session still active, expected publisher/room, positive dimensions,
JPEG encoding/size and UTC capture time. Session ID comes from backend task context,
not untrusted participant metadata. No OCR/AI fields required in this boundary.

Configure FRAME_SAMPLE_INTERVAL_SECONDS=1.0 (reject <1 or non-finite),
FRAME_RETENTION_HOURS=24, FRAME_MAX_SESSION_SECONDS=3600,
FRAME_MAX_SESSION_BYTES=268435456 and FRAME_MAX_JPEG_BYTES=2097152 as proposed
initial deployment defaults. These values are NOT implemented knobs in this checkout;
Member 2/3 must implement and validate them. Use monotonic sampling, a bounded
single-frame buffer, drop unsampled/stale frames, and no catch-up bursts. Stop
sampling on byte/time limits and report the reason; never queue unlimited frames.

Store files outside any public/static tree. Use generated opaque keys under
FRAME_STORAGE_ROOT (or private object storage), never caller paths. Write JPEG to
a temporary file, flush and atomically rename to a final private path, then insert
metadata and commit the transaction. On insert/commit failure roll back and delete
the new file. If commit outcome is uncertain, reconcile by unique frame ID before
deleting; do not break a successful row. A periodic reconciler removes expired
staging/unreferenced files after a grace period to cover crashes between file rename
and commit. A saved result is emitted only after both durable writes succeed.

Member 2 migration: add only width INTEGER, height INTEGER and expires_at UTC to
existing frames (image_path is the existing storage reference). Backfill or mark
legacy rows unavailable, index session_id/captured_at, and retain existing unrelated
columns. Do not use create_all as a migration. Do not store JPEG bytes in DB rows.
Cleanup must hide expired metadata immediately, delete expired files and rows with
retries, and verify both disappear. Enforce global disk quotas as well as per-session
limits; return receiver error on storage exhaustion. Test deletion and reconciliation.
The private image endpoint must enforce expires_at after that migration and resolve
opaque storage keys through Member 2's storage adapter. Restrict signed object URLs
to short TTL and never return filesystem paths as image URLs.

Session stop now removes publisher and issued viewer identities through LiveKit.
Consent withdrawal removes the family's issued identities using Cloud token revocation.
A failed remote disconnect is reported and can be retried; DB denial persists.
Publisher-disconnected webhook/lease reconciliation for process kills, lost create
responses and offline exits remains a Member 3 deployment task. Cancel receiver tasks
on stop when the receiver is integrated. No receiver/storage pipeline was added.

## Setup and verification

Backend: set LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET on server only, and
FRAME_STORAGE_ROOT to private storage (legacy relative image_path values resolve
from backend working directory). database.py now requires DATABASE_URL and auth.py requires JWT_SECRET_KEY;
run the explicit migrations before serving. No production credentials were added to either client.
Flutter: --dart-define=USE_MOCK=false --dart-define=API_BASE_URL=<backend URL>.
USE_MOCK=true simulates session controls without opening a camera/LiveKit connection;
mock session/status/frame calls do not contact the backend. Camera denial is explicit.
The screen stops on application pause; use a device to validate camera permissions,
reconnection, back gesture, backgrounding and repeated stop while connecting.
React: VITE_USE_MOCK=false and VITE_API_BASE_URL=<backend URL>. The dashboard login now calls setAccessToken(token), handles expired
tokens, and clears it on logout. See family-view-demo.md for seeded accounts. No development placeholder Bearer token is sent.
Use HTTPS on devices/deployment. Android default release configuration blocks HTTP;
use HTTPS or an explicitly scoped development network-security configuration.

Acceptance with Members 2/3: run backend and LiveKit, publish camera, verify correct
room and no microphone track, receive JPEG at <=1 Hz, check file+row+dimensions+UTC,
force disk/DB errors and verify compensation, expire/delete files, check unauthorized
media/session requests, stop/back/background during each startup stage, sever network,
and verify worker and session recovery. None of those live end-to-end checks have
been performed in this checkout.

## Historical checks for the original streaming-only change

- `python -m unittest discover -s backend/tests -v`: 4 isolated ASGI/SQLite tests
  passed. No real database or LiveKit connection used. Existing naive UTC model
  defaults emit Python deprecation notices; migrations remain Member 2-owned.
- Dart analysis of changed streaming/model/API/mock files: no issues.
- Pure Dart `--enable-asserts test/streaming_contract_check.dart`: passed legacy/full
  response parsing, UTC conversion and mock session/token/status/frame/stop checks.
- Whole-app Dart analysis still reports existing unused imports in main.dart and
  a print notice in the unused livekit_service.dart; unrelated code was preserved.
- `npm run build`: TypeScript + Vite passed; bundle-size advisory remains.
- No device camera, live backend, LiveKit transport, receiver, retention or persistence
  end-to-end test performed. Test commands do not constitute that verification.

Files changed: mobile_app/lib/api/{api_client,mock_data}.dart,
mobile_app/lib/models/camera_session.dart,
mobile_app/lib/screens/live_camera_screen.dart,
mobile_app/test/streaming_contract_check.dart,
backend/main.py, backend/tests/test_streaming_contract.py,
web_dashboard/src/api/{client,family}.ts,
web_dashboard/src/types/api.ts,
web_dashboard/src/components/{FrameTimeline,LiveKitVideo,SessionStatus}.tsx,
web_dashboard/src/pages/FamilyDashboard.tsx, README.md, shared/api-contracts.md.
