"""灶台状态快照：只接收设备已补偿的温度，不做任何二次处理。

温度解释权归温控节点固件（E-065）：模块 1 字节温度越过 255℃ 会回绕，
设备侧 compensate_temp() 累加补偿后只上报 TAG_TEMP_C（真实摄氏度）。
本层只保留一个 temp_c，不再持有换算、回绕识别、饱和保持、
temp_raw / temp_src / temp_capped 等任何字段与依赖。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict

from .protocol import LEVEL_NAMES, Tag

# 检火推断：模块没有独立检火位（byte6 恒 0），只能用温度迟滞
FLAME_OFF, FLAME_ON, FLAME_UNKNOWN = 0, 1, 2
FLAME_ON_C = 60.0
FLAME_OFF_C = 45.0


class CooktopState:
    """一份设备快照。所有字段都由遥测覆盖，读的时候统一走 snapshot()/get_temp()。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()

        # 身份
        self.role = ""
        self.dev_id = ""
        self.fw = ""
        self.caps = 0
        self.peer = ""

        # 温度：设备已补偿完毕，这里只保留一个真实摄氏度读数
        self.temp_c = 0.0
        self.temp_valid = False

        # 档位 / 火焰
        self.level = 0                  # 模块回显（byte2），实测恒 0x0E，仅供诊断
        self.level_cmd = 0              # 本机最后一次下发成功的档位 —— 显示用这个
        self.flame = 0                  # 模块原值（byte6 恒 0）
        self.flame_infer = FLAME_UNKNOWN

        # 网络 / 统计
        self.ssid = ""
        self.ip = ""
        self.rssi = 0
        self.uart_err = 0
        self.uptime_ms = 0
        self.unix_ms = 0

        # 时间
        self.last_rx_t = 0.0            # 最近一次收到遥测的本地时刻

    # ---------------------------------------------------------------- 遥测
    def apply_telemetry(self, fields: Dict[int, Any]) -> None:
        """把一帧 MSG_TELEMETRY 的 TLV 字段吃进来。缺字段就保留旧值。

        温度只认 Tag.TEMP_C：**原样采信**（可 >255℃），不换算、不钳位、不做回绕判断。
        """
        with self._lock:
            c = fields.get(Tag.TEMP_C)
            if c is not None:
                self.temp_c = float(c)
                self.temp_valid = bool(int(fields.get(Tag.TEMP_VALID, 1)))
            self.level = int(fields.get(Tag.LEVEL, self.level))
            self.flame = int(fields.get(Tag.FLAME, self.flame))
            self.uart_err = int(fields.get(Tag.UART_ERR, self.uart_err))
            self.rssi = int(fields.get(Tag.RSSI, self.rssi))
            self.uptime_ms = int(fields.get(Tag.UPTIME_MS, self.uptime_ms))
            self.unix_ms = int(fields.get(Tag.UNIX_MS, self.unix_ms) or 0)
            self.ssid = str(fields.get(Tag.WIFI_SSID, self.ssid) or self.ssid)
            self.ip = str(fields.get(Tag.IP_ADDR, self.ip) or self.ip)

            self._infer_flame()
            self.last_rx_t = time.time()

    def _infer_flame(self) -> None:
        """没有检火位，只能按温度迟滞推断：≥60 认为在烧，<45 认为熄了，中间保持。"""
        if not self.temp_valid:
            return
        if self.temp_c >= FLAME_ON_C:
            self.flame_infer = FLAME_ON
        elif self.temp_c < FLAME_OFF_C:
            self.flame_infer = FLAME_OFF

    # ---------------------------------------------------------------- 读取
    def set_level_cmd(self, level: int) -> None:
        """只在 ACK 成功后调用：界面显示的是「下发成功的档位」，不是模块回显。"""
        with self._lock:
            self.level_cmd = int(level)

    def get_temp(self, single_sensor: bool = True) -> Dict[str, float]:
        """给旧接口 get_current_temp() 用的字典。

        旧模块是串口 NTC，分左右两个键；新模块只有一个温度通道。
        single_sensor=True 时右侧镜像左侧（下游按 max/mean 取用都不会算错），
        若你的视觉逻辑明确需要右灶独立数据，把它设 False，右侧恒为 0.0。

        温度恒为设备已补偿的摄氏度；旧的 OUTPUT_UNIT="raw" / get_raw_pair()
        已随 E-065 删除 —— 设备不再上报原始值，留着只会返回假的 0。
        """
        with self._lock:
            c = float(self.temp_c) if self.temp_valid else 0.0
            return {"left": c, "right": c if single_sensor else 0.0}

    def age(self) -> float:
        """距上一帧遥测的秒数；没收到过返回一个很大的数。"""
        if not self.last_rx_t:
            return 1e9
        return time.time() - self.last_rx_t

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "role": self.role,
                "dev_id": self.dev_id,
                "fw": self.fw,
                "peer": self.peer,
                "temp_c": round(self.temp_c, 1) if self.temp_valid else None,
                "temp_valid": self.temp_valid,
                "level": self.level,
                "level_cmd": self.level_cmd,
                "level_name": LEVEL_NAMES.get(self.level_cmd, "?"),
                "flame_raw": self.flame,
                "flame": self.flame_infer,
                "ssid": self.ssid,
                "ip": self.ip,
                "rssi": self.rssi,
                "uart_err": self.uart_err,
                "uptime_ms": self.uptime_ms,
                "unix_ms": self.unix_ms,
                "age_s": None if not self.last_rx_t else round(time.time() - self.last_rx_t, 1),
            }
