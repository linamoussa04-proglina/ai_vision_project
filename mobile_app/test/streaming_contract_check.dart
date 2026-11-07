// Run with dart --enable-asserts test/streaming_contract_check.dart.
// Pure Dart contract checks; no camera, backend or LiveKit connection.
import 'dart:io';
import 'package:ai_vision_mobile/api/api_client.dart';
import 'package:ai_vision_mobile/config/app_config.dart';
import 'package:ai_vision_mobile/models/camera_session.dart';

Future<void> main() async {
  assert(AppConfig.useMock, 'Run this check with default USE_MOCK=true');
  final legacy = CameraSession.fromJson({
    'id': 'session',
    'status': 'active',
    'livekit_room_name': 'room_session',
  });
  assert(legacy.startedAt == null);
  assert(legacy.id == 'session');
  final full = CameraSession.fromJson({
    'id': 'session',
    'user_id': 'owner',
    'status': 'active',
    'livekit_room_name': 'room_session',
    'started_at': '2026-11-02T12:00:00+02:00',
    'ended_at': null,
  });
  assert(full.startedAt == DateTime.utc(2026, 11, 2, 10));
  final api = ApiClient.instance;
  await api.login('mock', 'mock');
  final session = CameraSession.fromJson(await api.createSession());
  final token =
      SessionToken.fromJson(await api.requestPublisherToken(session.id));
  assert(token.roomName == session.livekitRoomName);
  assert((await api.getSessionStatus(session.id))['status'] == 'active');
  assert(((await api.getFrames(session.id))['frames'] as List).isEmpty);
  await api.stopSession(session.id);
  await api.stopSession(session.id);
  assert((await api.getSessionStatus(session.id))['status'] == 'stopped');
  stdout.writeln(
      'PASS: legacy/full session models, UTC, mock room, status, frames and repeated stop');
}
