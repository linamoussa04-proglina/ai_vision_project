import 'package:livekit_client/livekit_client.dart';

class LiveKitService {
  Room? _room;
  bool get isConnected => _room?.connectionState == ConnectionState.connected;

  Future<bool> connect({
    required String url,
    required String token,
    required bool publishCamera,
  }) async {
    try {
      _room = Room();
      await _room!.connect(url, token);

      if (publishCamera) {
        // Request camera permission and turn on camera
        await _room!.localParticipant?.setCameraEnabled(true);
        // Optionally turn on microphone
        // await _room!.localParticipant?.setMicrophoneEnabled(true);
      }
      return true;
    } catch (e) {
      print("LiveKit connection error: $e");
      return false;
    }
  }

  Future<void> disconnect() async {
    await _room?.disconnect();
    await _room?.dispose();
    _room = null;
  }
}