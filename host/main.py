"""上位机入口：装配 Qt 引擎、图像提供者、Bridge 与 QML。

启动方式：
    cd host
    pip install -r requirements.txt
    python main.py
"""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine, QQmlContext
from PySide6.QtQuickControls2 import QQuickStyle

from app.bridge import Bridge
from app.core.config_store import ConfigStore
from app.video_provider import VideoImageProvider

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QML_DIR = os.path.join(BASE_DIR, "app", "ui", "qml")


def main() -> int:
    app = QGuiApplication(sys.argv)
    app.setApplicationName("灶台视觉温控系统")
    app.setOrganizationName("StoveVision")

    # Basic 样式：不引入平台皮肤，视觉完全由 QML 令牌控制
    QQuickStyle.setStyle("Basic")

    engine = QQmlApplicationEngine()

    provider = VideoImageProvider()
    engine.addImageProvider("video", provider)

    store = ConfigStore()
    bridge = Bridge(provider, store)

    ctx: QQmlContext = engine.rootContext()
    ctx.setContextProperty("backend", bridge)

    engine.load(QUrl.fromLocalFile(os.path.join(QML_DIR, "Main.qml")))
    if not engine.rootObjects():
        print("[fatal] QML 加载失败，请检查 app/ui/qml/Main.qml", file=sys.stderr)
        return 2

    # 设备是客户端（v0.2.0 起反转）：上位机开机即监听，不弹任何配置框。
    # 首次运行默认 0.0.0.0:8888（视频 8889）；用户要换地址/端口走「设置 → 本机监听」，
    # 那里会一并重启视频通道（E-034）。监听失败不影响界面，错误提示里会指路。
    bridge.startServer(store.bind_ip(), store.last_port())

    exit_code = app.exec()
    bridge.shutdown()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
