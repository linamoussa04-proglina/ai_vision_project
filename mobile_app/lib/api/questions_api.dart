// lib/api/questions_api.dart
import 'api_client.dart';

class QuestionsApi {
  final _c = ApiClient.instance;
  Future<Map<String, dynamic>> get(String id) => _c.getQuestion(id);
  Future<Map<String, dynamic>> askText(
          {required String sessionId,
          required String text,
          required String language}) =>
      _c.askText(sessionId: sessionId, text: text, language: language);
}