import '../models/question.dart';

class MockData {
  // Fake in-memory backend state
  static String? activeSessionId;
  static final Map<String, Question> questions = {};

  static Map<String, dynamic> createSession() {
    final id = 'sess_mock_${DateTime.now().millisecondsSinceEpoch}';
    activeSessionId = id;
    return {
      'id': id,
      'user_id': 'user_demo_01',
      'status': 'active',
      'started_at': DateTime.now().toUtc().toIso8601String(),
      'ended_at': null,
      'livekit_room_name': 'room_$id',
    };
  }

  static Map<String, dynamic> token() => {
        'token':
            'mock_publisher_token_${DateTime.now().millisecondsSinceEpoch}',
        'url': 'wss://mock.livekit.local',
        'room_name': 'room_${activeSessionId ?? 'unknown'}',
      };

  static Map<String, dynamic> uploadQuestion(
      String sessionId, String language) {
    final id = 'q_mock_${DateTime.now().millisecondsSinceEpoch}';
    final q = {
      'id': id,
      'session_id': sessionId,
      'question_text': null,
      'language': language,
      'status': 'queued',
      'asked_at': DateTime.now().toUtc().toIso8601String(),
      'error_message': null,
    };
    return q;
  }

  // Simulates the pipeline finishing after ~2s
  static Map<String, dynamic> getQuestion(String id) {
    final asked = DateTime.now().subtract(const Duration(seconds: 3)).toUtc();
    // Always "complete" the mock answer after a short delay by using time
    return {
      'question': {
        'id': id,
        'session_id': activeSessionId ?? 'sess_mock',
        'question_text': 'What was written on the door I just passed?',
        'language': 'en',
        'status': 'completed',
        'asked_at': asked.toIso8601String(),
        'error_message': null,
      },
      'answer': {
        'question_id': id,
        'answer_text':
            'The sign on the door you passed said "Maintenance — Staff Only". I saw it about 12 seconds ago.',
        'language': 'en',
        'is_uncertain': false,
        'audio_url': null,
        'status': 'completed',
        'evidence': [
          {
            'frame_id': 'frame_mock_001',
            'captured_at': DateTime.now()
                .subtract(const Duration(seconds: 12))
                .toUtc()
                .toIso8601String(),
            'image_url': 'https://picsum.photos/seed/door1/400/300',
            'ocr_snippet': 'Maintenance — Staff Only',
            'relevance_score': 0.92,
          },
          {
            'frame_id': 'frame_mock_002',
            'captured_at': DateTime.now()
                .subtract(const Duration(seconds: 5))
                .toUtc()
                .toIso8601String(),
            'image_url': 'https://picsum.photos/seed/corridor1/400/300',
            'ocr_snippet': null,
            'relevance_score': 0.55,
          },
        ],
      },
    };
  }

  static Map<String, dynamic> askText(
      String sessionId, String text, String language) {
    final id = 'q_mock_${DateTime.now().millisecondsSinceEpoch}';
    return {
      'question': {
        'id': id,
        'session_id': sessionId,
        'question_text': text,
        'language': language,
        'status': 'completed',
        'asked_at': DateTime.now().toUtc().toIso8601String(),
        'error_message': null,
      },
      'answer': {
        'question_id': id,
        'answer_text':
            'Mock answer for "$text": This is a demo response grounded in the current scene. (Replace with real VLM output once Member 3 wires the backend.)',
        'language': language,
        'is_uncertain': false,
        'audio_url': null,
        'status': 'completed',
        'evidence': [
          {
            'frame_id': 'frame_mock_recent',
            'captured_at': DateTime.now().toUtc().toIso8601String(),
            'image_url': 'https://picsum.photos/seed/current/400/300',
            'ocr_snippet': 'Exit',
            'relevance_score': 0.80,
          }
        ],
      },
    };
  }
}
