import 'dart:async';
import 'package:flutter/material.dart';
import 'package:livekit_client/livekit_client.dart' as lk;
import 'package:permission_handler/permission_handler.dart';
import '../api/api_client.dart';
import '../config/app_config.dart';
import '../models/camera_session.dart';
import 'login_screen.dart';
import '../services/audio_recorder_service.dart';
import '../services/answer_playback_service.dart';
import '../models/answer.dart';
import '../services/voice_question_audio.dart';
import 'family_sharing_screen.dart';

class LiveCameraScreen extends StatefulWidget {
  const LiveCameraScreen({super.key});
  @override
  State<LiveCameraScreen> createState() => _LiveCameraScreenState();
}

class _LiveCameraScreenState extends State<LiveCameraScreen>
    with WidgetsBindingObserver {
  final _api = ApiClient.instance;
  lk.Room? _room;
  CameraSession? _session;
  lk.VideoTrack? _video;
  Future<void> _startup = Future.value();
  Future<bool>? _stopping;
  Timer? _poll;
  bool _closing = false;
  bool _starting = false;
  bool _live = false;
  bool _canPop = false;
  String? _error;
  String _frames = 'Waiting for saved frames';
  final _recorder = AudioRecorderService();
  final _player = AnswerPlaybackService();
  late final _voice = VoiceQuestionAudio(_recorder, _player);
  bool _recording = false;
  bool _voiceBusy = false;
  String _voiceStatus = '';
  Answer? _answer;
  Timer? _recordLimit;
  int _announcementEpoch = 0;
  bool _stopConfirmed = false;

  Future<void> _begin() async {
    if (_starting || _live || _session != null) return;
    _closing = false;
    _stopping = null;
    setState(() {
      _starting = true;
      _error = null;
    });
    _startup = _start();
    await _startup;
  }

  Future<void> _toggleVoice() async {
    if (_voiceBusy) return;
    final session = _session;
    if (session == null || _closing) return;
    bool isCurrent() => mounted && !_closing && identical(_session, session);
    setState(() => _voiceBusy = true);
    try {
      if (!_recording) {
        if (!await _voice.start(isCurrent: isCurrent) || !isCurrent()) return;
        setState(() {
          _recording = true;
          _voiceStatus = 'Listening. Tap microphone again to submit.';
          _answer = null;
        });
        _recordLimit =
            Timer(const Duration(seconds: 15), () => unawaited(_toggleVoice()));
        return;
      }
      _recordLimit?.cancel();
      final id = await _voice.submit(
        isCurrent: isCurrent,
        onRecordingStopped: () => setState(() {
          _recording = false;
          _voiceStatus = 'Sending your question';
        }),
        upload: (path) => _api.uploadAudioQuestion(
            sessionId: session.id, language: 'auto', audioPath: path),
      );
      if (id == null || !isCurrent()) return;
      setState(() => _voiceStatus = 'Processing your question');
      final wait = Stopwatch()..start();
      while (wait.elapsed < const Duration(seconds: 45)) {
        if (!isCurrent()) return;
        final result = await _api.getQuestion(id);
        if (!isCurrent()) return;
        final question = result['question'] as Map<String, dynamic>;
        final status = question['status'];
        if (status == 'failed') {
          throw StateError(
              'The question could not be processed. Please try again.');
        }
        if (status == 'completed' || status == 'insufficient_evidence') {
          final answer = Answer.fromJson({
            ...result['answer'] as Map<String, dynamic>,
            'question': question
          });
          setState(() {
            _answer = answer;
            _voiceStatus = 'Response ready. ${answer.answerText}';
          });
          unawaited(_playAnswer(answer));
          return;
        }
        await Future<void>.delayed(const Duration(milliseconds: 500));
      }
      throw StateError('The response is taking too long. Please try again.');
    } catch (e) {
      if (isCurrent()) {
        setState(() => _voiceStatus = e is ApiException && e.statusCode == 404
            ? 'Voice question service is unavailable on this server.'
            : 'Question error: $e');
      }
    } finally {
      if (isCurrent()) setState(() => _voiceBusy = false);
    }
  }

  Future<void> _playAnswer(Answer answer) async {
    try {
      await _player.play(answer);
    } catch (_) {
      if (mounted && !_closing && identical(_answer, answer)) {
        setState(() {
          _voiceStatus = '${answer.answerText}\nSpoken playback unavailable.';
        });
      }
    }
  }

  Future<void> _signOut() async {
    final stopped = await _stop();
    if (!mounted) return;
    String? message = stopped
        ? null
        : 'Signed out locally. Server session stop could not be confirmed.';
    try {
      await _api.logout();
    } catch (_) {
      message = 'Signed out locally. Server disconnect could not be confirmed.';
    }
    if (!mounted) return;
    Navigator.of(context).pushAndRemoveUntil(
        MaterialPageRoute(builder: (_) => LoginScreen(initialMessage: message)),
        (_) => false);
  }

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    WidgetsBinding.instance.addPostFrameCallback((_) async {
      if (!AppConfig.useMock && await Permission.camera.isGranted && mounted) {
        await _begin();
      }
    });
  }

  Future<void> _start() async {
    try {
      if (!AppConfig.useMock && !await Permission.camera.request().isGranted) {
        throw StateError(
            'Camera permission denied. Enable camera access in Settings.');
      }
      if (_closing) return;
      _session = CameraSession.fromJson(await _api.startOrResumeSession());
      if (_closing) return;
      if (AppConfig.useMock) {
        _frames = 'MOCK: no camera, stream, or saved frames';
        return;
      }
      final token =
          SessionToken.fromJson(await _api.requestPublisherToken(_session!.id));
      if (_closing) return;
      if (token.roomName != _session!.livekitRoomName) {
        throw StateError('Publisher token room does not match this session.');
      }
      final room = lk.Room(
          roomOptions: const lk.RoomOptions(
        defaultCameraCaptureOptions: lk.CameraCaptureOptions(
            cameraPosition: lk.CameraPosition.back, maxFrameRate: 10),
      ));
      _room = room;
      room.addListener(_onRoomUpdate);
      await room.connect(token.url, token.token);
      if (_closing) return;
      final participant = room.localParticipant;
      if (participant == null) {
        throw StateError('Publisher participant unavailable');
      }
      // Spoken questions use HTTPS uploads; do not publish microphone audio.
      await participant.setMicrophoneEnabled(false);
      final publication = await participant.setCameraEnabled(true);
      if (_closing) return;
      _live = true;
      _onRoomUpdate();
      if (publication != null) {
        unawaited(_player.announce('Session started',
            isCurrent: () =>
                mounted &&
                !_closing &&
                identical(_room, room) &&
                room.connectionState == lk.ConnectionState.connected));
      }
      _poll =
          Timer.periodic(const Duration(seconds: 3), (_) => _refreshStatus());
      unawaited(_refreshStatus());
    } catch (e) {
      _error = e.toString();
      _closing = true;
      // Cleanup after startup has settled, including partial connections.
      scheduleMicrotask(() => _stop());
    } finally {
      _starting = false;
      if (mounted) setState(() {});
    }
  }

  void _onRoomUpdate() {
    if (!mounted || _closing) return;
    final room = _room;
    if (room == null) return;
    if (_live && room.connectionState == lk.ConnectionState.disconnected) {
      _error = 'Stream disconnected. Stop the session before starting again.';
      unawaited(_stop());
      return;
    }
    setState(() {
      _video = room.localParticipant?.videoTrackPublications.firstOrNull?.track;
    });
  }

  bool _polling = false;
  Future<void> _refreshStatus() async {
    if (_polling || _closing || _session == null) return;
    _polling = true;
    try {
      final status = await _api.getSessionStatus(_session!.id);
      if (_closing || !mounted) return;
      if (status['status'] == 'stopped') {
        _error = 'Session was stopped by the server.';
        unawaited(_stop());
        return;
      }
      setState(() {
        final last = status['last_frame_at'];
        final fresh = last != null &&
            DateTime.now()
                    .toUtc()
                    .difference(DateTime.parse(last as String).toUtc())
                    .inSeconds <
                10;
        final count = status['saved_frame_count'] as int? ?? 0;
        _frames = fresh
            ? 'Recent capture: $count frames saved'
            : count > 0
                ? '$count frames saved. No recent capture.'
                : 'Waiting for saved frames';
      });
    } catch (e) {
      if (mounted && !_closing) {
        setState(() {
          _frames = 'Frame status unavailable';
          if (e is ApiException && e.statusCode == 401) {
            _error =
                'Session expired. Please sign in again from Settings and account.';
          }
        });
        if (e is ApiException && e.statusCode == 401) unawaited(_stop());
      }
    } finally {
      _polling = false;
    }
  }

  Future<void> _stopFromButton() async {
    if (_stopping != null) return;
    final announce = !_starting && _session != null && !AppConfig.useMock;
    final epoch = _announcementEpoch;
    if (await _stop(preserveSpeech: announce) && announce && _stopConfirmed) {
      unawaited(_player.announce('Session ended',
          isCurrent: () => mounted && _closing && _announcementEpoch == epoch));
    }
  }

  Future<bool> _stop({bool preserveSpeech = false}) {
    if (_closing && _stopping == null && _session != null) {
      _error = null;
    }
    _closing = true;
    scheduleMicrotask(() {
      if (mounted) setState(() {});
    });
    _poll?.cancel();
    return _stopping ??= _cleanup(preserveSpeech: preserveSpeech);
  }

  Future<bool> _cleanup({required bool preserveSpeech}) async {
    await _startup;
    _recordLimit?.cancel();
    _recording = false;
    _voiceBusy = false;
    _voiceStatus = '';
    final room = _room;
    _room = null;
    room?.removeListener(_onRoomUpdate);
    final failures = <String>[];
    // Attempt each cleanup even when another fails.
    for (final action in <Future<void> Function()>[
      _voice.discard,
      if (!preserveSpeech) _player.stop,
      () async {
        if (room?.connectionState == lk.ConnectionState.connected) {
          await room?.localParticipant?.setCameraEnabled(false);
        }
      },
      () async {
        if (room?.connectionState == lk.ConnectionState.connected) {
          await room?.localParticipant?.setMicrophoneEnabled(false);
        }
      },
      () async {
        if (room?.connectionState != lk.ConnectionState.disconnected) {
          await room?.disconnect();
        }
      },
      () async {
        await room?.dispose();
      },
    ]) {
      try {
        await action();
      } catch (_) {
        failures.add('Camera cleanup failed');
      }
    }
    final session = _session;
    if (session != null) {
      try {
        final stopped = await _api.stopSession(session.id);
        if (stopped['status'] != 'stopped') {
          throw StateError(
              'The server did not confirm that the session stopped.');
        }
        _session = null;
      } catch (e) {
        if (e is ApiException && e.statusCode == 401) {
          failures.add(
              'Session expired. Sign in again using Settings and account, then Sign out.');
        } else if (e is ApiException && e.statusCode == 503) {
          failures.add(
              'The server could not finish disconnecting LiveKit. Retry Stop.');
        } else {
          failures.add(
              'Could not confirm the session stop. Check your connection and retry Stop.');
        }
      }
    }
    _live = false;
    _video = null;
    _stopConfirmed = session != null && _session == null && failures.isEmpty;
    if (failures.isNotEmpty) _error = failures.join(' ');
    if (mounted) setState(() {});
    if (_session != null) _stopping = null;
    return _session == null;
  }

  bool _leaving = false;
  Future<void> _leave() async {
    if (_leaving) return;
    _leaving = true;
    if (!await _stop() || !mounted) {
      _leaving = false;
      return;
    }
    setState(() => _canPop = true);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted) Navigator.pop(context);
    });
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.paused ||
        state == AppLifecycleState.detached) {
      _announcementEpoch++;
      unawaited(_player.stop());
      unawaited(_stop());
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _recordLimit?.cancel();
    unawaited(_player.stop());
    unawaited(_stop().whenComplete(() async {
      await _recorder.dispose();
      await _player.dispose();
    }));
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final connected =
        _live && _room?.connectionState == lk.ConnectionState.connected;
    final label = AppConfig.useMock
        ? 'MOCK session'
        : _closing && (_session != null || _starting)
            ? 'Stopping camera...'
            : connected
                ? 'LIVE - camera publishing'
                : _starting
                    ? 'Connecting camera...'
                    : _live
                        ? 'Reconnecting...'
                        : 'Camera stopped';
    return PopScope(
      canPop: _canPop,
      onPopInvokedWithResult: (didPop, result) {
        if (!didPop && Navigator.of(context).canPop()) unawaited(_leave());
      },
      child: Scaffold(
        appBar: AppBar(
            title: const Text('AI Vision Assistant',
                overflow: TextOverflow.ellipsis,
                style: TextStyle(fontSize: 18)),
            automaticallyImplyLeading: false,
            actions: [
              PopupMenuButton<String>(
                tooltip: 'Settings and account',
                onSelected: (value) {
                  if (value == 'sharing') {
                    Navigator.push(
                        context,
                        MaterialPageRoute(
                            builder: (_) => const FamilySharingScreen()));
                  } else {
                    unawaited(_signOut());
                  }
                },
                itemBuilder: (_) => const [
                  PopupMenuItem(
                      value: 'sharing', child: Text('Family sharing')),
                  PopupMenuItem(value: 'logout', child: Text('Sign out')),
                ],
              ),
            ]),
        body: SafeArea(
            child: ListView(padding: const EdgeInsets.all(24), children: [
          FilledButton.icon(
            onPressed: (_starting || _session != null || _live
                ? () => unawaited(_stopFromButton())
                : () => unawaited(_begin())),
            icon: Icon(_session != null || _live
                ? Icons.stop_circle_outlined
                : Icons.videocam_outlined),
            label: Text(_starting
                ? 'Cancel starting session'
                : _session != null || _live
                    ? 'Stop Live Session'
                    : 'Start Live Session'),
          ),
          const SizedBox(height: 24),
          Container(
            padding: const EdgeInsets.all(24),
            decoration: BoxDecoration(
              color: Theme.of(context).colorScheme.surface,
              borderRadius: BorderRadius.circular(20),
              border: Border.all(
                  color: Theme.of(context).colorScheme.outlineVariant),
            ),
            child:
                Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Semantics(
                  header: true,
                  child: Text('Your camera',
                      style: Theme.of(context).textTheme.headlineMedium)),
              const SizedBox(height: 12),
              Semantics(
                  liveRegion: true,
                  child: Text(label,
                      style: Theme.of(context).textTheme.titleLarge)),
              const SizedBox(height: 8),
              Text(
                  connected
                      ? 'Ask a question with the microphone below.'
                      : 'Start a session when you are ready.',
                  style: Theme.of(context).textTheme.bodyLarge),
            ]),
          ),
          if (_error != null) ...[
            const SizedBox(height: 16),
            Semantics(
                liveRegion: true,
                child: Container(
                  padding: const EdgeInsets.all(16),
                  decoration: BoxDecoration(
                      color: Theme.of(context).colorScheme.errorContainer,
                      borderRadius: BorderRadius.circular(12)),
                  child: Text(_error!,
                      style: TextStyle(
                          color:
                              Theme.of(context).colorScheme.onErrorContainer)),
                )),
          ],
          const SizedBox(height: 24),
          OutlinedButton.icon(
            onPressed:
                connected && !_closing && !_voiceBusy ? _toggleVoice : null,
            icon: Icon(_recording ? Icons.stop : Icons.mic_none, size: 32),
            label: Text(
                _recording ? 'Stop and send question' : 'Ask with microphone'),
          ),
          const SizedBox(height: 16),
          Semantics(
              liveRegion: true,
              child: Text(_voiceStatus,
                  style: Theme.of(context).textTheme.titleLarge)),
          if (_answer != null && AnswerPlaybackService.canPlay(_answer!))
            TextButton.icon(
                onPressed: _recording || _voiceBusy || _closing
                    ? null
                    : () => _playAnswer(_answer!),
                icon: const Icon(Icons.volume_up_outlined),
                label: const Text('Replay answer')),
          if (_video != null) ...[
            const SizedBox(height: 24),
            ExcludeSemantics(
                child: ClipRRect(
              borderRadius: BorderRadius.circular(16),
              child:
                  SizedBox(height: 160, child: lk.VideoTrackRenderer(_video!)),
            )),
          ],
          if (_live) ...[
            const SizedBox(height: 12),
            Text(_frames, style: Theme.of(context).textTheme.bodyMedium),
          ],
          if (_error is String && _error!.contains('sign in'))
            TextButton(
                onPressed: _signOut, child: const Text('Return to sign in')),
        ])),
      ),
    );
  }
}
