"""Toast 停留时长与去重（E-048）。

老实现只用一个一次性 Timer，实测"3 条里只有最旧那条会消失、其余永远不走"，
且删哪条取决于最后一次点击的时机。这个测试把正确行为固定下来：

  1. 单条消息：3 s 时还在，5 s 后必须消失（dwell = 4 s）；
  2. 三条不同消息：都在，且各自按自己的时间到期——不会因为后一条把前一条顶掉；
  3. 同文案连发：只留一条（去重），不堆成一摞。

用法：cd host && PYTHONPATH=. python tests/test_toast.py
"""
import os
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from PySide6.QtCore import QSettings, QUrl, QObject, QMetaObject, Q_ARG
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

from app.bridge import Bridge
from app.core.config_store import APP, ORG, ConfigStore
from app.video_provider import VideoImageProvider

tmp = tempfile.mkdtemp(prefix="toast_test_")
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

# 把"视频源"设成已接入，避免运行到第 10 秒时触发
# 「摄像头设备未接入」的提示 —— 它会往 toastModel 里塞一条，把计数全部顶偏 1（E-051 复盘时发现）
bridge._cam_source = "esp32"
bridge._state.video_connected = True
bridge._refresh_video_source()

failures = []


def pump(sec: float) -> None:
    end = time.time() + sec
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)


def find(obj, name):
    if obj.objectName() == name:
        return obj
    for child in obj.children():
        hit = find(child, name)
        if hit is not None:
            return hit
    return None


def push(text: str) -> None:
    QMetaObject.invokeMethod(win, "toast",
                             Q_ARG("QVariant", "success"), Q_ARG("QVariant", text))


def count() -> int:
    return int(model.property("count"))


def check(name: str, got, want) -> None:
    if got == want:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}：期望 {want}，实际 {got}")
        failures.append(name)


model = find(win, "toastModel")
if model is None:
    print("FAIL 找不到 toastModel（Main.qml 的 objectName 是否被改掉？）")
    sys.exit(1)

pump(0.5)

# ---- 1. 单条消息按自己的时长消失
print("[1] 单条消息停留时长")
push("单条测试")
pump(3.0)
check("3.0 s 时仍在（dwell 4 s）", count(), 1)
pump(1.8)                       # 累计 4.8 s
check("4.8 s 后已消失", count(), 0)

# ---- 2. 三条不同消息各自到期，不被后来的顶掉
# 每条相隔 1.2 s 推入，dwell 4 s → 到期时刻分别在 4.0 / 5.2 / 6.4 s；
# 每次检查都离到期时刻留 ≥0.5 s 余量，避免卡在边界上抖（200ms 的清理节拍）
print("[2] 三条消息互不影响")
push("第一条")
pump(1.2)
push("第二条")
pump(1.2)
push("第三条")
pump(0.6)                       # t=3.0：距第一条 3.0 s、距第三条 0.6 s
check("三条都在（最旧的一条没被顶掉）", count(), 3)
pump(1.5)                       # t=4.5：第一条（4.0 到期）已走
check("第一条到期后剩两条", count(), 2)
pump(1.2)                       # t=5.7：第二条（5.2 到期）已走
check("第二条到期后剩一条", count(), 1)
pump(1.2)                       # t=6.9：第三条（6.4 到期）也走了
check("全部清空", count(), 0)

# ---- 3. 同文案去重（反复点同一档位不该堆一摞）
print("[3] 同文案去重")
for _ in range(5):
    push("已切换 小火")
    pump(0.1)
check("连发 5 次相同文案只留 1 条", count(), 1)
pump(4.5)
check("去重后仍会正常消失", count(), 0)

bridge.shutdown()

print()
if failures:
    print(f"FAILED：{len(failures)} 项不通过 -> {failures}")
    sys.exit(1)
print("ALL PASS")
