"""独立蓝牙配网工具（不依赖、也不修改最小上位机 E:/other_dome/heater）。

用途：设备进入配网模式后，把新的上位机 IP 写进 GATT 配置特征。
只改 host（可选 ctrl），ssid / pass / ctrl 一律从设备**读回后原样带回**，
避免为了改 IP 把 WiFi 密码清掉。

典型现场流程（上位机换网段后）：
  1. 最小上位机在新 PC 上照常监听 8888（代码一行都不用改）；
  2. 设备连不上，30 s 后自动开配网（menuconfig 可改），板载 LED 以 3 Hz 闪烁；
     注意：若期间上位机重新启动并连上，设备会自动退出配网（E-062），
     此时不必再写配置；重新关掉上位机可再次进入配网；
  3. 本脚本连上蓝牙，写入新 host；设备立刻热更新连接目标并连上新上位机；
  4. 最小上位机的 reader.get_status()["connected"] 变 True。

UUID 从 ble_prov.c 的 BLE_UUID128_INIT 小端字节**自动反推**，不手抄整串
（手抄 128 位 UUID 出错会让 GATT 读写全失败，见 E-053 的排查教训）。

依赖：bleak（host/requirements.txt 已含，tempcontrol 环境为 3.1.0）

    python ble_provision.py --self-test                 # 离线自检
    python ble_provision.py --host 10.246.1.200         # 实际写入
    python ble_provision.py --host 10.246.1.200 --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import pathlib
import re
import sys

BLE_PROV_C = (pathlib.Path(__file__).resolve().parents[1]
              / "components" / "ble_prov" / "ble_prov.c")
NAME_PREFIX = "stove-heat"     # CONFIG_APP_DEVICE_NAME 默认值，可用 --name 覆盖


def derive_uuids(path: pathlib.Path = BLE_PROV_C):
    """从固件的 BLE_UUID128_INIT 字节反推 (svc, cfg, status) 三个标准 UUID。"""
    text = path.read_text(encoding="utf-8")
    blocks = re.findall(r"BLE_UUID128_INIT\((.*?)\)", text, re.S)
    if len(blocks) < 3:
        raise RuntimeError("ble_prov.c 里找不到 3 个 BLE_UUID128_INIT")
    out = []
    for block in blocks[:3]:
        bs = [int(x, 16) for x in re.findall(r"0x([0-9A-Fa-f]{2})", block)][:16]
        if len(bs) != 16:
            raise RuntimeError("UUID 字节不足 16 个：%r" % block)
        hx = "".join("%02x" % v for v in bs[::-1])   # 参数是小端，反序
        out.append("-".join((hx[0:8], hx[8:12], hx[12:16], hx[16:20], hx[20:32])))
    return tuple(out)


def parse_config(text: str) -> dict:
    cfg = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


def build_write_text(current: dict, host: str | None = None,
                     ctrl: int | None = None) -> str:
    """只覆盖 host / ctrl，其余字段从读回的配置原样带回。"""
    ssid = current.get("ssid", "")
    if not ssid:
        raise ValueError("设备读回的配置里没有 ssid，拒绝写入（会清空 WiFi）")
    new_host = host if host is not None else current.get("host", "")
    if not new_host:
        raise ValueError("host 不能为空")
    new_ctrl = ctrl if ctrl is not None else current.get("ctrl", "")
    lines = ["ssid=%s" % ssid,
             "pass=%s" % current.get("pass", ""),
             "host=%s" % new_host]
    if new_ctrl:
        lines.append("ctrl=%s" % new_ctrl)
    return "\n".join(lines) + "\n"


async def find_device(name_prefix: str, svc_uuid: str, timeout: float):
    """不过滤 service_uuids：WinRT 有时不上报 128 位 UUID（E-053）。"""
    from bleak import BleakScanner
    seen: dict = {}

    def on_detect(dev, adv):
        name = (getattr(adv, "local_name", None) or getattr(dev, "name", "") or "")
        if name and name.startswith(name_prefix):
            seen[dev.address] = (dev, name, getattr(adv, "rssi", 0))

    scanner = BleakScanner(detection_callback=on_detect, scanning_mode="active")
    await scanner.start()
    try:
        await asyncio.sleep(timeout)
    finally:
        await scanner.stop()
    if not seen:
        return None
    # 信号最强的那台
    return max(seen.values(), key=lambda x: x[2])


async def provision(host: str, ctrl: int | None, name_prefix: str,
                    timeout: float, dry_run: bool) -> int:
    svc_uuid, cfg_uuid, _sta_uuid = derive_uuids()
    print("UUID（由固件字节反推）：\n  service=%s\n  config =%s" % (svc_uuid, cfg_uuid))

    if dry_run:
        sample = {"ssid": "MyWiFi", "pass": "12345678", "host": "10.246.1.195",
                  "ctrl": "8888"}
        print("--dry-run：不连接设备，仅展示将写入的内容")
        print(build_write_text(sample, host, ctrl).rstrip())
        return 0

    from bleak import BleakClient

    found = await find_device(name_prefix, svc_uuid, timeout)
    if not found:
        print("未发现名为 %s-* 的设备。确认：① 设备已进入配网（心跳日志『配网 开』）"
              "② 蓝牙已开启 ③ 设备没被手机/其它上位机连着" % name_prefix)
        return 2
    dev, name, rssi = found
    print("发现 %s  %s  %s dBm" % (name, dev.address, rssi))

    async with BleakClient(dev.address, timeout=12.0) as client:
        # 服务复核：别把同名前缀的无关外设当成灶台设备
        have = set()
        for svc in client.services:
            have.add(str(getattr(svc, "uuid", "")).lower())
            for ch in getattr(svc, "characteristics", []):
                have.add(str(getattr(ch, "uuid", "")).lower())
        if cfg_uuid.lower() not in have:
            print("GATT 里找不到配置特征，拒绝写入（可能连到了别的设备）")
            return 3

        raw = await client.read_gatt_char(cfg_uuid)
        current = parse_config(raw.decode("utf-8", "replace"))
        print("当前配置：ssid=%s host=%s ctrl=%s"
              % (current.get("ssid"), current.get("host"), current.get("ctrl")))

        text = build_write_text(current, host, ctrl)
        if ("host=" + host) in raw.decode("utf-8", "replace") and ctrl is None:
            print("host 已经是 %s，无需写入" % host)
            return 0
        print("写入：\n" + text.rstrip())
        await client.write_gatt_char(cfg_uuid, text.encode("utf-8"), response=True)

        after = parse_config((await client.read_gatt_char(cfg_uuid))
                             .decode("utf-8", "replace"))
        print("回读：host=%s ctrl=%s" % (after.get("host"), after.get("ctrl")))
        if after.get("host") != host:
            print("回读不一致，写入可能失败")
            return 4
        print("完成。设备控制通道会立即改用新目标，无需重启；"
              "最小上位机侧不需要任何改动。")
    return 0


def self_test() -> int:
    svc, cfg, sta = derive_uuids()
    assert svc.startswith("0000a5a0-") and cfg.startswith("0000a5a1-") \
        and sta.startswith("0000a5a2-"), (svc, cfg, sta)
    assert svc[9:] == cfg[9:] == sta[9:], "三个 UUID 主体应一致"

    # 跨工程一致性：固件字节反推出的 UUID 必须与主上位机常量完全相同。
    # 用程序比对而不是肉眼看连续数字串（终端显示层会把长数字串显示成别的值，
    # 曾因此误判过一次「协议级 UUID 不一致」，见 E-053）。
    root = pathlib.Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "host"))
    try:
        from app.core.ble_filter import SVC_UUID, CFG_UUID  # noqa: PLC0415
    except Exception as exc:                              # noqa: BLE001
        print("  （跳过跨工程比对：%s）" % exc)
    else:
        assert svc == SVC_UUID, "固件服务 UUID 与主上位机不一致"
        assert cfg == CFG_UUID, "固件配置特征 UUID 与主上位机不一致"
    cur = {"ssid": "MyWiFi", "pass": "p@ss", "host": "10.0.0.1", "ctrl": "8888",
           "role": "heater", "fw": "0.3.0"}
    out = parse_config(build_write_text(cur, "10.0.0.9", None))
    assert out["ssid"] == "MyWiFi" and out["pass"] == "p@ss" \
        and out["ctrl"] == "8888" and out["host"] == "10.0.0.9", out
    assert parse_config(build_write_text(cur, "10.0.0.9", 8899))["ctrl"] == "8899"
    try:
        build_write_text({"pass": "x", "host": "1.2.3.4"}, "1.2.3.5", None)
    except ValueError:
        pass
    else:
        raise AssertionError("缺 ssid 时必须拒绝写入")
    print("self-test OK：UUID 反推一致；只改 host、ssid/pass/ctrl 原样保留；"
          "缺 ssid 会拒绝写入")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="温控节点蓝牙配网：只改上位机 IP")
    ap.add_argument("--host", help="新的上位机 IP（设备主动连接的目标）")
    ap.add_argument("--ctrl", type=int, help="可选：同时改控制端口")
    ap.add_argument("--name", default=NAME_PREFIX, help="设备广播名前缀")
    ap.add_argument("--timeout", type=float, default=8.0, help="扫描秒数")
    ap.add_argument("--dry-run", action="store_true", help="只展示将写入的文本")
    ap.add_argument("--self-test", action="store_true", help="离线自检")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if a.dry_run:
        return asyncio.run(provision(a.host or "10.246.1.200", a.ctrl,
                                     a.name, a.timeout, True))
    if not a.host:
        ap.error("实际写入必须给 --host（或用 --dry-run / --self-test）")
    return asyncio.run(provision(a.host, a.ctrl, a.name, a.timeout, False))


if __name__ == "__main__":
    sys.exit(main())
