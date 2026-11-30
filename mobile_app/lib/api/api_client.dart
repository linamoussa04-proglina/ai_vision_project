import 'dart:convert';
import 'package:http/http.dart' as http;
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import '../config/app_config.dart';
import 'mock_data.dart';

class ApiException implements Exception {
  final int? statusCode;
  final String message;
  ApiException(this.message, {this.statusCode});
  @override
  String toString() => message;
}

class ApiClient {
  ApiClient._();
  static final ApiClient instance = ApiClient._();

  static const _timeout = Duration(seconds: 20);
  String? _jwtToken;
  String? userId;
  static const _storage = FlutterSecureStorage(
      aOptions: AndroidOptions(encryptedSharedPreferences: true));

  Future<bool> restoreSession() async {
    if (AppConfig.useMock) return false;
    setToken(await _storage.read(key: 'access_token'));
    if (_jwtToken == null) return false;
    final me = await _getJson('/api/me');
    if (me['role'] != 'camera_user') {
      await clearSession();
      throw ApiException('Family accounts use the family dashboard.',
          statusCode: 401);
    }
    userId = me['user_id'] as String;
    return true;
  }

  Future<void> clearSession() async {
    setToken(null);
    userId = null;
    await _storage.delete(key: 'access_token');
  }

  Future<void> logout() async {
    try {
      if (!AppConfig.useMock) await _postJson('/api/logout', {});
    } finally {
      await clearSession();
    }
  }

  void setToken(String? token) {
    _jwtToken = token;
  }

  Map<String, String> _headers({bool json = true}) {
    return {
      if (json) 'Content-Type': 'application/json',
      if (_jwtToken != null) 'Authorization': 'Bearer $_jwtToken',
    };
  }

  Uri _uri(String path) => Uri.parse('${AppConfig.apiBaseUrl}$path');

  Future<Map<String, dynamic>> _getJson(String path) async {
    final res =
        await http.get(_uri(path), headers: _headers()).timeout(_timeout);
    return _handleJson(res);
  }

  Future<Map<String, dynamic>> _postJson(
      String path, Map<String, dynamic> body) async {
    final res = await http
        .post(_uri(path), headers: _headers(), body: jsonEncode(body))
        .timeout(_timeout);
    return _handleJson(res);
  }

  Future<Map<String, dynamic>> _handleJson(http.Response res) async {
    final code = res.statusCode;
    Map<String, dynamic> parsed = {};
    if (res.body.isNotEmpty) {
      try {
        parsed = jsonDecode(res.body) as Map<String, dynamic>;
      } catch (_) {
        throw ApiException('Invalid JSON from server (HTTP $code)',
            statusCode: code);
      }
    }
    if (code >= 200 && code < 300) return parsed;
    if (code == 401 && _jwtToken != null) {
      await clearSession();
    }
    final detail = parsed['detail'];
    final message = detail is List
        ? detail
            .map((e) => '${(e['loc'] as List).last}: ${e['msg']}')
            .join('\n')
        : detail?.toString();
    throw ApiException(
        code == 401
            ? 'Session expired or credentials invalid. Please sign in again.'
            : message ?? 'HTTP $code',
        statusCode: code);
  }

  // --- Auth ---
  Future<Map<String, dynamic>> login(String username, String password) async {
    if (AppConfig.useMock) {
      return {'user_id': 'user_demo_01', 'role': 'camera_user'};
    }
    final res = await http.post(
      _uri('/api/mobile/login'),
      headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: {'username': username, 'password': password},
    ).timeout(_timeout);

    final data = await _handleJson(res);
    if (data['access_token'] != null) {
      setToken(data['access_token']);
      userId = data['user_id'] as String;
      if (data['role'] == 'camera_user') {
        await _storage.write(key: 'access_token', value: _jwtToken);
      }
    }
    return data;
  }

  Future<Map<String, dynamic>> register(String username, String password,
      {String role = 'camera_user'}) async {
    if (AppConfig.useMock) {
      throw ApiException(
          'Registration requires the real backend. Disable mock mode.');
    }
    final path =
        role == 'family_member' ? '/api/family/register' : '/api/register';
    return _postJson(path, {'username': username.trim(), 'password': password});
  }

  Future<Map<String, dynamic>> pairFamilyAccount(
      String username, String password, String cameraUsername) async {
    if (AppConfig.useMock) {
      throw ApiException(
          'Pairing requires the real backend. Disable mock mode.');
    }
    final response = await http.post(
      _uri('/api/family/setup/pair'),
      body: {
        'username': username.trim(),
        'password': password,
        'camera_username': cameraUsername.trim(),
      },
    ).timeout(_timeout);
    if (response.statusCode == 401) {
      throw ApiException('Incorrect family username or password.',
          statusCode: 401);
    }
    return _handleJson(response);
  }

  Future<List<Map<String, dynamic>>> familyLinks() async {
    if (AppConfig.useMock) return [];
    final res = await http
        .get(_uri('/api/family-links'), headers: _headers())
        .timeout(_timeout);
    if (res.statusCode != 200) {
      throw ApiException('Sign in again or retry family sharing',
          statusCode: res.statusCode);
    }
    return (jsonDecode(res.body) as List).cast<Map<String, dynamic>>();
  }

  Future<void> changeFamilyLink(String id, bool approve) async {
    if (AppConfig.useMock) return;
    await _postJson(
        '/api/family-links/$id/${approve ? 'approve' : 'revoke'}', {});
  }

  // --- Sessions ---
  Future<Map<String, dynamic>> createSession() async {
    if (AppConfig.useMock) return MockData.createSession();
    return _postJson('/api/sessions', {});
  }

  Future<Map<String, dynamic>> startOrResumeSession() async {
    if (!AppConfig.useMock && userId != null) {
      try {
        return await _getJson('/api/users/$userId/active-session');
      } on ApiException catch (e) {
        if (e.statusCode != 404) rethrow;
      }
    }
    return createSession();
  }

  Future<Map<String, dynamic>> stopSession(String id) async {
    if (AppConfig.useMock) {
      MockData.activeSessionId = null;
      return {'status': 'stopped'};
    }
    return _postJson('/api/sessions/$id/stop', {});
  }

  Future<Map<String, dynamic>> requestPublisherToken(String sessionId) async {
    if (AppConfig.useMock) return MockData.token();
    return _postJson('/api/sessions/$sessionId/token', {});
  }

  Future<Map<String, dynamic>> getSessionStatus(String sessionId) async {
    if (AppConfig.useMock) {
      return {
        'id': sessionId,
        'status': MockData.activeSessionId == sessionId ? 'active' : 'stopped',
        'streaming_active': false,
        'saved_frame_count': 0,
        'last_frame_at': null,
        'receiver_state': 'unavailable',
      };
    }
    return _getJson('/api/sessions/$sessionId/status');
  }

  // --- Frames ---
  Future<Map<String, dynamic>> getFrames(String sessionId) async {
    if (AppConfig.useMock) return {'frames': <dynamic>[]};
    return _getJson('/api/sessions/$sessionId/frames');
  }

  // --- Questions (AI Pipeline) ---
  Future<Map<String, dynamic>> askText({
    required String sessionId,
    required String text,
    required String language,
  }) async {
    return _postJson('/api/ask-text', {
      'session_id': sessionId,
      'question_text': text,
      'language': language,
    });
  }

  Future<Map<String, dynamic>> getQuestion(String questionId) async {
    return _getJson('/api/questions/$questionId');
  }

  // Added missing method to fix the error in ask_question_screen.dart
  Future<Map<String, dynamic>> uploadAudioQuestion({
    required String sessionId,
    required String language,
    required String audioPath,
  }) async {
    final req = http.MultipartRequest(
      'POST',
      _uri('/api/sessions/$sessionId/questions/audio'),
    );
    req.headers.addAll(_headers(json: false));
    req.fields['language'] = language;
    req.files.add(await http.MultipartFile.fromPath('audio', audioPath));

    final streamed = await req.send().timeout(_timeout);
    final res = await http.Response.fromStream(streamed);
    return _handleJson(res);
  }
}
