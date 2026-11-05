"""录制时窗口不能卡：编码线程空闲时必须**阻塞等待**，不许空转抢 GIL（E-051）。

现场症状：点「开始录制」后上位机几乎卡死，但别的桌面程序都正常——
同进程里有个线程在空转抢 GIL，Qt 主线程的 16ms 刷新被拖到几百毫秒。

**必须在真实 GUI 环境里测**：裸 QCoreApplication + `processEvents()` 会让出 GIL，
空转线程根本抢不到，测不出问题（本文件的断言在那种环境里会假通过）。
所以这里加载真实的 Main.qml 并跑 `app.exec()`，量 16ms 定时器的实际间隔。

实测参考（同一台机器）：
  - 空转实现：p95 ≈ 260 ms、最大 ≈ 390 ms（就是"卡死"的手感）
  - 阻塞等待：p95 ≈ 17 ms、最大 ≈ 18 ms
"""
import os
import sys
import tempfile
import time
from io import BytesIO

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from PySide6.QtCore import QSettings, QUrl, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PIL import Image

from app.bridge import Bridge
from app.core.config_store import APP, ORG, ConfigStore
from app.video_provider import VideoImageProvider

tmp = tempfile.mkdtemp(prefix="recload_")
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, tmp)

app = QGuiApplication(sys.argv)
QQuickStyle.setStyle("Basic")
engine = QQmlApplicationEngine()
prov = VideoImageProvider()
engine.addImageProvider("video", prov)
store = ConfigStore(QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORG, APP))
bridge = Bridge(prov, store)
engine.rootContext().setContextProperty("backend", bridge)
engine.load(QUrl.fromLocalFile(os.path.join(BASE, "app", "ui", "qml", "Main.qml")))
win = engine.rootObjects()[0]

buf = BytesIO()
Image.new("RGB", (320, 240), (30, 40, 50)).save(buf, "JPEG", quality=80)
JPEG = buf.getvalue()

# 模拟"ESP32-CAM 已接入并出图"
bridge._cam_source = "esp32"
bridge._state.video_connected = True
bridge._refresh_video_source()
bridge._t0 = 0.0

ticks = []
mon = QTimer()
mon.setInterval(16)
mon.timeout.connect(lambda: ticks.append(time.time()))

seq = [0]
feeder = QTimer()
feeder.setInterval(125)          # 8 fps，与设备实测帧率一致


def feed():
    seq[0] += 1
    bridge._on_cam_frame(JPEG, int(time.time() * 1000), seq[0] * 125, seq[0])


feeder.timeout.connect(feed)

results = {}


def measure(label, sec, done):
    ticks.clear()
    mon.start()
    feeder.start()

    def stop():
        mon.stop()
        feeder.stop()
        gaps = sorted((b - a) * 1000 for a, b in zip(ticks, ticks[1:]))
        p95 = gaps[int(len(gaps) * 0.95)] if gaps else 9999
        results[label] = (p95, gaps[-1] if gaps else 9999, len(gaps))
        print(f"  {label}: tick {len(gaps)}，p95 {p95:.0f}ms，最大 {gaps[-1]:.0f}ms")
        done()

    QTimer.singleShot(int(sec * 1000), stop)


def after_recording():
    p95, worst, _ = results["recording"]
    ok = p95 <= 80
    print(f"  {'ok  ' if ok else 'FAIL'} 录制期间 p95={p95:.0f}ms（阈值 80ms）")
    if bridge._recorder.frames_written < 10:
        print(f"  FAIL 只写入 {bridge._recorder.frames_written} 帧，录制链路没跑起来")
        failures.append("frames")
    if not ok:
        failures.append("latency")
    print(f"  info 写入 {bridge._recorder.frames_written} 帧，丢弃 {bridge._recorder.frames_dropped} 帧")
    bridge._recorder.stop()
    bridge.shutdown()

    print()
    if failures:
        print(f"FAILED：{failures}")
    else:
        print("ALL PASS")
    app.quit()          # 必须显式退出事件循环，否则进程会一直挂着


def start_recording():
    print("[2] 录制中，8fps 出帧")
    bridge.startRecording(15, tempfile.mkdtemp(prefix="rec_"))
    measure("recording", 3.0, after_recording)


def start_baseline():
    print("[1] 未录制（基线）")
    measure("baseline", 2.0, start_recording)


failures = []
QTimer.singleShot(800, start_baseline)
app.exec()
sys.exit(1 if failures else 0)
