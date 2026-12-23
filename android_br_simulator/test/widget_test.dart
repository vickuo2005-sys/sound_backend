import 'package:android_br_simulator/main.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  testWidgets('starts with controls and no active listener', (tester) async {
    await tester.pumpWidget(const RelayApp());
    expect(find.text('Windows Gateway 私有 IPv4'), findsOneWidget);
    expect(find.text('Gateway Token'), findsOneWidget);
    expect(find.text('啟動監聽'), findsOneWidget);
    expect(find.text('停止監聽'), findsNothing);
  });
}
