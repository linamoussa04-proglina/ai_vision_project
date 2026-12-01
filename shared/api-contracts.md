# Current authentication and app updates

See [app-improvements.md](app-improvements.md) for the current registration,
secure session restoration and direct camera controls. See [AI question endpoints](#ai-question-endpoints)
for the current voice and text contracts.
`POST /api/register` creates camera accounts and `POST /api/family/register`
creates family accounts. Both accept JSON `username` and `password`. The server
assigns the role and rejects extra fields. Passwords use bcrypt.
`POST /api/mobile/login` accepts camera credentials, and
`POST /api/dashboard/login` accepts family credentials. The dashboard sends
authenticated `POST /api/family-links` requests with JSON `camera_username`
and polls `GET /api/family-links` for updates. The mobile camera owner uses
that list to review requests and calls `POST /api/family-links/{id}/approve` or
`POST /api/family-links/{id}/revoke`. Viewing requires approval.

`POST /api/family/setup/pair` remains a compatibility endpoint. It accepts
form fields `username`, `password`, and `camera_username` and returns the
same consent request without issuing a session token. The current mobile app
has no request-access screen.

## AI question endpoints

All AI question requests require the existing Bearer token. Camera owners and
family members with current approval may ask about a session. Polling requires
both ownership of the question and current access to the session.

| Endpoint | Request | Successful response |
| --- | --- | --- |
| `POST /api/sessions/{session_id}/questions/audio` | Multipart `audio` with AAC in an M4A container, optional `language` | `202` and the question object with `status: "pending"` |
| `GET /api/questions/{question_id}` | Bearer token | `200` with `{"question": {...}, "answer": {...}}` |
| `GET /api/sessions/{session_id}/questions` | Bearer token and current session access | `200` with `{"questions": [{"question": {...}, "answer": {...}}]}`. The family dashboard uses this route |
| `POST /api/ask-text` | JSON `session_id`, `question_text`, optional `language` | `200` with saved `question` and `answer` objects. The Flutter text client uses this route |
| `POST /api/sessions/{session_id}/questions/text` | JSON `question`, optional `language` | `200` with `{"question": "...", "answer": "..."}`. This route does not save the result |

AI questions and answers support English (`en`) and French (`fr`). The default
`auto` option selects French when detected in the typed question or transcript
and defaults to English otherwise. Arabic AI questions and answers are unsupported.
Audio uploads allow up to 5,000,000 bytes. Flutter's generic multipart file MIME
type is accepted after the M4A container check. Text questions allow up to 500 characters.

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

See [family-view-demo.md](family-view-demo.md) for setup and the consent demo.

# Streaming and raw-frame integration

## Current capture and AI pipeline

FastAPI's lifespan starts the camera frame service and waits for it to drain
on shutdown. The supervisor polls for eligible active sessions on startup and
throughout operation, with at most one receiver per session in the process.
The receiver joins the stored room with a server-side subscribe token and
accepts only the camera owner's camera track. It samples at most once per
second, applies quality and duplicate checks, and blurs detected faces before
saving. Direct LiveKit viewing and previously saved JPEGs may still show faces.

The worker calls `save_raw_frame` with the session ID, UTC capture time, JPEG,
dimensions, and configured storage and retention. Storage validates the frame
and active session, atomically renames the JPEG to a private opaque key, then
commits the metadata. It attempts to remove the JPEG if the metadata write
fails before commit and retains it if the commit outcome is uncertain.
Retention cleanup runs in bounded batches. Migrations add dimensions, expiry,
the session/capture index, OCR and object detections, and saved AI questions.

Optional OCR and YOLO enrichment run on saved frames with local models.
Authorized frame search and AI evidence selection use available JPEGs and their
metadata. The mounted AI and voice routers use Gemini for visual answers and
speech transcription. See [AI Assistant setup](../backend/AI_ASSISTANT.md).

## Implemented HTTP contracts

All `/api/` routes below require the existing Bearer login token. IDs alone
grant no access.
The family-only linked-users route returns approved camera users.
See [family-view-demo.md](family-view-demo.md)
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
Flutter verifies room_name before connecting and uploads spoken questions to the API.
POST /api/sessions/{id}/viewer-token checks approved consent and active session, then
returns the same shape with subscribe-only grants and a 60-second TTL (LiveKit Cloud required).
Grants/TTL reference: https://docs.livekit.io/reference/python/livekit/api/access_token.html

POST /api/sessions/{id}/stop is idempotent and returns the full stopped session.
It preserves the first ended_at timestamp. Flutter retries this on user request if
network failure prevents confirmation; it always attempts local teardown first.

`GET /api/sessions/{id}/status` returns the full database session and the following
fields. An `active` session is open and may be waiting for video or past its
capture time limit.

| Field | Meaning |
| --- | --- |
| `streaming_active` | `true` after a recent frame from the expected owner's camera reaches the receiver. `false` when the receiver confirms no camera track, observes track loss while in the room, or the session is stopped. `null` when the receiver cannot confirm camera activity, including during connection, failures, and capture expiry. Receipt telemetry becomes stale after ten seconds without another sampled frame. |
| `receiver_state` | `waiting` while connecting or awaiting camera frames, `receiving` while frame receipt is fresh, `disconnected` after track or room loss, `error` if the receiver failed, `stopped` when the session or receiver stops, `expired` at the capture time limit, or `unavailable` when telemetry is missing or stale. |
| `last_received_at` | UTC receipt time of the last sampled camera frame in the current receiver attempt, including frames rejected for storage. May be present after receipt telemetry goes stale. |
| `last_frame_rejection` | Latest skipped-sample reason since the last successful save in this attempt, or `null`. Safe codes are `blurry`, `near_duplicate`, `invalid_image`, and `redaction_failed`. |
| `saved_frame_count`, `last_frame_at` | Count and latest UTC capture time of committed, unexpired frames with available private JPEGs. Receiving or queuing a frame does not increment the count. |

The dashboard polls every three seconds and shows camera receipt and saved
frames separately. Per-session receiver telemetry is in memory and resets on
retry or API restart. The public `GET /health` endpoint reports API-managed
worker task liveness and returns HTTP 503 when the task is unavailable.

GET /api/sessions/{id}/frames returns {"frames":[...]} (latest 100, newest first).
The dashboard can set `include_highlights=true` to also receive each frame's
`highlight_id` (the representative frame ID), `ocr_snippet`, and `object_labels`.
Each frame: id, session_id, captured_at UTC, image_url, width, height. Dimensions
come from saved metadata and may be null on legacy rows with a valid expiry and
storage key. `GET /api/sessions/{id}/frames/search` searches available frames by
time range, OCR text, or object label.
GET /api/frames/{id}/image authenticates the owner or approved family viewer and serves a private JPEG only
inside `FRAME_STORAGE_ROOT`. Expired frames, unknown expiry, and missing or
invalid files are unavailable. React fetches with the same Bearer token and uses
a revoked-on-unmount blob URL. There is no public media mount or client upload route.

## Historical design targets and open deployment work

The original streaming handoff proposed 10 FPS camera publication, one sampled
JPEG per second, 24-hour retention, and a one-hour capture limit. Flutter caps
publication at 10 FPS and the receiver uses a fixed one-second sampling interval.
Retention and maximum capture age are required settings. The proposed
`FRAME_SAMPLE_INTERVAL_SECONDS`, `FRAME_MAX_SESSION_BYTES`, and
`FRAME_MAX_JPEG_BYTES` environment variables are not implemented. Storage
validates JPEG decoding and checks that the dimensions match the metadata.

Global and per-session disk quotas, storage-exhaustion reporting, automated
orphan removal, and publisher-disconnect webhook or lease recovery for abrupt
exits remain deployment work. The orphan detector only reports candidates.

Session stop persists the stopped state and attempts to remove the publisher
and issued viewer identities through LiveKit. The supervisor stops the receiver
on reconciliation. Consent withdrawal persists denial and revokes the family's
issued viewer identities through LiveKit Cloud. Failed remote disconnects are
reported and may be retried.

## Setup and verification

Apply the migrations and start Uvicorn with one worker and one API replica.
Configure server-side LiveKit credentials, a private `FRAME_STORAGE_ROOT`,
database and JWT settings, and the capture/cleanup settings in the
[backend setup guide](../README.md#backend-setup). Set `GEMINI_API_KEY` for AI questions.
Run Flutter with `--dart-define=USE_MOCK=false --dart-define=API_BASE_URL=<backend URL>`.
`USE_MOCK=true` simulates session controls without opening the camera or connecting
to LiveKit. Camera denial is explicit. The screen stops on application pause.
Use a device to validate camera permissions,
reconnection, back gesture, backgrounding and repeated stop while connecting.
React uses `VITE_USE_MOCK=false` and `VITE_API_BASE_URL=<backend URL>`.
The dashboard stores the login token in sessionStorage and clears it on
unauthorized responses or logout. See [demo accounts](family-view-demo.md).
Use HTTPS on devices/deployment. Android default release configuration blocks HTTP;
use HTTPS or an explicitly scoped development network-security configuration.

Live acceptance still needs to verify camera-only publication, sampling at
most once per second, JPEG and metadata persistence, rollback and retention
under disk or database errors, and denial of unauthorized media and session
requests. Device tests should also exercise stop, back navigation,
backgrounding, and recovery after network loss. See the
[offline checks](../README.md#offline-backend-verification).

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
