"""档位下发回显确认 / 有界补发自检（E-066）。

现场证据有两份，都是**已发生的事实**，不是推测：

1. `firmware_heater/serialdata/data.md`：CH340 + 串口助手，15:38:56~15:39:11
   单帧、间隔约 5 s 下发大火/中火/小火/大火，模块 byte2 依次
   01→0E→09→01，采纳延迟约 250~300 ms。**证明模块接受 byte2=0x01**，
   撤销 T-10「模块不认小火编码」的假设。
2. `~/StoveVision/logs/app-20261205.log`：ESP32 + 上位机 UI，15:22~15:25
   帧字节完全相同，但连点间隔 0.5~2 s，出现连续两帧未被采纳、
   回显锁死 0x0E；上位机 1.6 s 回显判据又因期间有新下发而误报 8 条 WARN。

本测试做三件事：
- 解析 CH340 抓包，把「帧正确 / 间隔 5 s / 采纳延迟 / 模块认 0x01」变成断言；
- 静态核对 heater.c 的确认闭环（Kconfig 三项都被读取、补发在锁外、
  关火路径不参与、窗口可关闭）；
- 用 Python 复刻状态机仿真：一帧采纳、丢帧补发、超时停手、连点只保最后一档。

不编译固件、不接真机、不下发任何调火指令。
"""
from __future__ import annotations

import os
import re
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FW = os.path.join(ROOT, "firmware_heater")
CAPTURE = os.path.join(FW, "serialdata", "data.md")
HEATER_C = os.path.join(FW, "components", "heater", "heater.c")
KCONFIG = os.path.join(FW, "main", "Kconfig.projbuild")


def read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------- 抓包解析
LINE_RE = re.compile(r"\[(\d{2}):(\d{2}):(\d{2})\.(\d{3})\]\s*(接收←|发送→)\s*([0-9A-F ]+?)\s*$")


def stamp_ms(h: str, m: str, s: str, ms: str) -> int:
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(ms)


def parse_capture() -> list[tuple[int, str, list[int]]]:
    out = []
    for line in read(CAPTURE).splitlines():
        m = LINE_RE.match(line.strip())
        if not m:
            continue
        out.append((stamp_ms(*m.group(1, 2, 3, 4)), m.group(5),
                    [int(x, 16) for x in m.group(6).split()]))
    return out


class TestCh340Capture(unittest.TestCase):
    """CH340 成功通信的客观事实，任何后续改动都不能推翻。"""

    @classmethod
    def setUpClass(cls):
        cls.events = parse_capture()
        cls.sent = [(t, f) for t, d, f in cls.events if d == "发送→"]
        cls.recv = [(t, f) for t, d, f in cls.events if d == "接收←"]

    def test_capture_is_complete(self):
        self.assertEqual(len(self.sent), 4, "应有 4 条下行帧")
        self.assertGreater(len(self.recv), 100, "应持续收到模块上报帧")
        for _t, f in self.sent:
            self.assertEqual(len(f), 10)
            self.assertEqual(f[0:2], [0xCC, 0x0A])
            self.assertEqual(f[9], sum(f[:9]) & 0xFF, "下行校验和 = Σ[0..8]&0xFF")
        for _t, f in self.recv:
            self.assertEqual(len(f), 9)
            self.assertEqual(f[0:2], [0xBB, 0x09])
            self.assertEqual(f[8], sum(f[:8]) & 0xFF, "上行校验和 = Σ[0..7]&0xFF")

    def test_downlink_frames_match_firmware_output(self):
        """CH340 的四条帧与 heater.c::make_frame() 输出逐字节一致。"""
        want = [
            [0xCC, 0x0A, 0x0E, 0, 0, 0, 0, 0, 0, 0xE4],
            [0xCC, 0x0A, 0x09, 0, 0, 0, 0, 0, 0, 0xDF],
            [0xCC, 0x0A, 0x01, 0, 0, 0, 0, 0, 0, 0xD7],
            [0xCC, 0x0A, 0x0E, 0, 0, 0, 0, 0, 0, 0xE4],
        ]
        self.assertEqual([f for _t, f in self.sent], want)

    def test_send_interval_is_about_five_seconds(self):
        """CH340 每次只发一帧、间隔 5 s —— 这是与 ESP32 连点的核心差异。"""
        gaps = [b[0] - a[0] for a, b in zip(self.sent, self.sent[1:])]
        for gap in gaps:
            self.assertTrue(4800 <= gap <= 5200, "帧间隔应约 5 s，实测 %d ms" % gap)

    def test_module_accepts_small_fire_0x01(self):
        """T-10 结案：模块采纳命令后 byte2 会变成下发的档位。"""
        # 第 4 条（15:39:11.885 大火）之后抓包只到 15:39:11.936 就结束，
        # 观察窗口只有 51 ms，不够模块采纳（约 300 ms），不能拿来当判据。
        for t, f in self.sent[:3]:
            level = f[2]
            confirmed = [rt for rt, rf in self.recv if t < rt <= t + 600 and rf[2] == level]
            self.assertTrue(confirmed,
                            "下发 0x%02X 后 600 ms 内应看到 byte2 回显变成同值" % level)
            delay = confirmed[0] - t
            self.assertTrue(200 <= delay <= 500,
                            "模块采纳延迟应约 250~300 ms，0x%02X 实测 %d ms" % (level, delay))
        last_t = self.sent[3][0]
        tail = [rt for rt, _f in self.recv if rt > last_t]
        self.assertLess(len(tail), 3, "第 4 条下发后抓包已截断，不应据此判定采纳")

    def test_capture_confirms_all_three_levels_in_order(self):
        """四条下发的档位序列 0E→09→01→0E，前三条回显依次跟上。"""
        self.assertEqual([f[2] for _t, f in self.sent], [0x0E, 0x09, 0x01, 0x0E])

    def test_small_fire_echo_transition_09_to_01(self):
        """第 88 行发小火 → 第 91 行回显由 0x09 变 0x01，直接证伪『模块不认 0x01』。"""
        t_small = self.sent[2][0]
        before = [rf[2] for rt, rf in self.recv if t_small - 400 <= rt < t_small]
        after = [rf[2] for rt, rf in self.recv if t_small < rt <= t_small + 600]
        self.assertIn(0x09, before)
        self.assertIn(0x01, after)
        self.assertNotIn(0x01, before)


# ---------------------------------------------------------------- 静态规格
class TestAckSpec(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = read(HEATER_C)
        cls.kc = read(KCONFIG)

    def test_all_three_kconfig_items_exist_and_are_read(self):
        for name, default in (("APP_HEATER_LEVEL_ACK_WINDOW_MS", "900"),
                              ("APP_HEATER_LEVEL_ACK_GAP_MS", "200"),
                              ("APP_HEATER_LEVEL_ACK_RETRIES", "2")):
            with self.subTest(name=name):
                m = re.search(r"config\s+%s\b.*?default\s+(\d+)" % name, self.kc, re.S)
                self.assertIsNotNone(m, "Kconfig 缺少 %s" % name)
                self.assertEqual(m.group(1), default)
                self.assertIn("CONFIG_" + name, self.c, "%s 定义了却没被代码读取" % name)

    def test_window_can_be_disabled(self):
        self.assertIn("LEVEL_ACK_ON", self.c)
        self.assertIn("CONFIG_APP_HEATER_LEVEL_ACK_WINDOW_MS > 0", self.c)
        self.assertIn("range 0 5000", self.kc)

    def test_pending_is_reset_on_init(self):
        self.assertIn("memset(&s_level_pending, 0, sizeof(s_level_pending))", self.c)

    def test_resend_happens_outside_status_lock(self):
        """死锁防线：send_frame() 必须在 s_st_lock 释放之后调用。"""
        give = self.c.index("xSemaphoreGive(s_st_lock);", self.c.index("do_resend = false"))
        send = self.c.index("send_frame(resend, sizeof(resend));")
        self.assertLess(give, send)

    def test_only_set_level_arms_confirmation(self):
        """关火帧（byte3/4=0xAA）回显语义未实测，不参与确认闭环。"""
        arm = self.c.index("arm_level_confirm(f, level);")
        self.assertGreater(arm, 0)
        # arm 只在 heater_set_level 里出现一次
        self.assertEqual(self.c.count("arm_level_confirm(f, level);"), 1)
        self.assertIn("return build_and_send(level, left, right);", self.c)

    def test_no_level_specific_branch(self):
        bad = [ln.strip() for ln in self.c.splitlines()
               if re.search(r"\blevel\s*(==|!=|>=|<=|>|<)\s*0x(01|09|0E)", ln)]
        self.assertEqual(bad, [], "不该有按档位分流的分支：%s" % bad)

    # ---- E-067：编译期防线，防止「改完编不过」与「编过了却静默失效」 ----
    def test_send_frame_prototype_precedes_first_call(self):
        """send_frame() 定义在「发送」段（文件后半），补发路径在 handle_frame()
        里先调用；没有前置原型会触发 -Werror=implicit-function-declaration，
        且后面的 static 定义与隐式声明冲突（E-067 现场编译错误）。"""
        proto = self.c.find("static esp_err_t send_frame(const uint8_t *frame, size_t len);")
        call = self.c.find("send_frame(resend, sizeof(resend));")
        definition = self.c.find("static esp_err_t send_frame(const uint8_t *frame, size_t len)\n{")
        self.assertGreater(proto, -1, "缺少 send_frame() 前置声明")
        self.assertGreater(call, -1)
        self.assertGreater(definition, -1)
        self.assertLess(proto, call, "前置声明必须早于第一次调用，不能删")
        self.assertLess(call, definition, "定义仍在调用之后，前置声明不可删")

    def test_kconfig_macros_have_compile_time_fallback(self):
        """旧的 build/config/sdkconfig.h 没有新宏时，`#if` 会把它们当 0，
        闭环被静默关闭且编译不报错。兜底值必须与 Kconfig default 一致。"""
        for name, default in (("APP_HEATER_LEVEL_ACK_WINDOW_MS", "900"),
                              ("APP_HEATER_LEVEL_ACK_GAP_MS", "200"),
                              ("APP_HEATER_LEVEL_ACK_RETRIES", "2")):
            with self.subTest(name=name):
                m = re.search(
                    r"#ifndef\s+CONFIG_%s\s*\n\s*#define\s+CONFIG_%s\s+(\d+)" % (name, name),
                    self.c)
                self.assertIsNotNone(m, "%s 缺少 #ifndef 兜底" % name)
                self.assertEqual(m.group(1), default, "兜底值必须等于 Kconfig default")

    def test_init_log_reports_effective_ack_params(self):
        self.assertIn("档位回显确认已启用 窗口=", self.c)
        self.assertIn("档位回显确认已关闭", self.c)

    def test_now_us_only_compiled_when_ack_enabled(self):
        """窗口关闭时保留 now_us 会产生 unused-variable 警告（E-067）。"""
        decl = self.c.find("const int64_t now_us = esp_timer_get_time();")
        self.assertGreater(decl, -1)
        guard = self.c.rfind("#if LEVEL_ACK_ON", 0, decl)
        self.assertGreater(guard, -1, "now_us 必须处在 #if LEVEL_ACK_ON 内")
        self.assertEqual(self.c.find("#endif", guard, decl), -1,
                         "now_us 与 #if LEVEL_ACK_ON 之间不应有 #endif")


# ---------------------------------------------------------------- 状态机仿真
class LevelAck:
    """复刻 heater.c 的 s_level_pending 状态机；时间单位 ms（C 里是 us）。"""

    def __init__(self, window_ms: int, gap_ms: int, retries: int):
        self.window, self.gap, self.max_retries = window_ms, gap_ms, retries
        self.enabled = window_ms > 0 and retries > 0
        self.target = 0
        self.frame = [0] * 10
        self.count = 0
        self.deadline = self.next_retry = 0

    def arm(self, frame: list[int], level: int, echo: int, now: int) -> None:
        if not self.enabled:
            return
        if echo == level:                 # 回显本来就相同，无法判定，跳过
            self.target = 0
            return
        self.target, self.frame, self.count = level, list(frame), 0
        self.deadline, self.next_retry = now + self.window, now + self.gap

    def on_frame(self, echo: int, now: int) -> list[list[int]]:
        """返回本拍需要补发的帧（0 或 1 条）。"""
        sent = []
        if self.target == 0:
            return sent
        if echo == self.target:
            self.target = 0
        elif now >= self.deadline:
            self.target = 0
        elif now >= self.next_retry and self.count < self.max_retries:
            sent.append(list(self.frame))
            self.count += 1
            self.next_retry = now + self.gap
        return sent


def frame(level: int) -> list[int]:
    f = [0xCC, 0x0A, level, 0, 0, 0, 0, 0, 0, 0]
    f[9] = sum(f[:9]) & 0xFF
    return f


class TestAckStateMachine(unittest.TestCase):
    def setUp(self):
        self.ack = LevelAck(900, 200, 2)

    def test_disabled_window_never_resends(self):
        ack = LevelAck(0, 200, 2)
        ack.arm(frame(0x01), 0x01, 0x0E, 0)
        for t in range(120, 1200, 120):
            self.assertEqual(ack.on_frame(0x0E, t), [])

    def test_first_frame_accepted_needs_no_resend(self):
        """CH340 场景：一帧就采纳，全程零补发。"""
        self.ack.arm(frame(0x01), 0x01, 0x0E, 0)
        sent = []
        for t in (120, 240, 360, 480):
            sent += self.ack.on_frame(0x01 if t >= 240 else 0x0E, t)
        self.assertEqual(sent, [])
        self.assertEqual(self.ack.target, 0)

    def test_dropped_frame_is_resent_then_confirmed(self):
        """首帧丢失 → gap 后补发一次 → 模块采纳 → 停止。"""
        self.ack.arm(frame(0x01), 0x01, 0x0E, 0)
        self.assertEqual(self.ack.on_frame(0x0E, 120), [])
        resent = self.ack.on_frame(0x0E, 240)
        self.assertEqual(resent, [frame(0x01)])
        self.assertEqual(self.ack.on_frame(0x0E, 360), [])   # 还没到下次补发时刻
        self.assertEqual(self.ack.on_frame(0x01, 480), [])   # 采纳，清账
        self.assertEqual(self.ack.target, 0)
        self.assertEqual(self.ack.on_frame(0x0E, 600), [])   # 清账后不再补发

    def test_resend_is_bounded_and_stops_at_deadline(self):
        """模块始终不采纳：最多补 2 次，窗口到点停手，不无限刷屏。"""
        self.ack.arm(frame(0x01), 0x01, 0x0E, 0)
        all_sent = []
        for t in range(120, 1500, 120):
            all_sent += self.ack.on_frame(0x0E, t)
        self.assertEqual(len(all_sent), 2)
        self.assertEqual(self.ack.target, 0)
        self.assertTrue(all(f == frame(0x01) for f in all_sent))

    def test_quick_clicks_only_guarantee_last_level(self):
        """连点时新命令覆盖 pending，绝不把中间档位补发回来。"""
        self.ack.arm(frame(0x0E), 0x0E, 0x01, 0)
        self.ack.arm(frame(0x09), 0x09, 0x01, 150)
        self.ack.arm(frame(0x01), 0x01, 0x01, 300)
        all_sent = []
        for t in range(420, 1400, 120):
            all_sent += self.ack.on_frame(0x0E, t)
        self.assertTrue(all(f == frame(0x01) for f in all_sent),
                        "补发的必须始终是最后一档小火：%s" % all_sent)

    def test_same_echo_skips_confirmation(self):
        """模块回显本来就等于目标档位时无法判定，不设 pending。"""
        self.ack.arm(frame(0x01), 0x01, 0x01, 0)
        self.assertEqual(self.ack.target, 0)
        self.assertEqual(self.ack.on_frame(0x01, 120), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
