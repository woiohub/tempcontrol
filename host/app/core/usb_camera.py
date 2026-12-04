"""本机 USB 摄像头：枚举 + 采集 → JPEG。

与 ESP32-CAM 是**二选一**的两种视频来源：
  - ESP32-CAM：走 8889 视频通道，JPEG 由设备编码；
  - USB 摄像头：本机直接读，本机编码成 JPEG。

两条路最后都进 `VideoImageProvider.set_jpeg()`，所以界面、截图、录制链路完全不用区分来源。

为什么用 OpenCV 而不是 QtMultimedia：本项目已经依赖 cv2（录制/图像处理），
而且 DirectShow 后端在 Windows 上开流超时短、拿得到真实分辨率；
QtMultimedia 还需要额外的 Qt 插件与后端匹配，收益不大。

三条现场经验（都是踩过的坑，改动前先读）：
1. **枚举 = 打开设备**：`list_cameras()` 每个索引都真的 `VideoCapture()` 一遍，
   一次 0.7~5 s。只能放后台线程；放 GUI 线程就是整窗冻结（E-054）。
2. **不能用 CAP_ANY 当首选**：本机 OpenCV 没编 libavdevice，CAP_ANY 会退到
   FFMPEG 并打 `should be configured with libavdevice`，开流直接失败。
   枚举只试 MSMF → DSHOW；采集路径才允许 CAP_ANY 兜底（E-053）。
3. **后台线程里每次 native 调用都要就地 try/except**：`cap.read()` / `imencode()`
   抛的是 C++ 异常，漏出去会让 Qt 打一句 `Error calling Python override`、
   线程静默死亡，界面还以为在采集（E-053）。
"""

from __future__ import annotations

import os
import time
from typing import List, Optional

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

_REOPEN_BACKOFF = 0.6       # 连续取帧失败后重开前的等待
_MAX_REOPEN = 3             # 重开次数上限：不有界重试会刷屏并掩盖真实原因
_MAX_FAIL_STREAK = 10       # 连续多少帧读失败才判定需要重开


def _backend_order(allow_any: bool) -> List[int]:
    out = []
    for name in ("CAP_MSMF", "CAP_DSHOW"):
        value = getattr(cv2, name, None)
        if value is not None and value not in out:
            out.append(value)
    if allow_any:
        out.append(cv2.CAP_ANY)
    return out


def _open_capture(index: int, allow_any: bool = True) -> Optional["cv2.VideoCapture"]:
    """按后端优先级开流，返回 isOpened() 成功的那个；全失败返回 None。"""
    for backend in _backend_order(allow_any):
        cap = None
        try:
            cap = cv2.VideoCapture(index, backend)
            if cap is not None and cap.isOpened():
                return cap
        except Exception:
            pass
        finally:
            if cap is not None and not cap.isOpened():
                try:
                    cap.release()
                except Exception:
                    pass
    return None


def list_cameras(max_index: int = 6) -> List[dict]:
    """枚举本机可用摄像头（最多试前 max_index 个索引）。

    `isOpened()` 成功就算「有这台设备」。**能不能立刻读到第一帧是时序问题**
    （MSMF 刚打开常读不到），据此判「没有」会误报且不自恢复；读不到只标
    `ready=False`，分辨率给个默认值供 QML 显示。
    """
    found: List[dict] = []
    for i in range(max_index):
        cap = None
        try:
            cap = _open_capture(i, allow_any=False)
            if cap is None:
                continue
            w, h, ready = 640, 480, False
            try:
                ok, frame = cap.read()
                if ok and frame is not None:
                    h, w = int(frame.shape[0]), int(frame.shape[1])
                    ready = True
            except Exception:
                pass
            found.append({
                "index": i,
                "width": max(1, w),
                "height": max(1, h),
                "label": f"USB 摄像头 #{i}" + (f"（{w}×{h}）" if ready else "（待开流）"),
                "ready": ready,
            })
        except Exception:
            pass
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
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
            # 线程还没退干净时不要重复 start()；调用方应等 finished 再起新一轮。
            self.statusText.emit(f"切换摄像头 #{self._index}（重新开流）")

    def stop_capture(self, wait_ms: int = 0) -> None:
        """只打旗标，默认**不 wait**。

        `cap.read()` 可能阻塞数秒，在调用线程 wait 会把 GUI 冻住（E-054）。
        换设备请用「stop → finished → 再起」的串行流程。
        """
        self._running = False
        if wait_ms > 0 and self.isRunning():
            self.wait(wait_ms)

    @property
    def active(self) -> bool:
        return self._running

    # ------------------------------------------------------------ 采集
    def run(self) -> None:  # noqa: D401 - QThread 入口
        cap = None
        reopened = 0
        try:
            while self._running:
                if cap is None:
                    cap = self._try_open()
                    if cap is None:
                        break
                    self.connectedChanged.emit(True)
                    self.statusText.emit(
                        f"USB 摄像头 #{self._index} 已开启（目标 {self._fps} fps）")

                interval = 1.0 / float(self._fps)
                next_at = time.time()
                fail_streak = 0
                encode_params = [int(cv2.IMWRITE_JPEG_QUALITY), self._quality]

                # 这一轮采集：任何一次 native 调用抛异常都只结束这一轮，
                # 不能让它冒出 run() —— 那样线程会静默死亡且界面毫无察觉。
                while self._running:
                    try:
                        ok, frame = cap.read()
                    except Exception as exc:
                        self.statusText.emit(f"USB 取帧异常：{exc}")
                        ok, frame = False, None
                    if not ok or frame is None:
                        fail_streak += 1
                        if fail_streak >= _MAX_FAIL_STREAK:
                            self.statusText.emit("USB 摄像头连续取帧失败，尝试重新开流")
                            break
                        time.sleep(0.05)
                        continue
                    fail_streak = 0

                    try:
                        enc_ok, buf = cv2.imencode(".jpg", frame, encode_params)
                        data = buf.tobytes() if enc_ok else b""
                    except Exception as exc:
                        self.statusText.emit(f"JPEG 编码异常：{exc}")
                        continue
                    if not data:
                        continue

                    now_ms = int(time.time() * 1000)
                    boot_ms = int((time.time() - self._t0) * 1000)
                    self._seq += 1
                    self.frameReady.emit(data, now_ms, boot_ms, self._seq)

                    next_at += interval
                    sleep = next_at - time.time()
                    if sleep > 0:
                        time.sleep(sleep)
                    else:
                        next_at = time.time()      # 落后太多就重置节拍，不追帧

                # 收尾这一轮：无条件释放，异常路径漏 release() 会让设备句柄
                # 留在进程里，表现为「一次抖动之后怎么重启都开不了流」。
                self._release(cap)
                cap = None
                if not self._running:
                    break
                reopened += 1
                if reopened > _MAX_REOPEN:
                    self.statusText.emit("USB 摄像头多次重开仍失败，已停止")
                    break
                time.sleep(_REOPEN_BACKOFF)
        finally:
            self._release(cap)
            self._running = False
            # **无条件**回报断开：上层靠它把状态打回"未连接"，
            # 漏了会永远卡在"已连接"，下次切回来不会重启采集（E-054）。
            self.connectedChanged.emit(False)
            self.statusText.emit(f"USB 摄像头 #{self._index} 已关闭")

    def _try_open(self) -> Optional["cv2.VideoCapture"]:
        try:
            cap = _open_capture(self._index, allow_any=True)
        except Exception as exc:
            self.statusText.emit(f"无法打开 USB 摄像头 #{self._index}：{exc}")
            return None
        if cap is None:
            self.statusText.emit(f"无法打开 USB 摄像头 #{self._index}")
        return cap

    @staticmethod
    def _release(cap) -> None:
        if cap is None:
            return
        try:
            cap.release()
        except Exception:
            pass
