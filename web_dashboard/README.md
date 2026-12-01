# AI Vision Assistant family dashboard

Start the [backend](../README.md#backend-setup), then run from `web_dashboard/`.

```powershell
$env:VITE_USE_MOCK = 'false'
$env:VITE_API_BASE_URL = 'http://localhost:8000'
npm.cmd install
npm.cmd run dev -- --host localhost --port 5173
```

Sign in with a family account. In **Family sharing**, enter the camera username,
select **Request access**, and check the status in the same panel. The camera
owner approves or revokes access in the Flutter app. Approval is required before the
dashboard can open the LiveKit stream, request private saved frames, or read the
camera owner's saved questions and answers for a session. Keep LiveKit server
credentials and the Gemini key on the backend.
See the [consent demo](../shared/family-view-demo.md) and [API contract](../shared/api-contracts.md).

Set `VITE_USE_MOCK=true` for a preview with sample data. Run `npm.cmd run build`
to type-check and build the dashboard.
