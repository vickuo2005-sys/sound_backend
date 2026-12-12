import 'dart:convert';
import 'dart:io';

import '../android_br_simulator/lib/relay_server.dart';

Future<void> main(List<String> args) async {
  final gateway = Uri.parse(args[0]);
  if (gateway.scheme != 'http' ||
      gateway.host != '127.0.0.1' ||
      gateway.path != '/v1/reports') {
    throw ArgumentError('The lab BR requires a loopback Gateway');
  }
  final relay = RelayServer(
    gateway: gateway,
    token: Platform.environment['GATEWAY_RECEIVE_TOKEN']!,
    onTiming: (sample) => stdout.writeln(jsonEncode(sample)),
  );
  await relay.start(InternetAddress.loopbackIPv4, int.parse(args[1]));
}
