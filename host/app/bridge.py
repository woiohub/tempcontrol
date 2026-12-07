"""Bridge —— QML 与业务层之间唯一的接口。

原则
- 只做状态聚合与信号转发，业务规则留在 core/ 下；
- 所有耗时操作（连接、录制、蓝牙、发现）都不在本类里阻塞；
- QML 只认这里的属性与槽，方便替换后端。
"""

from __future__ import annotations

import os
import socket
import time
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import Property, QObject, QThread, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QImage

from . import __version__
from .core import paths as paths
from .core import protocol as P
from .core.ble_service import BleService
from .core.config_store import ConfigStore
from .core.device_state import DeviceState, HISTORY_SECONDS, TempHistory
from .core.log_service import LogService
from .core.net_client import ControlServer, VideoServer
from .core.recorder import RecordOptions, Recorder
from .core.safety import AlarmEvent, SafetyMonitor
from .core.usb_camera import UsbCamera
from .core.usb_camera import list_cameras as list_usb_cameras

MOD_VIDEO = 1
MOD_TEMP = 2
MOD_STOVE = 4
MOD_FPS = 8

STATUS_DISCONNECTED = "disconnected"
STATUS_CONNECTING = "connecting"
STATUS_CONNECTED = "connected"
STATUS_RECONNECTING = "reconnecting"
STATUS_BLE = "ble"
STATUS_ERROR = "error"

# 多久没有新帧就认为"画面停了"。
# 判据必须是**有没有画面在动**，不是"哪个 socket 还连着"：
# ESP32-CAM 的视频 socket 与"画面"是两回事——本机 USB 摄像头出图时视频 socket
# 本来就不在；视频 socket 短暂重连时画面却可能一直在出（E-046）。
# 1.6 s ≈ 8fps 下 12 帧，够宽松，不会因为一帧抖动就闪遮罩。
VIDEO_STALE_S = 1.6


class UsbScanThread(QThread):
    """后台枚举本机摄像头。

    `list_cameras()` 会真的 `VideoCapture()` 每个索引（0.7~5 s/个），
    放在 GUI 线程里就是整窗冻结。这个线程只负责探测，结果通过信号回主线程。
    """

    found = Signal(object)

    def __init__(self, max_index: int = 6, parent=None) -> None:
        super().__init__(parent)
        self._max_index = max_index

    def run(self) -> None:
        try:
            items = list_usb_cameras(self._max_index)
        except Exception:
            items = []
        self.found.emit(items)


def _prop(typ, getter, notify):
    """属性声明简写。

    绝大多数状态属性共享 stateChanged；**只有 frameVersion 例外**：它每帧都变，
    QML 的 `Image.source` 绑定挂在它上面，notify 必须是 `_ingest_frame` 真正发出的
    `frameVersionChanged`。挂 stateChanged 时只有第一帧（videoLive 由 False 变 True）
    会触发重绘，之后画面永远冻结在那一帧（E-055）。
    """
    return Property(typ, getter, notify=notify)


class Bridge(QObject):
    # ---- 通知信号（QML 侧 Connections 接收） ----
    stateChanged = Signal()
    frameVersionChanged = Signal(int)
    toastRequested = Signal(str, str)                 # level, text
    alarmRaised = Signal(float, float, int, str, int)  # temp, threshold, level, action, target
    alarmCleared = Signal()
    autoDowngradeFailed = Signal(str)
    logAppended = Signal(str, str, str, str)
    logCleared = Signal()
    # 用 object 而非 dict：跨线程投递时 dict 会被转成 QVariantMap，int 键（TLV tag）会丢
    configLoaded = Signal(object)
    recordStarted = Signal(str, str)
    recordStopped = Signal(str, str, int, int)
    recordFailed = Signal(str)
    bleDevicesChanged = Signal(list)
    bleConfigText = Signal(str)
    bleStatusText = Signal(str)
    bleBusyChanged = Signal(bool)
    usbCamerasChanged = Signal(list)       # 后台枚举完成的本机摄像头列表
    videoReady = Signal(bool)
    # 视频源与现实不匹配时提示用户换源（QML 弹确认框，不自动切换）
    sourceSwitchSuggested = Signal(str, str)          # 目标源, 说明文案


    def __init__(self, provider, store: ConfigStore, parent=None) -> None:
        super().__init__(parent)
        self._provider = provider
        self._store = store

        log_dir = os.path.join(os.path.expanduser("~"), "StoveVision", "logs")
        self._log = LogService(log_dir)
        self._state = DeviceState()
        self._history = TempHistory()
        self._threshold = store.threshold()
        self._state.threshold = self._threshold

        self._ctrl = ControlServer(self)
        self._video = VideoServer(self)
        self._usb_cam = UsbCamera(self)
        self._usb_cameras: list = []       # 枚举缓存（只由后台线程写，避免 GUI 卡 1~5 s）
        self._usb_scan: Optional[UsbScanThread] = None
        self._pending_usb_start: Optional[Tuple[int, int, int]] = None
        self._usb_retried = False          # 开流失败后按枚举结果重试，最多一次
        self._recorder = Recorder(self)
        self._ble = BleService(self)
        # 显式起 BLE 事件循环线程：靠首次 scan() 里的懒启动会让 GUI 线程
        # 卡在 _ready.wait() 上（WinRT 初始化可能要好几百毫秒），而且
        # 蓝牙未开启时连一条可读的启动日志都没有。
        self._ble.start()

        self._safety = SafetyMonitor(self._auto_downgrade, self._on_alarm, self._on_alarm_clear)
        self._safety.set_threshold(self._threshold)

        self._frame_version = 0
        self._latency_ms = 0
        self._bitrate_kbps = 0
        self._bw_bytes = 0
        self._bw_t0 = 0.0
        self._last_frame_t = 0.0      # 最后一帧的时间戳，用来判"画面是否还在动"
        self._video_live = False
        self._video_port = 0
        self._status = STATUS_DISCONNECTED
        self._peer_ip = ""
        # 多设备：温控节点走控制通道，摄像头节点可来自 ESP32-CAM 或本机 USB 摄像头
        self._cam_online = False
        self._cam_peer = ""
        self._cam_fw = ""
        self._cam_source = store.camera_source()   # "esp32"（默认）/ "usb"
        self._usb_index = store.camera_usb_index()
        self._usb_active = False
        # 当前**真正在出图**的那一路："" / "esp32" / "usb"。
        # 两路视频是两条独立来源，谁的帧该画必须由它裁决——否则选了 USB
        # 而 CAM 还在推流时，两路帧交替写入同一个 provider，画面就会来回跳（E-050）。
        self._active_src = ""
        self._usb_ok = False             # USB 采集线程是否成功开流
        self._usb_failed = False         # 开流失败（区别于"还没试过"）
        self._src_hint_t0 = 0.0          # "请选择视频源"提示的限频时间戳
        self._t0 = time.time()           # 启动时刻：视频源提示要留一段宽限，别一开机就报警
        self._listening = False
        self._pending_cmd = ""
        self._auto_action = ""
        self._pending_level = 0          # 待确认的档位指令，ACK 成功后才写进显示状态
        self._pending_side = 3           # 关火指令的灶位：1=左 2=右 3=双
        # 回显判据的世代计数：每次新的调火下发都 +1。定时器触发时若世代已变，
        # 说明这 1.6 s 里又下发过别的档位，当前回显属于后一条指令，判据作废（E-066）。
        self._echo_check_token = 0
        self._last_csv_push = 0.0
        self._fps_warn_t0 = 0.0
        self._theme = store.theme()
        self._alarm_sound = store.alarm_sound()
        self._out_dir = store.out_dir() or paths.default_root()
        self._record_modules = MOD_VIDEO | MOD_TEMP | MOD_STOVE | MOD_FPS
        self._last_mp4 = ""
        self._last_csv = ""
        self._last_save_dir = ""

        self._wire()

        self._tick = QTimer(self)
        self._tick.setInterval(250)
        self._tick.timeout.connect(self._on_tick)
        self._tick.start()

        self._log.info("app", f"上位机启动 v{__version__}（监听模式：等设备主动接入）")
        self._log.info("safety",
                       f"高温阈值 {self._threshold:.0f}℃（本机判断，设备只执行转发）")

    # ------------------------------------------------------------ 信号连接
    def _wire(self) -> None:
        c = self._ctrl
        c.connectedChanged.connect(self._on_ctrl_connected)
        c.helloReceived.connect(self._on_hello)
        c.telemetryReceived.connect(self._on_telemetry)
        c.camTelemetryReceived.connect(self._on_cam_telemetry)
        c.deviceOnline.connect(self._on_device_online)
        c.deviceOffline.connect(self._on_device_offline)
        c.configReceived.connect(self._on_config)
        c.commandAck.connect(self._on_ack)
        c.logReceived.connect(self._on_device_log)
        c.eventReceived.connect(self._on_device_event)
        c.statusText.connect(lambda s: self._log.info("net", s))
        c.helloTimeout.connect(self._on_hello_timeout)
        c.listeningChanged.connect(self._on_listen_changed)
        c.peerChanged.connect(self._on_peer_changed)

        v = self._video
        v.frameReady.connect(self._on_cam_frame)
        v.connectedChanged.connect(self._on_video_connected)
        v.statusText.connect(lambda s: self._log.info("video", s))
        v.listeningChanged.connect(
            lambda ok, msg: self._log.log("INFO" if ok else "ERROR", "video", msg))

        u = self._usb_cam
        u.frameReady.connect(self._on_usb_frame)
        u.connectedChanged.connect(self._on_usb_connected)
        u.statusText.connect(lambda s: self._log.info("video", s))
        # 换摄像头必须等旧线程真正收尾再起新一轮：stop_capture() 不再 wait()，
        # 立即 start_capture() 会撞上"线程还活着但已打旗标退出"的窗口。
        u.finished.connect(self._on_usb_thread_finished)

        r = self._recorder
        r.started.connect(lambda mp4, csv: self.recordStarted.emit(mp4, csv))
        r.stopped.connect(self._on_record_stopped)
        r.failed.connect(self._on_record_failed)
        r.logLine.connect(lambda lv, msg: self._log.log(lv, "record", msg))

        b = self._ble
        b.scanFinished.connect(self._on_ble_scan)
        b.devicesUpdated.connect(self._on_ble_scan)
        b.connectedChanged.connect(self._on_ble_connected)
        b.configText.connect(self.bleConfigText.emit)
        b.statusText.connect(self.bleStatusText.emit)
        b.writeResult.connect(self._on_ble_write)
        b.busyChanged.connect(self.bleBusyChanged.emit)
        b.logLine.connect(lambda lv, msg: self._log.log(lv, "ble", msg))

        self._log.appended.connect(self.logAppended.emit)

    # ------------------------------------------------------------ 属性
    deviceStatus = _prop(str, lambda self: self._status, stateChanged)
    ssid = _prop(str, lambda self: self._state.ssid, stateChanged)
    deviceIp = _prop(str, lambda self: self._state.device_ip, stateChanged)
    # 多设备状态：温控节点与摄像头节点分别显示
    camOnline = _prop(bool, lambda self: self._cam_online, stateChanged)
    camPeer = _prop(str, lambda self: self._cam_peer, stateChanged)
    camFw = _prop(str, lambda self: self._cam_fw, stateChanged)
    cameraSource = _prop(str, lambda self: self._cam_source, stateChanged)
    usbActive = _prop(bool, lambda self: self._usb_active, stateChanged)
    usbIndex = _prop(int, lambda self: self._usb_index, stateChanged)
    hostIp = _prop(str, lambda self: self._store.host_ip(), stateChanged)
    lastHost = _prop(str, lambda self: self._store.last_host(), stateChanged)
    lastPort = _prop(int, lambda self: self._store.last_port(), stateChanged)
    bindIp = _prop(str, lambda self: self._store.bind_ip(), stateChanged)
    # 未启动监听时按"上次端口 + 1"预告，避免界面显示"—"让人以为没配置（E-034）
    videoPort = _prop(int, lambda self: self._video_port or (self._store.last_port() + 1), stateChanged)
    peerIp = _prop(str, lambda self: self._peer_ip, stateChanged)
    fpsActual = _prop(float, lambda self: round(self._state.fps_actual, 1), stateChanged)
    fpsConfigured = _prop(int, lambda self: self._state.fps_configured, stateChanged)
    tempC = _prop(float, lambda self: round(self._state.temp_c, 1) if self._state.temp_valid else float("nan"), stateChanged)
    tempValid = _prop(bool, lambda self: self._state.temp_valid, stateChanged)
    tempState = _prop(str, lambda self: self._state.temp_state(), stateChanged)
    threshold = _prop(float, lambda self: self._threshold, stateChanged)
    flame = _prop(int, lambda self: self._state.flame, stateChanged)
    # level 是**本机下发的档位**（显示与安全判断的唯一依据）；levelEcho 是设备回显，
    # 仅供诊断——模块 byte2 实测恒为 0x0E，拿它显示会让档位永远停在"大火"（E-037）。
    level = _prop(int, lambda self: self._state.level_display(), stateChanged)
    levelEcho = _prop(int, lambda self: self._state.level, stateChanged)
    levelName = _prop(str, lambda self: self._state.level_name, stateChanged)
    rssi = _prop(int, lambda self: self._state.rssi, stateChanged)
    dropCount = _prop(int, lambda self: self._state.drop_count, stateChanged)
    uartErr = _prop(int, lambda self: self._state.uart_err, stateChanged)
    videoConnected = _prop(bool, lambda self: self._state.video_connected, stateChanged)
    # 画面是否真的在动（与"哪一路视频源"无关）。界面遮罩、录制提示都用它，
    # 不再看 socket：否则 USB 出图时会一直显示"摄像头信号中断"（E-046）。
    videoLive = _prop(bool, lambda self: self._video_live, stateChanged)
    # 当前活动视频源是否就绪（只有它会上屏，见 _refresh_video_source）。
    # 不能写成 "CAM 通道 or USB 在跑"：选了 USB 而 CAM 也在推流时，
    # 那样会把"没在显示的那一路"算成在线（E-050）。
    videoSourceActive = _prop(bool, lambda self: self._active_src != "", stateChanged)
    videoSource = _prop(str, lambda self: self._video_source_label(), stateChanged)
    # 温控通道是否在线：决定"能不能下发指令"，与视频完全独立
    heaterOnline = _prop(bool, lambda self: self._status == STATUS_CONNECTED, stateChanged)
    bleActive = _prop(bool, lambda self: self._state.ble_active, stateChanged)
    latencyMs = _prop(int, lambda self: self._latency_ms, stateChanged)
    bitrateKbps = _prop(int, lambda self: self._bitrate_kbps, stateChanged)
    alarmSound = _prop(bool, lambda self: self._alarm_sound, stateChanged)
    frameVersion = _prop(int, lambda self: self._frame_version, frameVersionChanged)
    pendingCmd = _prop(str, lambda self: self._pending_cmd, stateChanged)
    theme = _prop(str, lambda self: self._theme, stateChanged)
    outDir = _prop(str, lambda self: self._out_dir, stateChanged)
    lastSaveDir = _prop(str, lambda self: self._last_save_dir, stateChanged)
    firmware = _prop(str, lambda self: self._state.fw, stateChanged)
    devId = _prop(str, lambda self: self._state.dev_id, stateChanged)
    tempValues = _prop("QVariantList", lambda self: self._history.values(), stateChanged)
    tempRange = _prop("QVariantList", lambda self: list(self._history.value_range()), stateChanged)
    historySeconds = Property(int, lambda self: HISTORY_SECONDS, constant=True)

    recording = _prop(bool, lambda self: self._recorder.active, stateChanged)
    recordElapsed = _prop(int, lambda self: self._recorder.elapsed_ms() // 1000, stateChanged)
    recordSize = _prop(int, lambda self: self._recorder.size_bytes, stateChanged)
    recordModules = _prop(int, lambda self: self._record_modules, stateChanged)
    lastMp4 = _prop(str, lambda self: self._last_mp4, stateChanged)
    lastCsv = _prop(str, lambda self: self._last_csv, stateChanged)
    recordDropped = _prop(int, lambda self: self._recorder.frames_dropped, stateChanged)

    # ------------------------------------------------------------ 连接
    @Slot(str, int)
    def startServer(self, bind_ip: str = "0.0.0.0", port: int = 8888) -> None:
        """开始监听，等待设备主动接入（v0.2.0 起设备是客户端）。"""
        bind_ip = (bind_ip or "").strip() or "0.0.0.0"
        try:
            port = int(port)
        except (TypeError, ValueError):
            self.toastRequested.emit("error", "端口非法")
            return
        if not (1024 <= port <= 65535):
            self.toastRequested.emit("error", "端口范围 1024~65535")
            return
        if bind_ip != "0.0.0.0" and bind_ip.count(".") != 3:
            self.toastRequested.emit("error", "监听地址格式不正确")
            return

        # 视频端口恒等于「控制端口 + 1」（v0.2.1 规格）。
        # 绝不能再从设备快照里取 video_port：快照可能是旧端口（8081），
        # 一旦控制端口也是 8081，两个通道会抢同一个端口——视频线程赢了并接上设备，
        # 控制端每秒 EADDRINUSE，现象是"视频有画面、主机永远离线"（E-029）。
        vport = port + 1
        if vport > 65535:
            self.toastRequested.emit("error", "控制端口过大，无法分配视频端口")
            return
        cached_vport = int(self._store.load_device_config().get("video_port") or 0)
        if cached_vport and cached_vport != vport:
            self._log.warn(
                "net",
                f"设备配置里视频端口是 {cached_vport}，本版固定用 控制+1={vport}；"
                f"请在「设置 → 设备配置」把视频端口改成 {vport} 并保存")
        cached_ctrl = int(self._store.load_device_config().get("ctrl_port") or 0)
        if cached_ctrl and cached_ctrl != port:
            # 设备侧若仍是旧端口，它根本连不上来，界面只会"等待设备"——提前说清楚
            self._log.warn(
                "net",
                f"设备上次上报的控制端口是 {cached_ctrl}，本机监听 {port}；"
                f"设备若仍是旧配置将连不上（擦掉 NVS 或改用 {cached_ctrl} 监听）")
        self._video_port = vport

        self._store.set_bind_ip(bind_ip)
        self._store.set_last_port(port)

        self._set_status(STATUS_CONNECTING)
        self._log.info("net", f"监听 {bind_ip}:{port}（视频 {vport}），等待设备接入")
        self._ctrl.start(bind_ip, port)
        self._video.start_server(bind_ip, vport)

        # 视频源是 auto 时，给 ESP32-CAM 一点时间连上来；连不上就退回本机摄像头
        QTimer.singleShot(2500, self._refresh_video_source)

    @Slot()
    def stopServer(self) -> None:
        self._ctrl.stop()
        self._video.stop_server()
        self._peer_ip = ""
        self._set_status(STATUS_DISCONNECTED)
        self._log.warn("net", "已停止监听")

    @Slot()
    def reconnect(self) -> None:
        """重新监听（沿用已保存的地址与端口）。

        端口不在这里改：换端口请走「设置 → 本机监听」，那里会一并重启视频通道。
        """
        self.startServer(self._store.bind_ip(), self._store.last_port())

    @Slot(result="QVariantList")
    def localAddresses(self) -> list:
        """本机可用的 IPv4 列表，给界面提示"设备该连哪个地址"。"""
        ips: list = []
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip.startswith("127.") or ip.startswith("169.254."):
                    continue
                if ip not in ips:
                    ips.append(ip)
        except OSError:
            pass
        return ips

    # ------------------------------------------------------------ 指令
    def _send(self, cmd: int, extra: bytes, tag: str) -> None:
        if self._status != STATUS_CONNECTED:
            self.toastRequested.emit("error", "设备未连接，指令未下发")
            return
        self._pending_cmd = tag
        self.stateChanged.emit()
        self._ctrl.send_command(cmd, extra)

    @Slot(int)
    def setLevel(self, level: int) -> None:
        if level not in (P.LEVEL_LOW, P.LEVEL_MID, P.LEVEL_HIGH):
            self.toastRequested.emit("error", "非法档位")
            return
        self._auto_action = ""
        self._pending_level = level      # 等 ACK 确认后再改显示值，失败则保持原档位
        self._echo_check_token += 1      # 作废旧的下发回显判据（E-066）
        self._send(P.Cmd.SET_LEVEL, P.tu8(P.Tag.LEVEL, level), "level")

    @Slot()
    def flameOff(self) -> None:
        """全部关火（左 + 右）。"""
        self._flame_off(3)

    @Slot()
    def flameOffLeft(self) -> None:
        """只关左灶（byte3=0xAA，byte4 不动）。"""
        self._flame_off(1)

    @Slot()
    def flameOffRight(self) -> None:
        """只关右灶（byte4=0xAA，byte3 不动）。"""
        self._flame_off(2)

    def _flame_off(self, side: int) -> None:
        """关火：灶位与当前档位都由本机带下来。

        设备只把这两个字节写进 `0xCC` 帧，**不自己挑档位、不判断该关哪边**（E-038）。
        """
        self._auto_action = ""
        self._pending_side = side
        extra = P.tu8(P.Tag.MODULE, side) + P.tu8(P.Tag.LEVEL, self._state.level_display())
        self._send(P.Cmd.FLAME_OFF, extra, "flame")

    @Slot(float)
    def applyThreshold(self, value: float) -> None:
        """阈值是上位机的安全参数，只在本机生效，不下发设备。"""
        value = max(0.0, min(1000.0, float(value)))
        self._threshold = value
        self._state.threshold = value
        self._safety.set_threshold(value)
        self._store.set_threshold(value)
        self.stateChanged.emit()
        self.toastRequested.emit("success", f"预警阈值已设为 {value:.0f}℃（本机生效）")
        self._log.info("safety", f"预警阈值设为 {value:.0f}℃（仅本机判断，设备不参与）")

    @Slot(str, str, str, int, int, int, int)
    def applyConfig(self, ssid: str, password: str, host_ip: str,
                    ctrl_port: int, video_port: int, fps: int,
                    jpeg_q: int) -> None:
        if not ssid.strip():
            self.toastRequested.emit("error", "SSID 不能为空")
            return
        if not (1024 <= ctrl_port <= 65535) or not (1024 <= video_port <= 65535):
            self.toastRequested.emit("error", "端口范围 1024~65535")
            return
        if ctrl_port == video_port:
            self.toastRequested.emit("error", "控制端口与视频端口不能相同")
            return
        if not (1 <= fps <= 30):
            self.toastRequested.emit("error", "帧率范围 1~30")
            return
        if not (6 <= jpeg_q <= 40):
            self.toastRequested.emit("error", "JPEG 质量范围 6~40")
            return

        cached_ctrl = int(self._store.load_device_config().get("ctrl_port")
                          or self._store.last_port())
        port_changed = (ctrl_port != cached_ctrl)
        self._pending_cmd = "config"
        self.stateChanged.emit()
        self._ctrl.set_config({
            P.Tag.CFG_WIFI_SSID: ssid,
            P.Tag.CFG_WIFI_PASS: password,
            P.Tag.CFG_HOST_IP: host_ip,
            P.Tag.CFG_CTRL_PORT: ctrl_port,
            P.Tag.CFG_VIDEO_PORT: video_port,
            P.Tag.CFG_FPS: fps,
            P.Tag.CFG_JPEG_Q: jpeg_q,
        })
        self._store.set_host_ip(host_ip)
        self._store.set_last_port(ctrl_port)

        if port_changed:
            self._log.warn("net", f"控制端口改为 {ctrl_port}，设备重启后需用新端口连接")
        self._log.info("net", "配置已下发，等待设备确认")

    @Slot()
    def requestConfig(self) -> None:
        self._ctrl.send_raw(P.MsgType.GET_CONFIG)

    @Slot()
    def syncTime(self) -> None:
        self._ctrl.send_raw(P.MsgType.TIME_SYNC, P.tu64(P.Tag.HOST_UNIX, int(time.time() * 1000)))

    @Slot()
    def startSniff(self) -> None:
        self._send(P.Cmd.SNIFF_START, b"", "sniff")

    @Slot()
    def stopSniff(self) -> None:
        self._send(P.Cmd.SNIFF_STOP, b"", "sniff")

    # ------------------------------------------------------------ ACK
    def _on_ack(self, cmd: int, result: int, msg: str, seq: int) -> None:
        self._pending_cmd = ""
        ok = (result == int(P.Res.OK))
        text = msg or P.RES_TEXT.get(P.Res(result), f"错误码 {result}")

        if ok:
            # 档位只在下发成功后落到显示状态：失败时界面保持原档位，不假装已切换
            if cmd == int(P.Cmd.SET_LEVEL):
                lvl = self._pending_level
                self._state.set_level_cmd(lvl)
                # 1.6 s 后回头看模块回显有没有变——这是现场唯一能自动拿到的
                # "模块到底认不认这帧"的证据（T-6 / E-047）。带上当时的世代，
                # 期间若有新下发就作废，避免拿后一档的回显去判前一档（E-066）。
                token = self._echo_check_token
                QTimer.singleShot(1600, lambda: self._check_level_echo(lvl, token))
            elif cmd == int(P.Cmd.FLAME_OFF) and self._pending_side == 3:
                # 只有"双灶都关"才把档位归零；只关单侧时另一侧还在烧，
                # 档位字段是两灶共用的，不能跟着清零（E-038）
                self._state.set_level_cmd(0x00)
            if self._auto_action == "level":
                self.toastRequested.emit("success", f"已自动降为{text}")
            elif cmd == int(P.Cmd.SET_LEVEL):
                self.toastRequested.emit("success", f"已切换 {text}")
            else:
                self.toastRequested.emit("success", text)
        else:
            if self._auto_action == "level":
                # 自动降档失败是安全事件：必须比普通下发失败更醒目
                self.autoDowngradeFailed.emit(text)
                self.toastRequested.emit("error", f"自动降档失败：{text}，请立即手动降档或关火")
                self._log.error("safety", f"自动降档失败：{text}")
            else:
                self.toastRequested.emit("error", text)
            self._log.error("cmd", f"指令 {cmd:#04x} 失败：{text}")
        self._auto_action = ""

        self.stateChanged.emit()

    # ------------------------------------------------------------ 安全
    def _auto_downgrade(self, target_level: int) -> None:
        self._auto_action = "level"
        self._pending_level = target_level
        self._echo_check_token += 1      # 自动降档也是一次新的下发（E-066）
        self._log.warn("safety", f"高温自动降档 → {P.LEVEL_NAMES.get(target_level, '?')}")
        self._ctrl.send_command(P.Cmd.SET_LEVEL, P.tu8(P.Tag.LEVEL, target_level))

    def _on_alarm(self, evt: AlarmEvent) -> None:
        self._log.warn("safety",
                       f"温度 {evt.temp_c:.1f}℃ 超过阈值 {evt.threshold:.0f}℃（当前 {P.LEVEL_NAMES.get(evt.level, '?')}）")
        if self._alarm_sound:
            self._beep()
        target = evt.target_level or 0
        self.alarmRaised.emit(evt.temp_c, evt.threshold, evt.level, evt.action, target)
        self.stateChanged.emit()

    @staticmethod
    def _beep() -> None:
        """不依赖音频素材的系统提示音，仅 Windows 实现，失败静默。"""
        try:
            import winsound  # type: ignore
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

    @Slot(bool)
    def setAlarmSound(self, enabled: bool) -> None:
        self._alarm_sound = bool(enabled)
        self._store.set_alarm_sound(self._alarm_sound)
        self.stateChanged.emit()

    @Slot()
    def rebootDevice(self) -> None:
        if self._status != STATUS_CONNECTED:
            self.toastRequested.emit("error", "设备未连接")
            return
        self._log.warn("cmd", "下发重启指令")
        self._send(P.Cmd.REBOOT, b"", "reboot")
        self.toastRequested.emit("warn", "设备正在重启，稍后会自动重连")

    def _on_alarm_clear(self) -> None:
        self._log.info("safety", "温度已回落，告警解除")
        self.alarmCleared.emit()
        self.stateChanged.emit()

    @Slot()
    def acknowledgeAlarm(self) -> None:
        self.alarmCleared.emit()
        self.stateChanged.emit()

    @Slot(str, str)
    def showToast(self, level: str, text: str) -> None:
        """QML 主动弹提示：用于"后端没有事件可依赖"的纯前端操作（如应用监听参数）。"""
        self.toastRequested.emit(level or "success", text)

    # ------------------------------------------------------------ 保存路径
    @Slot(result=str)
    def defaultOutDir(self) -> str:
        """默认保存根目录（用户目录下），供界面"恢复默认"使用。"""
        return paths.default_root()

    @Slot(str)
    def setOutDir(self, path: str) -> None:
        """设置保存根目录：先验证可创建再落盘，避免把不可写路径存进配置。"""
        path = (path or "").strip()
        if not path:
            self.toastRequested.emit("error", "保存路径不能为空")
            return
        path = os.path.abspath(os.path.expanduser(path))
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            self.toastRequested.emit("error", f"目录不可用：{exc}")
            self._log.error("io", f"保存目录不可用：{path}（{exc}）")
            return
        if path == self._out_dir:
            return
        self._out_dir = path
        self._store.set_out_dir(path)
        self._log.info("io", f"保存根目录改为 {path}")
        self.toastRequested.emit("success", "保存目录已更新")
        self.stateChanged.emit()

    @Slot(str, int, result=str)
    def previewRecordDir(self, root: str, modules: int) -> str:
        """算一次录制会落在哪个目录（不创建），供录制对话框实时预览。"""
        return paths.preview_dir(root or self._out_dir, paths.KIND_RECORD, int(modules))

    @Slot(str, result=str)
    def toLocalPath(self, url: str) -> str:
        """QML 目录对话框给的 `file:///...` → 本地路径。

        QML 里手写 `replace("file:///", "")` 会把中文和空格留成 `%E4%B8%AD` 这种
        百分号编码，目录名就真的带着百分号创建出来（见 E-032）。
        """
        if not url:
            return ""
        local = QUrl(url).toLocalFile()
        return local or url

    # ------------------------------------------------------------ 录制
    @Slot(int, str)
    def startRecording(self, modules: int, out_dir: str = "") -> None:
        if self._recorder.active:
            return
        root = (out_dir or self._out_dir).strip() or self._out_dir
        root = os.path.abspath(os.path.expanduser(root))
        self._out_dir = root
        self._store.set_out_dir(root)
        self._record_modules = int(modules)
        opts = RecordOptions(
            save_video=bool(modules & MOD_VIDEO),
            save_temp=bool(modules & MOD_TEMP),
            save_stove=bool(modules & MOD_STOVE),
            save_fps=bool(modules & MOD_FPS),
            out_dir=root,
            modules=int(modules),
            fps=self._state.fps_configured or 15,
        )
        try:
            self._recorder.start(opts)
            self._log.info("record", f"开始录制 → {self._recorder.session_dir}")
        except Exception as exc:
            self.toastRequested.emit("error", f"录制启动失败：{exc}")
            self._log.error("record", f"录制启动失败：{exc}")
        self.stateChanged.emit()

    @Slot()
    def stopRecording(self) -> None:
        if not self._recorder.active:
            return
        self._recorder.stop()
        self.stateChanged.emit()

    def _on_record_stopped(self, mp4: str, csv: str) -> None:
        self._last_mp4 = mp4
        self._last_csv = csv
        self._last_save_dir = self._recorder.session_dir
        self.recordStopped.emit(mp4, csv, self._recorder.frames_written, self._recorder.frames_dropped)
        self._log.info("record", f"录制结束：{self._last_save_dir}")
        self.stateChanged.emit()

    def _on_record_failed(self, msg: str) -> None:
        self.recordFailed.emit(msg)
        self.toastRequested.emit("error", f"录制失败：{msg}")
        self.stateChanged.emit()

    @Slot(str)
    def openPath(self, path: str) -> None:
        if not path:
            return
        target = path if os.path.isdir(path) else os.path.dirname(path)
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))
        else:
            self.toastRequested.emit("error", "目录不存在")

    @Slot(str)
    def exportLogs(self, path: str) -> None:
        try:
            n = self._log.export(path)
            self.toastRequested.emit("success", f"已导出 {n} 条日志")
        except Exception as exc:
            self.toastRequested.emit("error", f"导出失败：{exc}")

    @Slot()
    def clearLogs(self) -> None:
        self._log.clear()

    @Slot(str)
    def setTheme(self, theme: str) -> None:
        self._theme = theme
        self._store.set_theme(theme)
        self.stateChanged.emit()

    # ------------------------------------------------------------ 蓝牙
    @Slot()
    def bleScan(self) -> None:
        self._ble.scan()

    @Slot(str)
    def bleConnect(self, address: str) -> None:
        self._ble.connect_device(address)

    @Slot(str, str, str, int)
    def bleWrite(self, ssid: str, password: str, host_ip: str, fps: int) -> None:
        self._ble.write_config(ssid, password, host_ip, fps)

    @Slot()
    def bleDisconnect(self) -> None:
        self._ble.disconnect_device()

    @Slot()
    def bleRead(self) -> None:
        self._ble.read_config()

    # ------------------------------------------------------------ 内部回调
    def _set_status(self, status: str) -> None:
        if self._status != status:
            self._status = status
            self.stateChanged.emit()

    def _on_ctrl_connected(self, ok: bool) -> None:
        """设备接入 / 断开（不再代表"我方连上了设备"）。"""
        if ok:
            self._set_status(STATUS_CONNECTED)
            self._log.info("net", "控制通道已建立（设备已接入）")
        else:
            # 温控掉线后必须把温度标成失效：否则界面会一直显示断线前那一刻的
            # 88℃ 且 tempValid=True，看起来像还在实时测温。只清温度这一路，
            # 摄像头/视频状态一个都不动（两设备互不干扰）。
            self._state.temp_valid = False
            self._safety.update(self._state.temp_c, False, self._state.level_display())
            if self._status != STATUS_BLE:
                # 监听还在，只是设备掉线：显示"等待设备"而不是彻底断开
                self._set_status(STATUS_RECONNECTING if self._listening else STATUS_DISCONNECTED)
            self.stateChanged.emit()

    def _on_listen_changed(self, ok: bool, msg: str) -> None:
        self._listening = bool(ok)
        if not ok:
            self._set_status(STATUS_ERROR)
            # 端口被占用是最常见的失败：直接告诉用户去哪儿换端口，
            # 而不是让他对着"设备连不进来"猜（E-034）
            self.toastRequested.emit("error", f"{msg}（可在「设置 → 本机监听」换端口）")
        elif self._status in (STATUS_DISCONNECTED, STATUS_ERROR):
            self._set_status(STATUS_CONNECTING)
        self.stateChanged.emit()

    def _on_peer_changed(self, addr: str) -> None:
        self._peer_ip = addr
        self.stateChanged.emit()

    def _on_hello_timeout(self, msg: str) -> None:
        """设备接入但不握手：多半是固件版本/协议不匹配。"""
        self._log.error("net", msg)
        self.toastRequested.emit("error", "设备未应答握手，核对固件与上位机版本")

    def _on_video_connected(self, ok: bool) -> None:
        self._state.video_connected = ok
        self.videoReady.emit(ok)
        # 不断开就清画面：ESP32 视频通道掉了但本机摄像头还在出图时，
        # 清空会让 good 画面变黑；真没画面时由 _on_tick 的"新鲜度"判据统一处理
        self._refresh_video_source()
        self.stateChanged.emit()

    def _on_usb_connected(self, ok: bool) -> None:
        self._usb_active = ok
        self._usb_ok = ok
        if ok:
            self.videoReady.emit(True)
            self._usb_failed = False
        else:
            self._usb_failed = True      # 开流失败：等用户重新选源再试，别自动重试刷日志
            self.videoReady.emit(False)
            # 后台枚举一次：可能只是索引变了。不要在 UI 线程同步枚举。
            # 只有当前确实选了 USB 才做——切回 ESP32-CAM 时的正常收尾不该触发。
            if self._cam_source == "usb":
                self._ensure_usb_scanned()
        self._refresh_video_source()
        self.stateChanged.emit()

    # ------------------------------------------------------------ 摄像头源
    @Slot(result="QVariantList")
    def listUsbCameras(self) -> list:
        """给界面下拉框：本机所有可用摄像头。"""
        return list(self._usb_cameras)

    @Slot(result="QVariantList")
    def refreshUsbCameras(self) -> list:
        """触发一次后台枚举，立即返回**当前缓存**（结果稍后由 usbCamerasChanged 推送）。

        枚举会真的打开每个摄像头，一次 0.7~5 s；绝不能在 GUI 线程里同步做。
        """
        self._ensure_usb_scanned()
        return list(self._usb_cameras)

    def _ensure_usb_scanned(self) -> None:
        """只起一个后台枚举线程；探测期间不阻塞界面。"""
        if self._usb_scan is not None and self._usb_scan.isRunning():
            return
        t = UsbScanThread(6, self)
        t.found.connect(self._on_usb_scanned)
        t.finished.connect(t.deleteLater)
        self._usb_scan = t
        t.start()

    def _on_usb_scanned(self, items: list) -> None:
        self._usb_cameras = list(items or [])
        if self._usb_cameras:
            names = "、".join(c["label"] for c in self._usb_cameras)
            self._log.info("video", f"检测到 {len(self._usb_cameras)} 个本机摄像头：{names}")
        else:
            self._log.warn("video", "本机未检测到可用摄像头")
        self.usbCamerasChanged.emit(list(self._usb_cameras))

        # 选了 USB 但开流失败：枚举结果里若有别的索引，只重试一次，
        # 不有界重试的话故障时会刷屏并掩盖真实原因。
        if (self._cam_source == "usb" and not self._usb_ok
                and self._usb_cameras and not self._usb_retried):
            avail = [c["index"] for c in self._usb_cameras]
            if self._usb_index not in avail:
                self._usb_index = avail[0]
                self._store.set_camera_usb_index(self._usb_index)
            self._usb_retried = True
            self._usb_failed = False
            self._usb_cam.start_capture(self._usb_index,
                                         self._state.fps_configured or 15, 80)
        self.stateChanged.emit()

    def _on_usb_thread_finished(self) -> None:
        """采集线程收尾后，再起排队中的新一轮（换摄像头用）。"""
        pending = self._pending_usb_start
        self._pending_usb_start = None
        if pending and self._cam_source == "usb":
            self._usb_cam.start_capture(*pending)

    @Slot(str)
    def setCameraSource(self, source: str) -> None:
        """视频源：esp32（默认）/ usb。

        没有 "auto" 了：自动换源会在两路之间来回切，画面在"USB 残留帧"和
        "CAM 实时帧"之间跳（E-050）。需要换源时由界面**询问用户**。
        """
        if source == "auto":          # 兼容旧配置/旧调用
            source = "esp32"
        if source not in ("esp32", "usb"):
            return
        self._cam_source = source
        self._store.set_camera_source(source)
        self._usb_failed = False      # 用户重新选了源，允许再试一次
        self._usb_retried = False     # 允许按新的枚举结果再重试一次
        label = {"esp32": "ESP32-CAM", "usb": "本机 USB 摄像头"}[source]
        self._log.info("video", f"视频源设为「{label}」")
        self._refresh_video_source()
        self.stateChanged.emit()

    @Slot(int)
    def setUsbCamera(self, index: int) -> None:
        """指定用哪个本机摄像头；正在采集时立即重开。"""
        self._usb_index = int(index)
        self._store.set_camera_usb_index(self._usb_index)
        self._usb_failed = False
        self._usb_retried = False
        params = (self._usb_index, self._state.fps_configured or 15, 80)
        if self._usb_cam.isRunning():
            # 打旗标 → 线程收尾 → finished 里再起新一轮。
            # stop_capture() 不 wait()，所以这里绝不能紧接着 start_capture()：
            # 那时 QThread 还活着，start_capture() 只改参数、不会真的重新开流。
            self._pending_usb_start = params
            self._usb_cam.stop_capture()
        elif self._cam_source == "usb":
            self._usb_cam.start_capture(*params)
        else:
            self._refresh_video_source()
        self._log.info("video", f"本机摄像头切到 #{self._usb_index}")
        self.stateChanged.emit()

    def _refresh_video_source(self) -> None:
        """按「用户选择 + 现实情况」决定哪一路出图，并在不匹配时**提示/询问**。

        两条硬规则：
          1. **绝不自动换源**。以前 "auto" 模式会在 CAM 上下线时自己切换，
             用户看到的是画面在两路之间跳（E-050）；
          2. 任何时刻只有一路是 `_active_src`，另一路即使还在推流也不上屏
             （由 `_ingest_frame` 拦掉）。
        """
        if self._cam_source == "esp32":
            if self._usb_cam.active:
                self._usb_cam.stop_capture()
                self._usb_active = False
                self._log.info("video", "视频源为 ESP32-CAM，本机摄像头已停止")
            self._active_src = "esp32" if self._state.video_connected else ""
            if not self._state.video_connected:
                self._hint_no_cam()
            return

        # ---- 本机 USB 摄像头
        if self._usb_ok:
            self._active_src = "usb"
            return
        self._active_src = ""

        if self._usb_failed:
            # 试过了、开不了流：等用户重新选源。此处只提示，不再自动重试
            if self._state.video_connected:
                self._suggest_switch(
                    "esp32",
                    "本机 USB 摄像头未连接/打不开，但 ESP32-CAM 已接入。\n"
                    "要切换到 ESP32-CAM 吗？")
            else:
                self._hint_no_source("本机 USB 摄像头未连接：请插上摄像头并点「检测本机摄像头」")
            return

        # 首次启用 USB：**直接按上次保存的索引开流，不要先枚举**。
        # 枚举会真的打开每个设备，与正在开流的那一路互相抢，实测把 2 s 拖成 10 s，
        # 用户看到的是十几秒黑屏。枚举只在开流失败后由后台线程补做
        # （_on_usb_connected(False) → _ensure_usb_scanned → _on_usb_scanned 重试一次）。
        if not self._usb_cam.isRunning():
            self._usb_cam.start_capture(self._usb_index,
                                        self._state.fps_configured or 15, 80)
            self._log.info("video",
                           f"视频源切换到本机摄像头 #{self._usb_index}（编码质量 80）")
        return

    # ------------------------------------------------------------ 视频源提示
    def _hint_no_cam(self) -> None:
        """选了 ESP32-CAM 但它没接上：提醒用户接设备或改用本机摄像头。

        - 启动后 10 s 内不提示：设备上电、WiFi 重连都要时间，一开机就警告是误报；
        - 同一类提示 180 s 内只出一次（`_on_tick` 每 250 ms 会来问一遍），
          3 分钟足够让人注意到，又不至于变成唠叨。
        """
        now = time.time()
        if now - self._t0 < 10.0:
            return
        if now - self._src_hint_t0 < 180.0:
            return
        self._src_hint_t0 = now
        self._log.warn("video", "视频源为 ESP32-CAM，但摄像头设备未接入")
        self.toastRequested.emit(
            "warn", "摄像头设备未接入：请给 ESP32-CAM 上电/联网，或在「设置 → 视频源」改选本机 USB 摄像头")

    def _hint_no_source(self, text: str) -> None:
        now = time.time()
        if now - self._src_hint_t0 < 60.0:
            return
        self._src_hint_t0 = now
        self._log.warn("video", text)
        self.toastRequested.emit("warn", text)

    def _suggest_switch(self, target: str, text: str) -> None:
        """源与现实不匹配：弹确认框问用户，**不替他改**。"""
        now = time.time()
        if now - self._src_hint_t0 < 20.0:
            return
        self._src_hint_t0 = now
        self._log.warn("video", text.replace("\n", " "))
        self.sourceSwitchSuggested.emit(target, text)

    def _on_hello(self, info: Dict[str, Any]) -> None:
        self._state.fw = info.get("fw_str", "")
        self._state.dev_id = str(info.get(P.Tag.DEV_ID, ""))
        self._state.fps_configured = int(info.get(P.Tag.CFG_FPS, self._state.fps_configured))
        self.stateChanged.emit()

    def _on_telemetry(self, fields: Dict[str, Any]) -> None:
        self._state.apply_telemetry(fields)
        # 阈值以「配置快照 / 用户设置」为唯一真源，不采用遥测回灌值，
        # 否则下发与设备生效之间的时间差会让 UI 上的阈值来回跳。
        self._state.threshold = self._threshold
        self._history.push(self._state.temp_c, self._state.temp_valid)

        # 告警由 SafetyMonitor 内部经 _on_alarm 回调发出，这里不重复处理
        # 用本机下发的档位做安全判断：设备回显恒 0x0E，会让"降一档"永远从大火算起（E-037）
        self._safety.update(self._state.temp_c, self._state.temp_valid,
                            self._state.level_display())

        self._push_record_snapshot()
        self._check_fps_gap()
        self.stateChanged.emit()

    def _push_record_snapshot(self) -> None:
        """把当前状态快照写进 CSV（任意一路遥测到达都触发，统一 0.2s 节流）。

        以前只有温控遥测会推，于是「只有摄像头节点在线」时 CSV 里一行都没有，
        帧率也就没被记录下来。两路共用这一个节流器，不会出现双倍行。
        """
        if not self._recorder.active:
            return
        now = time.time()
        if now - self._last_csv_push < 0.2:
            return
        self._last_csv_push = now
        self._recorder.push_telemetry(self._state)

    def _on_cam_telemetry(self, fields: Dict[str, Any]) -> None:
        """摄像头节点的遥测：只有帧率与丢帧统计。

        温度、档位、检火都归温控节点，不能混进同一份 DeviceState ——
        否则两台设备的字段会互相覆盖（E-040）。
        """
        self._state.fps_actual = float(fields.get(P.Tag.FPS_ACTUAL, self._state.fps_actual))
        self._state.fps_configured = int(fields.get(P.Tag.CFG_FPS, self._state.fps_configured))
        self._state.drop_count = int(fields.get(P.Tag.DROP_COUNT, self._state.drop_count))
        self._state.send_err = int(fields.get(P.Tag.SEND_ERR, self._state.send_err))
        self._push_record_snapshot()   # 只有摄像头节点在线时也要把帧率写进 CSV
        self._check_fps_gap()
        self.stateChanged.emit()

    def _on_device_online(self, role: str, peer: str, fw: str) -> None:
        label = {"heater": "温控", "cam": "摄像头"}.get(role, "未知角色")
        if role == "cam":
            self._cam_online = True
            self._cam_peer = peer
            self._cam_fw = fw
        elif role == "heater":
            self._peer_ip = peer
        self._log.info("net", f"{label}设备在线 {peer}（fw {fw or '?'}）")
        self.stateChanged.emit()

    def _on_device_offline(self, role: str, peer: str) -> None:
        label = {"heater": "温控", "cam": "摄像头"}.get(role, "未知角色")
        if role == "cam":
            self._cam_online = False
            self._cam_peer = ""
            self._cam_fw = ""
        # 温度/档位属于温控节点，摄像头离线时一个都不碰
        self._log.warn("net", f"{label}设备离线 {peer}")
        self.stateChanged.emit()

    def _check_level_echo(self, level: int, token: int) -> None:
        """下发成功后，用模块回显（`byte2`）判断"模块认不认这帧"（E-066 更正）。

        `byte2` 是**模块采纳的最后一条下行命令的档位回显**，会跟着命令变：
        `firmware_heater/serialdata/data.md` 的 CH340 抓包里，15:39:06.880 下发
        `CC 0A 01 … D7`，15:39:07.180（+300 ms）回显就由 `0x09` 变成 `0x01`。
        旧注释说它「恒为 0x0E、不随手动调火变化」（T-6）是当时的误判——
        那次观察里命令根本没被采纳，或用户用的是灶台物理旋钮。
        T-6 / T-10 已据此结案：**模块接受 0x01，小火编码没有错**。

        注意回显≠火焰实际状态（物理旋钮、关火后都可能不更新），所以界面高亮
        与安全判断仍只用本机下发值 `level_cmd`（E-037 不变）。

        判据生效的前提是「这 1.6 s 内没有新的下发」：`token` 与当前世代不一致
        就直接跳过。旧实现读的是触发那一刻的**当前**回显，用户连点时会把
        后一档的回显算到前一档头上，日志里刷出一批"模块没有采用这一帧"的
        假告警（2026-12-05 现场日志 8 条全是这种误判）。

        结论只写日志、不弹窗：这是诊断信息，不是告警。真正的补发闭环在
        设备侧 heater 层，不在这里（E-066）。
        """
        if self._status != STATUS_CONNECTED:
            return
        if token != self._echo_check_token:
            self._log.info("cmd", "期间又有新的档位下发，跳过本次回显判据（避免张冠李戴）")
            return

        echo = self._state.level
        if echo == level and level != 0x0E:
            self._log.info(
                "cmd",
                f"下发 0x{level:02X} 后模块回显变成 0x{echo:02X}：这一帧被模块接受了")
        elif echo == level:
            self._log.info(
                "cmd",
                f"下发 0x{level:02X}，回显也是 0x{echo:02X}：原本可能就在大火档，"
                "回显无法区分是否采纳；设备侧已跳过确认，请以火焰为准")
        else:
            self._log.warn(
                "cmd",
                f"下发 0x{level:02X} 后模块回显仍为 0x{echo:02X}：本次未观察到目标回显。"
                "设备侧应在确认窗口内已补发，查看 dev/heat/heater 日志里的"
                "『回显未确认，补发』与『已被模块采纳』；若仍无变化，再查"
                "① 设备 TX 是否接到模块 RX、是否共地 ② TX #n 整帧日志。"
                "不要改『校验和跳过帧头』——四档帧的校验和已由 CH340 抓包反证正确")

    def _check_fps_gap(self) -> None:
        """实际帧率长期低于设定时，把原因说清楚（每 60 s 最多一条）。

        设备是「YUV422 取帧 → 软件 JPEG → 单帧发送」的串行链路：SC030IOT 没有
        硬件编码器，QVGA 每帧编码要几十毫秒，再叠加传感器出帧间隔。`vTaskDelayUntil`
        只能把循环**限速**到设定值，不能加速，所以设定 15 而实测 8 属于物理上限，
        不是丢包或链路问题。这里不静默，也不假装"配置即达到"（E-033）。
        """
        cfg = self._state.fps_configured
        act = self._state.fps_actual
        if cfg <= 0 or act <= 0.1 or act >= cfg * 0.7:
            return
        now = time.time()
        if now - self._fps_warn_t0 < 60.0:
            return
        self._fps_warn_t0 = now
        self._log.warn(
            "video",
            f"实际帧率 {act:.1f} fps < 设定 {cfg} fps：瓶颈在设备端软件 JPEG"
            f"（SC030IOT 无硬件编码，QVGA 每帧编码数十毫秒）。"
            f"设定值只是目标节拍；要提帧率需在设备侧降分辨率 / 调高 JPEG 质量值 / 换 OV2640"
            f"（见 docs/故障排查.md E-033）")

    def _on_config(self, fields: Dict[str, Any]) -> None:
        cfg = {
            "ssid": fields.get(P.Tag.CFG_WIFI_SSID, ""),
            "password": fields.get(P.Tag.CFG_WIFI_PASS, ""),
            "host_ip": fields.get(P.Tag.CFG_HOST_IP, ""),
            "ctrl_port": fields.get(P.Tag.CFG_CTRL_PORT, 8888),
            "video_port": fields.get(P.Tag.CFG_VIDEO_PORT, 8889),
            "fps": fields.get(P.Tag.CFG_FPS, 15),
            "jpeg_q": fields.get(P.Tag.CFG_JPEG_Q, 10),
        }
        self._store.save_device_config(cfg)
        self._pending_cmd = ""
        self._configLoadedApply(cfg)
        self.stateChanged.emit()

    def _configLoadedApply(self, cfg: Dict[str, Any]) -> None:
        """配置快照落地后做一致性检查。

        视频端口是**上位机自己的决定**（恒为 控制+1），不能被设备快照反向覆盖：
        否则设备一旦报 8081，而上位机控制端口也恰好是 8081，就会出现
        "两个通道抢同一端口 → 视频通、控制永远连不上"（E-029）。
        这里只提示不一致，让用户去把设备侧改齐。
        """
        vport = int(cfg.get("video_port") or 0)
        if vport and self._video_port and vport != self._video_port:
            self._log.warn(
                "net",
                f"设备视频端口是 {vport}，上位机监听 {self._video_port}；"
                f"视频通道连不上时请把设备视频端口改成 {self._video_port}")

        dctrl = int(cfg.get("ctrl_port") or 0)
        myctrl = self._ctrl._port    # noqa: SLF001  仅在桥内做一致性检查
        if dctrl and myctrl and dctrl != myctrl:
            # 能收到快照说明控制通道已经通了，这条只在"改过端口但没重启设备"时才有意义，
            # 但保留它能让端口不一致立刻可见，而不是等下一次重启才踩坑（E-029）
            self._log.warn(
                "net",
                f"设备控制端口是 {dctrl}，上位机监听 {myctrl}；"
                f"设备重启后会连不上，请把两端改成同一个端口")
        if cfg.get("host_ip") and self._peer_ip:
            self._log.info("net", f"设备侧上位机地址 = {cfg.get('host_ip')}（本机对端 {self._peer_ip}）")
        self.configLoaded.emit(cfg)

    def _on_device_log(self, level: str, module: str, msg: str) -> None:
        self._log.log(level, f"dev/{module}", msg)

    def _on_device_event(self, code: int, detail: str) -> None:
        names = {1: "WiFi 已连接", 2: "WiFi 断开", 3: "蓝牙已开启", 4: "蓝牙已关闭",
                 5: "档位变更", 6: "开火状态变更", 7: "配置已保存"}
        self._log.info("event", f"{names.get(code, f'事件 {code}')} {detail}".strip())
        if code in (3, 4):
            self._state.ble_active = (code == 3)
            if code == 3 and self._status != STATUS_CONNECTED:
                self._set_status(STATUS_BLE)
        self.stateChanged.emit()

    def _on_cam_frame(self, jpeg: bytes, unix_ms: int, boot_ms: int, seq: int) -> None:
        """ESP32-CAM 的帧：只有"当前活动源是它"时才上屏。"""
        self._ingest_frame(jpeg, unix_ms, boot_ms, "esp32")

    def _on_usb_frame(self, jpeg: bytes, unix_ms: int, boot_ms: int, seq: int) -> None:
        """本机 USB 摄像头的帧：同上，非活动源直接丢弃。"""
        self._ingest_frame(jpeg, unix_ms, boot_ms, "usb")

    def _ingest_frame(self, jpeg: bytes, unix_ms: int, boot_ms: int, src: str) -> None:
        """两路视频共用一条上屏通道，但**只有活动源**能写进来。

        早期两路都直接 `set_jpeg()`，于是"选了本机 USB、ESP32-CAM 仍在推流"时，
        两路帧交替覆盖同一个 provider：画面一会儿是 USB 的残留帧、一会儿是 CAM 的实时帧，
        看起来像"画面在跳"（E-050）。来源裁决放在这里，是因为这是唯一的上屏入口，
        比在每个调用点各写一遍判断可靠。
        """
        if src != self._active_src:
            return
        self._provider.set_jpeg(jpeg)
        self._frame_version += 1
        self._last_frame_t = time.time()
        if not self._video_live:
            # 停帧后又来画面：立刻把遮罩撤掉，不等 250ms 的 tick
            self._video_live = True
            self.stateChanged.emit()
        if unix_ms:
            self._latency_ms = max(0, int(time.time() * 1000) - unix_ms)

        now = time.time()
        self._bw_bytes += len(jpeg)
        if self._bw_t0 <= 0.0:
            self._bw_t0 = now
        elif now - self._bw_t0 >= 1.0:
            self._bitrate_kbps = int(self._bw_bytes * 8 / 1000.0 / (now - self._bw_t0))
            self._bw_bytes = 0
            self._bw_t0 = now

        if self._recorder.active:
            self._recorder.push_frame(jpeg, boot_ms, unix_ms)
        self.frameVersionChanged.emit(self._frame_version)

    @Slot()
    def screenshot(self) -> None:
        """把当前画面存为 PNG，文件名带本地时间戳。"""
        data = self._provider.latest()
        if not data:
            self.toastRequested.emit("error", "当前没有画面可保存")
            return
        img = QImage.fromData(data, "JPG")
        if img.isNull():
            self.toastRequested.emit("error", "画面解码失败，无法截图")
            self._log.error("shot", "JPEG 解码失败")
            return

        shot_dir = ""
        try:
            # 每次截图也单独一个目录（桌面截图工具式文件名会让上百张图平铺在同一层）
            shot_dir = paths.make_session_dir(self._out_dir, paths.KIND_SHOT)
            path = os.path.join(shot_dir, paths.SHOT_NAME)
            if not img.save(path, "PNG"):
                raise OSError("写入失败")
        except OSError as exc:
            self.toastRequested.emit("error", f"截图保存失败：{exc}")
            self._log.error("shot", f"截图保存失败：{exc}")
            return

        self._last_save_dir = shot_dir
        self._log.info("shot", f"已保存截图 {path}")
        self.toastRequested.emit("success", f"截图已保存：{os.path.basename(shot_dir)}")
        self.stateChanged.emit()

    def _on_tick(self) -> None:
        if self._recorder.active:
            self.stateChanged.emit()
        if self._status == STATUS_CONNECTED and not self._ctrl.is_connected:
            self._set_status(STATUS_RECONNECTING)

        # 选了 ESP32-CAM 却一直没有设备：定期提醒一次（内部有 10s 宽限 + 60s 限频）。
        # 只在"配置选了 esp32"时提醒，避免用户已改选 USB 还被唠叨。
        if self._cam_source == "esp32" and not self._state.video_connected:
            self._hint_no_cam()

        # 画面新鲜度：只有"一段时间没有新帧"才算停，socket 断开但仍在出帧不算
        live = bool(self._last_frame_t) and (time.time() - self._last_frame_t) <= VIDEO_STALE_S
        if live != self._video_live:
            self._video_live = live
            # 停帧时**不清空**最后一帧：遮罩文案就是"已保留最后一帧画面"，
            # 清掉会让画面变黑、和文案自相矛盾，还会在换源的瞬间闪一下
            self.stateChanged.emit()

    def _video_source_label(self) -> str:
        """画面当前来自哪一路（只认活动源，另一路即使在线也不是"正在看的那路"）。"""
        if self._active_src == "esp32":
            return "ESP32-CAM"
        if self._active_src == "usb":
            return "本机 USB"
        return ""

    def _on_ble_scan(self, items: List[dict]) -> None:
        self.bleDevicesChanged.emit(items)
        # 只有真正认出我方设备才算「配网中」；列表里可能全是兜底观察卡
        # （matched="unknown"），不能拿它们把状态改成蓝牙配网。
        ours = any(x.get("matched") in ("service", "name") for x in items)
        if ours and self._status != STATUS_CONNECTED:
            self._set_status(STATUS_BLE)

    def _on_ble_connected(self, ok: bool, info: str) -> None:
        if ok:
            self._log.info("ble", f"蓝牙已连接 {info}")
        else:
            self._log.warn("ble", f"蓝牙未连接：{info}")

    def _on_ble_write(self, ok: bool, msg: str) -> None:
        self.toastRequested.emit("success" if ok else "error", msg)
        self._log.log("INFO" if ok else "ERROR", "ble", msg)
        if ok:
            self._set_status(STATUS_CONNECTING)

    # ------------------------------------------------------------ 生命周期
    def shutdown(self) -> None:
        try:
            if self._recorder.active:
                self._recorder.stop()
            self._usb_cam.stop_capture()
            self._video.stop_server()
            self._ctrl.stop()
            self._ble.shutdown()
            self._log.close()
        except Exception:
            pass
