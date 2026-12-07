"""设备状态模型：遥测聚合、温度历史、派生状态判断。

纯数据层，不依赖 Qt / 网络，方便单测。

温度职责（E-065）：模块 1 字节温度越过 255℃ 会回绕，补偿与换算**全部在
温控节点固件**完成，设备只上报一个 `TAG_TEMP_C`（补偿后的真实摄氏度）。
本层只接收、显示、保存 `temp_c`，不再持有换算、回绕识别、饱和保持、
`temp_raw` / `temp_src` / `temp_capped` 等任何处理。
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, List, Tuple

from .protocol import LEVEL_NAMES, Tag

HISTORY_SECONDS = 60

# 模块没有独立检火位（byte6 恒 0），只能用温度迟滞推断
FLAME_OFF, FLAME_ON, FLAME_UNKNOWN = 0, 1, 2
FLAME_ON_C = 60.0
FLAME_OFF_C = 45.0


@dataclass
class DeviceState:
    # 连接
    connected: bool = False
    # 温控：设备已补偿完毕，这里只保留一个真实摄氏度读数
    temp_c: float = float("nan")
    temp_valid: bool = False
    flame: int = 2              # 0=关 1=开 2=未知（**推断值**，不是模块上报值）
    level: int = 0              # 设备回显（模块 byte2）。实测恒 0x0E，**不能用于显示**
    level_cmd: int = 0          # 上位机最后下发的档位，0=关火
    level_cmd_set: bool = False  # 是否下发过；未下发前只能退回回显值
    threshold: float = 250.0      # 仅来自上位机本地设置，遥测不参与
    uart_err: int = 0
    # 视频
    fps_actual: float = 0.0
    fps_configured: int = 15
    drop_count: int = 0
    send_err: int = 0
    video_connected: bool = False
    # 链路
    ssid: str = ""
    device_ip: str = ""
    rssi: int = 0
    ble_active: bool = False
    # 时间
    uptime_ms: int = 0
    boot_ms: int = 0
    unix_ms: int = 0
    # 固件
    fw: str = ""
    dev_id: str = ""

    def apply_telemetry(self, fields: dict) -> None:
        c = fields.get(Tag.TEMP_C)
        if c is not None:
            self.temp_c = float(c)
            self.temp_valid = bool(fields.get(Tag.TEMP_VALID, 1))

        self.level = fields.get(Tag.LEVEL, self.level)
        # 设备上报的 flame 是 byte6 原值，实测恒为 0（模块没有检火位），
        # 直接用会让界面永远显示"关火"，所以丢弃它、改由档位 + 温度推断
        self.flame = self._infer_flame()
        self.fps_actual = float(fields.get(Tag.FPS_ACTUAL, self.fps_actual))
        self.fps_configured = int(fields.get(Tag.CFG_FPS, self.fps_configured))
        self.rssi = int(fields.get(Tag.RSSI, self.rssi))
        self.drop_count = int(fields.get(Tag.DROP_COUNT, self.drop_count))
        self.send_err = int(fields.get(Tag.SEND_ERR, self.send_err))
        self.uart_err = int(fields.get(Tag.UART_ERR, self.uart_err))
        self.uptime_ms = int(fields.get(Tag.UPTIME_MS, self.uptime_ms))
        self.boot_ms = int(fields.get(Tag.BOOT_MS, self.boot_ms))
        self.unix_ms = int(fields.get(Tag.UNIX_MS, self.unix_ms) or 0)
        self.ssid = fields.get(Tag.WIFI_SSID, self.ssid) or self.ssid
        self.device_ip = fields.get(Tag.IP_ADDR, self.device_ip) or self.device_ip

    def _infer_flame(self) -> int:
        """推断「当前是否在燃烧」。

        模块没有检火位：`byte6` 在未点火 / 大火 / 中火 / 小火下恒为 `0x00`（E-036），
        设备上报的 flame 原值没有信息量。改用两条依据：
          1) 本机下发的档位为 `0x00` → 明确关火，不必等锅冷却；
          2) 否则按温度迟滞：≥ ON 阈值有火，≤ OFF 阈值无火，中间保持上次结论。
        局限：关火后余热仍高于 ON 阈值时会继续显示"有火"——
        模块不提供真实火焰信号，这是硬件限制，不是本逻辑的缺陷。
        """
        if self.level_display() == 0x00:
            return FLAME_OFF
        if not self.temp_valid:
            return FLAME_UNKNOWN
        if self.temp_c >= FLAME_ON_C:
            return FLAME_ON
        if self.temp_c <= FLAME_OFF_C:
            return FLAME_OFF
        if self.flame in (FLAME_OFF, FLAME_ON):
            return self.flame
        return FLAME_OFF

    def set_level_cmd(self, level: int) -> None:
        """记录上位机**成功下发**的档位（0x00=关火，0x01/0x09/0x0E=档位）。

        档位显示与安全判断都必须以本机下发值为准，不能采信设备回显：
        模块 `byte2` 是「模块采纳的最后一条下行命令的档位回显」，会随命令
        变化（CH340 抓包 E-066：0x09 → 0x01），但**不等于火焰实际状态**——
        物理旋钮、关火后、或命令未被采纳时它都可能停留旧值。T-6 记的
        「恒为 0x0E」正是命令未被采纳那一段的观察，已结案。
        拿它显示会让档位停在旧值；超温降档也会基于错误档位做判断，
        出现"已经是小火还在往小火降"的无效动作（E-037）。
        回显现在只用于「这一帧有没有被模块采纳」的诊断，不参与任何决策。
        """
        self.level_cmd = int(level) & 0xFF
        self.level_cmd_set = True
        self.flame = self._infer_flame()

    def level_display(self) -> int:
        """界面与安全逻辑使用的档位：优先本机下发值，未下发过才退回回显。"""
        return self.level_cmd if self.level_cmd_set else self.level

    @property
    def level_name(self) -> str:
        return LEVEL_NAMES.get(self.level_display(), "未知")

    @property
    def flame_text(self) -> str:
        return {0: "关火", 1: "开火", 2: "未知"}.get(self.flame, "未知")

    def temp_state(self) -> str:
        """normal / warn / over / unknown"""
        if not self.temp_valid:
            return "unknown"
        if self.temp_c > self.threshold:
            return "over"
        if self.temp_c > self.threshold * 0.9:
            return "warn"
        return "normal"


class TempHistory:
    """按秒采样的 60 秒温度环形缓冲，供曲线绘制。"""

    def __init__(self, seconds: int = HISTORY_SECONDS) -> None:
        self.seconds = seconds
        self._points: Deque[Tuple[float, float]] = deque(maxlen=seconds * 2)
        self._last_bucket = -1

    def push(self, temp_c: float, valid: bool = True) -> None:
        if not valid:
            return
        now = time.time()
        bucket = int(now)
        if bucket == self._last_bucket:
            self._points[-1] = (now, temp_c)
            return
        self._last_bucket = bucket
        self._points.append((now, temp_c))
        self.trim()

    def trim(self) -> None:
        cutoff = time.time() - self.seconds
        while self._points and self._points[0][0] < cutoff:
            self._points.popleft()

    def values(self) -> List[float]:
        self.trim()
        return [v for _, v in self._points]

    def value_range(self) -> Tuple[float, float]:
        vals = self.values()
        if not vals:
            return (0.0, 100.0)
        lo, hi = min(vals), max(vals)
        pad = max(5.0, (hi - lo) * 0.2)
        return (lo - pad, hi + pad)

    def clear(self) -> None:
        self._points.clear()
        self._last_bucket = -1
