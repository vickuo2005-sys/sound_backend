import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

const relayNodeIds = {'node_01', 'node_02', 'node_03', 'node_04'};
const _latencyDiagnostics = bool.fromEnvironment('GATEWAY_LATENCY_DIAGNOSTICS');
const _bodyLimit = 16 * 1024;

Uri gatewayEndpoint(String host, int port) {
  final octets = host.trim().split('.').map(int.tryParse).toList();
  if (octets.length != 4 ||
      octets.any((part) => part == null || part < 0 || part > 255) ||
      port < 1 ||
      port > 65535) {
    throw const FormatException('請輸入 Windows Gateway 的 IPv4 位址和連接埠');
  }
  final first = octets[0]!;
  final second = octets[1]!;
  if (!(first == 10 ||
      (first == 172 && second >= 16 && second <= 31) ||
      (first == 192 && second == 168))) {
    throw const FormatException('Windows Gateway 位址須為測試網路的私有 IPv4');
  }
  return Uri(
    scheme: 'http',
    host: octets.join('.'),
    port: port,
    path: '/v1/reports',
  );
}

Future<Uint8List> _readBody(Stream<List<int>> stream) async {
  final bytes = BytesBuilder(copy: false);
  await for (final chunk in stream) {
    if (bytes.length + chunk.length > _bodyLimit) throw const _TooLarge();
    bytes.add(chunk);
  }
  return bytes.takeBytes();
}

class _TooLarge implements Exception {
  const _TooLarge();
}

class _ForwardResult {
  const _ForwardResult(this.code, this.status, {this.gatewayHttpStatus});
  final int code;
  final String status;
  final int? gatewayHttpStatus;
}

class RelayServer {
  RelayServer({
    required this.gateway,
    required String token,
    this.onChange,
    this.onTiming,
    this.forwardTimeout = const Duration(seconds: 5),
  }) : _token = token {
    if (!RegExp(r'^[!-~]+$').hasMatch(token)) {
      throw const FormatException('請輸入不含空格的 Gateway Token');
    }
  }

  final Uri gateway;
  final String _token;
  final Duration forwardTimeout;
  final void Function()? onChange;
  final void Function(Map<String, Object?>)? onTiming;
  final _lastSeen = <String, int>{};
  HttpServer? _server;
  int _activeRequests = 0;
  int _received = 0;
  int _forwarded = 0;
  int _failed = 0;

  Map<String, int> get lastSeen => Map.unmodifiable(_lastSeen);
  int get received => _received;
  int get forwarded => _forwarded;
  int get failed => _failed;

  Future<int> start(InternetAddress address, int port) async {
    if (_server != null) throw StateError('BR 已啟動');
    final server = await HttpServer.bind(address, port);
    _server = server;
    server.idleTimeout = const Duration(seconds: 10);
    server.listen(_handle);
    return server.port;
  }

  Future<void> close() async {
    final server = _server;
    _server = null;
    await server?.close(force: true);
  }

  Future<void> _handle(HttpRequest request) async {
    if (request.method == 'GET' && request.uri.path == '/health') {
      await _respond(request, 200, 'ok');
      return;
    }
    if (request.method != 'POST' || request.uri.path != '/relay') {
      await _respond(request, 404, 'route_not_found');
      return;
    }
    if (_activeRequests >= 16) {
      await _respond(request, 503, 'relay_busy');
      return;
    }
    _activeRequests++;
    try {
      await _relay(request);
    } finally {
      _activeRequests--;
    }
  }

  Future<void> _relay(HttpRequest request) async {
    if (request.headers.contentType?.mimeType != 'application/json') {
      await _respond(request, 400, 'json_required');
      return;
    }
    if (request.contentLength > _bodyLimit) {
      await _respond(request, 413, 'report_too_large');
      return;
    }

    final requestClock = _latencyDiagnostics ? (Stopwatch()..start()) : null;
    final Uint8List body;
    final Object? report;
    final int receivedAt;
    try {
      body = await _readBody(request).timeout(const Duration(seconds: 2));
      receivedAt = DateTime.now().millisecondsSinceEpoch;
      report = jsonDecode(utf8.decode(body));
    } on _TooLarge {
      await _respond(request, 413, 'report_too_large');
      return;
    } on FormatException {
      await _respond(request, 400, 'invalid_json');
      return;
    } on TimeoutException {
      await _respond(request, 503, 'relay_read_timeout');
      return;
    } on IOException {
      return;
    }

    if (report is! Map ||
        !relayNodeIds.contains(report['device_id']) ||
        report['timestamp_ms'] is! int ||
        (report['event_id'] != null && report['event_id'] is! String)) {
      await _respond(request, 422, 'invalid_node_report');
      return;
    }
    final deviceId = report['device_id'] as String;
    _lastSeen[deviceId] = receivedAt;
    _received++;
    onChange?.call();

    final forwardedAt = DateTime.now().millisecondsSinceEpoch;
    final forwardStart = requestClock?.elapsedMicroseconds;
    final result = await _forward(body);
    final forwardEnd = requestClock?.elapsedMicroseconds;
    if (result.code == 201 || result.code == 200) {
      _forwarded++;
    } else {
      _failed++;
    }
    onTiming?.call({
      'device_id': deviceId,
      'timestamp_ms': report['timestamp_ms'],
      'event_id': report['event_id'],
      'br_received_at_ms': receivedAt,
      'br_forwarded_at_ms': forwardedAt,
      'br_result_at_ms': DateTime.now().millisecondsSinceEpoch,
      'gateway_http_status': result.gatewayHttpStatus,
      'status': result.status,
      if (forwardStart != null && forwardEnd != null) ...{
        'br_read_validate_ms': forwardStart / 1000,
        'br_gateway_ack_rtt_ms': (forwardEnd - forwardStart) / 1000,
      },
    });
    onChange?.call();
    await _respond(request, result.code, result.status);
  }

  Future<_ForwardResult> _forward(Uint8List body) async {
    final client = HttpClient()
      ..connectionTimeout = forwardTimeout
      ..findProxy = (_) => 'DIRECT';
    try {
      return await (() async {
        final outgoing = await client.postUrl(gateway);
        outgoing.followRedirects = false;
        outgoing.headers.contentType = ContentType.json;
        outgoing.headers.set('x-gateway-token', _token);
        outgoing.contentLength = body.length;
        outgoing.add(body);
        final response = await outgoing.close();
        final code = response.statusCode;
        if (code == 201 || code == 200) {
          final ack = jsonDecode(utf8.decode(await _readBody(response)));
          final expected = code == 201 ? 'accepted' : 'duplicate';
          if (ack is Map && ack['status'] == expected) {
            return _ForwardResult(code, expected, gatewayHttpStatus: code);
          }
          return _ForwardResult(
            502,
            'invalid_gateway_ack',
            gatewayHttpStatus: code,
          );
        }
        if (code == 401 || code == 403) {
          return _ForwardResult(
            502,
            'gateway_authentication_failed',
            gatewayHttpStatus: code,
          );
        }
        if ({400, 413, 422}.contains(code)) {
          return _ForwardResult(
            422,
            'gateway_rejected_report',
            gatewayHttpStatus: code,
          );
        }
        return _ForwardResult(
          503,
          'gateway_unavailable',
          gatewayHttpStatus: code,
        );
      })().timeout(forwardTimeout);
    } on TimeoutException {
      return const _ForwardResult(503, 'gateway_timeout');
    } on IOException {
      return const _ForwardResult(503, 'gateway_unavailable');
    } on FormatException {
      return const _ForwardResult(502, 'invalid_gateway_ack');
    } on _TooLarge {
      return const _ForwardResult(502, 'invalid_gateway_ack');
    } finally {
      client.close(force: true);
    }
  }

  Future<void> _respond(HttpRequest request, int code, String status) async {
    final response = request.response
      ..statusCode = code
      ..headers.contentType = ContentType.json
      ..persistentConnection = false;
    try {
      response.write(jsonEncode({'status': status}));
      await response.close();
    } on IOException {
      // The Node can retry if it disconnected before receiving this response.
    }
  }
}
