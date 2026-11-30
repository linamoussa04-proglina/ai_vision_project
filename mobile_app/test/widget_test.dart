import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:ai_vision_mobile/main.dart';
import 'package:ai_vision_mobile/api/api_client.dart';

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

  testWidgets('Family setup opens only the pairing form', (tester) async {
    await tester.pumpWidget(const AiVisionApp());
    await tester.pumpAndSettle();
    await tester.ensureVisible(find.text('Set up family sharing'));
    await tester.tap(find.text('Set up family sharing'));
    await tester.pumpAndSettle();
    expect(find.text('Camera username'), findsOneWidget);
    expect(find.text('Request access'), findsOneWidget);
    expect(find.text('Start Live Session'), findsNothing);
    await tester.ensureVisible(find.text('Back to sign in'));
    await tester.tap(find.text('Back to sign in'));
    await tester.pumpAndSettle();
    expect(find.text('Sign in'), findsOneWidget);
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
