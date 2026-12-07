"""协议编解码自测：确保 Python 侧与固件 proto.c 的字节级一致性。

运行：cd host && python -m unittest discover -s tests -v
"""

import struct
import unittest

from app.core import protocol as P


class TestHeader(unittest.TestCase):
    def test_build_and_parse(self):
        payload = P.tu8(P.Tag.LEVEL, 0x0E) + P.ti16(P.Tag.TEMP_C, 250)
        pkt = P.build(P.MsgType.COMMAND, 7, payload)
        self.assertEqual(len(pkt), P.HDR_LEN + len(payload))
        mtype, seq, plen = P.parse_header(pkt[:P.HDR_LEN])
        self.assertEqual(mtype, P.MsgType.COMMAND)
        self.assertEqual(seq, 7)
        self.assertEqual(plen, len(payload))

    def test_bad_crc_rejected(self):
        pkt = bytearray(P.build(P.MsgType.PING, 1))
        pkt[3] ^= 0xFF
        with self.assertRaises(ValueError):
            P.parse_header(bytes(pkt[:P.HDR_LEN]))

    def test_crc16_reference(self):
        # CRC-16/CCITT-FALSE("123456789") = 0x29B1
        self.assertEqual(P.crc16(b"123456789"), 0x29B1)


class TestTLV(unittest.TestCase):
    def test_roundtrip_types(self):
        payload = (
            P.tu8(P.Tag.FLAME, 1)
            + P.tu16(P.Tag.CFG_FPS, 15)
            + P.ti16(P.Tag.TEMP_C, 260)       # 设备实际发的：i16，值可 >255（已补偿）
            + P.tu32(P.Tag.DROP_COUNT, 123456)
            + P.tu64(P.Tag.HOST_UNIX, 1790000000123)
            + P.tstr(P.Tag.WIFI_SSID, "灶台-A")
        )
        f = P.parse_tlv(payload)
        self.assertEqual(f[P.Tag.FLAME], 1)
        self.assertEqual(f[P.Tag.CFG_FPS], 15)
        self.assertEqual(f[P.Tag.TEMP_C], 260)
        self.assertEqual(f[P.Tag.DROP_COUNT], 123456)
        self.assertEqual(f[P.Tag.HOST_UNIX], 1790000000123)
        self.assertEqual(f[P.Tag.WIFI_SSID], "灶台-A")

    def test_f32_codec_still_works(self):
        # F32 编解码能力保留，只是温度不再用它（设备上送 i16 的 temp_c）
        f = P.parse_tlv(P.tf32(0x7F, 268.5))
        self.assertAlmostEqual(f[0x7F], 268.5, places=4)

    def test_truncated_payload_is_safe(self):
        payload = P.tstr(P.Tag.MSG, "hello")[:-2]
        self.assertEqual(P.parse_tlv(payload), {})


class TestVideoHeader(unittest.TestCase):
    def test_parse_and_unwrap(self):
        now_ms = 1790000000123
        h = struct.pack("<HBBIIIIHH", P.VIDEO_MAGIC, 1, P.FLAG_UNIX_VALID, 7,
                        1234, now_ms & 0xFFFFFFFF, 9999, 0, 0)
        h = h[:20] + struct.pack("<H", P.crc16(h[:20])) + b"\x00\x00"
        plen, frame = P.parse_video_header(h, now_ms + 40)
        self.assertEqual(plen, 9999)
        self.assertEqual(frame.seq, 7)
        self.assertEqual(frame.unix_ms, now_ms)

    def test_bad_magic(self):
        with self.assertRaises(ValueError):
            P.parse_video_header(b"\x00" * P.VIDEO_HDR_LEN, 0)


if __name__ == "__main__":
    unittest.main()
