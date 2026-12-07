"""控制通道回归测试：上位机监听、设备主动连进来。

架构在 v0.2.0 反转（见 docs/故障排查.md E-023）：
旧测试里"上位机去连假设备"，现在必须"假设备连上位机"。
本文件验证三件事：
1. 设备连上后发 HELLO 能拿到 HELLO_ACK，PING 能拿到 PONG，TELEMETRY 能上抛；
2. 已有一台设备时，第二台被拒绝（单设备模型）；
3. 设备长时间不发数据会被主动断开，避免半开连接占着不放（E-020 的教训）。
"""

from __future__ import annotations

import socket
import threading
import time
import unittest

from app.core import protocol as P

try:                                    # 没装 PySide6 时跳过，不影响纯协议单测
    import PySide6  # noqa: F401
    from PySide6.QtCore import QCoreApplication
    from app.core import net_client
    from app.core.net_client import ControlServer
    HAVE_QT = True
except Exception:                       # pragma: no cover
    HAVE_QT = False


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _read_exact(sock: socket.socket, n: int):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


class FakeDevice(threading.Thread):
    """设备视角：主动连上位机，按真实固件的节奏发 HELLO / PING / TELEMETRY。"""

    def __init__(self, port: int, hello: bool = True, keepalive: bool = True,
                 caps: int = 0x0002, telemetry: bool = True) -> None:
        super().__init__(daemon=True)
        self.port = port
        self.hello = hello
        self.keepalive = keepalive
        self.caps = caps                 # 能力位决定上位机把它当温控还是摄像头节点
        self.want_telemetry = telemetry
        self.connected = False
        self.hello_ack = False
        self.pong = False
        self.rejected = False           # 被"已有设备"拒绝
        self._stop = False
        self._sock: socket.socket | None = None

    def run(self) -> None:
        try:
            s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        except OSError:
            return
        self._sock = s
        s.settimeout(0.3)
        self.connected = True

        seq = 1
        try:
            if self.hello:
                s.sendall(P.build(P.MsgType.HELLO, seq,
                                  P.tu8(P.Tag.PROTO_VER, P.VERSION)
                                  + P.tstr(P.Tag.DEV_ID, "fake-dev")
                                  + P.tu16(P.Tag.CAPS, self.caps)
                                  + P.tu8(P.Tag.FW_MAJOR, 0)
                                  + P.tu8(P.Tag.FW_MINOR, 2)
                                  + P.tu8(P.Tag.FW_PATCH, 0)))

            last_ping = 0.0
            sent_telem = False
            while not self._stop:
                now = time.time()
                if self.keepalive and now - last_ping >= 0.5:
                    last_ping = now
                    seq += 1
                    s.sendall(P.build(P.MsgType.PING, seq))
                if not sent_telem and self.want_telemetry:
                    sent_telem = True
                    seq += 1
                    if self.caps & 0x0001:          # 摄像头节点：只有帧率统计
                        body = P.tf32(P.Tag.FPS_ACTUAL, 8.0) + P.tu16(P.Tag.CFG_FPS, 15)
                    else:                           # 温控节点：补偿后的 temp_c + 档位
                        body = (P.tu8(P.Tag.TEMP_VALID, 1)
                                + P.ti16(P.Tag.TEMP_C, 124)
                                + P.tu8(P.Tag.LEVEL, P.LEVEL_MID))
                    s.sendall(P.build(P.MsgType.TELEMETRY, seq, body))

                try:
                    hdr = _read_exact(s, P.HDR_LEN)
                    if hdr is None:
                        break
                    mtype, _s, plen = P.parse_header(hdr)
                    body = _read_exact(s, plen) if plen else b""
                    if body is None:
                        break
                    if mtype == P.MsgType.HELLO_ACK:
                        self.hello_ack = True
                    elif mtype == P.MsgType.PONG:
                        self.pong = True
                except socket.timeout:
                    continue
        except OSError:
            self.rejected = True
        finally:
            try:
                s.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop = True
        try:
            if self._sock:
                self._sock.close()
        except OSError:
            pass


def _pump(app: QCoreApplication, seconds: float) -> None:
    """跑 Qt 事件循环，让跨线程信号真正投递到主线程。"""
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


@unittest.skipUnless(HAVE_QT, "需要 PySide6 才能测试控制通道客户端")
class ControlServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.app = QCoreApplication.instance() or QCoreApplication([])
        self.port = _free_port()
        self.srv = ControlServer()
        self.hellos: list = []
        self.telemetry: list = []
        self.cam_telemetry: list = []
        self.conn_events: list = []
        self.srv.helloReceived.connect(self.hellos.append)
        self.srv.telemetryReceived.connect(self.telemetry.append)
        self.srv.camTelemetryReceived.connect(self.cam_telemetry.append)
        self.srv.connectedChanged.connect(self.conn_events.append)
        self.srv.start("127.0.0.1", self.port)
        _pump(self.app, 0.6)            # 等 asyncio 线程把 server 起来

    def tearDown(self) -> None:
        self.srv.stop()
        _pump(self.app, 0.3)

    def test_handshake_keepalive_telemetry(self):
        dev = FakeDevice(self.port)
        dev.start()
        _pump(self.app, 2.5)
        dev.stop()
        _pump(self.app, 0.4)

        self.assertTrue(dev.connected, "设备没能连上上位机（监听未生效？）")
        self.assertTrue(dev.hello_ack, "设备没收到 HELLO_ACK")
        self.assertTrue(dev.pong, "设备没收到 PONG（心跳未应答）")
        self.assertGreaterEqual(len(self.hellos), 1, "上位机没上抛握手信息")
        self.assertEqual(self.hellos[0].get("fw_str"), "0.2.0")
        self.assertGreaterEqual(len(self.telemetry), 1, "上位机没收到遥测")
        self.assertAlmostEqual(float(self.telemetry[0].get(P.Tag.TEMP_C)), 124.0, places=2)
        self.assertNotIn(0x22, self.telemetry[0], "遥测不应再带温度来源标记")
        self.assertEqual(self.conn_events[:1], [True], f"接入事件异常：{self.conn_events}")

    def test_second_heater_replaces_first(self):
        """同角色只能有一个：第二台温控设备上线会顶掉第一台。

        多设备改造后**不同角色可以并存**（温控 + 摄像头），
        但同角色必须互斥，否则两台都会响应同一批指令（E-040）。
        """
        first = FakeDevice(self.port, caps=0x0002)
        first.start()
        _pump(self.app, 1.2)
        self.assertTrue(first.hello_ack, "第一台温控设备应握手成功")

        second = FakeDevice(self.port, caps=0x0002)
        second.start()
        _pump(self.app, 1.5)

        self.assertTrue(second.hello_ack, "第二台温控设备应顶替第一台并握手成功")
        self.assertTrue(self.srv.is_connected, "上位机应仍判定有温控设备在线")

        first.stop()
        second.stop()
        _pump(self.app, 0.4)

    def test_heater_and_cam_coexist(self):
        """温控节点与摄像头节点同时在线，遥测按角色分流。"""
        heat = FakeDevice(self.port, caps=0x0002)
        cam = FakeDevice(self.port, caps=0x0001)
        heat.start()
        cam.start()
        _pump(self.app, 2.0)
        heat.stop()
        cam.stop()
        _pump(self.app, 0.4)

        self.assertTrue(heat.hello_ack, "温控节点应握手成功")
        self.assertTrue(cam.hello_ack, "摄像头节点应握手成功")

        roles = sorted(h.get("role") for h in self.hellos)
        self.assertEqual(roles, ["cam", "heater"], f"角色识别异常：{roles}")

        # 温控遥测（补偿后的 temp_c）进 telemetryReceived，摄像头遥测（帧率）进 camTelemetryReceived
        self.assertGreaterEqual(len(self.telemetry), 1, "温控遥测未上抛")
        self.assertIn(P.Tag.TEMP_C, self.telemetry[0], "温控遥测应带 temp_c")
        self.assertNotIn(0x22, self.telemetry[0], "遥测不应再带 TEMP_SRC")
        self.assertNotIn(P.Tag.FPS_ACTUAL, self.telemetry[0], "摄像头字段不该混进温控遥测")

        self.assertGreaterEqual(len(self.cam_telemetry), 1, "摄像头遥测未上抛")
        self.assertIn(P.Tag.FPS_ACTUAL, self.cam_telemetry[0], "摄像头遥测应带帧率")

    def test_idle_peer_is_dropped(self):
        """设备不发任何数据 → 超过 PEER_IDLE_TIMEOUT 必须被断开。"""
        old = net_client.PEER_IDLE_TIMEOUT
        net_client.PEER_IDLE_TIMEOUT = 1.0
        try:
            s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
            _pump(self.app, 2.2)        # 只连接，不发数据
            s.settimeout(1.0)
            try:
                got = s.recv(64)
            except OSError:
                got = b""
            s.close()
            self.assertEqual(got, b"", "空闲设备没有被断开")
            self.assertIn(False, self.conn_events, f"断开事件未触发：{self.conn_events}")
        finally:
            net_client.PEER_IDLE_TIMEOUT = old


if __name__ == "__main__":
    unittest.main()
