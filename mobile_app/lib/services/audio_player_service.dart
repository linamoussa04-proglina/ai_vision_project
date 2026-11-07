import 'package:audioplayers/audioplayers.dart';

class AudioPlayerService {
  final AudioPlayer _player = AudioPlayer();
  String? _currentUrl;

  Future<void> playUrl(String url) async {
    await _player.stop();
    _currentUrl = url;
    await _player.play(UrlSource(url));
  }

  Future<void> stop() async {
    await _player.stop();
    _currentUrl = null;
  }

  String? get currentUrl => _currentUrl;

  Future<void> dispose() async {
    await _player.dispose();
  }
}