"""视频源裁决：只有"当前选中的那一路"能上屏，且不匹配时**提示/询问**而不是自动切换（E-050）。

复现的现场问题：选了「本机 USB」但 USB 没插，ESP32-CAM 却在推流 →
两路帧交替写同一个 provider，画面在"USB 残留帧"和"CAM 实时帧"之间跳。

用法：cd host && PYTHONPATH=. python tests/test_video_source.py
"""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from PySide6.QtCore import QCoreApplication, QSettings

from app.bridge import Bridge
from app.core.config_store import APP, ORG, ConfigStore

tmp = tempfile.mkdtemp(prefix="vsrc_")
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, tmp)
app = QCoreApplication(sys.argv)

failures = []


def check(name, got, want):
    if got == want:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}：期望 {want}，实际 {got}")
        failures.append(name)


class FakeProvider:
    def __init__(self):
        self.n = 0

    def set_jpeg(self, data):
        self.n += 1

    def clear(self):
        pass

    def latest(self):
        return b""


class FakeUsb:
    """替身：不真的开摄像头，只回报所需状态。"""

    def __init__(self):
        self.active = False

    def stop_capture(self):
        self.active = False

    def start_capture(self, index, fps=15, quality=80):
        self.active = True


def make_bridge():
    prov = FakeProvider()
    store = ConfigStore(QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORG, APP))
    b = Bridge(prov, store)
    b._usb_cam = FakeUsb()          # 不碰真实摄像头
    b._usb_cameras = []             # 不触发枚举（枚举会真去开设备）
    b._t0 = 0.0                     # 跳过"启动后 10s 宽限"，模拟已运行一段时间的界面
    suggestions = []
    b.sourceSwitchSuggested.connect(lambda t, m: suggestions.append(t))
    return b, prov, suggestions


JPEG = b"\xff\xd8fake"

# ---- 1. 选 ESP32-CAM：只有 CAM 的帧能上屏
print("[1] 视频源 = esp32")
b, prov, sug = make_bridge()
b._cam_source = "esp32"
b._state.video_connected = True
b._refresh_video_source()
check("活动源为 esp32", b._active_src, "esp32")
prov.n = 0
b._on_cam_frame(JPEG, 0, 0, 1)
check("CAM 帧上屏", prov.n, 1)
b._on_usb_frame(JPEG, 0, 0, 1)
check("USB 帧被丢弃", prov.n, 1)

# ---- 2. 选 ESP32-CAM 但它没接：提示一次，且两路都不上屏
print("[2] 视频源 = esp32，但没有摄像头设备")
b, prov, sug = make_bridge()
b._cam_source = "esp32"
b._state.video_connected = False
toasts = []
b.toastRequested.connect(lambda lv, t: toasts.append(t))
b._refresh_video_source()
check("无活动源", b._active_src, "")
check("给出了提示", len(toasts) >= 1, True)
check("提示里让用户二选一", ("ESP32-CAM" in toasts[-1] and "USB" in toasts[-1]), True)
n_before = len(toasts)
b._refresh_video_source()
check("限频窗口内不重复提示", len(toasts), n_before)

# ---- 3. 选 USB 但 USB 打不开、CAM 在线：问用户，不自动切
print("[3] 视频源 = usb，USB 打不开，CAM 在线")
b, prov, sug = make_bridge()
b._cam_source = "usb"
b._usb_ok = False
b._usb_failed = True           # 已经试过、失败
b._state.video_connected = True
b._refresh_video_source()
check("不自动切到 CAM（选项仍是 usb）", b._cam_source, "usb")
check("活动源为空（不显示 CAM 画面）", b._active_src, "")
check("弹出了切换询问", sug, ["esp32"])
prov.n = 0
b._on_cam_frame(JPEG, 0, 0, 1)
check("CAM 帧依然被丢弃（不会和 USB 残留帧打架）", prov.n, 0)

# ---- 4. 用户确认切换后才真正换源
print("[4] 用户点「切换到 ESP32-CAM」")
b.setCameraSource("esp32")
check("来源已改为 esp32", b._cam_source, "esp32")
check("活动源为 esp32", b._active_src, "esp32")
prov.n = 0
b._on_cam_frame(JPEG, 0, 0, 2)
check("CAM 帧恢复上屏", prov.n, 1)

# ---- 5. 选 USB 且 USB 正常：CAM 帧必须被挡掉
print("[5] 视频源 = usb，USB 正常，CAM 仍在推流")
b, prov, sug = make_bridge()
b._cam_source = "usb"
b._usb_ok = True
b._usb_active = True
b._state.video_connected = True
b._refresh_video_source()
check("活动源为 usb", b._active_src, "usb")
prov.n = 0
b._on_cam_frame(JPEG, 0, 0, 1)
check("CAM 帧被丢弃", prov.n, 0)
b._on_usb_frame(JPEG, 0, 0, 1)
check("USB 帧上屏", prov.n, 1)

print()
if failures:
    print(f"FAILED：{len(failures)} 项不通过 -> {failures}")
    sys.exit(1)
print("ALL PASS")
