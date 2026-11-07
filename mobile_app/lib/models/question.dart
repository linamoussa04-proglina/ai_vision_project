class Question {
  final String id;
  final String sessionId;
  final String? questionText;
  final String language;
  final String status; // queued | transcribing | retrieving | generating | completed | failed | insufficient_evidence
  final DateTime askedAt;
  final String? errorMessage;

  Question({
    required this.id,
    required this.sessionId,
    required this.language,
    required this.status,
    required this.askedAt,
    this.questionText,
    this.errorMessage,
  });

  factory Question.fromJson(Map<String, dynamic> j) => Question(
        id: j['id'] as String,
        sessionId: j['session_id'] as String,
        questionText: j['question_text'] as String?,
        language: (j['language'] ?? 'en') as String,
        status: (j['status'] ?? 'queued') as String,
        askedAt: DateTime.parse(j['asked_at'] as String).toUtc(),
        errorMessage: j['error_message'] as String?,
      );
}