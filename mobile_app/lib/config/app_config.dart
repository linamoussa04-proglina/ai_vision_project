/// Global configuration. Values are injected from --dart-define if provided,
/// otherwise fall back to localhost defaults for local dev.
class AppConfig {
  // Base URL for FastAPI backend. On Android emulator, use 10.0.2.2.
  static const String apiBaseUrl = String.fromEnvironment(
    'API_BASE_URL',
    defaultValue: 'http://10.0.2.2:8000',
  );

  // If true, the app uses the mock API (no backend needed).
  // Set with: --dart-define=USE_MOCK=true
  static const bool useMock = bool.fromEnvironment(
    'USE_MOCK',
    defaultValue: false,
  );

  // Supported languages (per guide: at least 2 of en/fr/ar)
  static const List<Map<String, String>> languages = [
    {'code': 'en', 'label': 'English'},
    {'code': 'fr', 'label': 'Français'},
    {'code': 'ar', 'label': 'العربية'},
  ];
}