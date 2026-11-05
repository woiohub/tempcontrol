"""设备状态模型：遥测聚合、温度历史、派生状态判断。

纯数据层，不依赖 Qt / 网络，方便单测。
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, List, Optional, Tuple

from .protocol import LEVEL_NAMES, Tag

HISTORY_SECONDS = 60

# ---- 温控模块的物理限制与推断规则（下位机只转发，判断全在这里，见 E-036）----
# 模块温度字段只有 1 字节：0~255℃，超过量程会回绕到 0
TEMP_BYTE_MAX = 255.0
TEMP_WRAP_PREV_C = 240.0     # 上一帧 >= 240 且本帧 <= 30 → 判为回绕
TEMP_WRAP_CUR_C = 30.0
TEMP_RECOVER_C = 150.0       # 回绕后落回此值以下才算真的降温回来
TEMP_RECOVER_N = 5           # 连续 5 帧（约 0.5 s）确认，避免毛刺误判

# 模块没有独立检火位（byte6 恒 0），只能用温度迟滞推断
FLAME_OFF, FLAME_ON, FLAME_UNKNOWN = 0, 1, 2
FLAME_ON_C = 60.0
FLAME_OFF_C = 45.0

# ---- 温度原始值的来源（与固件 HEATER_TEMP_SRC_* / Tag.TEMP_SRC 对齐）----
TEMP_SRC_NONE = 0     # 没有有效帧
TEMP_SRC_BYTE = 1     # 模块直接给的摄氏度数值（9 字节帧 byte7）
TEMP_SRC_NTC = 2      # NTC 原始 ADC 值（20 字节帧 byte17/18），需按 Beta 换算

# NTC 换算参数：设备不再换算（E-038），这套参数由上位机持有。
# 实测该模块只发 9 字节帧，这条路径仅作换模块兜底；换模块时按传感器规格改这里。
NTC_R25 = 10000.0     # NTC 25℃ 标称阻值 Ω
NTC_BETA = 3950.0     # B 值
NTC_SERIES = 10000.0  # 分压上拉电阻 Ω
NTC_ADC_BITS = 12     # ADC 有效位宽


def ntc_raw_to_c(raw: float, r25: float = NTC_R25, beta: float = NTC_BETA,
                 series: float = NTC_SERIES, bits: int = NTC_ADC_BITS) -> float:
    """NTC 原始 ADC 值 → 摄氏度（Beta 公式）。

    与固件原来那套公式逐项一致，只是**搬到了上位机**：设备只上报 ADC 原值，
    换算规则属于"解释"，不是"搬运"。
    """
    full = float((1 << bits) - 1)
    x = min(max(float(raw), 1.0), full - 1.0)
    r_ntc = series * x / (full - x)
    inv_t = 1.0 / 298.15 + math.log(r_ntc / r25) / beta
    return 1.0 / inv_t - 273.15


@dataclass
class DeviceState:
    # 连接
    connected: bool = False
    # 温控
    temp_c: float = float("nan")
    temp_valid: bool = False
    temp_raw: int = 0
    temp_src: int = 0           # TEMP_SRC_*：raw 的单位（0 无 / 1 摄氏度 / 2 NTC ADC）
    temp_capped: bool = False   # 当前读数是 8 位量程饱和值，不是真实温度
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
    # 温度解释用的内部状态
    _temp_prev_c: float = 0.0
    _temp_wrapped: bool = False
    _recover_n: int = 0

    def apply_telemetry(self, fields: dict) -> None:
        valid = bool(fields.get(Tag.TEMP_VALID, 1))
        raw = fields.get(Tag.TEMP_RAW)
        src = fields.get(Tag.TEMP_SRC)
        legacy_c = fields.get(Tag.TEMP_C)      # 只有 0.2.2 及以前的固件会发

        if raw is not None and src is not None:
            # 0.2.3 起：设备只给原始值 + 来源，换算在这里做（E-038）
            self.temp_raw = int(raw)
            self.temp_src = int(src)
            self._apply_temp_c(self._raw_to_c(self.temp_raw, self.temp_src), valid)
        elif legacy_c is not None:
            # 旧固件（≤0.2.2）已经把温度换算好了，直接当摄氏度用，保证升级期间仍能显示
            if raw is not None:
                self.temp_raw = int(raw)
            self.temp_src = TEMP_SRC_BYTE
            self._apply_temp_c(float(legacy_c), valid)
        elif raw is not None:
            # 既没有来源标记也没有换算值：按本模块的实测布局当作摄氏度原值
            self.temp_raw = int(raw)
            self.temp_src = TEMP_SRC_BYTE
            self._apply_temp_c(float(raw), valid)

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

    def _raw_to_c(self, raw: int, src: int) -> float:
        """原始值 → 摄氏度。设备不做这一步（E-038），换算规则由本机决定。"""
        if src == TEMP_SRC_NTC:
            return ntc_raw_to_c(raw)
        return float(raw)          # TEMP_SRC_BYTE 或没带 src 的旧设备：原值即摄氏度

    def _apply_temp_c(self, c: float, valid: bool) -> None:
        ok = valid and not math.isnan(c) and abs(c) < 1000
        self.temp_valid = ok
        if not ok:
            self.temp_c = c
            return
        if self.temp_src == TEMP_SRC_NTC:
            # NTC 换算值不受 8 位量程限制，不参与回绕判断
            self.temp_c = c
            self.temp_capped = False
            return
        self.temp_c = self._explain_temp(c)

    def _explain_temp(self, c: float) -> float:
        """把模块上报的温度原值解释成可信读数（8 位量程回绕保护）。

        模块温度字段只有 1 字节（0~255℃），超过量程会回绕到 0。若原样显示，
        上位机会看到「255℃ → 0℃」的断崖：超温告警永远触发不了，还可能被当成
        正常低温。判据「上一帧 ≥ 240 且本帧 ≤ 30」即判回绕，保持在 255℃ 饱和值，
        直到温度真的落回 150℃ 以下并连续 5 帧确认才恢复。
        """
        if not (0.0 <= c <= TEMP_BYTE_MAX):
            # 20 字节 NTC 换算出来的值不受 8 位量程限制，不参与回绕判断
            self._temp_wrapped = False
            self._recover_n = 0
            self._temp_prev_c = c
            self.temp_capped = False
            return c

        if self._temp_wrapped:
            if c < TEMP_RECOVER_C:
                self._recover_n += 1
                if self._recover_n >= TEMP_RECOVER_N:
                    self._temp_wrapped = False
                    self._recover_n = 0
                    self._temp_prev_c = c
                    self.temp_capped = False
                    return c
            else:
                self._recover_n = 0
            self.temp_capped = True
            return TEMP_BYTE_MAX

        if self._temp_prev_c >= TEMP_WRAP_PREV_C and c <= TEMP_WRAP_CUR_C:
            self._temp_wrapped = True
            self._recover_n = 0
            self._temp_prev_c = c
            self.temp_capped = True
            return TEMP_BYTE_MAX

        self._temp_prev_c = c
        self.temp_capped = False
        return c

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
        模块 `byte2` 在手动切大火/中火/小火时恒为 `0x0E`（T-6 实测），
        拿它显示会让档位永远停在"大火"；超温降档也会基于错误档位做判断，
        出现"已经是小火还在往小火降"的无效动作（E-037）。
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
