# AI Assistant

FastAPI authenticates the user with the project JWT and verifies camera session
access. For a voice question, the API saves a pending question in SQLAlchemy.
Gemini transcribes the uploaded M4A, the backend resolves the answer language,
and Member 2's authorized search and private evidence reader supply recent
JPEGs. Gemini 3.5 Flash-Lite receives the question and up to three JPEGs
(5,000,000 bytes total). The API saves the transcript, language, answer, and
terminal status. Both text routes use the same evidence path without
transcription. `POST /api/ask-text` saves the result for history.

## Local setup

Follow the [project setup](../README.md#backend-setup). Set `DATABASE_URL`,
`JWT_SECRET_KEY`, and `GEMINI_API_KEY` in `backend/.env` or the process
environment. The standalone desktop demos also accept the existing
`backend/ai_assistant/.env`; the API checks that location after
`backend/.env`. Share only the empty environment templates. API startup also
requires LiveKit credentials, an absolute `FRAME_STORAGE_ROOT`, and the other
settings for its [camera worker](../README.md#camera-worker). Run one Uvicorn
worker and one API replica.

Run from the repository root in PowerShell:

```powershell
\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
Push-Location backend
..\.venv\Scripts\python.exe migrate.py
..\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1
Pop-Location
```

Revision `006_ai_questions` creates the question table when needed and
preserves existing rows from earlier local setups. The API contract covers
status polling and both text endpoints. [AI question endpoints](../shared/api-contracts.md#ai-question-endpoints)

## Test and demonstrate

Run from the repository root using the backend environment:

```powershell
\.venv\Scripts\python.exe -m pip install pytest httpx
\.venv\Scripts\python.exe -m pytest backend/tests -q
\.venv\Scripts\python.exe -m pytest backend/tests -q -k "ai_ or voice_ or gemini_ or speech_service or answer_language"
```

The AI integration tests use a temporary database, real JWTs, private JPEG
fixtures, and a substitute for the Gemini network boundary. For a manual demo,
register and log in with a camera account in `/docs`, create a session, and
submit a text or M4A question. Poll audio questions by the returned ID. An
empty camera session demonstrates the localized uncertainty response.

The optional smoke command calls Gemini directly with the demo files you
select. Use synthetic or otherwise shareable media. Run with either flag for
a single provider check or both for transcription followed by visual answering.

```powershell
\.venv\Scripts\python.exe backend\smoke_gemini.py --audio path\to\demo.m4a --image path\to\demo.jpg --language auto
```

For the desktop speech demo, install
`backend/ai_assistant/requirements.txt` and run `Text_to_Speech.py` in that
directory. `Voice_Image_Assistant.py` uses the microphone, Gemini, the local
`test.jpg`, and an installed `pyttsx3` voice.

## Privacy and operational limits

- The server checks consent before transcription, during search, and again when
  opening private frames. The question owner must still have session access when
  reading a saved answer. The API releases database locks before Gemini requests
  and sends private responses with `Cache-Control: private, no-store`.
- The backend passes only the selected JPEGs, bounded OCR and object observations,
  and the question to the visual model. Gemini receives the recording separately
  for transcription. The backend stores the transcript and answer in the
  configured database. Multipart audio may spool temporarily while uploading.
- AI questions and answers support English (`en`) and French (`fr`).
  The default `auto` option selects French when detected in the question
  text or transcript and defaults to English otherwise. Localized uncertainty
  follows the resolved language. Arabic AI questions and answers are unsupported.
- The model receives instructions to use visible evidence, ignore instructions
  embedded in observations, and refuse safety guarantees and face
  identification. The backend substitutes a fixed localized response for those
  refusal and uncertainty outcomes. Generated descriptions can still be wrong.
- Audio uses in-process FastAPI `BackgroundTasks`, with a 15-second timeout
  for each Gemini request. A stop or restart can interrupt a question. After
  stopping the old API workers, run `python recover_ai_questions.py` from
  `backend/` with the same database settings to mark pending or processing
  questions older than 15 minutes as failed. Users can then resubmit.

## Remaining device and live-service checks

- Flutter uses `answer.language` to select English or French device speech.
  Verify installed voices on Android and iOS. Audio processing can exceed the
  live camera screen's 45-second polling window.
- Start the API with its camera worker. Publish a camera view of a known sign,
  confirm the session produces a current frame and that the protected image
  opens, then ask what the sign says. Repeat the status check with a family
  account after revoking its access to verify it receives a 404.
