"""BLE 广播识别规则单测（不依赖 Qt / bleak / 真实蓝牙硬件）。

回归背景（E-019）：旧实现用 ``BLEDevice.name`` 判空来收容设备，
Windows 上未配对设备该字段恒为空，于是列表被周围所有无名 BLE 设备占满，
用户看到一排「(未命名) 0 dBm」，真正带名字的灶台设备反而淹没在里面。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.ble_filter import (  # noqa: E402
    PLACEHOLDER_NAME,
    SVC_UUID,
    build_entry,
    classify,
    has_our_name,
    has_our_service,
    merge_entry,
    norm_uuid,
    sort_entries,
)

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILED.append(name)


def test_uuid_normalize():
    check("大写入参可识别", has_our_service([SVC_UUID.upper()]))
    check("0x 前缀可识别", has_our_service(["0x" + SVC_UUID]))
    check("带空格可识别", has_our_service([f" {SVC_UUID} "]))
    check("其它服务不误判", not has_our_service(["0000180d-0000-1000-8000-00805f9b34fb"]))
    check("空列表不炸", not has_our_service([]) and not has_our_service(None))
    check("norm 去前缀", norm_uuid("0XABC") == "abc")


def test_name_hint():
    check("camera-tempdetect 命中", has_our_name("camera-tempdetect-3E91"))
    check("stove 命中", has_our_name("stove-1A2B"))
    check("大小写不敏感", has_our_name("STOVE-1A2B"))
    check("任意蓝牙设备不命中", not has_our_name("Mi Smart Band 7"))
    check("空名不命中", not has_our_name("") and not has_our_name(None))
    check("中间包含不算（必须前缀）", not has_our_name("my-stove"))


def test_classify():
    check("服务优先", classify("whatever", [SVC_UUID]) == "service")
    check("服务优先于名字", classify("stove-1", [SVC_UUID]) == "service")
    check("仅名字", classify("stove-1", []) == "name")
    check("都不是", classify("", []) == "")


def test_build_entry_rejects_noise():
    # 这正是截图里的场景：无名 + 无我方服务 → 必须丢弃
    e = build_entry("", "27:56:44:EA:98:AE", 0, [])
    check("无名无服务被丢弃", e is None, repr(e))
    e = build_entry(None, "3E:0E:91:B4:DA:C3", -70, ["0000180f-0000-1000-8000-00805f9b34fb"])
    check("无关外设被丢弃", e is None, repr(e))
    e = build_entry("Mi Band", "AA:BB:CC:DD:EE:FF", -60, [])
    check("无关带名设备被丢弃", e is None, repr(e))


def test_build_entry_accepts_ours():
    e = build_entry("", "3E:0E:91:B4:DA:C3", -55, [SVC_UUID])
    check("有服务无名字可识别", e is not None and e["matched"] == "service", repr(e))
    check("占位名", e["name"] == PLACEHOLDER_NAME, repr(e))
    check("RSSI 保留", e["rssi"] == -55, repr(e))

    e = build_entry("camera-tempdetect-3E91", "11:22:33:44:55:66", -72, [])
    check("旧固件靠名字识别", e is not None and e["matched"] == "name", repr(e))
    check("名字保留", e["name"] == "camera-tempdetect-3E91", repr(e))


def test_merge():
    a = build_entry("", "AA", -70, [SVC_UUID])
    b = build_entry("stove-1A2B", "AA", -62, [SVC_UUID])
    m = merge_entry(a, b)
    check("后来拿到名字要补上", m["name"] == "stove-1A2B", repr(m))
    check("RSSI 取更强", m["rssi"] == -62, repr(m))

    m2 = merge_entry(b, a)  # 后来的这条没有名字，不能把已有名字抹掉
    check("空名不覆盖已有名", m2["name"] == "stove-1A2B", repr(m2))
    check("RSSI 不被 0 覆盖", m2["rssi"] == -62, repr(m2))

    check("首次合并返回自身", merge_entry(None, b)["name"] == "stove-1A2B")


def test_sort():
    items = [
        {"name": "b", "address": "2", "rssi": -40, "matched": "name"},
        {"name": "a", "address": "1", "rssi": -80, "matched": "service"},
        {"name": "c", "address": "3", "rssi": -30, "matched": "name"},
    ]
    out = sort_entries(items)
    check("服务匹配排最前", out[0]["address"] == "1", repr(out))
    check("同组按信号降序", [x["address"] for x in out[1:]] == ["3", "2"], repr(out))


def main():
    for fn in (test_uuid_normalize, test_name_hint, test_classify,
               test_build_entry_rejects_noise, test_build_entry_accepts_ours,
               test_merge, test_sort):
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
