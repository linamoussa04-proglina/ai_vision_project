import 'dart:async';
import 'dart:io';

import 'package:ai_vision_mobile/models/answer.dart';
import 'package:ai_vision_mobile/services/answer_playback_service.dart';
import 'package:ai_vision_mobile/services/audio_recorder_service.dart';
import 'package:ai_vision_mobile/services/voice_question_audio.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';

class FakeRecorder implements AudioRecorderService {
  FakeRecorder(this.events);

  final List<String> events;
  final stopRequested = Completer<void>();
  bool permission = true;
  Completer<String?>? finishing;

  @override
  bool isRecording = false;

  @override
  Future<bool> hasPermission() async {
    events.add('permission');
    return permission;
  }

  @override
  Future<void> start() async {
    events.add('recording started');
    isRecording = true;
  }

  @override
  Future<String?> stop() async {
    if (!isRecording) return null;
    stopRequested.complete();
    final path = await finishing?.future;
    isRecording = false;
    events.add('recorder finalized');
    return path;
  }

  @override
  Future<void> dispose() async {}
}

class FakeSpeech {
  FakeSpeech(this.events);

  final List<String> events;
  final started = <String, Completer<void>>{};
  final finishing = <String, Completer<int>>{};
  bool available = true;
  bool awaitsCompletion = false;

  Future<void> waitFor(String text) =>
      started.putIfAbsent(text, Completer<void>.new).future;

  Future<Object?> handle(MethodCall call) async {
    switch (call.method) {
      case 'awaitSpeakCompletion':
        awaitsCompletion = call.arguments == true;
        return 1;
      case 'setLanguage':
        return available ? 1 : 0;
      case 'speak':
        expect(awaitsCompletion, isTrue);
        final args = call.arguments;
        final text = (args is Map ? args['text'] : args) as String;
        events.add(text);
        final done = finishing[text] = Completer<int>();
        started.putIfAbsent(text, Completer<void>.new).complete();
        return done.future;
      case 'stop':
        for (final done in finishing.values) {
          if (!done.isCompleted) done.complete(0);
        }
        return 1;
      default:
        throw MissingPluginException(call.method);
    }
  }

  void finish(String text) => finishing[text]!.complete(1);
}

bool current() => true;

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  const channel = MethodChannel('flutter_tts');
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;

  late List<String> events;
  late FakeSpeech speech;
  late FakeRecorder recorder;
  late AnswerPlaybackService playback;
  late VoiceQuestionAudio audio;
  late Directory directory;

  setUp(() async {
    events = [];
    speech = FakeSpeech(events);
    recorder = FakeRecorder(events);
    playback = AnswerPlaybackService();
    audio = VoiceQuestionAudio(recorder, playback);
    directory = await Directory.systemTemp.createTemp('voice_announcements_');
    messenger.setMockMethodCallHandler(channel, speech.handle);
  });

  tearDown(() async {
    await playback.dispose();
    final finishing = recorder.finishing;
    if (finishing != null && !finishing.isCompleted) finishing.complete(null);
    await audio.discard();
    messenger.setMockMethodCallHandler(channel, null);
    await directory.delete(recursive: true);
  });

  test('speech, recording, accepted upload, and answer play in order',
      () async {
    final opened = playback.announce('Session started', isCurrent: current);
    await speech.waitFor('Session started');
    final recording = audio.start(isCurrent: current);
    expect(events, ['Session started', 'permission']);
    speech.finish('Session started');
    await opened;
    await speech.waitFor('Listening');
    expect(recorder.isRecording, isFalse);
    speech.finish('Listening');
    expect(await recording, isTrue);
    expect(recorder.isRecording, isTrue);

    final file = await File('${directory.path}/question.m4a').writeAsBytes([1]);
    recorder.finishing = Completer<String?>();
    final uploading = Completer<void>();
    final accepted = Completer<Map<String, dynamic>>();
    final submitted = audio.submit(
      isCurrent: current,
      onRecordingStopped: () => events.add('recording stopped'),
      upload: (path) async {
        expect(path, file.path);
        events.add('upload');
        uploading.complete();
        return accepted.future;
      },
    );
    await recorder.stopRequested.future;
    expect(events,
        ['Session started', 'permission', 'Listening', 'recording started']);
    recorder.finishing!.complete(file.path);
    await uploading.future;
    expect(events, isNot(contains('Processing')));
    accepted.complete({'id': 'question', 'status': 'pending'});
    expect(await submitted, 'question');
    expect(await file.exists(), isFalse);
    await speech.waitFor('Processing');

    final answer = playback.play(Answer(
      questionId: 'question',
      answerText: 'The door is open.',
      language: 'en',
      isUncertain: false,
      evidence: [],
      status: 'completed',
    ));
    final ended = playback.announce('Session ended', isCurrent: current);
    expect(events.last, 'Processing');
    speech.finish('Processing');
    await speech.waitFor('The door is open.');
    expect(events.last, 'The door is open.');
    speech.finish('The door is open.');
    await answer;
    await speech.waitFor('Session ended');
    speech.finish('Session ended');
    await ended;
    expect(events, [
      'Session started',
      'permission',
      'Listening',
      'recording started',
      'recorder finalized',
      'recording stopped',
      'upload',
      'Processing',
      'The door is open.',
      'Session ended',
    ]);
  });

  test('denied permission prevents Listening and recorder startup', () async {
    recorder.permission = false;
    await expectLater(audio.start(isCurrent: current), throwsStateError);
    expect(events, ['permission']);
  });

  test('speech from another screen waits for the microphone to close',
      () async {
    final recording = audio.start(isCurrent: current);
    await speech.waitFor('Listening');
    speech.finish('Listening');
    expect(await recording, isTrue);
    final otherScreen = AnswerPlaybackService();
    final announcement =
        otherScreen.announce('Session started', isCurrent: current);
    addTearDown(otherScreen.dispose);
    recorder.finishing = Completer<String?>();
    final discarded = audio.discard();
    await recorder.stopRequested.future;
    expect(events, ['permission', 'Listening', 'recording started']);
    recorder.finishing!.complete(null);
    await discarded;
    await speech.waitFor('Session started');
    expect(events.lastIndexOf('recorder finalized'),
        lessThan(events.lastIndexOf('Session started')));
    speech.finish('Session started');
    await announcement;
  });

  test('cancelling pending Listening does not start the recorder', () async {
    final recording = audio.start(isCurrent: current);
    await speech.waitFor('Listening');
    await playback.stop();
    expect(await recording, isFalse);
    expect(events, ['permission', 'Listening']);
  });

  test('unavailable speech does not prevent recording or accepted upload',
      () async {
    speech.available = false;
    expect(await audio.start(isCurrent: current), isTrue);
    final file = await File('${directory.path}/question.m4a').writeAsBytes([1]);
    recorder.finishing = Completer<String?>()..complete(file.path);
    expect(
      await audio.submit(
        isCurrent: current,
        onRecordingStopped: () => events.add('recording stopped'),
        upload: (_) async => {'id': 'accepted', 'status': 'pending'},
      ),
      'accepted',
    );
    expect(events, [
      'permission',
      'recording started',
      'recorder finalized',
      'recording stopped'
    ]);
    expect(await file.exists(), isFalse);
  });

  for (final empty in [true, false]) {
    test(
        'Processing is skipped for ${empty ? 'missing audio' : 'a rejected upload'}',
        () async {
      final recording = audio.start(isCurrent: current);
      await speech.waitFor('Listening');
      speech.finish('Listening');
      expect(await recording, isTrue);
      final file = File('${directory.path}/question.m4a');
      if (!empty) await file.writeAsBytes([1]);
      recorder.finishing = Completer<String?>()
        ..complete(empty ? null : file.path);
      await expectLater(
          audio.submit(
            isCurrent: current,
            onRecordingStopped: () {},
            upload: (_) async {
              expect(empty, isFalse);
              throw StateError('Rejected upload');
            },
          ),
          throwsStateError);
      expect(events, isNot(contains('Processing')));
      expect(await file.exists(), isFalse);
    });
  }
}
