"""网络层：控制/视频两个通道都由**上位机监听**，设备上电后主动连进来。

连接方向（v0.2.0 起反转）
------------------------
旧架构：设备监听固定端口，上位机当客户端去连设备 IP。
新架构：上位机监听固定端口，设备作为客户端主动连上位机。
好处是 PC 只要一个固定 IP，设备侧不用再"找"上位机；
代价是 PC 必须放行入站端口（Windows 首次会弹窗），且设备连不上时现场表现为
"设备在线、但没有数据"——所以这里的每个失败路径都要有明确日志。

控制通道时序
------------
设备连上后**立刻发 HELLO**（携带 proto/fw/dev_id），上位机回 HELLO_ACK；
之后设备以 1Hz 发 PING 保活、10Hz 推 TELEMETRY，上位机按需下发指令。
任何一方 15 秒收不到数据即判定该连接失效并关闭（半开连接不会自己发 FIN）。
"""

from __future__ import annotations

import asyncio
import itertools
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

from PySide6.QtCore import QObject, QThread, Signal

from . import protocol as P


def _addr_in_use(exc: OSError) -> bool:
    """bind 失败是不是「端口已被别的进程占用」。

    不同路径抛出的错误码形态不一样，只认一种就会漏掉提示：
      - Windows asyncio → OSError [Errno 10048]（errno=10048，winerror 通常没有）
      - Windows 原生 socket → WinError 10048（winerror=10048，errno 可能为 None）
      - Linux → errno.EADDRINUSE = 98；macOS/BSD → 48
    漏掉提示时日志只写「监听失败」，现场看不出「双开/残留进程」这个真正的原因
    （E-054：设备串口日志说连上了，当前窗口却没数据）。
    """
    if getattr(exc, "winerror", None) == 10048:
        return True
    return getattr(exc, "errno", None) in (48, 98, 10048)

ACK_TIMEOUT = 0.8
ACK_RETRY = 2

# 设备 1Hz 发 PING、10Hz 推遥测；15 秒完全没数据基本可以判定连接已死
PEER_IDLE_TIMEOUT = 15.0
# 设备接入后迟迟不握手：多半是固件版本对不上
HELLO_TIMEOUT = 5.0

LOG_LEVEL_NAMES = {0: "ERROR", 1: "WARN", 2: "INFO", 3: "DEBUG"}

# 设备能力位（与固件 app_config.h 的 APP_CAP_* 对齐）
CAP_VIDEO = 0x0001
CAP_TEMP = 0x0002
CAP_FLAME = 0x0004
CAP_BLE = 0x0008
CAP_SNIFF = 0x0010

ROLE_HEATER = "heater"
ROLE_CAM = "cam"


def role_from_caps(caps: int) -> str:
    """按能力位判断这台设备是谁。

    温控节点声明 CAP_TEMP，摄像头节点声明 CAP_VIDEO。
    早期单固件同时声明两者 —— 按 TEMP 优先当温控节点，保持向后兼容。
    """
    if caps & CAP_TEMP:
        return ROLE_HEATER
    if caps & CAP_VIDEO:
        return ROLE_CAM
    return ""


@dataclass
class _Session:
    """一条已接入的设备连接。"""

    writer: asyncio.StreamWriter
    key: str                       # ip:port，会话表主键（同一 IP 的多台设备也不撞）
    peer: str                      # 仅 IP，用于界面显示
    role: str = ""                 # "" 未识别 / "heater" / "cam"
    caps: int = 0
    fw: str = ""
    dev_id: str = ""
    hello_ok: bool = False
    last_rx: float = 0.0
    pending: Dict[int, asyncio.Future] = field(default_factory=dict)


class ControlServer(QObject):
    """控制通道服务端：监听固定端口，等待设备接入；带指令 ACK 匹配。"""

    connectedChanged = Signal(bool)             # 温控设备接入 / 断开（决定能否下发指令）
    listeningChanged = Signal(bool, str)        # 监听状态变化（是否成功, 描述）
    peerChanged = Signal(str)                   # 接入设备的地址
    # 注意：这三条必须是 Signal(object) 而不是 Signal(dict)。
    # PySide 跨线程投递 Signal(dict) 时会把 dict 转成 QVariantMap，
    # 而 QVariantMap 的键必须是 QString —— TLV 解析出来的键是 int（tag），
    # 转换时整条 dict 直接变空，上位机就会"连着但什么数据都没有"（E-024）。
    helloReceived = Signal(object)
    telemetryReceived = Signal(object)          # 温控设备的遥测（温度/档位/检火）
    camTelemetryReceived = Signal(object)       # 摄像头设备的遥测（帧率/丢帧）
    configReceived = Signal(object)
    commandAck = Signal(int, int, str, int)     # cmd, result, msg, seq
    logReceived = Signal(str, str, str)         # level, module, msg
    eventReceived = Signal(int, str)
    statusText = Signal(str)
    helloTimeout = Signal(str)
    deviceOnline = Signal(str, str, str)        # role, peer, 固件版本（上线/更新）
    deviceOffline = Signal(str, str)            # role, peer

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._bind = "0.0.0.0"
        self._port = 8888
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._main_task: Optional[asyncio.Task] = None
        self._running = False
        self._seq = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        # 一台设备一个会话：温控节点与摄像头节点同时在线，按 HELLO 的能力位分派
        self._sessions: Dict[str, _Session] = {}
        self._heater_sess: Optional[_Session] = None   # 当前承担控制角色的会话
        self._last_bind_err = ""      # 同一条 bind 错误只报一次（E-029）
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 会话查询
    @property
    def _heater(self) -> Optional[_Session]:
        # 用对象引用而不是字符串 key：同一 IP 的两台设备（或重启重连）不会互相清空
        s = self._heater_sess
        if s is not None and self._sessions.get(s.key) is not s:
            return None
        return s

    @property
    def _writer(self) -> Optional[asyncio.StreamWriter]:
        """兼容旧代码：指向温控设备的连接（唯一会收指令的那台）。"""
        h = self._heater
        return h.writer if h else None

    def session_role(self, peer: str) -> str:
        s = self._sessions.get(peer)
        return s.role if s else ""

    def online_roles(self) -> Dict[str, str]:
        """{role: peer}，给界面显示"哪台设备在线"。"""
        return {s.role: s.peer for s in self._sessions.values() if s.role}

    # ------------------------------------------------------------ 生命周期
    @property
    def is_connected(self) -> bool:
        """温控设备是否已接入（而不是"是否监听成功"）。"""
        return self._heater is not None

    @property
    def peer(self) -> str:
        h = self._heater
        return h.peer if h else ""

    @property
    def last_rx(self) -> float:
        h = self._heater
        return h.last_rx if h else 0.0

    def start(self, bind_ip: str = "0.0.0.0", port: int = 8888) -> None:
        self._bind = bind_ip or "0.0.0.0"
        self._port = port
        if self._running:
            self._restart()
            return
        self._running = True
        self._thread = threading.Thread(target=self._thread_main, name="ctrl-srv", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        loop, task = self._loop, self._main_task
        if loop:
            def _do() -> None:
                if task and not task.done():
                    # 先取消、等任务真正收尾再停循环；否则 close(loop) 时
                    # 会报 "Task was destroyed but it is pending"
                    task.cancel()
                    task.add_done_callback(lambda _t: loop.stop())
                    loop.call_later(1.0, loop.stop)   # 兜底，防任务卡住
                else:
                    loop.stop()
            try:
                loop.call_soon_threadsafe(_do)
            except RuntimeError:
                pass                       # 循环已关闭
        t = self._thread
        if t and t.is_alive():
            t.join(1.5)

    def _restart(self) -> None:
        """换端口 / 重新监听：在**同一个事件循环里重建** `_main` 任务。

        早期实现是直接 `_main_task.cancel()`，而线程主体是
        `loop.run_until_complete(_main())` —— 主任务一取消，线程随即结束，
        端口再没人监听，但界面仍显示"等待设备接入"（E-030）。
        现在线程跑 `run_forever()`，主任务可以反复取消、重建。
        """
        loop = self._loop
        if not loop:
            self._running = True
            self._thread = threading.Thread(target=self._thread_main,
                                            name="ctrl-srv", daemon=True)
            self._thread.start()
            return

        def _do() -> None:
            self._drop_peer()
            if self._main_task and not self._main_task.done():
                self._main_task.cancel()
            self._main_task = loop.create_task(self._main())

        loop.call_soon_threadsafe(_do)

    def _drop_peer(self) -> None:
        """关闭所有设备连接（换端口 / 停止监听时调用）。"""
        for sess in list(self._sessions.values()):
            try:
                sess.writer.close()
            except Exception:
                pass
        self._sessions.clear()
        self._heater_sess = None

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        self._main_task = loop.create_task(self._main())
        try:
            # 线程存活期 = 事件循环存活期（而不是"某一个主任务"的存活期），
            # 这样 _restart() 才能安全地重建监听任务（E-030）
            loop.run_forever()
        except (asyncio.CancelledError, Exception):
            pass
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()
            self._loop = None
            self._main_task = None

    # ------------------------------------------------------------ 发送
    def send_raw(self, msg_type: int, payload: bytes = b"") -> int:
        seq = next(self._seq)
        loop = self._loop
        if loop and self._heater is not None:
            loop.call_soon_threadsafe(self._do_send, msg_type, seq, payload)
        return seq

    def send_raw_to(self, role: str, msg_type: int, payload: bytes = b"") -> int:
        """指定角色下发（例如只给摄像头节点发 SET_STREAM）。"""
        seq = next(self._seq)
        loop = self._loop
        if loop:
            loop.call_soon_threadsafe(self._send_to_role, role, msg_type, seq, payload)
        return seq

    def _send_to_role(self, role: str, msg_type: int, seq: int, payload: bytes) -> None:
        for sess in self._sessions.values():
            if sess.role == role:
                self._do_send(msg_type, seq, payload, sess)

    def _do_send(self, msg_type: int, seq: int, payload: bytes = b"",
                 sess: Optional[_Session] = None) -> None:
        s = sess if sess is not None else self._heater
        if not s:
            return
        try:
            s.writer.write(P.build(msg_type, seq, payload))
        except Exception:
            return

    def send_command(self, cmd: int, extra: bytes = b"", seq: Optional[int] = None) -> int:
        """下发指令给**温控设备**并等待 ACK（重试 ACK_RETRY 次）。返回 seq。"""
        if seq is None:
            seq = next(self._seq)
        loop = self._loop
        if loop and self._heater is not None:
            loop.call_soon_threadsafe(self._issue_command, cmd, seq, extra)
        return seq

    def _issue_command(self, cmd: int, seq: int, extra: bytes) -> None:
        asyncio.ensure_future(self._command_task(cmd, seq, extra))

    async def _command_task(self, cmd: int, seq: int, extra: bytes) -> None:
        payload = P.tu8(P.Tag.CMD, int(cmd)) + extra
        for attempt in range(ACK_RETRY + 1):
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            self._pending[seq] = fut
            self._do_send(P.MsgType.COMMAND, seq, payload)
            try:
                cmd_id, result, msg = await asyncio.wait_for(fut, ACK_TIMEOUT)
                self.commandAck.emit(int(cmd_id), int(result), msg, seq)
                return
            except asyncio.TimeoutError:
                if attempt == ACK_RETRY:
                    self.commandAck.emit(int(cmd), int(P.Res.NOT_READY), "指令超时无应答", seq)
                else:
                    self.statusText.emit(f"指令 {int(cmd):#04x} 无 ACK，重试 {attempt + 1}")
            finally:
                self._pending.pop(seq, None)

    # ------------------------------------------------------------ 主循环
    async def _main(self) -> None:
        while self._running:
            bind = self._bind
            port = self._port
            try:
                # Windows 上 asyncio 默认 reuse_address=False（只有 posix 才默认 True），
                # 显式写出来是为了让"端口被别的实例占着"必定报错，而不是静默共听。
                kw = {"reuse_address": False} if os.name == "nt" else {}
                server = await asyncio.start_server(self._handle, bind, port, **kw)
            except OSError as exc:
                # 端口被占用 / 权限不足 / 地址不可用：说清是哪一种，别只说"失败"
                hint = ""
                if _addr_in_use(exc):
                    hint = "（端口已被其他程序占用，请关掉残留的上位机进程或换个控制端口）"
                msg = f"监听 {bind}:{port} 失败：{exc}{hint}"
                # 同一错误只报一次：端口被长期占用时每 3 秒刷一行会把日志糊死，
                # 真正有用的信息反而被埋掉（E-029）
                if msg != self._last_bind_err:
                    self._last_bind_err = msg
                    self.listeningChanged.emit(False, msg)
                    self.statusText.emit(msg)
                await asyncio.sleep(3.0)
                continue

            self._last_bind_err = ""

            self.listeningChanged.emit(True, f"{bind}:{port}")
            self.statusText.emit(f"已监听控制端口 {bind}:{port}，等待设备接入")
            try:
                async with server:
                    await server.serve_forever()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self.statusText.emit(f"监听异常：{exc}")
            finally:
                server.close()
                # 先断开当前设备连接，否则 _handle 还挂在 readexactly 上，
                # 解释器退出时会报 "Task was destroyed but it is pending"
                self._drop_peer()
                try:
                    await server.wait_closed()
                except Exception:
                    pass
                await asyncio.sleep(0.05)
                self.listeningChanged.emit(False, "监听已停止")
            if self._running:
                await asyncio.sleep(0.5)

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        """一台设备接入。

        温控节点与摄像头节点会分别连进来，所以这里**不再拒绝第二个连接**：
        先按地址建会话，等它发 HELLO 时用能力位确定身份（E-040）。
        同一地址重复连接时，新的顶掉旧的 —— 设备重启后旧连接往往是半开的。
        """
        peer = writer.get_extra_info("peername")
        addr = peer[0] if peer else "?"
        key = f"{peer[0]}:{peer[1]}" if peer else addr

        old = self._sessions.get(key)
        if old is not None:
            self.statusText.emit(f"{addr} 重新连接，关闭旧会话")
            try:
                old.writer.close()
            except Exception:
                pass
            self._sessions.pop(key, None)
            if self._heater_sess is old:
                self._heater_sess = None

        sess = _Session(writer=writer, key=key, peer=addr, last_rx=time.time())
        self._sessions[key] = sess
        self.peerChanged.emit(addr)
        self.statusText.emit(f"设备已接入 {addr}，等待握手")

        watch = asyncio.ensure_future(self._watch(sess))
        try:
            while self._running and self._sessions.get(key) is sess:
                hdr = await reader.readexactly(P.HDR_LEN)
                mtype, seq, plen = P.parse_header(hdr)
                payload = await reader.readexactly(plen) if plen else b""
                sess.last_rx = time.time()
                self._dispatch(sess, mtype, seq, payload)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise                      # 取消要往上抛，吞掉会让任务永远停不下来
        except Exception as exc:
            self.statusText.emit(f"控制通道异常（{addr}）：{exc}")
        finally:
            watch.cancel()
            was_heater = (self._heater_sess is sess)
            if self._sessions.get(key) is sess:
                self._sessions.pop(key, None)
            if was_heater:
                self._heater_sess = None
                for fut in list(self._pending.values()):
                    if not fut.done():
                        fut.set_exception(ConnectionError("连接中断"))
                self._pending.clear()
            try:
                writer.close()
            except Exception:
                pass
            self.statusText.emit(
                f"设备 {addr}（{sess.role or '未识别'}）已断开")
            self.deviceOffline.emit(sess.role, addr)
            self.connectedChanged.emit(self.is_connected)
            if not self.is_connected:
                self.peerChanged.emit("")

    async def _watch(self, sess: _Session) -> None:
        """两条判据：迟迟不握手（多半固件不匹配）、长时间无数据（连接已死）。"""
        started = time.time()
        warned = False
        while self._running and self._sessions.get(sess.key) is sess:
            await asyncio.sleep(0.5)
            now = time.time()
            if not sess.hello_ok and not warned and now - started > HELLO_TIMEOUT:
                warned = True
                msg = (f"{sess.peer} 已接入但 {HELLO_TIMEOUT:.0f} 秒未发握手："
                       f"核对固件版本是否匹配")
                self.helloTimeout.emit(msg)
                self.statusText.emit(msg)
            if now - sess.last_rx > PEER_IDLE_TIMEOUT:
                self.statusText.emit(
                    f"设备 {sess.peer} {PEER_IDLE_TIMEOUT:.0f} 秒无任何数据，主动断开该连接")
                try:
                    sess.writer.close()
                except Exception:
                    pass
                return

    # ------------------------------------------------------------ 收包分发
    def _dispatch(self, sess: _Session, mtype: int, seq: int, payload: bytes) -> None:
        fields = P.parse_tlv(payload)

        if mtype == P.MsgType.HELLO:
            # 设备是客户端，握手由它发起；这里回 ACK 并**确认身份**
            caps = int(fields.get(P.Tag.CAPS, 0))
            role = role_from_caps(caps)
            fw = "{}.{}.{}".format(fields.get(P.Tag.FW_MAJOR, 0),
                                   fields.get(P.Tag.FW_MINOR, 0),
                                   fields.get(P.Tag.FW_PATCH, 0))
            sess.caps = caps
            sess.role = role
            sess.hello_ok = True
            sess.fw = fw
            sess.dev_id = str(fields.get(P.Tag.DEV_ID, ""))

            if role == ROLE_HEATER:
                # 只允许一个温控设备：新来的顶掉旧的，避免两台同时下发指令
                for other_key, other in list(self._sessions.items()):
                    if other is not sess and other.role == ROLE_HEATER:
                        self.statusText.emit(
                            f"已有温控设备 {other.peer}，新设备 {sess.peer} 顶替旧连接")
                        other.role = ""
                        try:
                            other.writer.close()
                        except Exception:
                            pass
                        self._sessions.pop(other_key, None)
                self._heater_sess = sess
                self.connectedChanged.emit(True)

            info = dict(fields)
            info["fw_str"] = fw
            info["role"] = role
            info["peer"] = sess.peer
            self.helloReceived.emit(info)

            self._do_send(P.MsgType.HELLO_ACK, seq,
                          P.tu8(P.Tag.PROTO_VER, P.VERSION), sess)
            # 握手确认后补发校时与配置快照请求
            self._do_send(P.MsgType.TIME_SYNC, next(self._seq),
                          P.tu64(P.Tag.HOST_UNIX, int(time.time() * 1000)), sess)
            self._do_send(P.MsgType.GET_CONFIG, next(self._seq), b"", sess)

            label = {ROLE_HEATER: "温控设备", ROLE_CAM: "摄像头设备"}.get(role, "设备")
            self.deviceOnline.emit(role, sess.peer, fw)
            self.statusText.emit(f"{label} {sess.peer} 握手完成，固件 {fw}")
            return

        if mtype == P.MsgType.PING:
            self._do_send(P.MsgType.PONG, seq,
                          P.tu32(P.Tag.BOOT_MS, 0) + P.tu64(P.Tag.UNIX_MS, 0), sess)
            return

        if mtype == P.MsgType.TELEMETRY:
            # 两台设备都会推遥测，字段完全不同：按角色分流，别混进同一份状态
            if sess.role == ROLE_CAM:
                self.camTelemetryReceived.emit(fields)
            else:
                self.telemetryReceived.emit(fields)
            return

        if mtype == P.MsgType.CONFIG_SNAPSHOT:
            self.configReceived.emit(fields)
            return

        if mtype == P.MsgType.COMMAND_ACK:
            cmd = int(fields.get(P.Tag.CMD, 0))
            result = int(fields.get(P.Tag.RESULT, P.Res.NOT_READY))
            msg = str(fields.get(P.Tag.MSG, ""))
            fut = self._pending.get(seq)
            if fut and not fut.done():
                fut.set_result((cmd, result, msg))
            else:
                self.commandAck.emit(cmd, result, msg, seq)
            return

        if mtype == P.MsgType.LOG:
            level = LOG_LEVEL_NAMES.get(int(fields.get(P.Tag.LEVEL_LOG, 2)), "INFO")
            module = str(fields.get(P.Tag.MODULE, "-"))
            msg = str(fields.get(P.Tag.MSG, ""))
            tag = "heat" if sess.role == ROLE_HEATER else ("cam" if sess.role == ROLE_CAM else "")
            self.logReceived.emit(level, f"{tag}/{module}" if tag else module, msg)
            return

        if mtype == P.MsgType.EVENT:
            self.eventReceived.emit(int(fields.get(P.Tag.EVENT, 0)), str(fields.get(P.Tag.MSG, "")))
            return

    # ------------------------------------------------------------ 配置
    def set_config(self, fields: dict) -> None:
        """按 Tag -> value 下发部分配置。"""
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
        self.send_raw(P.MsgType.SET_CONFIG, payload)


class VideoServer(QThread):
    """视频通道服务端：监听固定端口，设备主动连进来送帧。

    与旧 VideoClient 的唯一区别是「谁 listen」。帧解析、卡顿判定都不变。
    """

    # 时间戳是 int64（unix 毫秒 ~1.7e12），不能声明成 int ——
    # Qt 的 int 是 32 位，emit 时 libshiboken 会抛 OverflowError，
    # 结果延迟计算拿不到值，界面一直显示 0ms。
    frameReady = Signal(bytes, object, object, object)   # jpeg, unix_ms, boot_ms, seq
    connectedChanged = Signal(bool)
    listeningChanged = Signal(bool, str)
    statusText = Signal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._bind = "0.0.0.0"
        self._port = 8889
        self._running = False
        self._srv: Optional[socket.socket] = None
        self._conn: Optional[socket.socket] = None
        self._lock = threading.Lock()
        self._last_bind_err = ""      # 同一条 bind 错误只报一次（E-029）
        self.frames = 0

    def set_port(self, port: int) -> None:
        """换端口：关掉监听让 run() 用新端口重建。"""
        self._port = port
        self._close_all()

    def start_server(self, bind_ip: str = "0.0.0.0", port: int = 8889) -> None:
        """开始监听；**已在运行时若地址/端口变了，逼 `run()` 用新值重建**。

        早期实现只在 `not isRunning()` 时才启动，于是用户在设置里把控制端口
        从 8888 改成 9000 后，控制通道换了端口、视频通道却还钉在 8889 上旧 socket，
        设备两条连接必有一条连不上（E-034）。
        """
        bind_ip = bind_ip or "0.0.0.0"
        changed = (bind_ip != self._bind) or (int(port) != self._port)
        self._bind = bind_ip
        self._port = int(port)
        if not self.isRunning():
            self._running = True
            self.start()
        elif changed:
            self._close_all()      # 置空 _srv/_conn，run() 随即按新地址重绑

    def stop_server(self) -> None:
        self._running = False
        self._close_all()
        self.wait(1500)

    def _close_all(self) -> None:
        with self._lock:
            srv, conn = self._srv, self._conn
            self._srv = None
            self._conn = None
        for s in (conn, srv):
            if not s:
                continue
            try:
                s.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                s.close()
            except Exception:
                pass

    @staticmethod
    def _read_exact(sock: socket.socket, n: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = sock.recv(n - len(buf))
            except socket.timeout:
                return None
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def run(self) -> None:
        while self._running:
            port = self._port
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if os.name == "nt":
                # Windows 的 SO_REUSEADDR 语义是「允许抢占别人已绑定的端口」，
                # 与 Linux「只放行 TIME_WAIT」完全不是一回事：双开上位机（或残留的
                # StoveVision.exe）时两个进程都能监听 8889，连接随机落到其中一个，
                # 现场表现是「设备串口日志说连上了，我这个窗口却什么都没显示」。
                # 用独占模式，第二个实例直接 bind 失败并给出可读的错误（E-056）。
                try:
                    srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except (AttributeError, OSError):
                    pass
            else:
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.settimeout(0.5)
            try:
                srv.bind((self._bind, port))
                srv.listen(1)
            except OSError as exc:
                hint = ("（端口已被其他程序占用，请关掉残留的上位机进程或换个视频端口）"
                        if _addr_in_use(exc) else "")
                msg = f"视频端口 {self._bind}:{port} 监听失败：{exc}{hint}"
                if msg != self._last_bind_err:      # 不刷屏（E-029）
                    self._last_bind_err = msg
                    self.listeningChanged.emit(False, msg)
                    self.statusText.emit(msg)
                try:
                    srv.close()
                except Exception:
                    pass
                self.msleep(2000)
                continue

            with self._lock:
                self._srv = srv
            self.listeningChanged.emit(True, f"{self._bind}:{port}")
            self._last_bind_err = ""
            self.statusText.emit(f"已监听视频端口 {self._bind}:{port}，等待设备接入")

            try:
                while self._running:
                    try:
                        conn, addr = srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break

                    conn.settimeout(3.0)
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    with self._lock:
                        self._conn = conn
                    self.frames = 0
                    self.connectedChanged.emit(True)
                    self.statusText.emit(f"视频设备已接入 {addr[0]}")
                    try:
                        self._serve(conn)
                    finally:
                        with self._lock:
                            self._conn = None
                        try:
                            conn.close()
                        except Exception:
                            pass
                        self.connectedChanged.emit(False)
                        self.statusText.emit("视频通道断开，继续等待设备重连")
            finally:
                with self._lock:
                    self._srv = None
                try:
                    srv.close()
                except Exception:
                    pass
            if self._running:
                self.msleep(300)

    def _serve(self, sock: socket.socket) -> None:
        try:
            while self._running:
                hdr = self._read_exact(sock, P.VIDEO_HDR_LEN)
                if hdr is None:
                    break
                ref = int(time.time() * 1000)
                plen, frame = P.parse_video_header(hdr, ref)
                if plen <= 0 or plen > 2 * 1024 * 1024:
                    self.statusText.emit(f"非法视频帧长 {plen}，断开重连")
                    break
                body = self._read_exact(sock, plen)
                if body is None:
                    break
                self.frames += 1
                self.frameReady.emit(body, frame.unix_ms, frame.boot_ms, frame.seq)
        except OSError as exc:
            # stop_server() 会在另一个线程里 close 掉 socket，这里必然报 10038，属正常收尾
            if self._running:
                self.statusText.emit(f"视频连接异常：{exc}")

