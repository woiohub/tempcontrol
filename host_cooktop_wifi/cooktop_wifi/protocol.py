from __future__ import annotations

import struct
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

    # 遥测
    TEMP_C = 0x10          # 补偿后的真实摄氏度（i16）；设备侧已完成 255 回绕补偿（E-065）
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
    # 0x1B / 0x1E 保留：设备侧不再持有阈值/断链策略
    WIFI_SSID = 0x1C
    IP_ADDR = 0x1D
    UART_ERR = 0x1F
    HOST_UNIX = 0x20
    TEMP_VALID = 0x21      # 0/1：本帧温度是否有效（只表有效性，不参与换算）
    # 0x22 保留：原 TEMP_SRC（温度来源）号段，已随补偿下沉到设备而废弃（E-065）

    # 配置
    CFG_WIFI_SSID = 0x30
    CFG_WIFI_PASS = 0x31
    CFG_HOST_IP = 0x32
    CFG_CTRL_PORT = 0x33
    CFG_VIDEO_PORT = 0x34
    CFG_FPS = 0x35
    CFG_JPEG_Q = 0x37
    # 0x36 / 0x38 / 0x39 / 0x3A / 0x3C 保留
    # （原阈值 / 断链关火 / 温度标定增益 / 温度标定偏移 / 默认档位；
    #   温度换算已下沉到设备，标定项不再由上位机持有，E-065）
    CFG_UART_BAUD = 0x3B


class Cmd(IntEnum):
    """设备侧只实现「转发类」指令；0x03/0x04 号段保留不实现。"""
    SET_LEVEL = 0x01
    FLAME_OFF = 0x02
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

# 档位只有这三个合法值：模块自己的编码，不是 0/1/2
LEVEL_LOW, LEVEL_MID, LEVEL_HIGH = 0x01, 0x09, 0x0E
LEVEL_OFF = 0x00
LEVEL_NAMES = {LEVEL_OFF: "关火", LEVEL_LOW: "小火", LEVEL_MID: "中火", LEVEL_HIGH: "大火"}
NAME_TO_LEVEL = {"关火": LEVEL_OFF, "小火": LEVEL_LOW, "中火": LEVEL_MID, "大火": LEVEL_HIGH}

# 灶位（关火时用）
SIDE_LEFT, SIDE_RIGHT, SIDE_BOTH = 1, 2, 3

# 能力位（与固件 app_config.h 的 APP_CAP_* 对齐）
CAP_VIDEO = 0x0001
CAP_TEMP = 0x0002
CAP_FLAME = 0x0004
CAP_BLE = 0x0008
CAP_SNIFF = 0x0010


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE，与固件 proto_crc16 逐位一致。

    自检向量：crc16(b"123456789") == 0x29B1。
    """
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


# ------------------------------------------------------------------ TLV 编码
def _tlv(tag: int, ttype: int, value: bytes) -> bytes:
    if len(value) > 255:
        raise ValueError("TLV 长度超限")
    return bytes((tag & 0xFF, int(ttype), len(value))) + value


def tu8(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.U8, struct.pack("<B", int(v) & 0xFF))


def ti16(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.I16, struct.pack("<h", int(v)))


def tu16(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.U16, struct.pack("<H", int(v) & 0xFFFF))


def tu32(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.U32, struct.pack("<I", int(v) & 0xFFFFFFFF))


def tu64(tag: int, v: int) -> bytes:
    return _tlv(tag, TLVType.U64, struct.pack("<Q", int(v) & 0xFFFFFFFFFFFFFFFF))


def tf32(tag: int, v: float) -> bytes:
    return _tlv(tag, TLVType.F32, struct.pack("<f", float(v)))


def tstr(tag: int, v: str) -> bytes:
    return _tlv(tag, TLVType.STR, str(v).encode("utf-8")[:255])


def parse_tlv(payload: bytes) -> Dict[int, Any]:
    """TLV 字节流 → {tag: value}。坏块直接停下，不抛异常（网络上来什么都要能活）。"""
    out: Dict[int, Any] = {}
    pos, n = 0, len(payload)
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


# ------------------------------------------------------------------ 报文
def build(msg_type: int, seq: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("载荷超长")
    head = struct.pack("<HBBIH", MAGIC, VERSION, int(msg_type), seq & 0xFFFFFFFF, len(payload))
    return head + struct.pack("<H", crc16(head)) + payload


def parse_header(buf: bytes) -> Tuple[int, int, int]:
    """返回 (type, seq, payload_len)；任何不合法都抛 ValueError（调用方断开重连）。"""
    if len(buf) < HDR_LEN:
        raise ValueError("包头不完整")
    magic, ver, mtype, seq, plen, crc = _HDR.unpack_from(buf, 0)
    if magic != MAGIC:
        raise ValueError("magic 不匹配")
    if ver != VERSION:
        raise ValueError("协议版本不支持: %d" % ver)
    if crc16(buf[:10]) != crc:
        raise ValueError("包头 CRC 错误")
    if plen > MAX_PAYLOAD:
        raise ValueError("载荷长度非法")
    return mtype, seq, plen


def role_from_caps(caps: int) -> str:
    """按能力位认设备身份：温控节点声明 CAP_TEMP，摄像头节点声明 CAP_VIDEO。"""
    if caps & CAP_TEMP:
        return "heater"
    if caps & CAP_VIDEO:
        return "cam"
    return "unknown"


def fw_str(fields: Dict[int, Any]) -> str:
    return "{}.{}.{}".format(
        int(fields.get(Tag.FW_MAJOR, 0)),
        int(fields.get(Tag.FW_MINOR, 0)),
        int(fields.get(Tag.FW_PATCH, 0)),
    )
