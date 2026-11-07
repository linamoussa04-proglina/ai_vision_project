import 'package:flutter/material.dart';
import 'live_camera_screen.dart';

// Preserve the existing route name for integrations.
class HomeScreen extends StatelessWidget {
  const HomeScreen({super.key});
  @override
  Widget build(BuildContext context) => const LiveCameraScreen();
}
