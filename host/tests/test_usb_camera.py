"""本机摄像头层单测：枚举结果结构与参数钳位（不依赖真实硬件）。

背景：视频源从"只有 ESP32-CAM"扩展成"ESP32-CAM 或本机 USB 摄像头"，
两条路都进同一个 VideoImageProvider。这里只验证枚举与参数校验，
真正的取流要连硬件，交给界面/实机验证。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QCoreApplication  # noqa: E402

from app.core.usb_camera import UsbCamera, list_cameras  # noqa: E402

# QThread 是 QObject：没有 QCoreApplication 时实例化会直接退出进程（连报错都没有）
_APP = QCoreApplication.instance() or QCoreApplication([])

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILED.append(name)


def test_list_cameras_shape():
    """枚举结果必须是可序列化给 QML 的普通 dict（QVariantList）。"""
    cams = list_cameras(max_index=2)
    check("返回 list", isinstance(cams, list), type(cams))
    for cam in cams:
        check(f"#{cam.get('index')} 有 index", isinstance(cam.get("index"), int), cam)
        check(f"#{cam.get('index')} 有 label", isinstance(cam.get("label"), str) and cam["label"], cam)
        check(f"#{cam.get('index')} 分辨率有效",
              int(cam.get("width", 0)) > 0 and int(cam.get("height", 0)) > 0, cam)


def test_param_clamp():
    """帧率与质量必须落在 OpenCV 能接受的范围内，越界要钳住而不是崩溃。"""
    cam = UsbCamera()
    cam.apply_params(0, fps=999, quality=999)      # 只写参数，不启动采集
    check("帧率上限钳到 30", cam._fps == 30, cam._fps)
    check("质量上限钳到 95", cam._quality == 95, cam._quality)

    cam.apply_params(0, fps=0, quality=1)
    check("帧率下限钳到 1", cam._fps == 1, cam._fps)
    check("质量下限钳到 10", cam._quality == 10, cam._quality)


def test_not_running_before_start():
    cam = UsbCamera()
    check("未启动时 active=False", cam.active is False)


def main():
    for fn in (test_list_cameras_shape, test_param_clamp, test_not_running_before_start):
        print(f"[{fn.__name__}]")
        fn()
    print()
    if FAILED:
        print(f"FAILED {len(FAILED)}: {FAILED}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
