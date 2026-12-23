import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'package:android_br_simulator/relay_server.dart';
import 'package:flutter_test/flutter_test.dart';

Future<({int code, Map body})> send(Uri target, List<int> body) async {
  final client = HttpClient();
  try {
    final request = await client.postUrl(target);
    request.headers.contentType = ContentType.json;
    request.contentLength = body.length;
    request.add(body);
    final response = await request.close();
    return (
      code: response.statusCode,
      body: jsonDecode(await utf8.decoder.bind(response).join()) as Map,
    );
  } finally {
    client.close(force: true);
  }
}

Uri relayUri(int port) => Uri.parse('http://127.0.0.1:$port/relay');
Uri localGateway(int port) => Uri.parse('http://127.0.0.1:$port/v1/reports');

void main() {
  final random = Random.secure();
  final token = base64UrlEncode(List.generate(16, (_) => random.nextInt(256)));
  test(
    'concurrent nodes keep raw JSON and receive only matching Gateway ACKs',
    () async {
      final first = utf8.encode(
        ' { "timestamp_ms": 7, "device_id": "node_01", "label": "聲音" }\n',
      );
      final second = utf8.encode('{"device_id":"node_02", "timestamp_ms": 7}');
      final gateway = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => gateway.close(force: true));
      final captured = <List<int>>[];
      final tokens = <String?>[];
      gateway.listen((request) async {
        final bytes = await request.expand((bytes) => bytes).toList();
        captured.add(bytes);
        tokens.add(request.headers.value('x-gateway-token'));
        final report = jsonDecode(utf8.decode(bytes)) as Map;
        final detected = report['device_id'] == 'node_01';
        request.response
          ..statusCode = detected ? 201 : 200
          ..write(jsonEncode({'status': detected ? 'accepted' : 'duplicate'}));
        await request.response.close();
      });
      final timings = <Map<String, Object?>>[];
      final relay = RelayServer(
        gateway: localGateway(gateway.port),
        token: token,
        onTiming: timings.add,
      );
      addTearDown(relay.close);
      final port = await relay.start(InternetAddress.loopbackIPv4, 0);
      final replies = await Future.wait([
        send(relayUri(port), first),
        send(relayUri(port), second),
      ]);
      expect(replies.map((reply) => reply.code), [201, 200]);
      expect(replies.map((reply) => reply.body['status']), [
        'accepted',
        'duplicate',
      ]);
      expect(captured, unorderedEquals([first, second]));
      expect(tokens, [token, token]);
      expect(relay.received, 2);
      expect(relay.forwarded, 2);
      expect(relay.failed, 0);
      expect(relay.lastSeen.keys, unorderedEquals(['node_01', 'node_02']));
      for (final timing in timings) {
        expect(
          (timing['br_forwarded_at_ms'] as int),
          greaterThanOrEqualTo(timing['br_received_at_ms'] as int),
        );
        expect(timing['timestamp_ms'], 7);
      }
      expect(
        (await send(
          relayUri(port),
          utf8.encode('{"device_id":"node_05","timestamp_ms":7}'),
        )).code,
        422,
      );
      expect(captured.length, 2);
    },
  );

  test(
    'two relay targets independently carry all four configured nodes',
    () async {
      Future<({int port, List<List<int>> bytes})> launchLane() async {
        final target = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
        addTearDown(() => target.close(force: true));
        final received = <List<int>>[];
        target.listen((request) async {
          received.add(await request.expand((bytes) => bytes).toList());
          request.response
            ..statusCode = 201
            ..write('{"status":"accepted"}');
          await request.response.close();
        });
        final relay = RelayServer(
          gateway: localGateway(target.port),
          token: token,
        );
        addTearDown(relay.close);
        return (
          port: await relay.start(InternetAddress.loopbackIPv4, 0),
          bytes: received,
        );
      }

      final first = await launchLane();
      final second = await launchLane();
      final reports = [
        for (final id in ['node_01', 'node_02', 'node_03', 'node_04'])
          utf8.encode(' { "device_id" : "$id", "timestamp_ms" : 7 } '),
      ];
      final accepted = await Future.wait([
        send(relayUri(first.port), reports[0]),
        send(relayUri(first.port), reports[1]),
        send(relayUri(second.port), reports[2]),
        send(relayUri(second.port), reports[3]),
      ]);
      expect(accepted.map((reply) => reply.code), everyElement(201));
      expect(first.bytes, unorderedEquals(reports.take(2)));
      expect(second.bytes, unorderedEquals(reports.skip(2)));
    },
  );

  test(
    'timeout, invalid ACK and upstream rejection never become successful Node ACKs',
    () async {
      final gateway = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => gateway.close(force: true));
      var code = 201;
      gateway.listen((request) async {
        await request.drain<void>();
        if (code == 504) {
          return; // The BR total timeout expires with no upstream response.
        }
        request.response
          ..statusCode = code
          ..write('{"status":"unconfirmed"}');
        await request.response.close();
      });
      final relay = RelayServer(
        gateway: localGateway(gateway.port),
        token: token,
        forwardTimeout: const Duration(milliseconds: 500),
      );
      addTearDown(relay.close);
      final port = await relay.start(InternetAddress.loopbackIPv4, 0);
      final target = relayUri(port);
      final report = utf8.encode('{"device_id":"node_01","timestamp_ms":7}');
      expect(
        (await send(target, report)).body['status'],
        'invalid_gateway_ack',
      );
      code = 401;
      final unauthorized = await send(target, report);
      expect(unauthorized.code, 502);
      expect(unauthorized.body['status'], 'gateway_authentication_failed');
      code = 422;
      expect((await send(target, report)).code, 422);
      code = 504;
      final timedOut = await send(target, report);
      expect(timedOut.code, 503);
      expect(timedOut.body['status'], 'gateway_timeout');
      expect(relay.forwarded, 0);
      expect(relay.failed, 4);
    },
  );
}
