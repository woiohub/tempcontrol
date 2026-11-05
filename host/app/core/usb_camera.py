"""本机 USB 摄像头：枚举 + 采集 → JPEG。

与 ESP32-CAM 是**二选一**的两种视频来源：
  - ESP32-CAM：走 8889 视频通道，JPEG 由设备编码；
  - USB 摄像头：本机直接读，本机编码成 JPEG。

两条路最后都进 `VideoImageProvider.set_jpeg()`，所以界面、截图、录制链路完全不用区分来源。

为什么用 OpenCV 而不是 QtMultimedia：本项目已经依赖 cv2（录制/图像处理），
而且 DirectShow 后端在 Windows 上开流超时短、拿得到真实分辨率；
QtMultimedia 还需要额外的 Qt 插件与后端匹配，收益不大。
"""

from __future__ import annotations

import os
import time
from typing import List

# OpenCV 的枚举探测会为不存在的索引刷一堆 ERROR 日志（obsensor/dshow），
# 而"索引不存在"本来就是正常结果。必须在 import cv2 之前设。
os.environ.setdefault("OPENCV_LOG_LEVEL", "SILENT")
os.environ.setdefault("OPENCV_VIDEOIO_PRIORITY_MSMF", "1")

import cv2
from PySide6.QtCore import QThread, Signal

try:                       # OpenCV >= 4.5
    cv2.setLogLevel(0)
except Exception:
    pass

# 0 = 让 OpenCV 自己挑后端。指定 CAP_DSHOW 在本机实测反而开不了流
# （"backend is generally available but can't be used to capture by index"）。
_BACKEND = 0


def _open(index: int) -> "cv2.VideoCapture":
    return cv2.VideoCapture(index, _BACKEND)


def list_cameras(max_index: int = 6) -> List[dict]:
    """枚举本机可用摄像头（最多试前 max_index 个索引）。

    每个索引都真的开一次流、读一帧，读得到才算可用——
    只靠 `isOpened()` 会把"能打开但出不了图"的虚拟设备也算进来。
    """
    found: List[dict] = []
    for i in range(max_index):
        cap = _open(i)
        if not cap.isOpened():
            continue
        try:
            ok, frame = cap.read()
            if ok and frame is not None:
                h, w = frame.shape[:2]
                found.append({
                    "index": i,
                    "width": int(w),
                    "height": int(h),
                    "label": f"USB 摄像头 #{i}（{w}×{h}）",
                })
        except Exception:
            pass
        finally:
            cap.release()
    return found


class UsbCamera(QThread):
    """在本机摄像头上按目标帧率取流，编码成 JPEG 后发出去。

    信号签名与 `VideoServer.frameReady` 保持一致，bridge 用同一个槽接收：
    `(jpeg, unix_ms, boot_ms, seq)`。unix_ms 用本机时钟，所以"延迟"显示的是
    编码+投递耗时，基本为 0——本地摄像头没有网络这一段。
    """

    frameReady = Signal(bytes, object, object, object)   # jpeg, unix_ms, boot_ms, seq
    connectedChanged = Signal(bool)
    statusText = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._index = 0
        self._fps = 15
        self._quality = 75
        self._running = False
        self._seq = 0
        self._t0 = time.time()

    # ------------------------------------------------------------ 控制
    def apply_params(self, index: int, fps: int = 15, quality: int = 75) -> None:
        """写入采集参数并钳位（不启动线程，供单测与内部复用）。"""
        self._index = int(index)
        self._fps = max(1, min(30, int(fps)))
        self._quality = max(10, min(95, int(quality)))

    def start_capture(self, index: int, fps: int = 15, quality: int = 75) -> None:
        self.apply_params(index, fps, quality)
        self._running = True
        if not self.isRunning():
            self._t0 = time.time()
            self.start()
        else:
            self.statusText.emit(f"切换摄像头 #{self._index}（重新开流）")

    def stop_capture(self) -> None:
        self._running = False
        if self.isRunning():
            self.wait(2000)

    @property
    def active(self) -> bool:
        return self._running

    # ------------------------------------------------------------ 采集
    def run(self) -> None:  # noqa: D401 - QThread 入口
        cap = _open(self._index)
        if not cap.isOpened():
            self.statusText.emit(f"无法打开 USB 摄像头 #{self._index}")
            self.connectedChanged.emit(False)
            self._running = False
            return

        self.connectedChanged.emit(True)
        self.statusText.emit(f"USB 摄像头 #{self._index} 已开启（目标 {self._fps} fps）")

        interval = 1.0 / float(self._fps)
        next_at = time.time()
        fail_streak = 0
        encode_params = [int(cv2.IMWRITE_JPEG_QUALITY), self._quality]

        while self._running:
            ok, frame = cap.read()
            if not ok or frame is None:
                fail_streak += 1
                if fail_streak >= 30:
                    self.statusText.emit("USB 摄像头连续取帧失败，已停止")
                    break
                time.sleep(0.05)
                continue
            fail_streak = 0

            try:
                enc_ok, buf = cv2.imencode(".jpg", frame, encode_params)
            except Exception as exc:
                self.statusText.emit(f"JPEG 编码失败：{exc}")
                break
            if not enc_ok:
                continue

            data = buf.tobytes()
            now_ms = int(time.time() * 1000)
            boot_ms = int((time.time() - self._t0) * 1000)
            self._seq += 1
            self.frameReady.emit(data, now_ms, boot_ms, self._seq)

            # 按目标帧率节流：摄像头本身可能只能给 30fps，别让它把 CPU 打满
            next_at += interval
            sleep = next_at - time.time()
            if sleep > 0:
                time.sleep(sleep)
            else:
                next_at = time.time()      # 落后太多就重置节拍，不追帧

        cap.release()
        self._running = False
        self.connectedChanged.emit(False)
        self.statusText.emit(f"USB 摄像头 #{self._index} 已关闭")
