# AI Vision Assistant mobile app

Start the [backend](../README.md#backend-setup), then run from `mobile_app/`.
The example uses an Android emulator. On a physical device, use a backend URL
reachable from that device. Use HTTPS for deployed builds.

```powershell
flutter pub get
flutter run --dart-define=USE_MOCK=false --dart-define=API_BASE_URL=http://10.0.2.2:8000
```

Family members can create an account here and request camera access from the
[React dashboard](../web_dashboard/README.md). Camera owners review, approve,
and revoke requests under **Settings and account → Family sharing**.

The live camera screen records M4A questions, submits them with `language=auto`,
and displays answers with optional device speech. AI questions and answers
support English and French. The `auto` option selects French when detected in
the transcript and defaults to English otherwise. Arabic AI questions and answers
are unsupported.
See the [API contract](../shared/api-contracts.md#ai-question-endpoints).
