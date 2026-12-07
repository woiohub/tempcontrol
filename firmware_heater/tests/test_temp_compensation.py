"""温控节点温度回绕补偿规格仿真（E-065）。

复刻 `firmware_heater/components/heater/heater.c::compensate_temp()` 的行为，
证明「温度超过 255℃ 时模块上报『真实温度-255』」能被设备侧还原成真实温度，
并顺带静态检查固件里已彻底移除 TEMP_RAW / TEMP_SRC。

不依赖 ESP-IDF，纯 Python 即可跑。
"""
from __future__ import annotations

import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FW = os.path.abspath(os.path.join(HERE, ".."))


def read(rel: str) -> str:
    with open(os.path.join(FW, rel), encoding="utf-8") as fh:
        return fh.read()


HEATER_C = read("components/heater/heater.c")
HEATER_H = read("components/heater/include/heater.h")
PROTO_H = read("components/proto/include/proto.h")
CTRL_C = read("components/ctrl_srv/ctrl_srv.c")
APP_STATE_H = read("components/app_state/include/app_state.h")
KCONFIG = read("main/Kconfig.projbuild")
SDKCONFIG = read("sdkconfig")
HOST_STATE = read(os.path.join("..", "host", "app", "core", "device_state.py"))
RECORDER = read(os.path.join("..", "host", "app", "core", "recorder.py"))


class Compensator:
    """与 heater.c 的补偿状态机逐行对齐（时间单位 us）。"""

    PREV = 240
    CUR = 30
    GAP_US = 5_000_000

    def __init__(self, step: int = 255) -> None:
        self.step = step
        self.wraps = 0
        self.prev = 0
        self.has_prev = False
        self.last_us = 0
        self.wrap_events: list[int] = []

    def feed(self, raw: int, now_us: int) -> int:
        if self.has_prev and now_us - self.last_us > self.GAP_US:
            self.wraps = 0
            self.has_prev = False
        self.last_us = now_us

        before = self.wraps
        if self.has_prev:
            if self.prev >= self.PREV and raw <= self.CUR:
                self.wraps += 1
            elif self.wraps > 0 and self.prev <= self.CUR and raw >= self.PREV:
                self.wraps -= 1
        self.prev = raw
        self.has_prev = True
        if self.wraps != before:
            self.wrap_events.append(self.wraps)
        return raw + self.wraps * self.step


def seq(comp: Compensator, values, start_us: int = 0, period_us: int = 127_000):
    return [comp.feed(v, start_us + i * period_us) for i, v in enumerate(values)]


class TestCompensation(unittest.TestCase):
    def test_no_wrap_in_range(self):
        """现场实测 27 / 76 / 190 / 250 / 253℃：量程内原样输出。"""
        c = Compensator()
        self.assertEqual(seq(c, [27, 76, 190, 250, 253]),
                         [27, 76, 190, 250, 253])
        self.assertEqual(c.wraps, 0)

    def test_wrap_returns_real_temperature(self):
        """250 → 253 → 255 → 0 → 1 → 5 应还原成 250…260℃。"""
        c = Compensator()
        self.assertEqual(seq(c, [250, 253, 255, 0, 1, 5]),
                         [250, 253, 255, 255, 256, 260])
        self.assertEqual(c.wraps, 1)
        self.assertEqual(c.wrap_events, [1])

    def test_multiple_wraps(self):
        c = Compensator()
        values = [250, 255, 0, 200, 255, 0, 10]
        self.assertEqual(seq(c, values),
                         [250, 255, 255, 455, 510, 510, 520])
        self.assertEqual(c.wrap_events, [1, 2])

    def test_reverse_wrap_on_cooling(self):
        """降温回落到 255 以内：反向递减补偿，不能继续报 500℃。"""
        c = Compensator()
        self.assertEqual(seq(c, [255, 0, 5, 251, 240, 200]),
                         [255, 255, 260, 251, 240, 200])
        self.assertEqual(c.wraps, 0)
        self.assertEqual(c.wrap_events, [1, 0])

    def test_long_gap_resets_offset(self):
        """停帧 5 s（灶台熄火冷却）后重新以 0 为基准。"""
        c = Compensator()
        seq(c, [255, 0, 5])
        self.assertEqual(c.feed(27, 10_000_000), 27)
        self.assertEqual(c.wraps, 0)

    def test_step_256_for_mod256_modules(self):
        c = Compensator(step=256)
        self.assertEqual(seq(c, [250, 255, 0, 1]), [250, 255, 256, 257])

    def test_normal_cooling_not_mistaken_for_wrap(self):
        c = Compensator()
        self.assertEqual(seq(c, [250, 200, 150, 90, 40]),
                         [250, 200, 150, 90, 40])
        self.assertEqual(c.wraps, 0)


class TestCSource(unittest.TestCase):
    def test_compensation_exists_in_firmware(self):
        for token in ("compensate_temp(", "s_temp_wraps",
                      "TEMP_WRAP_PREV_RAW", "TEMP_WRAP_CUR_RAW",
                      "CONFIG_APP_HEATER_TEMP_WRAP_STEP", "ntc_adc_to_c("):
            self.assertIn(token, HEATER_C, "heater.c 缺少 %s" % token)

    def test_kconfig_default_and_range(self):
        m = re.search(r"config\s+APP_HEATER_TEMP_WRAP_STEP(.*?)(?=\n\s*config\s|\n\s*endmenu)",
                      KCONFIG, re.S)
        self.assertIsNotNone(m)
        body = m.group(1)
        self.assertIn("default 255", body)
        self.assertIn("range 1 1000", body)
        self.assertIn("CONFIG_APP_HEATER_TEMP_WRAP_STEP=255", SDKCONFIG)

    def test_protocol_has_only_temp_c(self):
        self.assertIn("TAG_TEMP_C", PROTO_H)
        self.assertIn("= 0x10", PROTO_H)
        self.assertNotIn("TAG_TEMP_RAW", PROTO_H)
        self.assertNotIn("TAG_TEMP_SRC", PROTO_H)
        self.assertIn("tlv_put_i16(&w, TAG_TEMP_C, st.temp_c)", CTRL_C)
        self.assertNotIn("st.temp_raw", CTRL_C)
        self.assertIn("int16_t  temp_c;", APP_STATE_H)
        self.assertNotIn("temp_src", APP_STATE_H)
        self.assertNotIn("HEATER_TEMP_SRC", HEATER_H)

    def test_host_has_no_compensation(self):
        # 只看代码符号，注释/文档里说明"不再持有 temp_raw"是允许的
        patterns = (r"self\.temp_raw", r"self\.temp_src", r"self\.temp_capped",
                    r"temp_raw\s*:", r"temp_src\s*:", r"temp_capped\s*:",
                    r"def\s+_explain_temp", r"def\s+_raw_to_c",
                    r"def\s+ntc_raw_to_c", r"TEMP_BYTE_MAX\s*=")
        for pat in patterns:
            self.assertIsNone(re.search(pat, HOST_STATE),
                              "host/device_state.py 仍残留 %s" % pat)
        for pat in (r"row\.temp_raw", r"temp_raw\s*:", r"st\.temp_raw"):
            self.assertIsNone(re.search(pat, RECORDER),
                              "recorder.py 仍使用 %s" % pat)
        header = RECORDER.split("CSV_HEADER = [", 1)[1].split("]", 1)[0]
        for col in ("temp_raw", "temp_valid"):
            self.assertNotIn('"%s"' % col, header,
                             "CSV 不应再写 %s" % col)


if __name__ == "__main__":
    unittest.main(verbosity=2)
