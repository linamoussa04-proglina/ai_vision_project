import 'package:flutter/services.dart';
import 'package:flutter_tts/flutter_tts.dart';

import '../models/answer.dart';
import 'audio_player_service.dart';

class AnswerPlaybackService {
  final _player = AudioPlayerService();
  final _tts = FlutterTts();
  int _playbackRequest = 0;

  static bool canPlay(Answer answer) =>
      (answer.question?.status ?? answer.status) != 'failed' &&
      (answer.audioUrl != null || answer.answerText.trim().isNotEmpty);

  Future<void> play(Answer answer) async {
    if (!canPlay(answer)) return;
    final request = ++_playbackRequest;
    final url = answer.audioUrl;
    if (url != null) {
      await _stopSpeech();
      if (request == _playbackRequest) await _player.playUrl(url);
      return;
    }

    final locale =
        answer.language.toLowerCase().startsWith('fr') ? 'fr-FR' : 'en-US';
    final supported = await _tts.setLanguage(locale);
    if (request != _playbackRequest) return;
    if (supported != 1 && supported != true) {
      throw StateError('Speech voice unavailable for $locale.');
    }
    final started = await _tts.speak(answer.answerText, focus: true);
    if (request == _playbackRequest && started != 1 && started != true) {
      throw StateError('The speech engine could not play the answer.');
    }
  }

  Future<void> _stopSpeech() async {
    try {
      await _tts.stop();
    } on MissingPluginException {
      // The platform may not provide a speech engine.
    } on PlatformException {
      // An unavailable speech engine must not prevent recording or cleanup.
    }
  }

  Future<void> stop() async {
    _playbackRequest++;
    await Future.wait([_player.stop(), _stopSpeech()]);
  }

  Future<void> dispose() async {
    try {
      await stop();
    } finally {
      await _player.dispose();
    }
  }
}
