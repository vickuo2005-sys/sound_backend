import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';

import 'relay_server.dart';

void main() => runApp(const RelayApp());

class RelayApp extends StatelessWidget {
  const RelayApp({super.key});

  @override
  Widget build(BuildContext context) => MaterialApp(
    title: 'Android BR Simulator',
    theme: ThemeData(colorSchemeSeed: Colors.teal),
    home: const RelayPage(),
  );
}

class RelayPage extends StatefulWidget {
  const RelayPage({super.key});

  @override
  State<RelayPage> createState() => _RelayPageState();
}

class _RelayPageState extends State<RelayPage> with WidgetsBindingObserver {
  final _gatewayIp = TextEditingController();
  final _gatewayPort = TextEditingController(text: '8765');
  final _relayPort = TextEditingController(text: '8767');
  final _token = TextEditingController();
  RelayServer? _relay;
  bool _starting = false;
  bool _foreground = true;
  bool _listening = false;
  String _banner = '請輸入 Gateway 連線資料';
  String _addresses = '';
  Map<String, Object?>? _timing;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  Future<void> _start() async {
    setState(() => _starting = true);
    RelayServer? relay;
    try {
      final gateway = gatewayEndpoint(
        _gatewayIp.text,
        int.tryParse(_gatewayPort.text.trim()) ?? 0,
      );
      final port = int.tryParse(_relayPort.text.trim()) ?? 0;
      if (port < 1 || port > 65535) {
        throw const FormatException('BR 連接埠必須介於 1 到 65535');
      }
      relay = RelayServer(
        gateway: gateway,
        token: _token.text,
        onChange: () {
          if (mounted) setState(() {});
        },
        onTiming: (timing) {
          debugPrint('[GATEWAY_BR] ${jsonEncode(timing)}');
          if (mounted) setState(() => _timing = timing);
        },
      );
      await relay.start(InternetAddress.anyIPv4, port);
      if (!mounted || !_foreground) {
        await relay.close();
        return;
      }
      setState(() {
        _relay = relay;
        _listening = true;
        _timing = null;
        _banner = '監聽中 · /relay';
        _addresses = 'BR 連接埠 $port';
      });
      unawaited(_showAddresses(relay, port));
    } on FormatException catch (error) {
      if (mounted) setState(() => _banner = error.message);
    } on SocketException {
      if (mounted) setState(() => _banner = '無法監聽，請檢查連接埠及 Wi-Fi');
    } finally {
      if (mounted) setState(() => _starting = false);
    }
  }

  Future<void> _showAddresses(RelayServer relay, int port) async {
    try {
      final interfaces = await NetworkInterface.list(
        type: InternetAddressType.IPv4,
      );
      final addresses = interfaces
          .expand((network) => network.addresses)
          .map((address) => '${address.address}:$port')
          .toSet();
      if (mounted && _listening && _relay == relay && addresses.isNotEmpty) {
        setState(() => _addresses = 'BR ${addresses.join(' · ')}');
      }
    } on SocketException {
      // Android's Wi-Fi settings can also show the current IPv4 address.
    }
  }

  Future<void> _stop(String message) async {
    final relay = _relay;
    if (!_listening) return;
    setState(() {
      _listening = false;
      _banner = message;
    });
    await relay?.close();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      _foreground = true;
    } else if (state == AppLifecycleState.hidden ||
        state == AppLifecycleState.paused ||
        state == AppLifecycleState.detached) {
      _foreground = false;
      unawaited(_stop('已停止監聽 · 回前景後請重新啟動'));
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    unawaited(_relay?.close());
    _gatewayIp.dispose();
    _gatewayPort.dispose();
    _relayPort.dispose();
    _token.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final canEdit = !_starting && !_listening;
    final relay = _relay;
    final timing = _timing;
    return Scaffold(
      appBar: AppBar(title: const Text('Android BR Simulator')),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          TextField(
            controller: _gatewayIp,
            enabled: canEdit,
            decoration: const InputDecoration(
              labelText: 'Windows Gateway 私有 IPv4',
            ),
          ),
          TextField(
            controller: _gatewayPort,
            enabled: canEdit,
            keyboardType: TextInputType.number,
            decoration: const InputDecoration(labelText: 'Gateway 連接埠'),
          ),
          TextField(
            controller: _relayPort,
            enabled: canEdit,
            keyboardType: TextInputType.number,
            decoration: const InputDecoration(labelText: 'BR 監聽連接埠'),
          ),
          TextField(
            controller: _token,
            enabled: canEdit,
            obscureText: true,
            autocorrect: false,
            enableSuggestions: false,
            decoration: const InputDecoration(labelText: 'Gateway Token'),
          ),
          const SizedBox(height: 16),
          FilledButton(
            onPressed: _starting
                ? null
                : _listening
                ? () => _stop('已停止監聽')
                : _start,
            child: Text(_listening ? '停止監聽' : '啟動監聽'),
          ),
          Text(_banner),
          if (_listening) Text(_addresses),
          const Divider(),
          Text(
            '接收 ${relay?.received ?? 0} 筆 · Gateway ACK ${relay?.forwarded ?? 0} 筆 · 失敗 ${relay?.failed ?? 0} 筆',
          ),
          const SizedBox(height: 12),
          const Text('節點最近收件（HTTP）'),
          for (final node in const ['node_01', 'node_02'])
            Text('$node  ${_lastSeen(relay?.lastSeen[node])}'),
          if (timing != null) ...[
            const Divider(),
            const Text('最近一次轉送'),
            Text('${timing['device_id']} · ${timing['status']}'),
            Text('Node ${timing['timestamp_ms']} ms'),
            Text('BR 收件 ${timing['br_received_at_ms']} ms'),
            Text('BR 轉送 ${timing['br_forwarded_at_ms']} ms'),
          ],
        ],
      ),
    );
  }

  String _lastSeen(int? milliseconds) {
    if (milliseconds == null) return '尚未收到';
    return DateTime.fromMillisecondsSinceEpoch(
      milliseconds,
    ).toLocal().toString();
  }
}
