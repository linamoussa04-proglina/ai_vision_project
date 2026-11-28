import 'package:flutter/material.dart';
import '../api/api_client.dart';
import '../models/answer.dart';
import '../models/question.dart';
import '../services/answer_playback_service.dart';
import '../services/audio_recorder_service.dart';

class AskQuestionScreen extends StatefulWidget {
  final String sessionId;
  const AskQuestionScreen({super.key, required this.sessionId});

  @override
  State<AskQuestionScreen> createState() => _AskQuestionScreenState();
}

class _AskQuestionScreenState extends State<AskQuestionScreen> {
  final _api = ApiClient.instance;
  final _recorder = AudioRecorderService();
  final _player = AnswerPlaybackService();
  final _textCtrl = TextEditingController();

  bool _busy = false;
  bool _recording = false;
  Answer? _answer;
  String? _error;

  Future<void> _toggleRecord() async {
    if (_recording) {
      final path = await _recorder.stop();
      setState(() => _recording = false);
      if (path == null) {
        setState(() => _error = 'No audio captured');
        return;
      }
      await _sendAudio(path);
    } else {
      try {
        await _player.stop();
        if (!mounted) return;
        await _recorder.start();
        setState(() {
          _recording = true;
          _error = null;
        });
      } catch (e) {
        setState(() => _error = e.toString());
      }
    }
  }

  Future<void> _sendAudio(String path) async {
    setState(() {
      _busy = true;
      _error = null;
      _answer = null;
    });
    try {
      final created =
          await _api.uploadAudioQuestion(sessionId: widget.sessionId, language: 'auto', audioPath: path);
      final q = Question.fromJson(created);
      // Poll
      for (var i = 0; i < 20; i++) {
        await Future.delayed(const Duration(milliseconds: 500));
        final res = await _api.getQuestion(q.id);
        final qStatus = (res['question'] as Map<String, dynamic>)['status'] as String;
        if (qStatus == 'failed') {
          throw StateError('The question could not be processed. Please try again.');
        }
        if (qStatus == 'completed' || qStatus == 'insufficient_evidence') {
          if (!mounted) return;
          await _showAnswer(res);
          return;
        }
      }
      throw Exception('Timed out waiting for answer');
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _error = e.toString();
        _busy = false;
      });
    }
  }

  Future<void> _sendText() async {
    if (_busy || _recording) return;
    final text = _textCtrl.text.trim();
    if (text.isEmpty) return;
    setState(() {
      _busy = true;
      _error = null;
      _answer = null;
    });
    try {
      await _player.stop();
      final res = await _api.askText(
        sessionId: widget.sessionId,
        text: text,
        language: 'auto',
      );
      if (!mounted) return;
      await _showAnswer(res);
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _error = e.toString();
        _busy = false;
      });
    }
  }

  Future<void> _showAnswer(Map<String, dynamic> result) async {
    final answer = Answer.fromJson({
      ...result['answer'] as Map<String, dynamic>,
      'question': result['question'],
    });
    setState(() {
      _answer = answer;
      _busy = false;
    });
    await _playAnswer(answer);
  }

  Future<void> _playAnswer(Answer answer) async {
    try {
      await _player.play(answer);
    } catch (_) {
      if (mounted && identical(_answer, answer)) {
        setState(() => _error = 'Spoken playback unavailable.');
      }
    }
  }

  @override
  void dispose() {
    _recorder.dispose();
    _player.dispose();
    _textCtrl.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Scaffold(
      appBar: AppBar(title: const Text('Ask a question')),
      body: SingleChildScrollView(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            // Voice
            Card(
              child: Padding(
                padding: const EdgeInsets.all(16),
                child: Column(
                  children: [
                    const Text('Speak your question'),
                    const SizedBox(height: 12),
                    IconButton.filledTonal(
                      iconSize: 48,
                      onPressed: _busy ? null : _toggleRecord,
                      icon: Icon(_recording ? Icons.stop : Icons.mic),
                    ),
                    if (_recording)
                      const Padding(
                        padding: EdgeInsets.only(top: 8),
                        child: Text('Recording…', style: TextStyle(color: Colors.red)),
                      ),
                    const SizedBox(height: 8),
                    const Text(
                      'M4A · max 15s',
                      style: TextStyle(fontSize: 12, color: Colors.grey),
                    ),
                  ],
                ),
              ),
            ),

            const SizedBox(height: 8),
            const Center(child: Text('or')),
            const SizedBox(height: 8),

            // Text (debug/testing)
            Card(
              child: Padding(
                padding: const EdgeInsets.all(16),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    TextField(
                      controller: _textCtrl,
                      decoration: const InputDecoration(
                        labelText: 'Type a question (test mode)',
                        border: OutlineInputBorder(),
                      ),
                      onSubmitted: (_) => _sendText(),
                    ),
                    const SizedBox(height: 8),
                    FilledButton.tonal(
                      onPressed: _busy || _recording ? null : _sendText,
                      child: const Text('Ask as text'),
                    ),
                  ],
                ),
              ),
            ),

            if (_busy) ...[
              const SizedBox(height: 16),
              const Center(child: CircularProgressIndicator()),
            ],

            if (_error != null) ...[
              const SizedBox(height: 16),
              Text(
                _error!,
                style: TextStyle(color: cs.error),
                textAlign: TextAlign.center,
              ),
            ],

            if (_answer != null) ...[
              const SizedBox(height: 16),
              _AnswerCard(
                answer: _answer!,
                onPlay: _busy || _recording ? null : () => _playAnswer(_answer!),
              ),
            ],
          ],
        ),
      ),
    );
  }
}

class _AnswerCard extends StatelessWidget {
  final Answer answer;
  final VoidCallback? onPlay;
  const _AnswerCard({required this.answer, required this.onPlay});

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Card(
      color: cs.primaryContainer,
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (answer.question?.questionText != null) ...[
              Text(
                'Q: ${answer.question!.questionText}',
                style: const TextStyle(fontWeight: FontWeight.bold),
              ),
              const SizedBox(height: 8),
            ],
            Text(answer.answerText),
            if (answer.isUncertain)
              const Padding(
                padding: EdgeInsets.only(top: 8),
                child: Row(
                  children: [
                    Icon(Icons.warning_amber, size: 16, color: Colors.orange),
                    SizedBox(width: 4),
                    Text('Low confidence',
                        style: TextStyle(fontSize: 12, color: Colors.orange)),
                  ],
                ),
              ),
            const SizedBox(height: 8),
            if (AnswerPlaybackService.canPlay(answer))
              TextButton.icon(
                onPressed: onPlay,
                icon: const Icon(Icons.play_arrow),
                label: const Text('Play answer'),
              ),
            const Divider(),
            Text('Evidence (${answer.evidence.length})',
                style: const TextStyle(fontWeight: FontWeight.bold)),
            const SizedBox(height: 8),
            Wrap(
              spacing: 8,
              runSpacing: 8,
              children: answer.evidence
                  .map(
                    (e) => Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        ClipRRect(
                          borderRadius: BorderRadius.circular(8),
                          child: e.imageUrl != null
                              ? Image.network(
                                  e.imageUrl!,
                                  width: 100,
                                  height: 75,
                                  fit: BoxFit.cover,
                                  errorBuilder: (_, __, ___) => Container(
                                    width: 100,
                                    height: 75,
                                    color: Colors.black12,
                                    child: const Icon(Icons.image_not_supported),
                                  ),
                                )
                              : Container(
                                  width: 100,
                                  height: 75,
                                  color: Colors.black12,
                                  child: const Icon(Icons.image),
                                ),
                        ),
                        if (e.ocrSnippet != null)
                          SizedBox(
                            width: 100,
                            child: Text(
                              e.ocrSnippet!,
                              maxLines: 2,
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(fontSize: 10),
                            ),
                          ),
                      ],
                    ),
                  )
                  .toList(),
            ),
          ],
        ),
      ),
    );
  }
}
