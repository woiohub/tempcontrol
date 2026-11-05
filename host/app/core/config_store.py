"""上位机侧配置缓存（QSettings）。

设备 NVS 是唯一真源；这里只做「未连接时也能显示上次配置」的镜像，
并记录纯上位机的偏好（保存目录、主题、窗口几何）。
"""

from __future__ import annotations

import json
from typing import Any, Dict

from PySide6.QtCore import QSettings

ORG = "StoveVision"
APP = "TempControl"


class ConfigStore:
    """设置存储。

    `settings` 参数用于注入自定义后端（**测试专用**）：PySide6 里
    `QSettings(org, app)` 这个两参数构造走的是 **NativeFormat**，会无视
    `QSettings.setDefaultFormat(IniFormat)` / `setPath()`，所以测试里靠改全局
    默认格式是隔离不了的——离屏冒烟曾因此把临时端口 `18099/127.0.0.1`
    写进真实注册表，进而让下一次 `main.py` 监听在回环地址上（见 E-028）。
    测试必须显式传入 `QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORG, APP)`。
    """

    def __init__(self, settings: QSettings | None = None) -> None:
        self._s = settings if settings is not None else QSettings(ORG, APP)

    # ------------------------------------------------------------ 设备镜像
    def load_device_config(self) -> Dict[str, Any]:
        raw = self._s.value("device/config_json", "")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (ValueError, TypeError):
            return {}

    def save_device_config(self, cfg: Dict[str, Any]) -> None:
        self._s.setValue("device/config_json", json.dumps(cfg, ensure_ascii=False))
        self._s.sync()

    # ------------------------------------------------------------ 连接信息
    def last_host(self) -> str:
        """上一台设备的 IP（仅用于 UDP 发现时单播直达，不再是连接目标）。"""
        return str(self._s.value("conn/host", "") or "")

    def set_last_host(self, host: str) -> None:
        self._s.setValue("conn/host", host)

    def bind_ip(self) -> str:
        """本机监听地址。0.0.0.0 = 所有网卡。"""
        return str(self._s.value("conn/bind_ip", "0.0.0.0") or "0.0.0.0")

    def set_bind_ip(self, value: str) -> None:
        self._s.setValue("conn/bind_ip", value or "0.0.0.0")

    def last_port(self) -> int:
        try:
            return int(self._s.value("conn/port", 8888))
        except (TypeError, ValueError):
            return 8888

    def set_last_port(self, port: int) -> None:
        self._s.setValue("conn/port", int(port))

    # ------------------------------------------------------------ 偏好
    def out_dir(self) -> str:
        return str(self._s.value("io/out_dir", "") or "")

    def set_out_dir(self, path: str) -> None:
        self._s.setValue("io/out_dir", path)

    def theme(self) -> str:
        return str(self._s.value("ui/theme", "dark") or "dark")

    def set_theme(self, theme: str) -> None:
        self._s.setValue("ui/theme", theme)

    def threshold(self) -> float:
        try:
            return float(self._s.value("safety/threshold", 250.0))
        except (TypeError, ValueError):
            return 250.0

    def set_threshold(self, value: float) -> None:
        self._s.setValue("safety/threshold", float(value))

    def host_ip(self) -> str:
        return str(self._s.value("net/host_ip", "") or "")

    def set_host_ip(self, value: str) -> None:
        self._s.setValue("net/host_ip", value)

    def alarm_sound(self) -> bool:
        return str(self._s.value("safety/alarm_sound", "true")).lower() in ("true", "1", "yes")

    def set_alarm_sound(self, enabled: bool) -> None:
        self._s.setValue("safety/alarm_sound", "true" if enabled else "false")

    # ------------------------------------------------------------ 摄像头源
    def camera_source(self) -> str:
        """视频来源："esp32"（摄像头节点，默认）或 "usb"（本机 USB 摄像头）。

        早期还有第三档 "auto"（CAM 在线就用它、否则退回 USB）。它会在两台设备
        交替上下线时**自己换源**，画面在"USB 残留帧"和"CAM 帧"之间来回跳（E-050）。
        现在只保留两个显式来源，切换必须由用户确认；旧的 "auto" 一律迁移成 "esp32"
        （CAM 优先，与 auto 在 CAM 在线时的表现一致）。
        """
        v = str(self._s.value("video/source", "esp32") or "esp32")
        if v == "auto":
            v = "esp32"
            self._s.setValue("video/source", v)      # 顺手把旧值改掉，避免每次都迁移
        return v if v in ("esp32", "usb") else "esp32"

    def set_camera_source(self, source: str) -> None:
        self._s.setValue("video/source", source)

    def camera_usb_index(self) -> int:
        try:
            return int(self._s.value("video/usb_index", 0))
        except (TypeError, ValueError):
            return 0

    def set_camera_usb_index(self, index: int) -> None:
        self._s.setValue("video/usb_index", int(index))
