from __future__ import annotations

import errno
import itertools
import os
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional

from . import protocol as P


class AckResult:
    """一次指令的最终结果。ok 只有 result==0 才为真。"""

    __slots__ = ("cmd", "result", "msg", "seq", "attempts", "error")

    def __init__(self, cmd: int, result: int, msg: str = "", seq: int = 0,
                 attempts: int = 0, error: str = "") -> None:
        self.cmd = cmd
        self.result = result
        self.msg = msg
        self.seq = seq
        self.attempts = attempts
        self.error = error        # 传输层错误（未连接/断开），与 result 互斥

    @property
    def ok(self) -> bool:
        return self.error == "" and self.result == int(P.Res.OK)

    @property
    def text(self) -> str:
        if self.error:
            return self.error
        if self.msg:
            return self.msg
        try:
            return P.RES_TEXT[P.Res(self.result)]
        except ValueError:
            return "错误码 %d" % self.result

    def __repr__(self) -> str:
        return "AckResult(cmd=0x%02X, ok=%s, %s)" % (self.cmd, self.ok, self.text)


class CooktopLink:
    """控制通道服务端。一个实例只服务一台温控设备（第二台顶替第一台）。"""

    def __init__(self,
                 on_telemetry: Optional[Callable[[Dict[int, Any]], None]] = None,
                 on_hello: Optional[Callable[[str, Dict[int, Any]], None]] = None,
                 on_event: Optional[Callable[[int, str], None]] = None,
                 on_log: Optional[Callable[[str, str, str], None]] = None,
                 on_config: Optional[Callable[[Dict[int, Any]], None]] = None,
                 on_conn: Optional[Callable[[bool, str], None]] = None,
                 bind_ip: str = "0.0.0.0",
                 port: int = 8888,
                 ack_timeout: float = 0.8,
                 ack_retry: int = 2,
                 idle_timeout: float = 12.0,
                 log: Callable[[str], None] = print) -> None:
        self._on_telemetry = on_telemetry
        self._on_hello = on_hello
        self._on_event = on_event
        self._on_log = on_log
        self._on_config = on_config
        self._on_conn = on_conn
        self._log = log

        self.bind_ip = bind_ip
        self.port = int(port)
        self.ack_timeout = float(ack_timeout)
        self.ack_retry = int(ack_retry)
        self.idle_timeout = float(idle_timeout)
        # 该连接的最后活跃时刻 + idle_timeout。拔网线不会发 FIN，
        # 只靠 recv 是等不到 EOF 的，必须自己判死。
        self._idle_deadline = 0.0

        self._srv: Optional[socket.socket] = None
        self._conn: Optional[socket.socket] = None
        self._peer = ""
        self._run = False
        self._accept_thread: Optional[threading.Thread] = None
        self._sess_thread: Optional[threading.Thread] = None

        self._conn_lock = threading.Lock()
        self._tx_lock = threading.Lock()
        self._seq = itertools.count(1)

        self._pending: Dict[int, threading.Event] = {}
        self._pending_res: Dict[int, tuple] = {}
        self._pending_lock = threading.Lock()

        self.device: Dict[str, Any] = {}     # HELLO 解析出来的设备信息
        self.connected = False               # 有温控设备在线（cam 不算）
        self.last_rx_t = 0.0                 # 最近一次收到**任何**报文
        self.last_tel_t = 0.0                # 最近一次收到**遥测**
        self.rx_count = 0

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> bool:
        """开始监听。返回 False 时调用方应把原因显示给用户（最常见是端口被占用）。"""
        if self._run:
            return True
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name == "nt":
            # Windows 的 SO_REUSEADDR 语义是「允许抢占别人已绑定的端口」，
            # 与 Linux「只放行 TIME_WAIT」完全不是一回事：双开时两个进程都能 listen，
            # 连接随机落到其中一个，表现为「有时收不到数据，有时又正常」。
            # 用独占模式，端口被占用时 bind 直接失败（E-056）。
            try:
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except (AttributeError, OSError):
                pass
        else:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.settimeout(1.0)
        try:
            srv.bind((self.bind_ip, self.port))
            srv.listen(2)
        except OSError as exc:
            try:
                srv.close()
            except OSError:
                pass
            self._log("[链路] 监听 %s:%d 失败：%s（端口被占用？或地址不属于本机）"
                      % (self.bind_ip, self.port, exc))
            return False

        # port=0 时由系统分配，回填真实端口，方便测试与"换端口重试"
        try:
            self.port = srv.getsockname()[1]
        except OSError:
            pass

        self._srv = srv
        self._run = True
        self._accept_thread = threading.Thread(target=self._accept_loop, name="cooktop-accept",
                                               daemon=True)
        self._accept_thread.start()
        self._log("[链路] 已监听 %s:%d，等待设备主动接入" % (self.bind_ip, self.port))
        return True

    def stop(self) -> None:
        self._run = False
        self._close_conn("主动停止")
        self.connected = False
        with self._conn_lock:
            srv, self._srv = self._srv, None
        if srv:
            try:
                srv.close()
            except OSError:
                pass
        for t in (self._accept_thread, self._sess_thread):
            if t and t.is_alive():
                t.join(timeout=2.0)
        self._accept_thread = None
        self._sess_thread = None
        self._release_pending(None)
        self._log("[链路] 已停止监听")

    def restart(self, bind_ip: Optional[str] = None, port: Optional[int] = None) -> bool:
        """换地址/端口：整条链路重建。设备侧会自己退避重连，不用管。"""
        self.stop()
        if bind_ip is not None:
            self.bind_ip = bind_ip
        if port is not None:
            self.port = int(port)
        return self.start()

    # ---------------------------------------------------------------- 连接
    @property
    def listening(self) -> bool:
        return self._run

    @property
    def peer(self) -> str:
        return self._peer

    @property
    def streaming(self) -> bool:
        """最近 3 s 有没有**遥测**。用它判断"温度是不是真的在更新"，别只看 socket。

        必须单独记遥测时间：设备判定上位机离线后只停遥测、PING 照发（固件设计），
        用 last_rx_t 的话 PONG 一来就把时间刷新了，界面会一直显示"在流"而温度冻住。
        """
        return bool(self.last_tel_t) and (time.time() - self.last_tel_t) < 3.0

    def _accept_loop(self) -> None:
        while self._run:
            srv = self._srv
            if srv is None:
                break
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._run:
                    self._log("[链路] accept 异常，1 s 后继续")
                    time.sleep(1.0)
                continue

            peer = "%s:%d" % (addr[0], addr[1])
            # 单设备语义：新连接顶替旧连接，避免两台同时接受指令
            with self._conn_lock:
                old, self._conn = self._conn, conn
                self._peer = peer
            if old is not None:
                self._log("[链路] 新设备 %s 接入，顶替旧连接" % peer)
                try:
                    old.close()
                except OSError:
                    pass
                # 旧连接上正在等 ACK 的调用必须立刻醒：不释放的话它们会白等到
                # 超时（0.8 s × 3），而设备早就换了，重发也发不到原来那台。
                self._release_pending(None)
            else:
                self._log("[链路] 设备接入 %s" % peer)

            try:
                conn.settimeout(1.0)
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            self._idle_deadline = time.time() + self.idle_timeout

            self._sess_thread = threading.Thread(target=self._session_loop, args=(conn,),
                                                 name="cooktop-session", daemon=True)
            self._sess_thread.start()

    def _close_conn(self, why: str) -> None:
        with self._conn_lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            self._log("[链路] 连接断开（%s）" % why)

    def _session_loop(self, conn: socket.socket) -> None:
        """一条连接的读循环：12 字节头 → 载荷 → 分发。任何异常都当作断线。"""
        while self._run:
            hdr = self._recv_exact(conn, P.HDR_LEN)
            if hdr is None:
                break
            try:
                mtype, seq, plen = P.parse_header(hdr)
            except ValueError as exc:
                self._log("[链路] 包头非法（%s），断开重连" % exc)
                break
            payload = b""
            if plen:
                payload = self._recv_exact(conn, plen)
                if payload is None:
                    break
            try:
                self._dispatch(mtype, seq, payload)
            except Exception as exc:                      # noqa: BLE001
                # 单帧处理出错不能打死会话：设备还在推流，丢掉这一帧继续
                self._log("[链路] 处理 0x%02X 出错：%s" % (mtype, exc))

        with self._conn_lock:
            still_current = (self._conn is conn)
        if still_current:
            self._close_conn("对端关闭或读失败")
            self._mark_offline()
            self._release_pending(None)

    def _mark_offline(self) -> None:
        """连接没了就把 connected 打回 False。

        早期漏了这一步，拔掉设备后 `connected` 永远为 True：界面一直显示在线，
        点调火会报"发送失败"而不是"设备不在线"，排查方向直接被带偏。
        """
        was = self.connected
        self.connected = False
        if was and self._on_conn:
            self._on_conn(False, self._peer)

    def _recv_exact(self, conn: socket.socket, n: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = conn.recv(n - len(buf))
            except socket.timeout:
                # 读超时本身不是断线，但"长时间一个字节都没有"是。
                # 设备 10 Hz 遥测 + 1 Hz PING，绝不会安静超过几秒。
                if not self._run:
                    return None
                with self._conn_lock:
                    if self._conn is not conn:
                        return None
                if self._idle_deadline and time.time() > self._idle_deadline:
                    self._log("[链路] %.0f s 未收到任何报文，判定连接失效" % self.idle_timeout)
                    return None
                continue
            except OSError as exc:
                if exc.errno not in (errno.ECONNRESET, errno.EBADF, errno.ENOTCONN):
                    self._log("[链路] recv 异常：%s" % exc)
                return None
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    # ---------------------------------------------------------------- 分发
    def _dispatch(self, mtype: int, seq: int, payload: bytes) -> None:
        self.last_rx_t = time.time()
        self._idle_deadline = self.last_rx_t + self.idle_timeout
        self.rx_count += 1
        fields = P.parse_tlv(payload)

        if mtype == P.MsgType.HELLO:
            self._handle_hello(seq, fields)
            return

        if mtype == P.MsgType.PING:
            # 必须回：不回的话设备 3.5 s 后认定上位机离线并停发遥测
            self._send(P.MsgType.PONG, seq,
                       P.tu32(P.Tag.BOOT_MS, 0) + P.tu64(P.Tag.UNIX_MS, 0))
            return

        if mtype == P.MsgType.TELEMETRY:
            self.last_tel_t = time.time()
            if self._on_telemetry:
                self._on_telemetry(fields)
            return

        if mtype == P.MsgType.COMMAND_ACK:
            cmd = int(fields.get(P.Tag.CMD, 0))
            result = int(fields.get(P.Tag.RESULT, int(P.Res.NOT_READY)))
            msg = str(fields.get(P.Tag.MSG, ""))
            self._resolve(seq, cmd, result, msg)
            return

        if mtype == P.MsgType.CONFIG_SNAPSHOT:
            if self._on_config:
                self._on_config(fields)
            return

        if mtype == P.MsgType.EVENT:
            if self._on_event:
                self._on_event(int(fields.get(P.Tag.EVENT, 0)), str(fields.get(P.Tag.MSG, "")))
            return

        if mtype == P.MsgType.LOG:
            if self._on_log:
                lv = {0: "ERROR", 1: "WARN", 2: "INFO", 3: "DEBUG"}.get(
                    int(fields.get(P.Tag.LEVEL_LOG, 2)), "INFO")
                self._on_log(lv, str(fields.get(P.Tag.MODULE, "-")),
                             str(fields.get(P.Tag.MSG, "")))
            return

        # HELLO_ACK / PONG / TIME_SYNC_ACK 不需要处理：它们只是确认
        return

    def _handle_hello(self, seq: int, fields: Dict[int, Any]) -> None:
        caps = int(fields.get(P.Tag.CAPS, 0))
        role = P.role_from_caps(caps)
        self.device = {
            "role": role,
            "caps": caps,
            "fw": P.fw_str(fields),
            "dev_id": str(fields.get(P.Tag.DEV_ID, "")),
            "proto": int(fields.get(P.Tag.PROTO_VER, 0)),
            "peer": self._peer,
        }
        # 摄像头节点也会连 8888（它要收配置/校时）。回 ACK 但不当温控设备，
        # 否则 is_connected 会骗人，调火会打到摄像头上。
        self.connected = (role == "heater")

        if role != "heater":
            self._log("[链路] %s 接入，但它是 %s 节点，不按温控设备处理"
                      % (self._peer, "摄像头" if role == "cam" else "未知"))

        self._send(P.MsgType.HELLO_ACK, seq,
                   P.tu8(P.Tag.PROTO_VER, P.VERSION) + P.tu16(P.Tag.CAPS, caps))
        # 握手后补两条：校时（让设备 unix_ms 可用）+ 拉一次配置快照
        self.time_sync()
        self.request_config()

        if self._on_conn:
            self._on_conn(self.connected, self._peer)
        if self._on_hello:
            self._on_hello(role, self.device)

    # ---------------------------------------------------------------- 发送
    def _send(self, msg_type: int, seq: int, payload: bytes = b"") -> bool:
        conn = self._conn
        if conn is None:
            return False
        data = P.build(msg_type, seq, payload)
        try:
            with self._tx_lock:
                conn.sendall(data)
            return True
        except OSError as exc:
            self._log("[链路] 发送失败：%s" % exc)
            return False

    def _request(self, msg_type: int, cmd: int, payload: bytes,
                 timeout: Optional[float] = None,
                 retry: Optional[int] = None) -> AckResult:
        """统一的「发一包 → 等同一 seq 的 ACK → 超时重发」流程。

        重发复用同一个 seq：设备按 (seq, cmd) 在 3 s 窗口内判重，
        换 seq 会让灶台真的执行两次动作。
        """
        if threading.current_thread() is self._sess_thread:
            raise RuntimeError(
                "不要在会话线程里等 ACK：请在回调里把事件丢给别的线程/队列再下发")

        if not self.connected:
            return AckResult(cmd, int(P.Res.NOT_READY), "设备不在线", 0, 0, "未连接")

        timeout = self.ack_timeout if timeout is None else float(timeout)
        retry = self.ack_retry if retry is None else int(retry)
        seq = next(self._seq)
        ev = threading.Event()
        with self._pending_lock:
            self._pending[seq] = ev

        attempts = 0
        try:
            for attempts in range(1, retry + 2):
                if not self._send(msg_type, seq, payload):
                    return AckResult(cmd, int(P.Res.NOT_READY), "发送失败", seq,
                                     attempts, "发送失败")
                if ev.wait(timeout):
                    break
            else:
                return AckResult(cmd, int(P.Res.NOT_READY), "超时（%d 次）" % attempts,
                                 seq, attempts, "超时")

            with self._pending_lock:
                res = self._pending_res.pop(seq, None)
            if res is None:
                return AckResult(cmd, int(P.Res.NOT_READY), "ACK 丢失", seq,
                                 attempts, "ACK 丢失")
            return AckResult(cmd, res[0], res[1], seq, attempts)
        finally:
            with self._pending_lock:
                self._pending.pop(seq, None)

    def send_command(self, cmd: int, extra: bytes = b"",
                     timeout: Optional[float] = None,
                     retry: Optional[int] = None) -> AckResult:
        """发一条指令并等 ACK（阻塞，最坏 timeout × (retry+1) 秒）。"""
        return self._request(P.MsgType.COMMAND, cmd,
                             P.tu8(P.Tag.CMD, cmd) + extra, timeout, retry)

    def _resolve(self, seq: int, cmd: int, result: int, msg: str) -> None:
        with self._pending_lock:
            ev = self._pending.get(seq)
            if ev is None:
                return                      # 迟到的 ACK（已超时重发），忽略
            self._pending_res[seq] = (result, msg)
        ev.set()

    def _release_pending(self, value: Any) -> None:
        """断线时把所有等待中的调用唤醒，避免调用方线程永久挂住。

        唤醒后调用方会走到 `_pending_res.pop()`，所以这里要**先把结果填好**，
        否则它只能报「ACK 丢失」——现场看到那句会以为是协议问题。
        """
        with self._pending_lock:
            if value is None:
                for seq in list(self._pending.keys()):
                    self._pending_res[seq] = (int(P.Res.NOT_READY), "连接已断开")
            events = list(self._pending.values())
        for ev in events:
            ev.set()

    # ---------------------------------------------------------------- 便捷指令
    def set_level(self, level: int, **kw) -> AckResult:
        """调火。level 只能是 0x01 小火 / 0x09 中火 / 0x0E 大火。"""
        return self.send_command(P.Cmd.SET_LEVEL, P.tu8(P.Tag.LEVEL, level), **kw)

    def flame_off(self, side: int = P.SIDE_BOTH, level: int = 0, **kw) -> AckResult:
        """关火。side: 1=左 2=右 3=双；level 原样写进帧的 byte2（0 即关）。"""
        return self.send_command(P.Cmd.FLAME_OFF,
                                 P.tu8(P.Tag.MODULE, side) + P.tu8(P.Tag.LEVEL, level), **kw)

    def time_sync(self) -> bool:
        now_ms = int(time.time() * 1000)
        return self._send(P.MsgType.TIME_SYNC, next(self._seq), P.tu64(P.Tag.HOST_UNIX, now_ms))

    def request_config(self) -> bool:
        return self._send(P.MsgType.GET_CONFIG, next(self._seq))

    def set_config(self, fields: Dict[int, Any], **kw) -> AckResult:
        """下发配置并落 NVS。SET_CONFIG 的载荷就是 TLV，不带 TAG_CMD。"""
        payload = b""
        for tag, value in fields.items():
            if isinstance(value, bool):
                payload += P.tu8(tag, int(value))
            elif isinstance(value, int):
                if value <= 0xFF:
                    payload += P.tu8(tag, value)
                elif value <= 0xFFFF:
                    payload += P.tu16(tag, value)
                else:
                    payload += P.tu32(tag, value)
            elif isinstance(value, float):
                payload += P.tf32(tag, value)
            elif isinstance(value, str):
                payload += P.tstr(tag, value)
            else:
                raise TypeError("配置值类型不支持: %r" % (value,))
        return self._request(P.MsgType.SET_CONFIG, 0, payload, **kw)

    def sniff(self, on: bool) -> AckResult:
        return self.send_command(P.Cmd.SNIFF_START if on else P.Cmd.SNIFF_STOP)

    def reboot(self) -> AckResult:
        return self.send_command(P.Cmd.REBOOT)
