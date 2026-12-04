#!/usr/bin/env python
"""现场探测温控模块真实的「小火」档位编码（T-10 / E-064）。

用途：当 0x0E(大火) ↔ 0x09(中火) 双向切换都生效、只有 0x01(小火) 无效时，
用 USB-TTL 直接连模块，逐值试 byte2，找出模块真正认的小火编码。

接线（**先断开 ESP32 的 TX**，否则两个发送端会打架）：
    USB-TTL TX  -> 模块 RX
    USB-TTL RX  -> 模块 TX   （可选，用于读模块上报的温度）
    GND         <-> GND      （必须共地）
    模块按自身规格独立供电；串口 9600 8N1，发送十六进制。

安全：这是真实燃气灶。先跑 --off 确认关火帧可用、随时能熄火，
      保持通风、人不要离开、不要长时间干烧。默认每个候选值都要回车确认。

推荐顺序：
    python probe_level.py COM3 --level 0x0E    # 阳性对照：应变大火
    python probe_level.py COM3 --off           # 确认能关火（应急手段）
    python probe_level.py COM3 --level 0x01    # 复现「小火无效」
    python probe_level.py COM3 --scan          # 逐值扫 0x00..0x0E

校验和：cks = (0xCC + 0x0A + level + left + right) & 0xFF
        调火帧 byte3/byte4 为 0，所以 cks = (0xD6 + level) & 0xFF
"""
from __future__ import annotations

import argparse
import sys
import time

try:
    import serial
except ImportError:
    sys.exit("缺少 pyserial，请先执行：pip install pyserial")

FRAME_LEN = 10


def build(level: int, left: int = 0x00, right: int = 0x00) -> bytes:
    """逐字节复刻 heater.c::build_and_send()，含帧头累加校验。"""
    f = bytearray([0xCC, 0x0A, level & 0xFF, left & 0xFF, right & 0xFF,
                   0x00, 0x00, 0x00, 0x00, 0x00])
    f[FRAME_LEN - 1] = sum(f[:FRAME_LEN - 1]) & 0xFF
    return bytes(f)


def hexs(b: bytes) -> str:
    return " ".join("%02X" % x for x in b)


def feedback(ser, wait: float) -> list[int]:
    """读模块上报的 9 字节状态帧，取出温度原值（byte7）。

    注意：byte2 恒 0x0E，不反映实际火力（T-6）；这里只用来确认模块还活着、
    以及观察温度趋势，**不能**据此判断某个档位是否生效。
    """
    time.sleep(wait)
    n = ser.in_waiting
    if not n:
        return []
    buf = bytearray(ser.read(n))
    temps = []
    for i in range(len(buf) - 8):
        if buf[i] == 0xBB and buf[i + 1] == 0x09 and \
                (sum(buf[i:i + 8]) & 0xFF) == buf[i + 8]:
            temps.append(buf[i + 7])
    return sorted(set(temps))


def send(ser, frame: bytes, label: str, wait: float) -> None:
    print("  TX  %s  %s" % (hexs(frame), label))
    ser.write(frame)
    ser.flush()
    temps = feedback(ser, wait)
    if temps:
        print("  RX  模块在线，温度原值 %s ℃（byte2 恒 0x0E，仅供参考）"
              % "/".join(str(t) for t in temps))
    else:
        print("  RX  未读到状态帧（若只接了 TX 线属正常）")


def main() -> int:
    ap = argparse.ArgumentParser(description="探测温控模块真实档位编码")
    ap.add_argument("port", help="串口号，如 COM3 / /dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=9600)
    ap.add_argument("--level", type=lambda x: int(x, 0),
                    help="只发一个 byte2 值，可用十六进制，如 0x02")
    ap.add_argument("--off", action="store_true",
                    help="发双灶关火帧 CC 0A 0E AA AA 00 00 00 00 38")
    ap.add_argument("--scan", action="store_true",
                    help="逐值扫描 0x00..0x0E")
    ap.add_argument("--gap", type=float, default=2.0,
                    help="每值之间等待秒数，默认 2.0")
    ap.add_argument("--yes", action="store_true",
                    help="跳过逐值回车确认（谨慎，仅确认过安全时使用）")
    args = ap.parse_args()

    if sum(bool(x) for x in (args.off, args.scan, args.level is not None)) != 1:
        ap.error("请在 --off / --level / --scan 中恰好选一个")

    print("串口 %s @ %d 8N1" % (args.port, args.baud))
    print("关火帧随时可用： python %s %s --off" % (sys.argv[0], args.port))
    print("危险提示：确认通风、人不要离开、随时能手动关气源。\n")

    with serial.Serial(args.port, args.baud, timeout=0.2) as ser:
        time.sleep(0.2)
        ser.reset_input_buffer()

        if args.off:
            send(ser, build(0x0E, 0xAA, 0xAA), "双灶关火", args.gap)
            return 0

        if args.level is not None:
            send(ser, build(args.level), "byte2=0x%02X" % args.level, args.gap)
            return 0

        print("扫描 0x00..0x0E；请肉眼观察火焰并把结果记下来：\n")
        for level in range(0x00, 0x0F):
            frame = build(level)
            tag = {0x01: "协议表的小火", 0x09: "中火（对照）",
                   0x0E: "大火（对照）"}.get(level, "候选值")
            if not args.yes:
                try:
                    input("  下一帧 byte2=0x%02X cks=0x%02X (%s) — 回车发送，Ctrl+C 中止： "
                          % (level, frame[9], tag))
                except KeyboardInterrupt:
                    print("\n已中止。收尾发关火帧：")
                    send(ser, build(0x0E, 0xAA, 0xAA), "双灶关火", args.gap)
                    return 1
            send(ser, frame, "byte2=0x%02X %s" % (level, tag), args.gap)
        print("\n扫描结束。请把「哪个 byte2 让火变小」的结果记录下来。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
