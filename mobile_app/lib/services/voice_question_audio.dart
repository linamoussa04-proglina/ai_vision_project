import 'dart:async';
import 'dart:io';

import 'answer_playback_service.dart';
import 'audio_recorder_service.dart';

/// Sequences speech, recorder finalization, and upload for both question screens.
class VoiceQuestionAudio {
  VoiceQuestionAudio(this._recorder, this._playback);

  final AudioRecorderService _recorder;
  final AnswerPlaybackService _playback;
  Future<void>? _starting;
  Future<String?>? _stopping;
  Completer<void>? _microphoneReleased;

  Future<bool> start({required bool Function() isCurrent}) async {
    if (!await _recorder.hasPermission()) {
      throw StateError('Microphone permission denied');
    }
    if (!isCurrent()) return false;

    final started = Completer<bool>();
    final recording = _playback.recordQuestion((current) async {
      final released = _microphoneReleased = Completer<void>();
      try {
        final starting = _starting = _recorder.start();
        try {
          await starting;
        } finally {
          _starting = null;
        }
        started.complete(current());
        await released.future;
      } finally {
        _microphoneReleased = null;
      }
    }, isCurrent: isCurrent);
    unawaited(recording.then<void>(
      (_) {
        if (!started.isCompleted) started.complete(false);
      },
      onError: (Object error, StackTrace stack) {
        if (!started.isCompleted) started.completeError(error, stack);
      },
    ));
    return started.future;
  }

  Future<String?> submit({
    required bool Function() isCurrent,
    required void Function() onRecordingStopped,
    required Future<Map<String, dynamic>> Function(String) upload,
  }) async {
    final path = await _stopRecorder();
    try {
      if (!isCurrent()) return null;
      onRecordingStopped();
      if (path == null) {
        throw StateError('No audio captured. Please try again.');
      }
      final accepted = await upload(path);
      if (!isCurrent()) return null;
      final id = accepted['id'] ?? accepted['question_id'];
      if (id is! String || id.isEmpty || accepted['status'] == 'failed') {
        throw StateError('The audio question was not accepted.');
      }
      unawaited(_playback.announce('Processing', isCurrent: isCurrent));
      return id;
    } finally {
      await _deleteRecording(path);
    }
  }

  Future<String?> _stopRecorder() async {
    final starting = _starting;
    if (starting != null) {
      try {
        await starting;
      } catch (_) {
        return null;
      }
    }
    final inProgress = _stopping;
    if (inProgress != null) {
      await inProgress;
      return null;
    }
    final stopping = _stopping = _recorder.stop();
    try {
      return await stopping;
    } finally {
      _stopping = null;
      final released = _microphoneReleased;
      if (released != null && !released.isCompleted) released.complete();
    }
  }

  Future<void> discard() async => _deleteRecording(await _stopRecorder());

  Future<void> _deleteRecording(String? path) async {
    if (path == null) return;
    try {
      await File(path).delete();
    } catch (_) {
      // Temporary file cleanup must not replace the question result.
    }
  }
}
