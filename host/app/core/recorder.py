"""录制服务：MP4（PyAV，PTS 用本机帧到达时间）+ CSV（带时区毫秒时间戳）。

时间对齐策略
- **视频帧 PTS 只用「帧到达本机的时间」**（毫秒墙钟 - 首帧墙钟）。
  设备 `boot_ms` 与 USB 采集线程 `boot_ms` 是两套基准，换源/线程重启会清零，
  混用必然出现重复/倒退的 pts，muxer 直接 `returned 22`（EINVAL）。
  又因为 `stream.time_base` 会被 muxer 改写成 1/16000，喂帧时基必须用固定常量
  1/1000，读 `stream.time_base` 会让整段录像被压缩成十几倍速（E-055）。
- CSV 同时写 t_device_ms 与本地 ISO8601（含毫秒+时区）；
- 编码器跟不上时丢去旧帧并计数，日志里明确记录，绝不静默；
- 单帧编码/封装失败只跳过这一帧，不让一个坏包带走整段录制。

线程模型
- 采集/网络线程只做 push_*（非阻塞，队列满则丢旧）；
- 编码在一个独立线程串行执行；
- 结果通过 Qt 信号回到主线程。
"""

from __future__ import annotations

import csv
import datetime as _dt
import os
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Deque, Optional, Tuple

from PySide6.QtCore import QObject, Signal

try:
    import av  # PyAV
except Exception:  # pragma: no cover - 运行期缺失时降级提示
    av = None

from PIL import Image
from io import BytesIO

from . import paths as _paths


@dataclass
class RecordOptions:
    save_video: bool = True
    save_temp: bool = True
    save_stove: bool = True
    save_fps: bool = True
    out_dir: str = ""          # 保存根目录（一次录制会在其下新建独立子目录）
    modules: int = 0           # 模块掩码，只用于生成目录名
    fps: int = 15
    quality: int = 23


_PTS_TIME_BASE = Fraction(1, 1000)


@dataclass
class _FrameItem:
    jpeg: bytes
    boot_ms: int
    unix_ms: int
    wall_ms: int = 0        # 帧到达本机的墙钟毫秒，PTS 唯一基准


@dataclass
class _RowItem:
    boot_ms: int
    unix_ms: int
    temp_raw: int
    temp_c: float
    temp_valid: bool
    flame: int
    level: int
    level_name: str
    fps_actual: float
    fps_cfg: int
    drop_count: int
    uart_err: int


CSV_HEADER = [
    "t_device_ms", "t_local_iso8601", "temp_raw", "temp_c", "temp_valid",
    "flame", "level", "level_name", "fps_actual", "fps_configured",
    "drop_count", "uart_err",
]


class Recorder(QObject):
    started = Signal(str, str)          # mp4_path, csv_path
    stopped = Signal(str, str)          # mp4_path, csv_path
    failed = Signal(str)
    progress = Signal(int, int, int)    # elapsed_ms, frames, dropped
    logLine = Signal(str, str)          # level, msg

    MAX_FRAME_QUEUE = 30

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._frames: Deque[_FrameItem] = deque()
        self._rows: Deque[_RowItem] = deque(maxlen=6000)
        # 编码线程"有事才醒"用的闸门：没帧没遥测时**阻塞等待**，不许空转。
        # 之前是 `while` 里一路空转，虽然能出文件，但会持续抢 GIL：
        # 真实 Qt 事件循环下主线程被饿死，界面 16ms 的刷新被拖到 200~400ms（E-051）。
        self._wake = threading.Event()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._opts = RecordOptions()

        self.mp4_path = ""
        self.csv_path = ""
        self.session_dir = ""          # 本次保存的独立目录
        self.frames_written = 0
        self.frames_dropped = 0
        self.rows_written = 0
        self.size_bytes = 0
        self._start_time = 0.0
        self._first_wall_ms: Optional[int] = None
        self._last_pts = 0
        self._encode_warned = False

    # ------------------------------------------------------------ 状态
    @property
    def active(self) -> bool:
        return self._running

    def elapsed_ms(self) -> int:
        return int((time.time() - self._start_time) * 1000) if self._running else 0

    # ------------------------------------------------------------ 控制
    def start(self, opts: RecordOptions) -> Tuple[str, str]:
        if self._running:
            raise RuntimeError("已在录制中")
        if not opts.save_video and not opts.save_temp and not opts.save_stove and not opts.save_fps:
            raise ValueError("至少选择一个保存模块")
        if opts.save_video and av is None:
            raise RuntimeError("缺少 PyAV，无法录制 MP4；请先执行 pip install -r requirements.txt")

        # 一次录制 = 一个独立目录：目录名带时间与模块，MP4 与 CSV 成对放在里面，
        # 用户整目录拷走也不会拆散「画面 ↔ 遥测」的时间对齐关系。
        try:
            session = _paths.make_session_dir(opts.out_dir, _paths.KIND_RECORD, opts.modules)
        except OSError as exc:
            raise RuntimeError(f"无法创建保存目录：{exc}") from exc

        # 录制前做一次磁盘空间预检：宁可在开始前拒绝，也不要录到一半静默中断
        try:
            free = shutil.disk_usage(session).free
            need = 200 * 1024 * 1024 if opts.save_video else 20 * 1024 * 1024
            if free < need:
                raise RuntimeError(
                    f"磁盘剩余空间不足（{free / 1048576:.0f} MB），"
                    f"至少需要 {need // 1048576} MB")
        except OSError:
            pass

        self.session_dir = session
        self.mp4_path = os.path.join(session, _paths.VIDEO_NAME) if opts.save_video else ""
        self.csv_path = os.path.join(session, _paths.CSV_NAME) if (
            opts.save_temp or opts.save_stove or opts.save_fps) else ""

        self._opts = opts
        self._running = True
        self.frames_written = 0
        self.frames_dropped = 0
        self.rows_written = 0
        self.size_bytes = 0
        self._first_wall_ms = None
        self._last_pts = 0
        self._encode_warned = False
        self._start_time = time.time()
        with self._lock:
            self._frames.clear()
            self._rows.clear()

        self._thread = threading.Thread(target=self._run, name="recorder", daemon=True)
        self._thread.start()
        self.started.emit(self.mp4_path, self.csv_path)
        return self.mp4_path, self.csv_path

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._wake.set()            # 立刻叫醒等待中的编码线程，别让 join 干等
        if self._thread:
            self._thread.join(timeout=6.0)
        self.stopped.emit(self.mp4_path, self.csv_path)

    # ------------------------------------------------------------ 生产
    def push_frame(self, jpeg: bytes, boot_ms: int, unix_ms: int) -> None:
        if not self._running or not self._opts.save_video:
            return
        with self._lock:
            if len(self._frames) >= self.MAX_FRAME_QUEUE:
                self._frames.popleft()
                self.frames_dropped += 1
            self._frames.append(_FrameItem(jpeg, boot_ms, unix_ms,
                                           int(time.time() * 1000)))
        self._wake.set()

    def push_telemetry(self, st) -> None:
        if not self._running:
            return
        if not (self._opts.save_temp or self._opts.save_stove or self._opts.save_fps):
            return
        with self._lock:
            self._rows.append(_RowItem(
                boot_ms=int(st.boot_ms), unix_ms=int(st.unix_ms or 0),
                temp_raw=int(st.temp_raw), temp_c=float(st.temp_c),
                temp_valid=bool(st.temp_valid), flame=int(st.flame),
                level=int(st.level), level_name=st.level_name,
                fps_actual=float(st.fps_actual), fps_cfg=int(st.fps_configured),
                drop_count=int(st.drop_count), uart_err=int(st.uart_err),
            ))
        self._wake.set()

    # ------------------------------------------------------------ 消费
    def _run(self) -> None:
        container = None
        stream = None
        csv_file = None
        writer = None
        try:
            if self.csv_path:
                csv_file = open(self.csv_path, "w", newline="", encoding="utf-8-sig")
                writer = csv.writer(csv_file)
                writer.writerow(CSV_HEADER)

            last_report = 0.0
            while self._running or self._has_pending():
                # 先清闸门再取数据：这样"取完没活"和"刚要睡就有新帧"不会互相漏掉
                self._wake.clear()

                item = self._pop_frame()
                if item is not None and self._opts.save_video:
                    # 视频流在拿到首帧后才创建：分辨率由真实画面决定，
                    # 避免"先写死尺寸、后面再改"导致编码器拒绝或拉伸。
                    if container is None:
                        container, stream = self._open_video(item.jpeg)
                    self._encode(container, stream, item)

                rows = self._pop_rows(64)
                for row in rows:
                    writer.writerow(self._row_to_csv(row))

                now = time.time()
                if now - last_report >= 0.5:
                    last_report = now
                    self.size_bytes = self._measure_size()
                    self.progress.emit(self.elapsed_ms(), self.frames_written, self.frames_dropped)

                # 没活干就**阻塞**等唤醒（最多 50 ms，保证进度上报和退出都及时）。
                # 绝不能改成 `continue` 空转：那样 100% 占满一个核并持续抢 GIL，
                # 主线程的 16 ms 刷新会被拖到几百毫秒，界面看起来就是"卡死"（E-051）。
                if self._running and not self._has_pending():
                    self._wake.wait(0.05)

        except Exception as exc:
            self.logLine.emit("ERROR", f"录制失败：{exc}")
            self.failed.emit(str(exc))
            self._running = False
        finally:
            try:
                if stream is not None and container is not None:
                    for pkt in stream.encode(None):
                        container.mux(pkt)
            except Exception:
                pass
            try:
                if container is not None:
                    container.close()
            except Exception:
                pass
            try:
                if csv_file is not None:
                    csv_file.flush()
                    csv_file.close()
            except Exception:
                pass
            self.size_bytes = self._measure_size()
            # 选了"视频"却一帧没收到：容器要到首帧才创建，此时目录里只有 CSV。
            # 不提示的话用户会以为 MP4 悄悄丢了（E-032）。
            if self._opts.save_video and self.frames_written == 0:
                self.logLine.emit(
                    "WARN",
                    "本次录制没有收到任何视频帧，未生成 MP4；请确认视频通道已连接且设备在出图")

    def _has_pending(self) -> bool:
        with self._lock:
            return bool(self._frames) or bool(self._rows)

    def _pop_frame(self) -> Optional[_FrameItem]:
        with self._lock:
            return self._frames.popleft() if self._frames else None

    def _pop_rows(self, n: int) -> list[_RowItem]:
        out = []
        with self._lock:
            while self._rows and len(out) < n:
                out.append(self._rows.popleft())
        return out

    def _measure_size(self) -> int:
        total = 0
        for p in (self.mp4_path, self.csv_path):
            if p and os.path.exists(p):
                try:
                    total += os.path.getsize(p)
                except OSError:
                    pass
        return total

    def _open_video(self, first_jpeg: bytes):
        """用首帧确定分辨率后建流。编码器只在此时配置一次。"""
        try:
            probe = Image.open(BytesIO(first_jpeg))
            w, h = probe.width - probe.width % 2, probe.height - probe.height % 2
        except Exception:
            w, h = 320, 240
        w = max(16, w)
        h = max(16, h)

        container = av.open(self.mp4_path, mode="w", format="mp4")
        stream = None
        for codec in ("libx264", "mpeg4"):
            try:
                stream = container.add_stream(codec, rate=self._opts.fps)
                if codec == "mpeg4":
                    self.logLine.emit("WARN", "libx264 不可用，回退 mpeg4（体积更大，兼容性足够）")
                break
            except Exception as exc:
                self.logLine.emit("WARN", f"编码器 {codec} 不可用：{exc}")
                stream = None
        if stream is None:
            container.close()
            raise RuntimeError("没有可用的 H.264/mpeg4 编码器，请检查 PyAV 安装")

        stream.width = w
        stream.height = h
        stream.pix_fmt = "yuv420p"
        stream.time_base = _PTS_TIME_BASE
        # **编码器时基也必须设成 1/1000**，只设 stream.time_base 是不够的：
        # `add_stream(codec, rate=15)` 让编码器内部仍是 1/15，喂毫秒 pts 时会被量化成
        # 0,0,0,0,0,1,1…，出现重复 dts，mux 直接报
        # `Invalid argument: 'xxx.mp4' returned 22`（EINVAL），而且**前几帧还能写进去**，
        # 现场表现成"录制开始几帧后失败"，很容易误判成路径或编码器问题（E-049）。
        #
        # 注意：stream.time_base 之后会被 muxer 改写成 1/16000（mp4），所以喂帧时
        # 必须用下面这个固定常量，绝不能再读 stream.time_base。
        stream.codec_context.time_base = _PTS_TIME_BASE
        if self._opts.quality and stream.codec_context.name == "libx264":
            try:
                stream.codec_context.options = {
                    "crf": str(self._opts.quality),
                    "preset": "veryfast",
                    "tune": "zerolatency",
                }
            except Exception:
                pass
        self.logLine.emit("INFO", f"MP4 编码：{stream.codec_context.name} {w}x{h} @{self._opts.fps}fps")
        return container, stream

    def _encode(self, container, stream, item: _FrameItem) -> None:
        # PTS 基准是「帧到达本机」的墙钟：ESP32-CAM 的 boot_ms 与 USB 采集线程的
        # boot_ms 不是同一套时钟，换源或线程重启就清零，混用会出重复/倒退 pts。
        wall = item.wall_ms or int(time.time() * 1000)
        if self._first_wall_ms is None:
            self._first_wall_ms = wall
        pts = max(0, wall - self._first_wall_ms)
        if pts <= self._last_pts and self.frames_written > 0:
            pts = self._last_pts + 1            # 保证严格递增，避免编码器拒绝

        try:
            img = Image.open(BytesIO(item.jpeg)).convert("RGB")
            if (img.width, img.height) != (stream.width, stream.height):
                img = img.resize((stream.width, stream.height))
            vf = av.VideoFrame.from_image(img)
            vf.pts = pts
            vf.time_base = _PTS_TIME_BASE      # 不能用 stream.time_base（会被 muxer 改写）
            for pkt in stream.encode(vf):
                container.mux(pkt)
        except Exception as exc:
            # 一帧坏包只丢这一帧。让单帧异常冒到 _run() 会带走整段录制。
            self.frames_dropped += 1
            if not self._encode_warned:
                self._encode_warned = True
                self.logLine.emit("WARN", f"有帧编码/封装失败，已跳过该帧：{exc}")
            return
        self._last_pts = pts
        self.frames_written += 1

    def _row_to_csv(self, row: _RowItem) -> list:
        if row.unix_ms:
            dt = _dt.datetime.fromtimestamp(row.unix_ms / 1000.0).astimezone()
            ms = int(row.unix_ms % 1000)
        else:
            dt = _dt.datetime.now().astimezone()
            ms = dt.microsecond // 1000
        ts = dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms:03d}" + dt.strftime("%z")

        cells = [
            row.boot_ms,
            ts,
            row.temp_raw,
            f"{row.temp_c:.2f}" if row.temp_valid else "",
            int(row.temp_valid),
            row.flame,
            row.level,
            row.level_name,
            f"{row.fps_actual:.2f}",
            row.fps_cfg,
            row.drop_count,
            row.uart_err,
        ]
        if not self._opts.save_temp:
            cells[2] = cells[3] = cells[4] = ""
        if not self._opts.save_stove:
            cells[5] = cells[6] = cells[7] = ""
        if not self._opts.save_fps:
            cells[8] = cells[9] = ""
        self.rows_written += 1
        return cells
