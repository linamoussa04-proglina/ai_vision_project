import 'package:flutter/material.dart';

class SessionHistoryScreen extends StatelessWidget {
  const SessionHistoryScreen({super.key});

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('Session history')),
      body: const Center(
        child: Text('Wire to GET /api/sessions/{id}/questions once available.\nMock data pending.'),
      ),
    );
  }
}