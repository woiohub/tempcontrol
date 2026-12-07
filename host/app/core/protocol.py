"""上下位机应用层协议（严格对应 firmware/components/proto/proto.c）。

包头 12 字节小端：

    off  size  field
    0    2     magic = 0xA55A
    2    1     version = 1
    3    1     type
    4    4     seq
    8    2     payload_len
    10   2     header_crc16 (CRC-16/CCITT-FALSE, 覆盖 0..9)

载荷为 TLV 序列：tag(1) | type(1) | len(1) | value(len)
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Dict, Tuple

MAGIC = 0xA55A
VERSION = 1
HDR_LEN = 12
MAX_PAYLOAD = 512
_HDR = struct.Struct("<HBBIHH")


class MsgType(IntEnum):
    HELLO = 0x01
    HELLO_ACK = 0x02
    TELEMETRY = 0x10
    COMMAND = 0x20
    COMMAND_ACK = 0x21
    GET_CONFIG = 0x30
    SET_CONFIG = 0x31
    CONFIG_SNAPSHOT = 0x32
    PING = 0x40
    PONG = 0x41
    EVENT = 0x50
    LOG = 0x60
    TIME_SYNC = 0x70
    TIME_SYNC_ACK = 0x71


class TLVType(IntEnum):
    U8 = 0x01
    I16 = 0x02
    U16 = 0x03
    I32 = 0x04
    U32 = 0x05
    U64 = 0x06
    F32 = 0x07
    STR = 0x08
    BYTES = 0x09


class Tag(IntEnum):
    # 握手 / 通用
    PROTO_VER = 0x01
    FW_MAJOR = 0x02
    FW_MINOR = 0x03
    FW_PATCH = 0x04
    CAPS = 0x05
    DEV_ID = 0x06
    CMD = 0x08
    RESULT = 0x09
    MSG = 0x0A
    EVENT = 0x0B
    LEVEL_LOG = 0x0C
    MODULE = 0x0D

    # 遥测：温度只发一个字段，值已由设备补偿（E-065）
    TEMP_C = 0x10
    # 0x11 保留：原「旧固件换算值 TEMP_C」号段，不再回收
    FLAME = 0x12
    LEVEL = 0x13
    FPS_ACTUAL = 0x14
    RSSI = 0x15
    DROP_COUNT = 0x16
    SEND_ERR = 0x17
    UPTIME_MS = 0x18
    BOOT_MS = 0x19
    UNIX_MS = 0x1A
    # 0x1B / 0x1E 保留（原「阈值」「断链关火」）：设备侧不再持有安全策略
    WIFI_SSID = 0x1C
    IP_ADDR = 0x1D
    UART_ERR = 0x1F
    HOST_UNIX = 0x20
    TEMP_VALID = 0x21      # 0/1：本帧温度是否有效（不做换算，仅有效性）
    # 0x22 保留：原 TEMP_SRC（温度来源）号段，随补偿下沉到设备而废弃

    # 配置
    CFG_WIFI_SSID = 0x30
    CFG_WIFI_PASS = 0x31
    CFG_HOST_IP = 0x32
    CFG_CTRL_PORT = 0x33
    CFG_VIDEO_PORT = 0x34
    CFG_FPS = 0x35
    # 0x36 / 0x38 / 0x39 / 0x3A / 0x3C 保留
    # （原阈值 / 断链关火 / 温度标定增益 / 温度标定偏移 / 默认档位；
    #   温度换算已下沉到设备，标定项不再由上位机持有，E-065）
    CFG_JPEG_Q = 0x37
    CFG_UART_BAUD = 0x3B


class Cmd(IntEnum):
    """设备侧只实现「转发类」指令；0x03/0x04 号段保留不实现。"""
    SET_LEVEL = 0x01        # 唯一调火入口
    FLAME_OFF = 0x02        # 转发关火帧
    SET_STREAM = 0x05
    SNIFF_START = 0x06
    SNIFF_STOP = 0x07
    SAVE_CONFIG = 0x08
    REBOOT = 0x09


class Res(IntEnum):
    OK = 0
    INVALID_PARAM = 1
    UART_TIMEOUT = 2
    UART_CRC = 3
    NVS = 4
    BUSY = 5
    UNSUPPORTED = 6
    NOT_READY = 7


RES_TEXT = {
    Res.OK: "成功",
    Res.INVALID_PARAM: "参数非法",
    Res.UART_TIMEOUT: "串口无应答",
    Res.UART_CRC: "串口校验失败",
    Res.NVS: "存储失败",
    Res.BUSY: "设备忙",
    Res.UNSUPPORTED: "不支持",
    Res.NOT_READY: "设备未就绪",
}

LEVEL_LOW, LEVEL_MID, LEVEL_HIGH = 0x01, 0x09, 0x0E
LEVEL_NAMES = {0x00: "关火", LEVEL_LOW: "小火", LEVEL_MID: "中火", LEVEL_HIGH: "大火"}
LEVEL_ORDER = [LEVEL_HIGH, LEVEL_MID, LEVEL_LOW]


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE，与固件 proto_crc16 一致。"""
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


# ---------------------------------------------------------------- TLV 编码
def _tlv(tag: int, ttype: int, value: bytes) -> bytes:
    if len(value) > 255:
        raise ValueError("TLV 长度超限")
    return bytes((tag & 0xFF, int(ttype), len(value))) + value


def tu8(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.U8, struct.pack("<B", v))


def ti16(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.I16, struct.pack("<h", v))


def tu16(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.U16, struct.pack("<H", v))


def tu32(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.U32, struct.pack("<I", v))


def tu64(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.U64, struct.pack("<Q", v))


def tf32(tag: int, v: float) -> bytes:
    return _tlv(tag, TLVType.F32, struct.pack("<f", float(v)))


def tstr(tag: int, v: str) -> bytes:
    return _tlv(tag, TLVType.STR, v.encode("utf-8")[:255])


def parse_tlv(payload: bytes) -> Dict[int, Any]:
    out: Dict[int, Any] = {}
    pos = 0
    n = len(payload)
    while pos + 3 <= n:
        tag, ttype, ln = payload[pos], payload[pos + 1], payload[pos + 2]
        pos += 3
        if pos + ln > n:
            break
        raw = payload[pos:pos + ln]
        pos += ln
        try:
            if ttype == TLVType.U8 and ln == 1:
                out[tag] = raw[0]
            elif ttype == TLVType.I16 and ln == 2:
                out[tag] = struct.unpack("<h", raw)[0]
            elif ttype == TLVType.U16 and ln == 2:
                out[tag] = struct.unpack("<H", raw)[0]
            elif ttype == TLVType.I32 and ln == 4:
                out[tag] = struct.unpack("<i", raw)[0]
            elif ttype == TLVType.U32 and ln == 4:
                out[tag] = struct.unpack("<I", raw)[0]
            elif ttype == TLVType.U64 and ln == 8:
                out[tag] = struct.unpack("<Q", raw)[0]
            elif ttype == TLVType.F32 and ln == 4:
                out[tag] = struct.unpack("<f", raw)[0]
            elif ttype == TLVType.STR:
                out[tag] = raw.decode("utf-8", "replace")
            else:
                out[tag] = raw
        except struct.error:
            continue
    return out


# ---------------------------------------------------------------- 报文
def build(msg_type: int, seq: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("载荷超长")
    head = struct.pack("<HBBIH", MAGIC, VERSION, int(msg_type), seq & 0xFFFFFFFF, len(payload))
    hdr = head + struct.pack("<H", crc16(head))
    return hdr + payload


def parse_header(buf: bytes) -> Tuple[int, int, int]:
    """返回 (type, seq, payload_len)；校验失败抛 ValueError。"""
    if len(buf) < HDR_LEN:
        raise ValueError("包头不完整")
    magic, ver, mtype, seq, plen, crc = _HDR.unpack_from(buf, 0)
    if magic != MAGIC:
        raise ValueError("magic 不匹配")
    if ver != VERSION:
        raise ValueError(f"协议版本不支持: {ver}")
    if crc16(buf[:10]) != crc:
        raise ValueError("包头 CRC 错误")
    if plen > MAX_PAYLOAD:
        raise ValueError("载荷长度非法")
    return mtype, seq, plen


# ---------------------------------------------------------------- 视频帧
VIDEO_MAGIC = 0xC0DE
VIDEO_VERSION = 1
VIDEO_HDR_LEN = 24
_VIDEO_HDR = struct.Struct("<HBBIIIIHH")

FLAG_UNIX_VALID = 1 << 0
FLAG_HW_JPEG = 1 << 1


@dataclass
class VideoFrame:
    seq: int
    boot_ms: int
    unix_ms: int          # 已还原为完整 64 位毫秒时间戳（0 表示设备未校时）
    flags: int
    payload: bytes

    @property
    def hw_jpeg(self) -> bool:
        return bool(self.flags & FLAG_HW_JPEG)

    @property
    def size(self) -> int:
        return len(self.payload)


def unwrap_u32_ms(value: int, ref_ms: int) -> int:
    """把 32 位毫秒时间戳还原到 ref_ms 附近的 64 位值。"""
    if value == 0:
        return 0
    base = ref_ms - (ref_ms & 0xFFFFFFFF)
    cand = base + value
    if cand - ref_ms > 0x7FFFFFFF:
        cand -= 0x100000000
    elif ref_ms - cand > 0x7FFFFFFF:
        cand += 0x100000000
    return cand


def parse_video_header(buf: bytes, ref_ms: int) -> Tuple[int, VideoFrame]:
    """解析视频帧头，返回 (载荷长度, 帧信息)；非法返回 (-1, None)。"""
    if len(buf) < VIDEO_HDR_LEN:
        raise ValueError("视频头不完整")
    magic, ver, flags, seq, boot_ms, unix_ms, plen, crc, _rsv = _VIDEO_HDR.unpack_from(buf, 0)
    if magic != VIDEO_MAGIC:
        raise ValueError("视频 magic 不匹配")
    if ver != VIDEO_VERSION:
        raise ValueError(f"视频版本不支持: {ver}")
    if crc16(buf[:20]) != crc:
        raise ValueError("视频头 CRC 错误")
    frame = VideoFrame(
        seq=seq,
        boot_ms=boot_ms,
        unix_ms=unwrap_u32_ms(unix_ms, ref_ms) if flags & FLAG_UNIX_VALID else 0,
        flags=flags,
        payload=b"",
    )
    return plen, frame
