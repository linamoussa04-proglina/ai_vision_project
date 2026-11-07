class CameraSession {
  final String id;
  final String userId;
  final String status; // 'active' | 'stopped'
  final DateTime? startedAt;
  final DateTime? endedAt;
  final String livekitRoomName;

  CameraSession({
    required this.id,
    required this.userId,
    required this.status,
    required this.startedAt,
    this.endedAt,
    required this.livekitRoomName,
  });

  factory CameraSession.fromJson(Map<String, dynamic> j) => CameraSession(
        id: j['id'] as String,
        userId: (j['user_id'] ?? '') as String,
        status: (j['status'] ?? 'active') as String,
        startedAt: j['started_at'] == null
            ? null
            : DateTime.parse(j['started_at'] as String).toUtc(),
        endedAt: j['ended_at'] != null
            ? DateTime.parse(j['ended_at'] as String).toUtc()
            : null,
        livekitRoomName: (j['livekit_room_name'] ?? '') as String,
      );
}

class SessionToken {
  final String token;
  final String url;
  final String roomName;
  SessionToken(
      {required this.token, required this.url, required this.roomName});

  factory SessionToken.fromJson(Map<String, dynamic> j) => SessionToken(
        token: j['token'] as String,
        url: j['url'] as String,
        roomName: (j['room_name'] ?? '') as String,
      );
}
