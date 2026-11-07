// lib/api/sessions_api.dart
import 'api_client.dart';

class SessionsApi {
  final _c = ApiClient.instance;
  Future<Map<String, dynamic>> create() => _c.createSession();
  Future<Map<String, dynamic>> stop(String id) => _c.stopSession(id);
  Future<Map<String, dynamic>> status(String id) => _c.getSessionStatus(id);
  Future<Map<String, dynamic>> frames(String id) => _c.getFrames(id);
}