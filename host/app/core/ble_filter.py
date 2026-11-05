"""BLE 广播识别规则（零依赖纯函数，可脱离 Qt/bleak 单测）。

为什么单独成文件：Windows 上 ``bleak`` 返回的 ``BLEDevice.name`` 对未配对设备
通常是空字符串，真正的广播名在 ``AdvertisementData.local_name`` 里。若按
``BLEDevice.name`` 判空来"收容无名设备"，列表会被周围所有无名 BLE 设备淹没
（表现为一排「(未命名) X dBm」，见 docs/故障排查.md E-019）。

因此识别只认两件事：
1. 广播（含 scan response）里带了我方 128 位服务 UUID —— 最可靠，改名字也不会丢；
2. 名字命中已知前缀 —— 兼容尚未重新烧录、广播里还没有 UUID 的旧固件。
两者都不满足的设备一律丢弃，不再进列表。
"""

from __future__ import annotations

from typing import Iterable, Optional

# 与固件 components/ble_prov/ble_prov.c 保持一致
SVC_UUID = "0000a5a0-1234-5678-89ab-cdef12345678"
CFG_UUID = "0000a5a1-1234-5678-89ab-cdef12345678"
STA_UUID = "0000a5a2-1234-5678-89ab-cdef12345678"

# 名字兜底前缀（大小写不敏感，前缀匹配）
NAME_HINTS = ("stove", "tempcontrol", "tempdetect", "camera-temp")

PLACEHOLDER_NAME = "(未广播名称)"


def norm_uuid(value: object) -> str:
    """统一 UUID 文本：小写、去空格、去 0x 前缀。"""
    if not value:
        return ""
    text = str(value).strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    return text


def has_our_service(uuids: Optional[Iterable[object]]) -> bool:
    """广播是否声明了我方服务 UUID。

    只比较前 8 个字符（``0000a5a0``），兼容部分平台把 128 位 UUID 折成
    16 位短形式的返回结果。
    """
    if not uuids:
        return False
    target = norm_uuid(SVC_UUID)[:8]
    for u in uuids:
        n = norm_uuid(u)
        if n == norm_uuid(SVC_UUID) or n.startswith(target):
            return True
    return False


def has_our_name(name: Optional[str]) -> bool:
    n = (name or "").strip().lower()
    if not n:
        return False
    return any(n.startswith(h) for h in NAME_HINTS)


def classify(name: Optional[str], service_uuids: Optional[Iterable[object]]) -> str:
    """返回匹配依据："service" / "name" / ""（非我方设备）。"""
    if has_our_service(service_uuids):
        return "service"
    if has_our_name(name):
        return "name"
    return ""


def build_entry(name: Optional[str], address: str, rssi: int,
                service_uuids: Optional[Iterable[object]]) -> Optional[dict]:
    """把一条广播转成列表项；非我方设备返回 None。"""
    matched = classify(name, service_uuids)
    if not matched:
        return None
    clean = (name or "").strip()
    return {
        "name": clean or PLACEHOLDER_NAME,
        "address": address or "",
        "rssi": int(rssi or 0),
        "matched": matched,
    }


def merge_entry(prev: Optional[dict], entry: dict) -> dict:
    """同地址重复广播时合并：名字取第一个非占位的，RSSI 取绝对值小的（更近）。"""
    if not prev:
        return entry
    out = dict(prev)
    if entry.get("name") and entry["name"] != PLACEHOLDER_NAME:
        out["name"] = entry["name"]
    new_rssi = int(entry.get("rssi") or 0)
    old_rssi = int(prev.get("rssi") or 0)
    if new_rssi:
        out["rssi"] = new_rssi if not old_rssi else max(new_rssi, old_rssi)
    if entry.get("matched") == "service":
        out["matched"] = "service"
    return out


def sort_entries(items: Iterable[dict]) -> list:
    """服务匹配优先，其次按信号强度从强到弱。"""
    return sorted(items, key=lambda x: (0 if x.get("matched") == "service" else 1,
                                        -int(x.get("rssi") or 0)))
