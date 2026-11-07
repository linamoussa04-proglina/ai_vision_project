# App improvements and verification

## Registration findings and fixes

The inspected snapshot did not reproduce a universal registration crash. Its
configured database already contained users and consent tables, and isolated
registration/login with the current bcrypt implementation succeeds. No existing
account or deployed database was modified to investigate this.

Concrete failures found: the dashboard had no registration form/API call; the
backend ignored role and always created camera accounts, so a family signup could
not produce a usable family account; mobile registration sent untrimmed usernames
although login trimmed them; both clients defaulted to mock mode and mobile mock
registration reported success without creating an account. Mobile had no inline
registration rules and rendered raw FastAPI validation data as an opaque error.

Both forms now POST JSON to `/api/register` with `username`, `password`, and `role`.
The backend trims usernames and accepts only `camera_user` or `family_member`.
Omitting role still creates a camera user for existing integrations. Other role
values receive 422. Username: 1-80 ASCII letters, digits, underscores, dots or
hyphens, case-sensitive as before. Password: at least 8 Unicode code points and
at most 72 UTF-8 bytes, without trimming. Both clients apply these rules and show
server validation errors accessibly. Bcrypt hashing and existing login hashes are
preserved. The unique username constraint and an IntegrityError rollback protect
concurrent duplicate requests; account IDs now use full UUIDs. Registration creates
no family links, grants, sessions, or viewing consent. Existing/demo accounts are
never overwritten. Reusing an existing name produces a clear error.

## Session persistence

Mobile stores only the access token in flutter_secure_storage (Android encrypted
preferences backed by platform secure storage; Keychain on iOS). Android backup
is disabled to prevent encrypted preferences being restored without their keys.
On launch `/api/me` validates the saved token and camera role before opening the
camera screen. Connectivity failures offer Retry. Expired/invalid tokens are
removed and sign-in displays an explanation. Sign out performs local camera
teardown, attempts backend stop/logout, and clears saved credentials even if the
server cannot confirm disconnection. No password is saved.

Dashboard retains its bearer token in sessionStorage, scoped to the browser tab,
and validates it with `/api/me` after reload. Unauthorized responses clear it.
Closing the tab ends that persistence. Logout clears client state immediately and
attempts the existing viewer-disconnect API.

This backend has access tokens only, with the existing one-hour expiry. There is
no refresh-token API, so this update does not invent one or extend token lifetime.
Users sign in again on expiry. Server logout still is not global JWT revocation.

## Mobile and visual behavior

Both interfaces use teal #08776F, pale #F3F6F6 surfaces, dark readable text, system
sans-serif typography, outlined camera/microphone controls, 8px button corners,
and consistent spacing. Mobile primary controls have a minimum height of 64px;
the dashboard remains responsive with at least 48px controls. Existing Material
and dashboard CSS are used; no UI library was added.

Login and valid restore open the camera screen directly. Already-granted camera
permission triggers automatic start. First-time users see Start Live Session.
Start/resume looks up the user's existing active session before creating another.
Stop, retry, and microphone live on the same screen. Starting can be cancelled.
Camera capture and backend teardown still run on pause/disposal. Foregrounding a
paused screen leaves an obvious Start button; it does not start a background
service. Family sharing and Sign out are in Settings and account. Family consent,
revocation, publisher/viewer token restrictions, private media, and camera-only
LiveKit publication are preserved.

Status/errors use live-region semantics, text labels, and standard focusable
Material controls. The scrollable layout supports enlarged text. Microphone tap
starts recording immediately (after required OS permission); a second tap stops
and submits. At 15 seconds it automatically stops/submits. Processing prevents
repeat submissions. Stopping/disposal stops recording/playback and discards
unfinished temporary audio. Completed uploads remove their temporary audio.

## Missing voice backend (confirmed by project owner)

The recording UI calls the existing client contract:

- POST `/api/sessions/{session_id}/questions/audio`, multipart `audio` M4A and
  `language=auto`; expected response contains `id` or `question_id`.
- GET `/api/questions/{id}` returns `question` (with status) and, when complete,
  `answer` compatible with mobile_app/lib/models/answer.dart.
- Terminal states are completed, insufficient_evidence, and failed. The screen
  announces the answer and automatically plays an audio URL if provided.

These endpoints, STT, automatic language detection, retrieval and answer generation
DO NOT exist in backend/main.py. The owner confirmed there is no other service.
The UI reports this dependency clearly when the server returns 404; no success,
transcript, evidence, or answer is mocked. `language=auto` is the intended detection
contract for the future service, not a claim that this server implements detection.
There is no language selection, text entry, or microphone page in the main flow.
The older AskQuestionScreen is retained for source compatibility but is not linked
from the camera experience. Implementing the AI pipeline requires a separately
configured real provider and evidence receiver; no provider keys were introduced.

## Files changed

- backend/main.py; backend/tests/test_streaming_contract.py.
- mobile_app/pubspec.yaml and pubspec.lock; lib/main.dart;
  lib/config/app_config.dart; lib/api/api_client.dart;
  lib/screens/login_screen.dart, home_screen.dart, live_camera_screen.dart;
  android/app/src/main/AndroidManifest.xml; test/widget_test.dart.
- Flutter regenerates platform plugin registration/CMake files for secure storage
  in linux/flutter, macos/Flutter, and windows/flutter during pub get.
- web_dashboard/src/App.tsx, api/client.ts, styles/dashboard.css.
- README.md; shared/api-contracts.md, family-view-demo.md, app-improvements.md.

No database schema migration is needed for this update. Existing versioned
migrations must already have been applied; `backend/migrate.py` remains idempotent.
No secret values were copied into either client.

## Checks

- Backend: `.venv/Scripts/python.exe -m unittest discover -s tests -q`: all 10
  isolated ASGI/SQLite tests pass. They cover bcrypt/JWT/login, both signup roles,
  validation, duplicate prevention, consent and revocation, tokens, stop/retry,
  private media, and migrations. LiveKit server calls are stubbed in these tests.
- Dashboard: `npm.cmd run build`: TypeScript/Vite passes. Existing large-bundle
  advisory remains.
- Mobile: `flutter test`: all 6 tests pass (signed-out startup, registration
  validation, secure token clearing, password visibility, large-text layout, and
  accessibility guidelines). Dart analysis has no compile errors;
  the unused legacy LiveKit service's print lint remains.

These checks do not prove real camera/LiveKit transport, TalkBack on a device,
backgrounding, or AI responses. Device acceptance: sign up each role, reject
invalid/duplicate signup, restart a signed-in app, refresh the dashboard, expire a
token, sign out and reopen, deny/grant camera and microphone permission, exercise
large-text/TalkBack controls, start/cancel/stop/restart, pause/resume, request and
approve family access, revoke while watching, and verify missing voice service
errors are announced. See README.md for exact run commands.

## Mobile design refinement (November 7, 2026)

Refined the mobile theme, login/register page, camera presentation, and family
sharing layout. Authentication now has a bounded, scrollable form card, clear
headings, spaced fields, field-specific registration guidance, and explicit
Show/Hide password labels. Autofill, next/done keyboard actions, reading-order
focus traversal, and persistent labeled submit controls support assistive use.
Errors and loading feedback retain live-region semantics. Account role, username
and password validation, API calls, and session navigation are unchanged.

The camera screen puts status and large primary actions before the preview; the
microphone uses an outlined secondary button. Family sharing actions wrap instead
of overflowing a row. Shared high-contrast teal styling, input focus borders,
minimum touch targets, and readable typography apply across the app. No backend,
LiveKit, permission, session lifecycle, or family consent logic was changed.

Layout verification includes a 320px viewport with 200% text scaling, password
visibility labels, Android touch target sizes, labeled controls, text contrast,
and the existing registration/session regression tests. All 6 mobile tests pass.
Real-device TalkBack and switch navigation still need manual verification.
