import 'dart:async';

import 'package:audioplayers/audioplayers.dart';

class AudioPlayerService {
  final AudioPlayer _player = AudioPlayer();
  Completer<void>? _playing;

  Future<void> playUrl(String url) async {
    final playing = _playing = Completer<void>();
    final subscription = _player.onPlayerComplete.listen((_) {
      if (!playing.isCompleted) playing.complete();
    });
    try {
      await _player.play(UrlSource(url));
      await playing.future;
    } finally {
      await subscription.cancel();
      _playing = null;
    }
  }

  Future<void> stop() async {
    try {
      await _player.stop();
    } finally {
      final playing = _playing;
      if (playing != null && !playing.isCompleted) playing.complete();
    }
  }

  Future<void> dispose() async {
    await _player.dispose();
  }
}
