"""蓝牙配网服务（bleak）。所有异步操作跑在独立事件循环线程，UI 线程零阻塞。

GATT 约定（与固件 ble_prov.c 的 BLE_UUID128_INIT 小端字节序一致）
- 0000a5a0-1234-5678-89ab-cdef12345678  配网服务（广播的 scan response 里声明）
- 0000a5a1-1234-5678-89ab-cdef12345678  配置读写（读=当前配置文本，写=提交）
- 0000a5a2-1234-5678-89ab-cdef12345678  状态读取

尾段口径：上位机常量与固件 `BLE_UUID128_INIT` 的小端字节、接口文档三方一致。
连接层仍按候选表依次尝试，方便以后固件换 UUID 时不用改调用点。

扫描为什么不用 BleakScanner.discover()
------------------------------------
Windows 后端返回的 ``BLEDevice.name`` 取自系统缓存的 ``BluetoothLEDevice.Name``，
未配对设备通常为空；真正的广播名在 ``AdvertisementData.local_name``，RSSI 也只在
``AdvertisementData.rssi`` 里（``BLEDevice`` 没有该属性，取不到就是 0）。
discover() 只把 BLEDevice 交回来，于是界面上一排「(未命名) 0 dBm」并且分不清
哪台是自己的设备（E-019）。这里改用 detection_callback 直接消费 AdvertisementData，
并按服务 UUID / 名字前缀筛掉无关设备。
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QObject, Signal

from .ble_filter import (
    CFG_UUIDS,
    STA_UUIDS,
    SVC_UUIDS,
    build_entry,
    build_unknown_entry,
    merge_entry,
    norm_uuid,
    sort_entries,
)

try:
    from bleak import BleakClient, BleakScanner
except Exception:  # pragma: no cover
    BleakClient = None
    BleakScanner = None

SCAN_REFRESH_SEC = 0.4      # 扫描期间增量刷新 UI 的最小间隔


class BleService(QObject):
    scanFinished = Signal(list)          # [{name, address, rssi, matched}]
    devicesUpdated = Signal(list)        # 扫描中的增量结果（同结构）
    scanStarted = Signal()
    connectedChanged = Signal(bool, str)
    configText = Signal(str)
    statusText = Signal(str)
    writeResult = Signal(bool, str)
    busyChanged = Signal(bool)
    logLine = Signal(str, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client = None
        self._ready = threading.Event()
        self._scanning = False
        self._variant = 0        # 本次连接命中的候选表下标

    # ------------------------------------------------------------ 线程
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._thread_main, name="ble", daemon=True)
        self._thread.start()

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        self._ready.set()
        loop.run_forever()

    def _submit(self, factory: Callable[[], "asyncio.Future"]) -> bool:
        """把协程丢进 BLE 事件循环。返回 False 表示没排上（调用方要收尾）。"""
        if BleakClient is None:
            self.logLine.emit("ERROR", "未安装 bleak，请执行 pip install -r requirements.txt")
            self.writeResult.emit(False, "未安装 bleak，请执行 pip install -r requirements.txt")
            return False
        loop = self._loop
        if not loop:
            self.start()
            self._ready.wait(2.0)
            loop = self._loop
        if not loop:
            self.logLine.emit("ERROR", "蓝牙事件循环未就绪，请重启上位机")
            return False
        try:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(factory()))
        except RuntimeError:
            self.logLine.emit("ERROR", "蓝牙事件循环已关闭，请重启上位机")
            return False
        return True

    # ------------------------------------------------------------ 扫描
    def scan(self, timeout: float = 6.0) -> None:
        # 置位放在协程外：协程要等事件循环调度，连点两次扫描会两个协程并发起
        # 两个 BleakScanner，WinRT 直接报 "The device is not ready"。
        if self._scanning:
            return
        self._scanning = True
        if not self._submit(lambda: self._scan(timeout)):
            self._finish_scan([], "扫描未能启动（见上方错误）")

    async def _scan(self, timeout: float) -> None:
        self.busyChanged.emit(True)
        self.scanStarted.emit()

        found: Dict[str, dict] = {}       # 命中我方服务/名字的设备
        nearby: Dict[str, dict] = {}      # 有广播名但没命中的「兜底观察卡」
        dropped = 0
        last_emit = 0.0

        def on_detect(device, adv) -> None:
            nonlocal dropped, last_emit
            name = (getattr(adv, "local_name", None) or getattr(device, "name", "") or "").strip()
            uuids = list(getattr(adv, "service_uuids", None) or [])
            rssi = int(getattr(adv, "rssi", 0) or 0)
            address = getattr(device, "address", "") or ""

            entry = build_entry(name, address, rssi, uuids)
            if entry is None:
                dropped += 1
                # 只收「有名字」的：无名设备照样丢，否则列表会被周围一圈
                # 无名的信标淹没（E-019）。
                unknown = build_unknown_entry(name, address, rssi)
                if unknown is not None:
                    key = unknown["address"]
                    nearby[key] = merge_entry(nearby.get(key), unknown)
                return

            key = entry["address"]
            found[key] = merge_entry(found.get(key), entry)
            nearby.pop(key, None)       # 后来识别出来了，就不必再当兜底

            now = time.monotonic()
            if now - last_emit >= SCAN_REFRESH_SEC:
                last_emit = now
                self.devicesUpdated.emit(sort_entries(found.values()))

        scanner = None
        try:
            scanner = BleakScanner(detection_callback=on_detect, scanning_mode="active")
            await scanner.start()
            await asyncio.sleep(timeout)
        except TypeError:
            # 老版本 bleak 不接受 scanning_mode 关键字，退回位置参数写法
            try:
                scanner = BleakScanner(on_detect)
                await scanner.start()
                await asyncio.sleep(timeout)
            except Exception as exc:
                self._finish_scan([], f"蓝牙扫描失败：{exc}")
                return
        except Exception as exc:
            self._finish_scan([], f"蓝牙扫描失败：{exc}")
            return
        finally:
            if scanner is not None:
                try:
                    await scanner.stop()
                except Exception:
                    pass

        items = sort_entries(found.values())
        observed = [x["name"] for x in sort_entries(nearby.values())]
        if not items:
            # 一台我方设备都没认出来时，把附近**有名字**的设备列出来。
            # 这样现场至少能回答「设备到底有没有在广播」：改名过、或 WinRT
            # 没把 128 位服务 UUID 放进 service_uuids 时，旧实现只会给一个空列表。
            # 连接阶段 _verify_service() 仍会校验 GATT，不会误配无关外设。
            items = sort_entries(nearby.values())[:10]
        self._finish_scan(items, None, dropped, observed)

    def _finish_scan(self, items: List[dict], error: Optional[str],
                     dropped: int = 0, observed: Optional[List[str]] = None) -> None:
        self._scanning = False
        self.scanFinished.emit(items)
        if error:
            self.logLine.emit("ERROR", error)
        else:
            ours = [x for x in items if x.get("matched") in ("service", "name")]
            if ours:
                by_svc = sum(1 for x in ours if x.get("matched") == "service")
                self.logLine.emit(
                    "INFO",
                    f"蓝牙扫描完成：发现 {len(ours)} 台灶台设备"
                    f"（服务匹配 {by_svc} 台），已忽略 {dropped} 条无关广播",
                )
            else:
                self.logLine.emit(
                    "WARN",
                    f"蓝牙扫描完成：未识别到灶台设备（已忽略 {dropped} 条无名/无关广播）。"
                    "请确认设备串口日志出现「蓝牙就绪」，且未与手机等其他主机保持连接",
                )
            if observed:
                self.logLine.emit(
                    "INFO",
                    "附近可见的 BLE 设备：" + "、".join(observed[:6])
                    + "。若其中有你的设备，可点「连接」尝试（连上会校验灶台服务）；"
                      "常见原因是改过 APP_DEVICE_NAME，或 WinRT 未上报 128 位服务 UUID",
                )
        self.busyChanged.emit(False)

    # ------------------------------------------------------------ 连接 / 读写
    def connect_device(self, address: str) -> None:
        self._submit(lambda: self._connect(address))

    async def _read_char(self, uuids) -> bytes:
        """按候选表依次读 GATT 特征，命中后记住下标并把原始错误抛给上层。

        当前候选表只有一套 UUID（已与固件字节核对一致）；保留这个结构是为了
        以后固件换 UUID 时只改常量表，不改动调用点。
        """

        last = None
        for idx, uuid in enumerate(uuids):
            try:
                raw = await self._client.read_gatt_char(uuid)
                self._variant = idx
                return raw
            except Exception as exc:  # noqa: BLE001
                last = exc
        raise last if last else RuntimeError("没有可用的 GATT 特征 UUID")

    async def _write_char(self, uuids, data: bytes) -> None:
        last = None
        for idx, uuid in enumerate(uuids):
            try:
                await self._client.write_gatt_char(uuid, data, response=True)
                self._variant = idx
                return
            except Exception as exc:  # noqa: BLE001
                last = exc
        raise last if last else RuntimeError("没有可用的 GATT 特征 UUID")

    async def _verify_service(self) -> bool:
        """确认对端真的是灶台设备，避免连上同名的无关 BLE 外设。"""
        wanted = {norm_uuid(u) for u in SVC_UUIDS}
        try:
            for svc in self._client.services:
                if norm_uuid(getattr(svc, "uuid", "")) in wanted:
                    return True
        except Exception:
            pass
        # services 结构在不同 bleak 版本间有差异，再用一次真实读操作兜底
        try:
            await self._read_char(CFG_UUIDS)
            return True
        except Exception:
            return False

    async def _connect(self, address: str) -> None:
        self.busyChanged.emit(True)
        try:
            if self._client and self._client.is_connected:
                await self._client.disconnect()
            self._client = BleakClient(address, timeout=12.0)
            self._variant = 0         # 新连接重新探测 UUID 套系
            await self._client.connect()

            if not await self._verify_service():
                try:
                    await self._client.disconnect()
                except Exception:
                    pass
                self._client = None
                msg = "该设备不是灶台设备（缺少配网服务），请重新扫描"
                self.connectedChanged.emit(False, msg)
                self.logLine.emit("ERROR", msg)
                return

            self.connectedChanged.emit(True, address)
            self.logLine.emit("INFO", f"蓝牙已连接 {address}")
            await self._read_config()
        except Exception as exc:
            self.connectedChanged.emit(False, str(exc))
            self.logLine.emit("ERROR", f"蓝牙连接失败：{exc}")
        finally:
            self.busyChanged.emit(False)

    def read_config(self) -> None:
        self._submit(self._read_config)

    async def _read_config(self) -> None:
        if not self._client or not self._client.is_connected:
            self.writeResult.emit(False, "蓝牙未连接")
            return
        try:
            raw = await self._read_char(CFG_UUIDS)
            self.configText.emit(raw.decode("utf-8", "replace"))
            try:
                sta = await self._read_char(STA_UUIDS)
                self.statusText.emit(sta.decode("utf-8", "replace"))
            except Exception:
                pass
        except Exception as exc:
            self.logLine.emit("ERROR", f"读取蓝牙配置失败：{exc}")

    def write_config(self, ssid: str, password: str, host_ip: str, fps: int) -> None:
        self._submit(lambda: self._write(ssid, password, host_ip, fps))

    async def _write(self, ssid: str, password: str, host_ip: str, fps: int) -> None:
        if not self._client or not self._client.is_connected:
            self.writeResult.emit(False, "蓝牙未连接")
            return
        if not ssid.strip():
            self.writeResult.emit(False, "SSID 不能为空")
            return
        text = f"ssid={ssid}\npass={password}\nhost={host_ip}\nfps={int(fps)}\n"
        try:
            await self._write_char(CFG_UUIDS, text.encode("utf-8"))
            self.writeResult.emit(True, "写入成功，请等待设备重启并连接 WiFi")
            self.logLine.emit("INFO", "蓝牙配网写入成功")
        except Exception as exc:
            self.writeResult.emit(False, f"写入失败：{exc}")
            self.logLine.emit("ERROR", f"蓝牙写入失败：{exc}")

    def disconnect_device(self) -> None:
        self._submit(self._disconnect)

    async def _disconnect(self) -> None:
        try:
            if self._client and self._client.is_connected:
                await self._client.disconnect()
        except Exception:
            pass
        self.connectedChanged.emit(False, "已断开")
        self._client = None

    def shutdown(self) -> None:
        loop = self._loop
        if loop:
            loop.call_soon_threadsafe(loop.stop)
