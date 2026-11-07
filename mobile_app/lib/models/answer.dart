import 'question.dart';

class EvidenceFrame {
  final String frameId;
  final DateTime capturedAt;
  final String? imageUrl;
  final String? ocrSnippet;
  final double relevance;

  EvidenceFrame({
    required this.frameId,
    required this.capturedAt,
    required this.relevance,
    this.imageUrl,
    this.ocrSnippet,
  });

  factory EvidenceFrame.fromJson(Map<String, dynamic> j) => EvidenceFrame(
        frameId: j['frame_id'] as String,
        capturedAt: DateTime.parse(j['captured_at'] as String).toUtc(),
        imageUrl: j['image_url'] as String?,
        ocrSnippet: j['ocr_snippet'] as String?,
        relevance: (j['relevance_score'] as num?)?.toDouble() ?? 0.0,
      );
}

class Answer {
  final String questionId;
  final Question? question;
  final String answerText;
  final String language;
  final bool isUncertain;
  final String? audioUrl;
  final List<EvidenceFrame> evidence;
  final String status;

  Answer({
    required this.questionId,
    required this.answerText,
    required this.language,
    required this.isUncertain,
    required this.evidence,
    required this.status,
    this.question,
    this.audioUrl,
  });

  factory Answer.fromJson(Map<String, dynamic> j) => Answer(
        questionId: j['question_id'] as String,
        question: j['question'] != null
            ? Question.fromJson(j['question'] as Map<String, dynamic>)
            : null,
        answerText: (j['answer_text'] ?? '') as String,
        language: (j['language'] ?? 'en') as String,
        isUncertain: (j['is_uncertain'] ?? false) as bool,
        audioUrl: j['audio_url'] as String?,
        status: (j['status'] ?? 'completed') as String,
        evidence: (j['evidence'] as List<dynamic>? ?? [])
            .map((e) => EvidenceFrame.fromJson(e as Map<String, dynamic>))
            .toList(),
      );
}