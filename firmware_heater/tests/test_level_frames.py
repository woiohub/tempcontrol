"""温控节点下行 0xCC 帧逐档自检（E-064）。

背景：现场反馈「小火调不下来，大火/中火/关火都正常」。
本测试用可执行的证据回答「下位机是否存在小火特异问题」：

1. 从 heater.h / proto.h / ctrl_srv.c 直接读常量与分支，确认 0x01 不是特殊值；
2. 复刻 heater.c 的 build_and_send() + calc_checksum()，把四条指令路径
   实际写进 UART 的 10 字节全部算出来并逐字节比对；
3. 扫描工程内所有 markdown 里的 `TX #n CC 0A …` 帧示例与
   SensorMaterial/温控协议.md 的字段表，防止「文档写 A、代码做 B」。

不编译固件、不依赖 ESP-IDF，纯静态 + Python 复刻即可跑。
"""
from __future__ import annotations

import os
import re
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FW = os.path.join(ROOT, "firmware_heater")


def read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


HEATER_C = read("firmware_heater/components/heater/heater.c")
HEATER_H = read("firmware_heater/components/heater/include/heater.h")
CTRL_C = read("firmware_heater/components/ctrl_srv/ctrl_srv.c")
PROTO_H = read("firmware_heater/components/proto/include/proto.h")
PROTO_DOC = read("SensorMaterial/温控协议.md")


def build_frame(level: int, left_off: bool = False, right_off: bool = False,
                skip_header: bool = False) -> list[int]:
    """逐行复刻 heater.c: build_and_send() + calc_checksum()。"""
    f = [0x00] * 10
    f[0] = 0xCC
    f[1] = 0x0A
    f[2] = level & 0xFF
    f[3] = 0xAA if left_off else 0x00
    f[4] = 0xAA if right_off else 0x00
    # calc_checksum: sum(start .. p[len-1)-1)，len=10 ⇒ 覆盖 f[0..8]
    f[9] = sum(f[(1 if skip_header else 0):9]) & 0xFF
    return f


def as_hex(f: list[int]) -> str:
    return " ".join("%02X" % b for b in f)


class TestProtocolConstants(unittest.TestCase):
    def test_level_codes_match_sensor_material(self):
        """三档编码必须与现场协议表一致，0x01 不能是「顺手写的值」。"""
        for name, val in (("LOW", 0x01), ("MID", 0x09), ("HIGH", 0x0E)):
            m = re.search(r"#define\s+HEATER_LEVEL_%s\s+(0x[0-9A-Fa-f]+|\d+)" % name,
                          HEATER_H)
            self.assertIsNotNone(m, "heater.h 缺少 HEATER_LEVEL_%s" % name)
            self.assertEqual(int(m.group(1), 0), val)
        self.assertIn("0x01小火，0x09中火，0x0E大火", PROTO_DOC)
        self.assertIn("byte2  火力档位", PROTO_DOC)
        self.assertIn("byte9  checksum", PROTO_DOC)

    def test_validator_accepts_all_three_levels(self):
        """heater_level_valid() 对三档一视同仁，没有 0x01 的例外。"""
        m = re.search(r"bool\s+heater_level_valid\s*\(uint8_t\s+level\)\s*\{(.*?)\}",
                      HEATER_C, re.S)
        self.assertIsNotNone(m)
        body = m.group(1)
        for name in ("HEATER_LEVEL_LOW", "HEATER_LEVEL_MID", "HEATER_LEVEL_HIGH"):
            self.assertIn(name, body)
        self.assertNotIn("level >", body)
        self.assertNotIn("level <", body)

    def test_set_level_is_pure_forward(self):
        """CMD_SET_LEVEL 只做取值校验 + 原样转发，设备不挑档、不改值。"""
        start = CTRL_C.index("case CMD_SET_LEVEL:")
        end = CTRL_C.index("case CMD_FLAME_OFF:", start)
        body = CTRL_C[start:end]
        self.assertIn("tlv_find_u8(p, len, TAG_LEVEL, &level)", body)
        self.assertIn("heater_set_level(level)", body)
        # 去掉注释与字符串字面量后再查：ACK 文案里会正常出现 "0x01/0x09/0x0E"
        code = re.sub(r"/\*.*?\*/", " ", body, flags=re.S)
        code = re.sub(r'"(?:\\.|[^"\\])*"', '""', code)
        self.assertNotRegex(code, r"\blevel\s*(==|!=|>=|<=|>|<)\s*0x",
                            "分支里不该出现某个具体档位值")
        self.assertNotIn("CMD_FLAME_OFF", code)
        m2 = re.search(r"CMD_SET_LEVEL\s*=\s*(0x[0-9A-Fa-f]+|\d+)", PROTO_H)
        self.assertIsNotNone(m2)
        self.assertEqual(int(m2.group(1), 0), 0x01)

    def test_no_level_specific_branch_anywhere(self):
        """全工程不该有「档位等于某个值就走另一条路」的判断。"""
        for path, text in (("heater.c", HEATER_C), ("ctrl_srv.c", CTRL_C)):
            bad = [line.strip() for line in text.splitlines()
                   if re.search(r"\blevel\s*(==|!=|>=|<=|>|<)\s*0x(01|09|0E)", line)]
            self.assertEqual(bad, [], "%s 存在档位特异分支：%s" % (path, bad))


class TestDownlinkFrames(unittest.TestCase):
    """四条现场指令路径实际写进 UART 的 10 字节。"""

    EXPECTED = {
        "小火 SET_LEVEL 0x01": ([0x01, False, False],
                              "CC 0A 01 00 00 00 00 00 00 D7"),
        "中火 SET_LEVEL 0x09": ([0x09, False, False],
                              "CC 0A 09 00 00 00 00 00 00 DF"),
        "大火 SET_LEVEL 0x0E": ([0x0E, False, False],
                              "CC 0A 0E 00 00 00 00 00 00 E4"),
        "关火 FLAME_OFF 双灶": ([0x0E, True, True],
                              "CC 0A 0E AA AA 00 00 00 00 38"),
    }

    def test_all_frames(self):
        for name, (args, want) in self.EXPECTED.items():
            with self.subTest(name=name):
                got = as_hex(build_frame(*args))
                self.assertEqual(got, want)

    def test_frames_differ_only_in_level_and_checksum(self):
        """这是「下位机没有小火特异 bug」的核心证据：结构完全一致。"""
        frames = [build_frame(lv) for lv in (0x01, 0x09, 0x0E)]
        for f in frames:
            self.assertEqual(len(f), 10)
            self.assertEqual(f[0:2], [0xCC, 0x0A])
            self.assertEqual(f[3:9], [0x00] * 6)
            self.assertEqual(f[9], (sum(f[:9]) & 0xFF))
        # 只有 byte2 与随之变化的 checksum 不同
        diffs = {i for i in range(10) if len({f[i] for f in frames}) > 1}
        self.assertEqual(diffs, {2, 9})

    def test_checksum_algorithm_matches_real_rx_captures(self):
        """用真机抓包反证求和算法：Σ[0..len-2] & 0xFF，含帧头。"""
        for frame in ("BB 09 0E 00 00 00 00 1B ED",
                      "BB 09 0E 00 00 00 00 4C 1E",
                      "BB 09 0E 00 00 00 00 BE 90",
                      "BB 09 0E 00 00 00 00 FA CC"):
            b = [int(x, 16) for x in frame.split()]
            self.assertEqual(sum(b[:8]) & 0xFF, b[8], frame)

    def test_flame_off_does_not_validate_level(self):
        """关火走另一条分支，档位原样写入，不经过 heater_level_valid()。"""
        m = re.search(r"case\s+CMD_FLAME_OFF\s*:\s*\{(.*?)\n\s*\}", CTRL_C, re.S)
        self.assertIsNotNone(m)
        self.assertIn("heater_flame_off(side, level)", m.group(1))
        self.assertNotIn("heater_level_valid", m.group(1))


class TestDocFrameExamples(unittest.TestCase):
    """文档里的整帧示例必须和设备实际发出的字节一致（E-064 的直接起因）。"""

    FRAME_RE = re.compile(
        r"\bCC\s+0A\s+([0-9A-F]{2})\s+((?:[0-9A-F]{2}\s+){6})([0-9A-F]{2})\b")

    def collect(self):
        out = []
        for base, _dirs, files in os.walk(ROOT):
            if ".git" in base or "__pycache__" in base:
                continue
            for fn in files:
                if not fn.endswith(".md"):
                    continue
                p = os.path.join(base, fn)
                with open(p, encoding="utf-8", errors="ignore") as fh:
                    txt = fh.read()
                for m in self.FRAME_RE.finditer(txt):
                    level = int(m.group(1), 16)
                    mid = [int(x, 16) for x in m.group(2).split()]
                    cks = int(m.group(3), 16)
                    out.append((os.path.relpath(p, ROOT), level, mid, cks))
        return out

    def test_examples_are_not_empty(self):
        self.assertGreaterEqual(len(self.collect()), 3)

    def test_every_example_has_correct_checksum(self):
        for rel, level, mid, cks in self.collect():
            with self.subTest(doc=rel, level=level):
                f = [0xCC, 0x0A, level] + mid + [cks]
                self.assertEqual(len(f), 10, "%s 的示例帧不是 10 字节" % rel)
                want = sum(f[:9]) & 0xFF
                self.assertEqual(cks, want,
                                 "%s 的示例帧校验和应为 0x%02X，实际写成 0x%02X"
                                 % (rel, want, cks))

    def test_small_fire_example_matches_code_output(self):
        hits = [x for x in self.collect() if x[1] == 0x01 and x[2][:2] == [0, 0]]
        self.assertTrue(hits, "文档里应有小火示例帧")
        want = build_frame(0x01)
        for rel, _lv, mid, cks in hits:
            with self.subTest(doc=rel):
                got = [0xCC, 0x0A, 0x01] + mid + [cks]
                self.assertEqual(got, want,
                                 "%s 的小火示例与固件实际帧不一致" % rel)


if __name__ == "__main__":
    unittest.main(verbosity=2)
