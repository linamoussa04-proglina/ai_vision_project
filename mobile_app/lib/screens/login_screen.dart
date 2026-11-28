import 'package:flutter/material.dart';
import '../api/api_client.dart';
import 'live_camera_screen.dart';
import 'dart:convert';

class LoginScreen extends StatefulWidget {
  final String? initialMessage;
  const LoginScreen({super.key, this.initialMessage});
  @override
  State<LoginScreen> createState() => _LoginScreenState();
}

class _LoginScreenState extends State<LoginScreen> {
  final _userCtrl = TextEditingController();
  final _passCtrl = TextEditingController();
  final _cameraCtrl = TextEditingController();
  String _error = "";
  String _notice = "";
  bool _loading = false;
  bool _registering = false;
  bool _pairing = false;
  String _role = 'camera_user';
  bool _obscurePassword = true;

  @override
  void initState() {
    super.initState();
    _error = widget.initialMessage ?? '';
  }

  String? _validation() {
    final username = _userCtrl.text.trim();
    if (!RegExp(r'^[a-zA-Z0-9_.-]{1,80}$').hasMatch(username)) {
      return 'Username: use 1-80 letters, numbers, dots, underscores or hyphens.';
    }
    if (_passCtrl.text.runes.length < 8 ||
        utf8.encode(_passCtrl.text).length > 72) {
      return 'Password: use at least 8 characters and at most 72 UTF-8 bytes.';
    }
    return null;
  }

  Future<void> _login() async {
    setState(() {
      _loading = true;
      _error = "";
    });
    try {
      final result =
          await ApiClient.instance.login(_userCtrl.text.trim(), _passCtrl.text);
      if (result['role'] != 'camera_user') {
        await ApiClient.instance.clearSession();
        throw StateError(
            'Sign in with a camera account. Family accounts use the dashboard.');
      }
      if (!mounted) return;
      Navigator.pushReplacement(
          context, MaterialPageRoute(builder: (_) => const LiveCameraScreen()));
    } catch (e) {
      if (mounted) setState(() => _error = e.toString());
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _register() async {
    setState(() {
      _loading = true;
      _error = "";
    });
    try {
      final validation = _validation();
      if (validation != null) throw ApiException(validation);
      await ApiClient.instance
          .register(_userCtrl.text.trim(), _passCtrl.text, role: _role);
      if (!mounted) return;
      setState(() {
        _registering = false;
        _pairing = _role == 'family_member';
      });
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(_role == 'camera_user'
              ? 'Account created. Sign in to start your camera.'
              : 'Family account created. Request access below.')));
    } catch (e) {
      if (mounted) setState(() => _error = e.toString());
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _pair() async {
    if (_cameraCtrl.text.trim().isEmpty) {
      setState(() => _error = 'Enter the camera user’s username.');
      return;
    }
    setState(() {
      _loading = true;
      _error = '';
      _notice = '';
    });
    try {
      final link = await ApiClient.instance
          .pairFamilyAccount(_userCtrl.text, _passCtrl.text, _cameraCtrl.text);
      if (!mounted) return;
      _passCtrl.clear();
      setState(() {
        _notice = link['status'] == 'approved'
            ? 'Access approved. Sign in to the family dashboard.'
            : 'The camera user must approve access in Family sharing. Use this account to sign in to the family dashboard.';
      });
    } catch (e) {
      if (mounted) setState(() => _error = e.toString());
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  @override
  void dispose() {
    _userCtrl.dispose();
    _passCtrl.dispose();
    _cameraCtrl.dispose();
    super.dispose();
  }

  void _submit() {
    if (_loading) return;
    FocusScope.of(context).unfocus();
    if (_registering) {
      _register();
    } else if (_pairing) {
      _pair();
    } else {
      _login();
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final colors = theme.colorScheme;
    return Scaffold(
      body: SafeArea(
        child: FocusTraversalGroup(
          policy: ReadingOrderTraversalPolicy(),
          child: LayoutBuilder(builder: (context, constraints) {
            return SingleChildScrollView(
              keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
              padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 32),
              child: Center(
                child: ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 480),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      Row(children: [
                        ExcludeSemantics(
                            child: Container(
                          padding: const EdgeInsets.all(12),
                          decoration: BoxDecoration(
                              color: colors.primary,
                              borderRadius: BorderRadius.circular(16)),
                          child: Icon(Icons.visibility_outlined,
                              color: colors.onPrimary, size: 28),
                        )),
                        const SizedBox(width: 16),
                        Expanded(
                            child: Text('AI Vision Assistant',
                                style: theme.textTheme.titleLarge)),
                      ]),
                      const SizedBox(height: 32),
                      Semantics(
                          header: true,
                          child: Text(
                            _registering
                                ? 'Create your account'
                                : _pairing
                                    ? 'Set up family sharing'
                                    : 'Welcome back',
                            style: theme.textTheme.headlineMedium,
                          )),
                      const SizedBox(height: 8),
                      Text(
                          _registering
                              ? 'Choose your account type to get started.'
                              : _pairing
                                  ? 'Enter your family account credentials and the camera user’s username.'
                                  : 'Sign in to start your live camera session.',
                          style: theme.textTheme.bodyLarge),
                      const SizedBox(height: 24),
                      Container(
                        padding: const EdgeInsets.all(24),
                        decoration: BoxDecoration(
                          color: colors.surface,
                          border: Border.all(color: colors.outlineVariant),
                          borderRadius: BorderRadius.circular(20),
                        ),
                        child: AutofillGroup(
                            child: Column(
                          crossAxisAlignment: CrossAxisAlignment.stretch,
                          children: [
                            TextField(
                              controller: _userCtrl,
                              enabled: !_loading,
                              autocorrect: false,
                              enableSuggestions: false,
                              autofillHints: const [AutofillHints.username],
                              textInputAction: TextInputAction.next,
                              decoration: InputDecoration(
                                labelText: 'Username',
                                helperText: _registering
                                    ? '1-80 letters, numbers, dots, underscores or hyphens.'
                                    : null,
                                helperMaxLines: 4,
                              ),
                            ),
                            const SizedBox(height: 24),
                            TextField(
                              controller: _passCtrl,
                              enabled: !_loading,
                              obscureText: _obscurePassword,
                              autocorrect: false,
                              enableSuggestions: false,
                              autofillHints: [
                                _registering
                                    ? AutofillHints.newPassword
                                    : AutofillHints.password
                              ],
                              textInputAction: _pairing
                                  ? TextInputAction.next
                                  : TextInputAction.done,
                              onSubmitted: _pairing ? null : (_) => _submit(),
                              decoration: InputDecoration(
                                labelText: 'Password',
                                helperText: _registering
                                    ? 'At least 8 characters.'
                                    : null,
                                helperMaxLines: 4,
                                suffixIcon: IconButton(
                                  tooltip: _obscurePassword
                                      ? 'Show password'
                                      : 'Hide password',
                                  onPressed: _loading
                                      ? null
                                      : () => setState(() =>
                                          _obscurePassword = !_obscurePassword),
                                  icon: Icon(_obscurePassword
                                      ? Icons.visibility_outlined
                                      : Icons.visibility_off_outlined),
                                ),
                              ),
                            ),
                            if (_pairing) ...[
                              const SizedBox(height: 24),
                              TextField(
                                controller: _cameraCtrl,
                                enabled: !_loading,
                                autocorrect: false,
                                decoration: const InputDecoration(
                                    labelText: 'Camera username'),
                                onSubmitted: (_) => _submit(),
                              ),
                            ],
                            if (_registering) ...[
                              const SizedBox(height: 24),
                              DropdownButtonFormField<String>(
                                initialValue: _role,
                                isExpanded: true,
                                decoration: const InputDecoration(
                                    labelText: 'Account type'),
                                items: const [
                                  DropdownMenuItem(
                                      value: 'camera_user',
                                      child: Text('Camera user')),
                                  DropdownMenuItem(
                                      value: 'family_member',
                                      child: Text('Family member')),
                                ],
                                onChanged: _loading
                                    ? null
                                    : (value) => setState(() => _role = value!),
                              ),
                              const SizedBox(height: 12),
                              Text(
                                  _role == 'camera_user'
                                      ? 'Use the camera app. You choose who can view your sessions.'
                                      : 'Use the family dashboard. Camera access requires their approval.',
                                  style: theme.textTheme.bodyMedium),
                            ],
                            if (_error.isNotEmpty) ...[
                              const SizedBox(height: 24),
                              Semantics(
                                  liveRegion: true,
                                  child: Container(
                                    padding: const EdgeInsets.all(16),
                                    decoration: BoxDecoration(
                                        color: colors.errorContainer,
                                        borderRadius:
                                            BorderRadius.circular(12)),
                                    child: Text(_error,
                                        style: TextStyle(
                                            color: colors.onErrorContainer)),
                                  )),
                            ],
                            const SizedBox(height: 24),
                            if (_notice.isNotEmpty)
                              Semantics(liveRegion: true, child: Text(_notice)),
                            FilledButton(
                              onPressed: _loading ? null : _submit,
                              child: Text(_loading
                                  ? (_registering
                                      ? 'Creating account...'
                                      : _pairing
                                          ? 'Requesting access...'
                                          : 'Signing in...')
                                  : (_registering
                                      ? 'Create account'
                                      : _pairing
                                          ? 'Request access'
                                          : 'Sign in')),
                            ),
                            if (_loading) ...[
                              const SizedBox(height: 12),
                              Semantics(
                                  liveRegion: true,
                                  child: Text(
                                      _registering
                                          ? 'Creating your account. Please wait.'
                                          : _pairing
                                              ? 'Requesting access. Please wait.'
                                              : 'Signing you in. Please wait.',
                                      textAlign: TextAlign.center)),
                            ],
                            const SizedBox(height: 12),
                            TextButton(
                              onPressed: _loading
                                  ? null
                                  : () => setState(() {
                                        if (_pairing) {
                                          _pairing = false;
                                          _passCtrl.clear();
                                        } else {
                                          _registering = !_registering;
                                        }
                                        _obscurePassword = true;
                                        _error = '';
                                        _notice = '';
                                      }),
                              child: Text(_registering || _pairing
                                  ? 'Back to sign in'
                                  : 'Create an account'),
                            ),
                            if (!_registering && !_pairing)
                              TextButton(
                                onPressed: _loading
                                    ? null
                                    : () => setState(() {
                                          _pairing = true;
                                          _passCtrl.clear();
                                          _error = '';
                                          _notice = '';
                                          _obscurePassword = true;
                                        }),
                                child: const Text('Set up family sharing'),
                              ),
                          ],
                        )),
                      ),
                    ],
                  ),
                ),
              ),
            );
          }),
        ),
      ),
    );
  }
}
