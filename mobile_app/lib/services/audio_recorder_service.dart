import 'dart:io';
import 'package:path_provider/path_provider.dart';
import 'package:record/record.dart';

class AudioRecorderService {
  final AudioRecorder _recorder = AudioRecorder();
  String? _path;
  bool _recording = false;

  bool get isRecording => _recording;

  Future<bool> hasPermission() => _recorder.hasPermission();

  Future<void> start() async {
    if (!await hasPermission()) {
      throw Exception('Microphone permission denied');
    }
    final dir = await getTemporaryDirectory();
    final path =
        '${dir.path}/question_${DateTime.now().millisecondsSinceEpoch}.m4a';
    await _recorder.start(
      const RecordConfig(encoder: AudioEncoder.aacLc, bitRate: 64000),
      path: path,
    );
    _path = path;
    _recording = true;
  }

  Future<String?> stop() async {
    if (!_recording) return null;
    final p = await _recorder.stop();
    _recording = false;
    final result = p ?? _path;
    _path = null;
    if (result != null) {
      final f = File(result);
      if (await f.exists()) {
        if (await f.length() > 0) return result;
        await f.delete();
      }
    }
    return null;
  }

  Future<void> dispose() async {
    await _recorder.dispose();
  }
}
