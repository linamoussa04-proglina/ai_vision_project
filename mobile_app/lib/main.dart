import 'package:flutter/material.dart';
import 'screens/login_screen.dart';
import 'screens/live_camera_screen.dart';
import 'api/api_client.dart';

void main() {
  runApp(const AiVisionApp());
}

class AiVisionApp extends StatelessWidget {
  const AiVisionApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'AI Vision Assistant',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: const Color(0xFF08776F))
            .copyWith(
                primary: const Color(0xFF08776F),
                onPrimary: Colors.white,
                surface: Colors.white,
                outlineVariant: const Color(0xFFDCE5E7)),
        useMaterial3: true,
        scaffoldBackgroundColor: const Color(0xFFF3F6F6),
        filledButtonTheme: FilledButtonThemeData(
            style: FilledButton.styleFrom(
          minimumSize: const Size(double.infinity, 64),
          padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 16),
          textStyle: const TextStyle(fontSize: 20, fontWeight: FontWeight.w600),
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(8)),
        )),
        textTheme: const TextTheme(
          headlineMedium: TextStyle(
              fontSize: 30,
              fontWeight: FontWeight.w700,
              color: Color(0xFF1D3039),
              height: 1.2),
          titleLarge: TextStyle(
              fontSize: 21,
              fontWeight: FontWeight.w600,
              color: Color(0xFF1D3039)),
          bodyLarge:
              TextStyle(fontSize: 17, height: 1.5, color: Color(0xFF405660)),
          bodyMedium:
              TextStyle(fontSize: 16, height: 1.5, color: Color(0xFF405660)),
        ),
        appBarTheme: const AppBarTheme(
          backgroundColor: Color(0xFFF3F6F6),
          foregroundColor: Color(0xFF1D3039),
          elevation: 0,
          scrolledUnderElevation: 0,
          centerTitle: false,
        ),
        textButtonTheme: TextButtonThemeData(
            style: TextButton.styleFrom(
          minimumSize: const Size(48, 56),
          textStyle: const TextStyle(fontSize: 17, fontWeight: FontWeight.w600),
        )),
        outlinedButtonTheme: OutlinedButtonThemeData(
            style: OutlinedButton.styleFrom(
          minimumSize: const Size(double.infinity, 64),
          padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 16),
          side: const BorderSide(color: Color(0xFF08776F), width: 1.5),
          textStyle: const TextStyle(fontSize: 20, fontWeight: FontWeight.w600),
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(8)),
        )),
        iconButtonTheme: IconButtonThemeData(
            style: IconButton.styleFrom(minimumSize: const Size(56, 56))),
        inputDecorationTheme: InputDecorationTheme(
          filled: true,
          fillColor: const Color(0xFFFAFCFC),
          contentPadding:
              const EdgeInsets.symmetric(horizontal: 16, vertical: 20),
          border: OutlineInputBorder(borderRadius: BorderRadius.circular(12)),
          enabledBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(12),
              borderSide: const BorderSide(color: Color(0xFF70858C))),
          focusedBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(12),
              borderSide: const BorderSide(color: Color(0xFF08776F), width: 2)),
        ),
      ),
      home: const SessionGate(),
    );
  }
}

class SessionGate extends StatefulWidget {
  const SessionGate({super.key});
  @override
  State<SessionGate> createState() => _SessionGateState();
}

class _SessionGateState extends State<SessionGate> {
  late Future<bool> _restore;
  @override
  void initState() {
    super.initState();
    _restore = ApiClient.instance.restoreSession();
  }

  @override
  Widget build(BuildContext context) => FutureBuilder<bool>(
        future: _restore,
        builder: (context, snapshot) {
          if (snapshot.connectionState != ConnectionState.done) {
            return Scaffold(
                body: Center(
                    child: Semantics(
                        liveRegion: true,
                        label: 'Restoring your session',
                        child: const CircularProgressIndicator())));
          }
          if (snapshot.data == true) return const LiveCameraScreen();
          if (snapshot.hasError &&
              (snapshot.error is! ApiException ||
                  (snapshot.error as ApiException).statusCode != 401)) {
            return Scaffold(
                body: SafeArea(
                    child: Padding(
                        padding: const EdgeInsets.all(24),
                        child: Column(
                            mainAxisAlignment: MainAxisAlignment.center,
                            children: [
                              const Text(
                                  'Unable to restore your session. Check your connection.'),
                              FilledButton(
                                  onPressed: () => setState(() {
                                        _restore =
                                            ApiClient.instance.restoreSession();
                                      }),
                                  child: const Text('Retry')),
                            ]))));
          }
          return LoginScreen(initialMessage: snapshot.error?.toString());
        },
      );
}
