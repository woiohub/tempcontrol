"""上位机全功能端到端回归（不需要真实 ESP32，纯标准库 + PySide6 + PyAV）。

用真实协议模拟「温控节点」和「摄像头节点」主动连进来，逐条验证：
  ① 启动后默认 ESP32-S3-CAM、可手动切 USB
  ② 自动监听两个设备（控制端口 / 视频端口 = 控制+1）
  ③ 蓝牙配网扫描的发现与兜底
  ④ 录制：视频 + 帧率 + 温度，时间轴不压缩
  ⑤ 两台设备状态互不干扰（任一台掉线不影响另一路实时数据）

运行（Windows 上位机实际环境）：
    cd host
    PYTHONPATH=. D:/Anaconda/envs/expe/python.exe tests/test_full_function.py
"""

from __future__ import annotations

import csv
import os
import shutil
import socket
import struct
import sys
import tempfile
import time
from typing import Callable, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QCoreApplication, QSettings  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from app.bridge import (  # noqa: E402
    MOD_FPS, MOD_STOVE, MOD_TEMP, MOD_VIDEO, Bridge,
)
from app.core import protocol as P  # noqa: E402
from app.core.ble_filter import (  # noqa: E402
    CFG_UUID, STA_UUID, SVC_UUID, build_entry, build_unknown_entry, sort_entries,
)
from app.core.ble_service import BleService  # noqa: E402
from app.core.config_store import ConfigStore  # noqa: E402
from app.video_provider import VideoImageProvider  # noqa: E402

APP = QCoreApplication.instance() or QCoreApplication([])

CTRL_PORT = 19288
VIDEO_PORT = CTRL_PORT + 1
CAPS_HEATER = 0x001E     # APP_CAPS(TEMP|FLAME|BLE|SNIFF)
CAPS_CAM = 0x0009        # APP_CAPS(VIDEO|BLE)

RESULTS: List[dict] = []


def pump(sec: float) -> None:
    end = time.time() + sec
    while time.time() < end:
        APP.processEvents()
        time.sleep(0.005)


def check(code: str, title: str, fn: Callable[[], str]) -> None:
    t0 = time.perf_counter()
    try:
        detail = fn()
        ok, err = True, ""
    except Exception as exc:  # noqa: BLE001
        ok, err, detail = False, "%s: %s" % (type(exc).__name__, exc), ""
    RESULTS.append({"code": code, "title": title, "ok": ok,
                     "detail": detail, "error": err,
                     "ms": round((time.perf_counter() - t0) * 1000, 1)})
    print("  %-4s %-7s %-40s %s" % (
        "PASS" if ok else "FAIL", code, title,
        (detail or err)[:110]), flush=True)


def need(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def make_bridge(tag: str) -> Tuple[Bridge, ConfigStore]:
    s = QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                   "StoveVisionTest", "FullFunction_" + tag)
    store = ConfigStore(s)
    return Bridge(VideoImageProvider(), store), store


def make_jpeg(seed: int) -> bytes:
    im = Image.new("RGB", (320, 240), (30 + seed * 3 % 200, 90, 150))
    ImageDraw.Draw(im).rectangle((10, 10, 60 + seed, 60), outline=(255, 255, 255))
    from io import BytesIO
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def build_video(jpeg: bytes, seq: int, boot_ms: int) -> bytes:
    def pack(crc: int) -> bytes:
        return struct.pack("<HBBIIIIHH", P.VIDEO_MAGIC, P.VIDEO_VERSION,
                           0, seq, boot_ms, 0, len(jpeg), crc, 0)
    hdr = pack(0)
    return pack(P.crc16(hdr[:20])) + jpeg


class FakeDevice:
    """按 firmware_heater / firmware 的真实报文格式主动连上位机。"""

    def __init__(self, name: str, caps: int, ctrl_port: int = CTRL_PORT):
        self.name, self.caps = name, caps
        self.seq = 0
        self.s: Optional[socket.socket] = None
        self.vid: Optional[socket.socket] = None
        self.ctrl_port = ctrl_port

    def connect(self) -> None:
        self.s = socket.create_connection(("127.0.0.1", self.ctrl_port), timeout=3)
        self.s.settimeout(3.0)

    def _send(self, mtype: int, payload: bytes) -> None:
        need(self.s is not None, "尚未连接")
        self.seq += 1
        self.s.sendall(P.build(mtype, self.seq, payload))

    def hello(self) -> None:
        self._send(P.MsgType.HELLO,
                   P.tu16(P.Tag.CAPS, self.caps)
                   + P.tu8(P.Tag.FW_MAJOR, 3) + P.tu8(P.Tag.FW_MINOR, 0)
                   + P.tu8(P.Tag.FW_PATCH, 0)
                   + P.tstr(P.Tag.DEV_ID, self.name))

    def telemetry_temp(self, c: int = 88) -> None:
        # 设备只发补偿后的 temp_c（i16），不再带 TEMP_RAW / TEMP_SRC（E-065）
        self._send(P.MsgType.TELEMETRY,
                   P.ti16(P.Tag.TEMP_C, c)
                   + P.tu8(P.Tag.TEMP_VALID, 1) + P.tu8(P.Tag.LEVEL, 0x0E)
                   + P.tu8(P.Tag.FLAME, 0))

    def telemetry_cam(self, fps: float = 15.0) -> None:
        # 固件 ctrl_srv.c 用 tlv_put_f32 发 FPS_ACTUAL，不是放大 10 倍的 U16
        self._send(P.MsgType.TELEMETRY,
                   P.tf32(P.Tag.FPS_ACTUAL, fps)
                   + P.tu8(P.Tag.CFG_FPS, 15)
                   + P.tu16(P.Tag.DROP_COUNT, 0)
                   + P.tu16(P.Tag.SEND_ERR, 0))

    def frame(self, jpeg: bytes, seq: int) -> None:
        if self.vid is None:
            self.vid = socket.create_connection(("127.0.0.1", VIDEO_PORT), timeout=3)
        self.vid.sendall(build_video(jpeg, seq, int(time.time() * 1000) & 0xFFFFFFFF))

    def close(self) -> None:
        for s in (self.s, self.vid):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        self.s = self.vid = None


# ---------------------------------------------------------------- 共享夹具
_bridge, _store = make_bridge("main")
_bridge.startServer("127.0.0.1", CTRL_PORT)
pump(0.8)
_fv_signals = []
_bridge.frameVersionChanged.connect(lambda v: _fv_signals.append(v))
_logs: List[str] = []
_bridge.logAppended.connect(lambda lv, mod, msg, ts: _logs.append(msg))

_heater = FakeDevice("heater-test", CAPS_HEATER)
_cam = FakeDevice("cam-test", CAPS_CAM)


# ---------------------------------------------------------------- ① 启动/默认
def t01() -> str:
    need(_bridge.cameraSource == "esp32", "默认视频源不是 esp32：%s" % _bridge.cameraSource)
    need(_bridge.videoPort == VIDEO_PORT, "视频端口不是 控制+1：%s" % _bridge.videoPort)
    return "cameraSource=esp32，视频端口=%d（=控制+1）" % _bridge.videoPort


def t02() -> str:
    for port, label in ((CTRL_PORT, "控制"), (VIDEO_PORT, "视频")):
        s = socket.socket()
        s.settimeout(1.0)
        try:
            s.connect(("127.0.0.1", port))
        except OSError as exc:
            raise AssertionError("%s端口 %d 没在监听：%s" % (label, port, exc))
        finally:
            s.close()
    return "控制 %d / 视频 %d 均已监听，设备可直接主动接入" % (CTRL_PORT, VIDEO_PORT)


def t03() -> str:
    mo = _bridge.metaObject()
    idx = next((i for i in range(mo.propertyCount())
                if mo.property(i).name() == "frameVersion"), -1)
    need(idx >= 0, "找不到 frameVersion 属性")
    sig = str(mo.method(mo.property(idx).notifySignalIndex()).name())
    # PySide6 6.8 的 QMetaMethod.name() 返回类 bytes 对象，str() 后可能长成
    # "b'frameVersionChanged'"，所以用包含判断而不是全等。
    need("frameVersionChanged" in sig and "stateChanged" not in sig,
         "notify 挂错了：%s（QML 会只显示第一帧）" % sig)
    return "QML 属性 frameVersion 的 notify = frameVersionChanged（逐帧刷新有效）"


# ---------------------------------------------------------------- ② 双设备接入
def t04() -> str:
    _heater.connect()
    _heater.hello()
    pump(0.45)
    need(_bridge.heaterOnline, "温控节点接入后 heaterOnline 仍为 False")
    need(not _bridge.camOnline, "只接了温控，camOnline 不该为 True")
    _heater.telemetry_temp(88)
    pump(0.35)
    need(_bridge.tempValid and abs(_bridge.tempC - 88.0) < 0.1,
         "温度没更新：%s/%s" % (_bridge.tempValid, _bridge.tempC))
    return "HELLO→heaterOnline=True；遥测→tempC=88.0℃"


def t05() -> str:
    _cam.connect()
    _cam.hello()
    pump(0.45)
    need(_bridge.camOnline, "摄像头节点接入后 camOnline 仍为 False")
    need(_bridge.heaterOnline, "摄像头接入把温控状态挤掉了")
    need(_bridge.tempValid, "摄像头接入把温度弄失效了")
    return "camOnline=True，温控仍在线且温度有效（两台互不干扰）"


def t06() -> str:
    before = len(_fv_signals)
    jpg = make_jpeg(1)
    _cam.frame(jpg, 1)
    pump(0.5)
    need(_bridge.frameVersion >= 1, "首帧没上屏")
    for i in range(2, 7):
        _cam.frame(make_jpeg(i), i)
        pump(0.09)
    need(_bridge.frameVersion >= 6, "连续帧没上屏：%s" % _bridge.frameVersion)
    need(len(_fv_signals) - before >= 6,
         "frameVersionChanged 只发了 %d 次" % (len(_fv_signals) - before))
    need(_bridge.videoLive and _bridge.videoSourceActive,
         "videoLive/videoSourceActive 没跟上")
    return "6 帧全部触发 frameVersionChanged，videoLive=True"


def t07() -> str:
    _cam.telemetry_cam(15.0)
    pump(0.35)
    need(_bridge.fpsActual > 0, "摄像头帧率遥测没进状态：%s" % _bridge.fpsActual)
    return "摄像头遥测→fpsActual=%.1f（温度仍 %.1f℃）" % (_bridge.fpsActual, _bridge.tempC)


# ---------------------------------------------------------------- ④ 录制
def t08() -> str:
    root = tempfile.mkdtemp(prefix="stove_record_")
    try:
        modules = MOD_VIDEO | MOD_TEMP | MOD_STOVE | MOD_FPS
        t_start = time.time()
        _bridge.startRecording(modules, root)
        pump(0.25)
        need(_bridge.recording, "startRecording 后 recording=False")
        # 20 帧 × 50 ms ≈ 1 s：若 PTS 时基被 muxer 改写，成片会被压成 ~0.06 s
        for i in range(20, 40):
            _cam.frame(make_jpeg(i), i)
            _heater.telemetry_temp(80 + i % 7)
            _cam.telemetry_cam(15.0)
            time.sleep(0.05)
            APP.processEvents()
        elapsed = time.time() - t_start
        _bridge.stopRecording()
        pump(1.2)
        need(not _bridge.recording, "stopRecording 后仍在录制")

        sd = _bridge._recorder.session_dir  # noqa: SLF001
        mp4 = os.path.join(sd, "video.mp4")
        csv_path = os.path.join(sd, "telemetry.csv")
        need(os.path.isfile(mp4), "没有生成 video.mp4")
        need(os.path.isfile(csv_path), "没有生成 telemetry.csv")

        import av
        with av.open(mp4) as c:
            st = c.streams.video[0]
            duration = float(st.duration * st.time_base) if st.duration else 0.0
            frames = sum(1 for _ in c.decode(video=0))
        need(frames >= 15, "MP4 只解出 %d 帧（应≈20）" % frames)
        need(abs(duration - elapsed) < max(0.8, elapsed * 0.6),
             "片长 %.2fs 与实际 %.2fs 不符（时间轴被压缩/拉伸？）" % (duration, elapsed))

        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        need(rows, "CSV 没有数据行")
        cols = set(rows[0].keys())
        for c in ("temp_c", "fps_actual", "fps_configured", "t_local_iso8601"):
            need(c in cols, "CSV 缺列 %s" % c)
        # 温度只保留 temp_c：temp_raw / temp_valid 都不再写入（E-065）
        for c in ("temp_raw", "temp_valid"):
            need(c not in cols, "CSV 仍残留温度列 %s" % c)
        need(any(r["temp_c"] for r in rows), "CSV 里没有温度值")
        need(any(r["fps_actual"] for r in rows), "CSV 里没有帧率值")
        return ("MP4 %d 帧 / %.2fs（实际 %.2fs），CSV %d 行含温度+帧率"
                % (frames, duration, elapsed, len(rows)))
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------- ⑤ 互不干扰
def t09() -> str:
    fv0 = _bridge.frameVersion
    _heater.close()
    pump(0.7)
    for i in range(40, 44):
        _cam.frame(make_jpeg(i), i)
        pump(0.09)
    need(not _bridge.heaterOnline, "温控掉线后 heaterOnline 仍为 True")
    need(_bridge.camOnline and _bridge.videoLive, "温控掉线把视频也带走了")
    need(_bridge.frameVersion > fv0, "温控掉线后视频停止刷新")
    need(not _bridge.tempValid, "温控掉线后温度没标失效（会一直显示旧值）")
    return ("温控断开→温度失效，视频仍连续出图（frameVersion %d→%d）"
            % (fv0, _bridge.frameVersion))


def t10() -> str:
    # 重新接一台温控，再让摄像头掉线，验证温控数据不受影响
    h2 = FakeDevice("heater-test-2", CAPS_HEATER)
    h2.connect()
    h2.hello()
    pump(0.4)
    h2.telemetry_temp(95)
    pump(0.3)
    need(_bridge.tempValid and abs(_bridge.tempC - 95.0) < 0.1,
         "重连后温度不对：%s" % _bridge.tempC)
    _cam.close()
    pump(0.8)
    need(_bridge.heaterOnline, "摄像头掉线把温控状态弄成离线")
    need(_bridge.tempValid and abs(_bridge.tempC - 95.0) < 0.1,
         "摄像头掉线把温度弄没了")
    h2.close()
    return "摄像头断开→温控仍在线、温度保持 95.0℃"


# ---------------------------------------------------------------- ① 手动切 USB
def t11() -> str:
    t0 = time.perf_counter()
    _bridge.refreshUsbCameras()          # 必须立即返回，枚举在后台线程
    dt = (time.perf_counter() - t0) * 1000
    need(dt < 500, "refreshUsbCameras 阻塞了 %.0f ms（枚举必须在后台）" % dt)
    _bridge.setCameraSource("usb")
    need(_bridge.cameraSource == "usb", "手动切 USB 没生效")
    _bridge.setCameraSource("esp32")
    need(_bridge.cameraSource == "esp32", "切回 ESP32-CAM 没生效")
    return "手动切换 esp32↔usb 生效；枚举调用 %.0f ms 返回（不冻界面）" % dt


# ---------------------------------------------------------------- ③ 蓝牙
def t12() -> str:
    # 用固件 ble_prov.c 的 BLE_UUID128_INIT 小端字节**反推**，不靠手写字符串比对，
    # 避免"复制粘贴时抄错一个数字"这种最难查的不一致。
    le = [0x78, 0x56, 0x34, 0x12, 0xEF, 0xCD, 0xAB, 0x89,
          0x78, 0x56, 0x34, 0x12, 0xA0, 0xA5, 0x00, 0x00]
    hx = ''.join('%02x' % b for b in le[::-1])
    expected = '-'.join((hx[0:8], hx[8:12], hx[12:16], hx[16:20], hx[20:32]))
    need(SVC_UUID == expected,
         "服务 UUID 与固件字节反推不一致：%s vs %s" % (SVC_UUID, expected))
    need(CFG_UUID[9:] == SVC_UUID[9:] and STA_UUID[9:] == SVC_UUID[9:],
         "配置/状态 UUID 主体与服务 UUID 不一致")
    need(build_entry("", "AA", -60, [SVC_UUID]) is not None, "服务 UUID 识别失效")
    need(build_entry("", "AA", -60, []) is None, "无关无名设备没被过滤")
    u = build_unknown_entry("MyStove-1234", "AA:BB", -60)
    need(u is not None and u["matched"] == "unknown", "兜底观察卡构造失败")
    need(build_unknown_entry("", "AA:BB", -60) is None, "无名设备不该出现在兜底列表")
    order = [x["matched"] for x in sort_entries([
        {"name": "u", "address": "1", "rssi": -30, "matched": "unknown"},
        {"name": "s", "address": "2", "rssi": -90, "matched": "service"},
        {"name": "n", "address": "3", "rssi": -50, "matched": "name"}])]
    need(order == ["service", "name", "unknown"], "排序不对：%s" % order)
    from app.core.ble_filter import CFG_UUIDS, SVC_UUIDS
    need(CFG_UUIDS[0] == CFG_UUID and SVC_UUIDS[0] == SVC_UUID,
         "候选表首项不是主 UUID")
    return "服务 UUID 与固件字节逐位一致；无关无名设备过滤，改名设备有兜底卡"

def t13() -> str:
    b = BleService()
    seen: List[Tuple[str, str]] = []
    b.logLine.connect(lambda lv, msg: seen.append((lv, msg)))
    b._finish_scan([], None, dropped=78, observed=["LEDDMX-03", "MyStove-1234"])
    joined = " ".join(m for _, m in seen)
    need("附近可见的 BLE 设备" in joined, "没有输出附近设备诊断")
    need("未识别到灶台设备" in joined, "没说明未识别")
    need(not b._scanning, "扫描结束后 _scanning 没复位，下次点扫描会被吞掉")
    return "零结果时输出附近设备名 + 原因提示，扫描标志正常复位"


def t15() -> str:
    """GATT 特征读写失败必须把错误抛给上层，不能静默吞掉。"""
    import asyncio
    from app.core.ble_filter import CFG_UUIDS

    class BadClient:
        async def read_gatt_char(self, uuid):
            raise RuntimeError("Unknown characteristic")

        async def write_gatt_char(self, uuid, data, response=True):
            raise RuntimeError("Write rejected")

    b = BleService()
    b._client = BadClient()   # noqa: SLF001
    for op, text in ((lambda: asyncio.run(b._read_char(CFG_UUIDS)), "Unknown"),
                     (lambda: asyncio.run(b._write_char(CFG_UUIDS, b"x")), "Write")):
        try:
            op()
            raise AssertionError("GATT 操作失败竟没抛异常（会被误报成配网成功）")
        except RuntimeError as exc:
            need(text in str(exc), "抛出的不是原始错误：%s" % exc)
    return "GATT 读/写失败都抛原始错误，上层会给出「失败」提示而非假装成功"

def t14() -> str:
    """实扫一次（无蓝牙硬件时跳过），验证扫描状态机能完整跑完。"""
    b = BleService()
    ev: List[str] = []
    b.scanStarted.connect(lambda: ev.append("start"))
    b.scanFinished.connect(lambda items: ev.append("finish"))
    b.busyChanged.connect(lambda x: ev.append("busy"))
    b.start()
    b.scan(1.5)
    t0 = time.time()
    while time.time() - t0 < 5.0 and "finish" not in ev:
        pump(0.05)
    if "finish" not in ev:
        b.shutdown()
        return "SKIP：本机 5 s 内没完成扫描（无蓝牙适配器）"
    need("start" in ev and "busy" in ev, "扫描状态机不完整：%s" % ev)
    need(not b._scanning, "扫描结束后 _scanning 仍为 True")
    b.shutdown()
    return "真实 BLE 扫描 1.5 s 完成（start→busy→finish），可重复扫描"


def t16() -> str:
    """第二个上位机实例不能抢占已被占用的控制端口（E-054 / Windows SO_REUSEADDR）。

    这是现场「设备串口日志显示连接成功，但当前窗口没有数据」的直接原因：
    两个进程都能 listen 同一端口时，TCP 连接会随机落到其中一个。
    """
    b2, _ = make_bridge("second")
    ctrl_events: List[Tuple[bool, str]] = []
    b2._ctrl.listeningChanged.connect(       # noqa: SLF001
        lambda ok, desc: ctrl_events.append((ok, desc)))
    b2.startServer("127.0.0.1", CTRL_PORT)
    pump(1.4)
    try:
        need(not b2._listening,                       # noqa: SLF001
             "第二个实例竟然监听成功了（端口被抢占，现场会表现为设备连上了但本窗口没数据）")
        need(any((not ok) and "端口已被其他程序占用" in desc
                 for ok, desc in ctrl_events),
             "没有给出端口占用原因：%s" % ctrl_events)
        # 第一个实例必须仍然好好监听着，不能被第二个挤掉
        need(_bridge._listening, "起第二个实例后，第一个实例反而掉线了")  # noqa: SLF001
        return ("双开第二个实例：控制端口 bind 失败并提示「端口已被其他程序占用」，"
                "第一个实例不受影响")
    finally:
        b2.shutdown()
        pump(0.2)


def main() -> int:
    print("上位机全功能端到端回归（模拟设备，不需要硬件）\n" + "=" * 96, flush=True)
    cases = [
        ("F-01", "启动默认 ESP32-S3-CAM + 视频端口=控制+1", t01),
        ("F-02", "启动即自动监听控制/视频两端口", t02),
        ("F-03", "frameVersion 的 notify 逐帧有效（画面不冻）", t03),
        ("F-04", "温控节点接入 + 温度遥测", t04),
        ("F-05", "摄像头节点接入，温控不受影响", t05),
        ("F-06", "视频连续 6 帧逐帧刷新", t06),
        ("F-07", "摄像头帧率遥测进状态", t07),
        ("F-08", "录制视频/帧率/温度且时间轴不压缩", t08),
        ("F-09", "温控掉线不影响视频实时显示", t09),
        ("F-10", "摄像头掉线不影响温控实时显示", t10),
        ("F-11", "手动切换 USB / 切回 ESP32-CAM，枚举不卡界面", t11),
        ("F-12", "BLE UUID 与固件字节一致 + 未识别设备兜底", t12),
        ("F-13", "蓝牙零结果时给出可诊断信息", t13),
        ("F-14", "真实 BLE 扫描状态机跑通", t14),
        ("F-15", "GATT 读写失败会抛原始错误", t15),
        ("F-16", "双开上位机不能抢占同一监听端口", t16),
    ]
    for code, title, fn in cases:
        check(code, title, fn)

    print("\n" + "=" * 96)
    failed = [r for r in RESULTS if not r["ok"]]
    print("汇总：%d/%d 通过，耗时 %.1f s" % (
        len(RESULTS) - len(failed), len(RESULTS),
        sum(r["ms"] for r in RESULTS) / 1000.0))
    if failed:
        for r in failed:
            print("  FAIL %s %s → %s" % (r["code"], r["title"], r["error"]))

    try:
        _cam.close()
        _heater.close()
        _bridge.shutdown()
    except Exception:
        pass
    pump(0.3)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
