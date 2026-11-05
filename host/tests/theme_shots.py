"""离屏渲染两套主题，用于人工核对配色对比度。

用法：cd host && python tests/theme_shots.py
产出：临时目录下的 dark.png / light.png（路径会打印出来）

用途：改完配色后跑一次，肉眼确认"深字压深底"这类问题没有回归（见 E-031）。
离屏环境没有内置字体，脚本会先加载系统中的微软雅黑，否则中文会渲染成方块。
"""

import os
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QSettings, QUrl
from PySide6.QtGui import QFontDatabase, QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

from app.bridge import Bridge
from app.core.config_store import APP, ORG, ConfigStore
from app.video_provider import VideoImageProvider

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

out_dir = tempfile.mkdtemp(prefix="theme_shots_")
tmp = tempfile.mkdtemp(prefix="theme_cfg_")
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, tmp)

app = QGuiApplication(sys.argv)
# 离屏环境没有自带字体，中文字会渲染成方块；加载系统字体后才能核对可读性
for f in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyhbd.ttc",
          r"C:\Windows\Fonts\consola.ttf", r"C:\Windows\Fonts\simhei.ttf"):
    if os.path.exists(f):
        QFontDatabase.addApplicationFont(f)

QQuickStyle.setStyle("Basic")
engine = QQmlApplicationEngine()
prov = VideoImageProvider()
engine.addImageProvider("video", prov)
store = ConfigStore(QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORG, APP))
bridge = Bridge(prov, store)
engine.rootContext().setContextProperty("backend", bridge)
engine.load(QUrl.fromLocalFile(os.path.join(BASE, "app", "ui", "qml", "Main.qml")))
win = engine.rootObjects()[0]


def pump(sec: float) -> None:
    end = time.time() + sec
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


def populate() -> None:
    for i in range(5):
        bridge.logAppended.emit(f"2026-11-03 00:23:2{i}.484",
                                "WARN" if i % 2 else "INFO", "dev/ctrl",
                                "未知消息类型 0x41（示例日志，用于核对可读性）")
    bridge.toastRequested.emit("success", "已切换 中火")
    bridge.toastRequested.emit("warn", "设备未应答握手，请重启下位机")


def shot(theme: str, path: str) -> None:
    bridge.setTheme(theme)
    populate()
    pump(1.5)
    img = win.grabWindow()
    img.save(path)
    print("saved", path, f"{img.width()}x{img.height()}")


pump(1.0)
shot("dark", os.path.join(out_dir, "dark.png"))
shot("light", os.path.join(out_dir, "light.png"))
bridge.shutdown()
