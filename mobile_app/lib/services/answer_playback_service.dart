import 'dart:async';

import 'package:flutter_tts/flutter_tts.dart';

import '../models/answer.dart';
import 'audio_player_service.dart';

class AnswerPlaybackService {
  static final _tts = FlutterTts();
  static Future<void> _speechQueue = Future.value();

  AudioPlayerService? _player;
  Future<void> Function()? _interrupt;
  Future<void>? _interrupting;
  int _generation = 0;

  static bool canPlay(Answer answer) =>
      (answer.question?.status ?? answer.status) != 'failed' &&
      (answer.audioUrl != null || answer.answerText.trim().isNotEmpty);

  Future<void> announce(String text,
      {required bool Function() isCurrent}) async {
    try {
      await _enqueue((current) => _speak(text, 'en-US', current), isCurrent);
    } catch (_) {
      // Status messages are optional. Visual feedback and app actions continue.
    }
  }

  Future<void> recordQuestion(
    Future<void> Function(bool Function()) record, {
    required bool Function() isCurrent,
  }) {
    return _enqueue((current) async {
      try {
        await _speak('Listening', 'en-US', current);
      } catch (_) {
        // Recording should still work if the voice is unavailable.
      } finally {
        await _interrupting;
        _interrupt = null;
        _interrupting = null;
      }
      if (current()) await record(current);
    }, isCurrent);
  }

  Future<void> play(Answer answer) async {
    if (!canPlay(answer)) return;
    await _enqueue((current) async {
      final url = answer.audioUrl;
      if (url != null) {
        final player = _player ??= AudioPlayerService();
        _interrupt = player.stop;
        await player.playUrl(url);
        return;
      }
      final locale =
          answer.language.toLowerCase().startsWith('fr') ? 'fr-FR' : 'en-US';
      await _speak(answer.answerText, locale, current);
    });
  }

  Future<void> _enqueue(
    Future<void> Function(bool Function()) play, [
    bool Function()? isCurrent,
  ]) {
    final generation = _generation;
    bool current() =>
        generation == _generation && (isCurrent == null || isCurrent());

    final result = _speechQueue.then((_) async {
      if (!current()) return;
      try {
        await play(current);
      } finally {
        await _interrupting;
        _interrupt = null;
        _interrupting = null;
      }
    });
    _speechQueue =
        result.then<void>((_) {}, onError: (Object _, StackTrace __) {});
    return result;
  }

  Future<void> _speak(
      String text, String locale, bool Function() current) async {
    await _tts.awaitSpeakCompletion(true);
    if (!current()) return;
    final supported = await _tts.setLanguage(locale);
    if (!current()) return;
    if (supported != 1 && supported != true) {
      throw StateError('Speech voice unavailable for $locale.');
    }

    final interrupted = Completer<void>();
    void fail() {
      if (!interrupted.isCompleted) {
        interrupted.completeError(
            StateError('The speech engine interrupted playback.'));
      }
    }

    // Some engines signal cancellation or failure only through callbacks.
    _tts.setCancelHandler(fail);
    _tts.setErrorHandler((_) => fail());
    _interrupt = () async {
      try {
        await _tts.stop();
      } finally {
        if (!interrupted.isCompleted) interrupted.complete();
      }
    };
    try {
      await Future.any([
        interrupted.future,
        _tts.speak(text, focus: true).then<void>((result) {
          if (current() && result != 1 && result != true) {
            throw StateError('The speech engine could not play the message.');
          }
        }),
      ]);
    } finally {
      if (!interrupted.isCompleted) interrupted.complete();
    }
  }

  Future<void> stop() async {
    _generation++;
    final interrupt = _interrupt;
    if (interrupt != null) {
      await (_interrupting ??= Future<void>.sync(interrupt)
          .then<void>((_) {}, onError: (Object _, StackTrace __) {}));
    }
  }

  Future<void> dispose() async {
    await stop();
    await _player?.dispose();
  }
}
