from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from . import config as default_cfg
from . import protocol as P
from .link import AckResult, CooktopLink
from .state import CooktopState

# 目标工程里已有 data_recorder.DataRecorder（CSV 落盘）。独立跑测试时用空实现兜底，
# 这样本目录不依赖那个工程也能 import / 单测 / demo。
try:                                                    # pragma: no cover
    from data_recorder import DataRecorder             # type: ignore
except Exception:                                       # noqa: BLE001
    DataRecorder = None                                 # type: ignore


class _NullRecorder:
    """没有 data_recorder 时的兜底：只记内存，不落盘。"""

    def __init__(self, module_name: str = "cooktop") -> None:
        self.module_name = module_name
        self.is_recording = False
        self.rows = 0

    def start(self) -> None:
        self.is_recording = True

    def stop(self) -> None:
        self.is_recording = False

    def write(self, row: Dict[str, Any]) -> None:
        self.rows += 1


class CooktopReader:
    """灶台温控：监听 → 收温度 → 调火。"""

    def __init__(self,
                 simulate: bool = False,
                 auto_start: bool = True,
                 bind_ip: Optional[str] = None,
                 port: Optional[int] = None,
                 overrides: Optional[Dict[str, Any]] = None,
                 recorder: Any = None,
                 log: Callable[[str], None] = print) -> None:
        """
        Args:
            simulate:  没有设备时是否用模拟温度（旧版默认是模拟，新版默认关闭）。
                       做界面联调、没接硬件时打开。
            auto_start: 构造完就立即监听（推荐）。False 时自己调 start_listen()。
            bind_ip/port: 覆盖配置里的监听地址/端口。
            overrides:  批量覆盖 cooktop_wifi.config 里的常量。
            recorder:   传入自己的 DataRecorder；不传就自动建一个。
            log:        日志输出函数（默认 print，可换成你项目的 logger）。
        """
        cfg = {k: getattr(default_cfg, k) for k in dir(default_cfg) if k.isupper()}
        if overrides:
            cfg.update(overrides)

        self._cfg = cfg
        self._log = log
        self.bind_ip = bind_ip if bind_ip is not None else cfg["BIND_IP"]
        self.port = int(port if port is not None else cfg["CTRL_PORT"])

        self._state = CooktopState()
        self._lock = threading.Lock()
        self._simulate = bool(simulate)
        self._sim_stop = threading.Event()
        self._sim_thread: Optional[threading.Thread] = None
        self._sim_temp = 26.0

        self._event_cb: Optional[Callable[[int, str], None]] = None

        self._link = CooktopLink(
            on_telemetry=self._on_telemetry,
            on_hello=self._on_hello,
            on_event=self._on_event,
            on_log=self._on_log,
            on_config=self._on_config,
            on_conn=self._on_conn,
            bind_ip=self.bind_ip,
            port=self.port,
            ack_timeout=float(cfg["ACK_TIMEOUT"]),
            ack_retry=int(cfg["ACK_RETRY"]),
            idle_timeout=float(cfg.get("IDLE_TIMEOUT", 12.0)),
            log=log,
        )

        # 录制：旧 CSV 的列名（left_temp）必须保留，老分析脚本还在用
        if recorder is not None:
            self.data_recorder = recorder
        elif DataRecorder is not None:
            self.data_recorder = DataRecorder("cooktop")
        else:
            self.data_recorder = _NullRecorder("cooktop")

        self.global_t0: Optional[float] = None
        self._last_record_t = 0.0
        self.last_ack: Optional[AckResult] = None

        if auto_start:
            self.start_listen()

    # ================================================================ 监听
    def start_listen(self, bind_ip: Optional[str] = None, port: Optional[int] = None) -> bool:
        """开始监听（等价于旧版的「打开串口」）。返回 False 时端口多半被占用。"""
        if bind_ip is not None:
            self.bind_ip = bind_ip
        if port is not None:
            self.port = int(port)
        ok = self._link.start()
        if ok:
            self.port = self._link.port      # port=0 时由系统分配，回填真实端口
            if self._simulate:
                self._start_sim()
        return ok

    def stop_listen(self) -> None:
        self._stop_sim()
        self._link.stop()

    def restart_listen(self, bind_ip: Optional[str] = None, port: Optional[int] = None) -> bool:
        """改监听地址/端口：整条链路重建，设备会自己重连。"""
        self._stop_sim()
        ok = self._link.restart(bind_ip, port)
        if ok:
            self.bind_ip, self.port = self._link.bind_ip, self._link.port
            if self._simulate:
                self._start_sim()
        return ok

    @property
    def listening(self) -> bool:
        return self._link.listening

    @property
    def link(self) -> CooktopLink:
        """需要原始能力（配置下发 / 抓包 / 重启设备）时用它。"""
        return self._link

    # ================================================================ 旧接口（保持签名）
    def scan_cooktop_ports(self) -> list:
        """兼容旧接口。新架构没有串口可扫——设备会主动连过来。

        返回值恒为空列表；界面上的「扫描串口」按钮应该改成
        「本机地址」下拉（用 local_ips()）或直接隐藏。
        """
        self._log("[灶台] 当前为 WiFi 直连模式，无串口可扫描；请确认设备已上电并连到本机")
        return []

    @staticmethod
    def local_ips() -> list:
        """本机 IPv4 列表，给「设备该连哪个 IP」的下拉框用（不依赖第三方库）。"""
        import socket as _s
        ips = []
        try:
            host = _s.gethostname()
            for info in _s.getaddrinfo(host, None, _s.AF_INET):
                ip = info[4][0]
                if ip not in ips and not ip.startswith("127."):
                    ips.append(ip)
        except OSError:
            pass
        if not ips:
            # 拿不到主机名解析时，用「连一下外部地址看本机出口 IP」的土办法（不真的发数据）
            try:
                s = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
                s.connect(("8.8.8.8", 80))
                ips.append(s.getsockname()[0])
                s.close()
            except OSError:
                pass
        return ips or ["127.0.0.1"]

    def connect_cooktop_ports(self, port: Any = None) -> bool:
        """兼容旧接口：旧版是「打开串口 COMx」，新版是「开始监听」。

        为了不改动调用方，这里接受几种入参：
            None            → 用配置里的端口监听
            8888 / "8888"   → 指定监听端口
            "0.0.0.0:8888"  → 指定监听地址 + 端口
            "COM3" 等非数字 → 忽略（本版本没有串口），用默认端口监听，并打一条 WARN
        """
        bind_ip, lport = self.bind_ip, self.port
        if isinstance(port, int):
            lport = port
        elif isinstance(port, str) and port.strip():
            text = port.strip()
            if text.isdigit():
                lport = int(text)
            elif ":" in text:
                host, _, tail = text.partition(":")
                if tail.isdigit():
                    bind_ip, lport = host or bind_ip, int(tail)
            else:
                self._log("[灶台] 忽略端口参数 %r：当前为 WiFi 直连，没有串口可打开" % text)
        return self.start_listen(bind_ip, lport)

    def disconnect_cooktop_ports(self) -> None:
        """兼容旧接口：断开串口 → 现在等价于停止监听并踢掉设备。"""
        self.stop_listen()

    def get_current_temp(self) -> Dict[str, float]:
        """（旧接口，必须保留）返回 {'left': ℃, 'right': ℃}。

        视觉侧 get_frame_data() 就是这么取的，键名与类型都不能变。
        没有有效帧时返回 0.0（旧版同样返回 0.0，视觉侧的 0 判空逻辑继续有效）。

        温度恒为设备侧已补偿的真实摄氏度（E-065）；旧的 OUTPUT_UNIT="raw"
        分支与 get_raw_pair() 已删除 —— 设备不再上报原始值，上位机也不做任何换算。
        """
        return self._state.get_temp(single_sensor=bool(self._cfg["SINGLE_SENSOR"]))

    def set_global_timer(self, t0: Optional[float]) -> None:
        self.global_t0 = t0

    def get_elapsed(self) -> float:
        if self.global_t0 is None:
            return 0.0
        return round(time.time() - self.global_t0, 3)

    # ================================================================ 录制
    def start_recording(self) -> None:
        self.data_recorder.start()
        self._log("[灶台] 开始记录数据")

    def stop_recording(self) -> None:
        self.data_recorder.stop()
        self._log("[灶台] 停止记录数据")

    def is_recording(self) -> bool:
        return bool(getattr(self.data_recorder, "is_recording", False))

    # ================================================================ 调火（新增）
    def set_level(self, level: int) -> AckResult:
        """调火。level: 0x01 小火 / 0x09 中火 / 0x0E 大火。

        阻塞到收到 ACK 或重试耗尽（最坏约 2.4 s）。**不要**在界面线程里循环调它，
        点一次调一次即可。
        """
        res = self._link.set_level(int(level))
        self.last_ack = res
        if res.ok:
            # 只有 ACK 成功才改显示档位：失败时界面必须保持原档位，不假装切换
            self._state.set_level_cmd(int(level))
            self._log("[灶台] 档位 → %s（%s）" % (P.LEVEL_NAMES.get(int(level), "?"), res.text))
        else:
            self._log("[灶台] 调火失败：%s" % res.text)
        return res

    def set_level_by_name(self, name: str) -> AckResult:
        """按中文名调火：'大火' / '中火' / '小火' / '关火'。"""
        level = P.NAME_TO_LEVEL.get(name)
        if level is None:
            return AckResult(0, int(P.Res.INVALID_PARAM), "未知档位 %r" % name, 0, 0, "参数非法")
        if level == P.LEVEL_OFF:
            return self.flame_off(P.SIDE_BOTH)
        return self.set_level(level)

    def flame_off(self, side: str = "both") -> AckResult:
        """关火。side: 'left' / 'right' / 'both'。

        档位字段是两灶共用的：**单侧关火必须把当前档位原样带下去**，
        写成 0 会把还在燃烧的另一侧一起熄掉。本机没下发过档位时（level_cmd=0）
        无法判断另一侧该烧多大，直接拒绝，避免误动作 —— 要全关就用 "both"。
        """
        s = {"left": P.SIDE_LEFT, "right": P.SIDE_RIGHT, "both": P.SIDE_BOTH}.get(
            str(side).lower(), P.SIDE_BOTH)

        if s == P.SIDE_BOTH:
            level = P.LEVEL_OFF
        else:
            level = int(self._state.level_cmd)
            if level == P.LEVEL_OFF:
                res = AckResult(0, int(P.Res.INVALID_PARAM), "未知当前档位", 0, 0,
                                "未知当前档位：请先调火，或改用双灶关火")
                self.last_ack = res
                self._log("[灶台] %s：%s" % ({1: "关左灶", 2: "关右灶"}[s], res.text))
                return res

        res = self._link.flame_off(s, level)
        self.last_ack = res
        if res.ok and s == P.SIDE_BOTH:
            self._state.set_level_cmd(P.LEVEL_OFF)
        self._log("[灶台] %s：%s" % ({1: "关左灶", 2: "关右灶", 3: "双灶关火"}[s], res.text))
        return res

    # ================================================================ 状态
    def get_status(self) -> Dict[str, Any]:
        """给界面/日志用的一份完整快照（温度、档位、连接、设备信息）。"""
        st = self._state.snapshot()
        st.update({
            "connected": self._link.connected,
            "streaming": self._link.streaming,
            "peer": self._link.peer,
            "listen": "%s:%d" % (self.bind_ip, self.port),
            "device": dict(self._link.device),
            "simulating": self._simulate and not self._link.connected,
        })
        return st

    def on_event(self, cb: Optional[Callable[[int, str], None]]) -> None:
        """注册设备事件回调（档位变更、检火变更、配置保存…）。传 None 取消。"""
        self._event_cb = cb

    # ================================================================ 内部回调
    def _on_hello(self, role: str, info: Dict[str, Any]) -> None:
        self._state.role = role
        self._state.dev_id = str(info.get("dev_id", ""))
        self._state.fw = str(info.get("fw", ""))
        self._state.caps = int(info.get("caps", 0))
        self._state.peer = str(info.get("peer", ""))
        if role == "heater":
            self._stop_sim()
            self._log("[灶台] 温控设备已连接 %s，固件 %s" % (self._state.peer, self._state.fw))

    def _on_telemetry(self, fields: Dict[int, Any]) -> None:
        self._state.apply_telemetry(fields)
        self._record_if_needed()

    def _on_event(self, code: int, detail: str) -> None:
        self._log("[灶台] 设备事件 %d：%s" % (code, detail))
        if self._event_cb:
            try:
                self._event_cb(code, detail)
            except Exception as exc:                     # noqa: BLE001
                self._log("[灶台] 事件回调异常：%s" % exc)

    def _on_log(self, level: str, module: str, msg: str) -> None:
        # 设备日志默认丢掉 DEBUG，避免把上位机日志刷满
        if level != "DEBUG":
            self._log("[设备/%s] %s %s" % (module, level, msg))

    def _on_config(self, fields: Dict[int, Any]) -> None:
        ssid = fields.get(P.Tag.CFG_WIFI_SSID, "")
        self._log("[灶台] 配置快照：SSID=%s host=%s port=%s" % (
            ssid, fields.get(P.Tag.CFG_HOST_IP, ""), fields.get(P.Tag.CFG_CTRL_PORT, "")))

    def _on_conn(self, connected: bool, peer: str) -> None:
        if connected:
            self._stop_sim()
        else:
            self._log("[灶台] 设备断开 %s" % peer)
            if self._simulate:
                self._start_sim()

    # ---------------------------------------------------------------- 录制
    def _record_if_needed(self) -> None:
        if not self.is_recording():
            return
        now = time.time()
        if now - self._last_record_t < 1.0 / float(self._cfg["RECORD_HZ"]):
            return
        self._last_record_t = now

        snap = self._state.snapshot()
        # 沿用旧 CSV 的左右灶列名（老分析脚本不用改）；两列都直接来自 temp_c。
        # 不再写 temp_raw / temp_src / temp_capped：设备已给补偿后的真实摄氏度（E-065）。
        row = {
            "elapsed": self.get_elapsed(),
            "时间戳": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            self._cfg["RECORD_LEFT_KEY"]: snap["temp_c"] if snap["temp_c"] is not None else "",
            "right_temp": snap["temp_c"] if snap["temp_c"] is not None else "",
            "level": snap["level_cmd"],
            "level_echo": snap["level"],
            "flame": snap["flame"],
            "rssi": snap["rssi"],
            "uart_err": snap["uart_err"],
        }
        try:
            self.data_recorder.write(row)
        except Exception as exc:                         # noqa: BLE001
            self._log("[灶台] 写录制失败：%s" % exc)

    # ---------------------------------------------------------------- 模拟
    def _start_sim(self) -> None:
        """没有设备时给界面喂一条平滑曲线，方便联调（不是给你看的假数据）。"""
        if self._sim_thread and self._sim_thread.is_alive():
            return
        self._sim_stop.clear()
        self._sim_thread = threading.Thread(target=self._sim_loop, name="cooktop-sim", daemon=True)
        self._sim_thread.start()
        self._log("[灶台] 未连接设备，使用模拟温度（仅联调用）")

    def _stop_sim(self) -> None:
        self._sim_stop.set()
        t = self._sim_thread
        if t and t.is_alive():
            t.join(timeout=1.0)
        self._sim_thread = None

    def _sim_loop(self) -> None:
        import math
        t0 = time.time()
        while not self._sim_stop.is_set() and not self._link.connected:
            t = time.time() - t0
            c = 80 + 60 * math.sin(t / 8.0)
            self._state.temp_c = c
            self._state.temp_valid = True
            self._state.last_rx_t = time.time()
            self._sim_stop.wait(0.2)

    # ================================================================ 释放
    def close(self) -> None:
        """释放全部资源。顺序很重要：先停采集（监听），再停录制，否则录制线程会等一个不来的帧。"""
        try:
            self.stop_listen()
        finally:
            try:
                self.data_recorder.stop()
            except Exception:                            # noqa: BLE001
                pass
            self._log("[灶台] 资源已释放")
