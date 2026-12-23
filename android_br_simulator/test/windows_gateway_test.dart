import 'dart:convert';
import 'dart:io';

import 'package:android_br_simulator/relay_server.dart';
import 'package:flutter_test/flutter_test.dart';

import 'relay_server_test.dart' show relayUri, send;

Future<Map> getJson(Uri uri, String token) async {
  final client = HttpClient();
  try {
    final request = await client.getUrl(uri);
    request.headers.set('x-gateway-token', token);
    final response = await request.close();
    expect(response.statusCode, 200);
    return jsonDecode(await utf8.decoder.bind(response).join()) as Map;
  } finally {
    client.close(force: true);
  }
}

void main() {
  final origin = Platform.environment['GATEWAY_ANDROID_SMOKE_URL'];

  test(
    'two Dart nodes traverse the BR and real Gateway to Mock Backend',
    () async {
      final gateway = Uri.parse(origin!);
      final token = Platform.environment['GATEWAY_RECEIVE_TOKEN']!;
      final relay = RelayServer(
        gateway: gateway.resolve('/v1/reports'),
        token: token,
      );
      addTearDown(relay.close);
      final relayPort = await relay.start(InternetAddress.loopbackIPv4, 0);
      final url = relayUri(relayPort);

      final example =
          jsonDecode(
                await File(
                  '../local_gateway/examples/two-node-batch.json',
                ).readAsString(),
              )
              as Map;
      final event = (example['reports'] as List)[0] as Map;
      final periodic = (example['reports'] as List)[1] as Map;
      periodic['timestamp_ms'] = event['timestamp_ms'];
      final replies = await Future.wait([
        send(url, utf8.encode(jsonEncode(event))),
        send(url, utf8.encode(jsonEncode(periodic))),
      ]);
      expect(replies.map((reply) => reply.code), [201, 201]);

      final duplicate = await send(
        url,
        utf8.encode(jsonEncode({...event, 'battery': 83})),
      );
      expect(duplicate.code, 200);
      expect(duplicate.body['status'], 'duplicate');

      var stats = await getJson(gateway.resolve('/stats'), token);
      final deadline = DateTime.now().add(const Duration(seconds: 10));
      while (stats['delivered_batches'] == 0 &&
          DateTime.now().isBefore(deadline)) {
        await Future<void>.delayed(const Duration(milliseconds: 50));
        stats = await getJson(gateway.resolve('/stats'), token);
      }
      expect(stats['received_reports'], 2);
      expect(stats['distinct_nodes'], 2);
      expect(stats['pending_reports'], 0);
      expect(stats['delivered_batches'], 1);
      expect(stats['duplicate_reports'], 1);
      expect((stats['last_upload'] as Map)['reason'], 'mock_backend_ack');

      final batch = await getJson(gateway.resolve('/debug/last-batch'), token);
      expect(batch['schema_version'], 'gateway.telemetry.batch.v1');
      expect(batch['reports'], unorderedEquals([event, periodic]));
      for (final report in [event, periodic]) {
        final timingUrl = gateway
            .resolve('/debug/report-timing')
            .replace(
              queryParameters: {
                'device_id': report['device_id'] as String,
                'timestamp_ms': report['timestamp_ms'].toString(),
              },
            );
        final response = await getJson(timingUrl, token);
        final timing = (response['reports'] as List).single as Map;
        expect(timing['timestamp_ms'], report['timestamp_ms']);
        expect(timing['event_id'], report['event_id']);
        expect(timing['batch_state'], 'delivered');
        expect(
          timing['batch_upload_result_at_ms'],
          greaterThanOrEqualTo(timing['gateway_received_at_ms'] as int),
        );
      }
    },
    skip: origin == null
        ? 'Run python -m local_gateway.android_smoke to start Gateway and Mock Backend.'
        : false,
  );
}
