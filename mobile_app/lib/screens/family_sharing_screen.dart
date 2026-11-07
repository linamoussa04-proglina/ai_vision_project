import 'package:flutter/material.dart';
import '../api/api_client.dart';
import '../config/app_config.dart';

class FamilySharingScreen extends StatefulWidget {
  const FamilySharingScreen({super.key});
  @override
  State<FamilySharingScreen> createState() => _FamilySharingScreenState();
}

class _FamilySharingScreenState extends State<FamilySharingScreen> {
  List<Map<String, dynamic>> _links = [];
  String? _error;
  bool _busy = false;
  @override
  void initState() {
    super.initState();
    _refresh();
  }

  Future<void> _refresh() async {
    setState(() => _busy = true);
    try {
      final links = await ApiClient.instance.familyLinks();
      if (mounted) {
        setState(() {
          _links = links;
          _error = null;
        });
      }
    } catch (e) {
      if (mounted) setState(() => _error = e.toString());
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _change(String id, bool approve) async {
    setState(() => _busy = true);
    try {
      await ApiClient.instance.changeFamilyLink(id, approve);
      await _refresh();
    } catch (e) {
      if (mounted) setState(() => _error = e.toString());
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('Family sharing')),
        body: ListView(padding: const EdgeInsets.all(24), children: [
          const ListTile(
              title: Text(
                  'Sharing is off until you approve a request. Revoking disconnects family viewing.')),
          if (AppConfig.useMock)
            const ListTile(title: Text('MOCK MODE ? no real consent changes')),
          if (_error != null)
            Semantics(
                liveRegion: true,
                child: ListTile(
                    title: Text(_error!,
                        style: TextStyle(
                            color: Theme.of(context).colorScheme.error)))),
          TextButton(
              onPressed: _busy ? null : _refresh,
              child: const Text('Refresh requests')),
          for (final link in _links)
            ListTile(
              title: Text('${link['family_username']}: ${link['status']}'),
              subtitle: Wrap(spacing: 12, runSpacing: 8, children: [
                TextButton(
                    onPressed: _busy || link['status'] == 'approved'
                        ? null
                        : () => _change(link['id'] as String, true),
                    child: const Text('Approve sharing')),
                TextButton(
                    onPressed: _busy
                        ? null
                        : () => _change(link['id'] as String, false),
                    child: const Text('Revoke / retry')),
              ]),
            ),
        ]),
      );
}
