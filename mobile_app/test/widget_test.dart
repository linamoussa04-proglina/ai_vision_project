import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:ai_vision_mobile/main.dart';
import 'package:ai_vision_mobile/api/api_client.dart';
import 'package:ai_vision_mobile/screens/family_sharing_screen.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

void main() {
  setUp(() => FlutterSecureStorage.setMockInitialValues({}));

  testWidgets('No saved session opens accessible sign in, not camera',
      (tester) async {
    await tester.pumpWidget(const AiVisionApp());
    await tester.pumpAndSettle();
    expect(find.text('Sign in'), findsOneWidget);
    expect(find.text('AI Vision Assistant'), findsOneWidget);
    expect(find.text('Start Live Session'), findsNothing);
  });

  testWidgets('Registration validates before contacting backend',
      (tester) async {
    await tester.pumpWidget(const AiVisionApp());
    await tester.pumpAndSettle();
    await tester.tap(find.text('Create an account'));
    await tester.pumpAndSettle();
    expect(find.text('Account type'), findsOneWidget);
    await tester.enterText(find.byType(TextField).first, 'bad username');
    await tester.enterText(find.byType(TextField).last, 'short');
    await tester.ensureVisible(find.text('Create account'));
    await tester.tap(find.text('Create account'));
    await tester.pumpAndSettle();
    expect(find.textContaining('Username: use'), findsOneWidget);
    expect(find.text('Start Live Session'), findsNothing);
  });

  testWidgets(
      'Family signup creates an account and directs requests to the dashboard',
      (tester) async {
    final requests = <String>[];
    await http.runWithClient(() async {
      await tester.pumpWidget(const AiVisionApp());
      await tester.pumpAndSettle();
      expect(find.text('Set up family sharing'), findsNothing);
      await tester.tap(find.text('Create an account'));
      await tester.pumpAndSettle();
      final accountType = find.byType(DropdownButtonFormField<String>);
      await tester.ensureVisible(accountType);
      await tester.tap(accountType);
      await tester.pumpAndSettle();
      await tester.tap(find.text('Family member').last);
      await tester.pumpAndSettle();
      await tester.enterText(find.byType(TextField).first, 'new_family');
      await tester.enterText(find.byType(TextField).last, 'sample-password');
      await tester.ensureVisible(find.text('Create account'));
      await tester.tap(find.text('Create account'));
      await tester.pumpAndSettle();
      expect(requests, ['POST /api/family/register']);
      expect(
          find.textContaining(
              'Sign in to the family dashboard to request camera access'),
          findsOneWidget);
      expect(find.text('Camera username'), findsNothing);
      expect(find.text('Request access'), findsNothing);
      expect(find.text('Start Live Session'), findsNothing);
    },
        () => MockClient((request) async {
              requests.add('${request.method} ${request.url.path}');
              return http.Response('{}', 200);
            }));
  });

  testWidgets('Owner can approve and revoke an existing family request',
      (tester) async {
    var status = 'pending';
    final actions = <String>[];
    await http.runWithClient(() async {
      await tester.pumpWidget(const MaterialApp(home: FamilySharingScreen()));
      await tester.pumpAndSettle();
      expect(find.text('family: pending'), findsOneWidget);
      await tester.tap(find.text('Approve sharing'));
      await tester.pumpAndSettle();
      expect(find.text('family: approved'), findsOneWidget);
      await tester.tap(find.text('Revoke / retry'));
      await tester.pumpAndSettle();
      expect(find.text('family: revoked'), findsOneWidget);
      expect(actions, ['approve', 'revoke']);
      expect(find.text('Request access'), findsNothing);
    },
        () => MockClient((request) async {
              if (request.method == 'POST') {
                final action = request.url.pathSegments.last;
                expect(request.url.path, '/api/family-links/link/$action');
                actions.add(action);
                status = action == 'approve' ? 'approved' : 'revoked';
                return http.Response('{}', 200);
              }
              expect(request.url.path, '/api/family-links');
              return http.Response(
                  '[{"id":"link","family_username":"family","status":"$status"}]',
                  200);
            }));
  });

  testWidgets('Password visibility has explicit accessible labels',
      (tester) async {
    await tester.pumpWidget(const AiVisionApp());
    await tester.pumpAndSettle();
    expect(find.byTooltip('Show password'), findsOneWidget);
    expect(tester.widget<TextField>(find.byType(TextField).last).obscureText,
        isTrue);
    await tester.tap(find.byTooltip('Show password'));
    await tester.pump();
    expect(find.byTooltip('Hide password'), findsOneWidget);
    expect(tester.widget<TextField>(find.byType(TextField).last).obscureText,
        isFalse);
  });

  testWidgets('Small screen and enlarged text keep registration reachable',
      (tester) async {
    tester.view.physicalSize = const Size(320, 800);
    tester.view.devicePixelRatio = 1;
    tester.platformDispatcher.textScaleFactorTestValue = 2;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
    await tester.pumpWidget(const AiVisionApp());
    await tester.pumpAndSettle();
    await tester.ensureVisible(find.text('Create an account'));
    await tester.tap(find.text('Create an account'));
    await tester.pumpAndSettle();
    await tester.ensureVisible(find.text('Create account'));
    expect(find.text('Create account').hitTestable(), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('Authentication controls meet touch target and label guidelines',
      (tester) async {
    final semantics = tester.ensureSemantics();
    try {
      await tester.pumpWidget(const AiVisionApp());
      await tester.pumpAndSettle();
      await expectLater(tester, meetsGuideline(androidTapTargetGuideline));
      await expectLater(tester, meetsGuideline(labeledTapTargetGuideline));
      await expectLater(tester, meetsGuideline(textContrastGuideline));
      await tester.tap(find.text('Create an account'));
      await tester.pumpAndSettle();
      await tester.ensureVisible(find.text('Create account'));
      await expectLater(tester, meetsGuideline(androidTapTargetGuideline));
      await expectLater(tester, meetsGuideline(labeledTapTargetGuideline));
      await expectLater(tester, meetsGuideline(textContrastGuideline));
    } finally {
      semantics.dispose();
    }
  });

  test('Clearing session removes securely stored token', () async {
    FlutterSecureStorage.setMockInitialValues({'access_token': 'saved-token'});
    await ApiClient.instance.clearSession();
    expect(
        await const FlutterSecureStorage().read(key: 'access_token'), isNull);
    expect(await ApiClient.instance.restoreSession(), isFalse);
  });
}
