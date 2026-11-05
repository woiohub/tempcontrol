"""高温安全逻辑自测：防抖、降档目标、小火仅提醒、回落解除。"""

import time
import unittest

from app.core import protocol as P
from app.core.safety import DEBOUNCE_SEC, SafetyMonitor


class _Harness:
    def __init__(self):
        self.sent = []
        self.events = []
        self.cleared = 0
        self.mon = SafetyMonitor(self.sent.append, self.events.append, self._on_clear)

    def _on_clear(self):
        self.cleared += 1

    def feed(self, temp, valid=True, level=0x0E):
        return self.mon.update(temp, valid, level)


class TestSafety(unittest.TestCase):
    def test_below_threshold_does_nothing(self):
        h = _Harness()
        h.mon.set_threshold(250)
        h.feed(200.0, level=P.LEVEL_HIGH)
        self.assertEqual(h.events, [])
        self.assertEqual(h.sent, [])

    def test_debounce_requires_sustained_overrun(self):
        h = _Harness()
        h.mon.set_threshold(250)
        h.feed(300.0, level=P.LEVEL_HIGH)
        self.assertEqual(h.events, [], "首次超限不应立即动作")
        self.assertGreater(DEBOUNCE_SEC, 0.5)

    def test_high_downgrades_to_mid(self):
        h = _Harness()
        h.mon.set_threshold(250)
        h.feed(300.0, level=P.LEVEL_HIGH)
        h.mon._over_since -= DEBOUNCE_SEC + 0.1     # 模拟持续超限
        evt = h.feed(300.0, level=P.LEVEL_HIGH)
        self.assertIsNotNone(evt)
        self.assertEqual(evt.action, "downgraded")
        self.assertEqual(h.sent, [P.LEVEL_MID])

    def test_mid_downgrades_to_low(self):
        h = _Harness()
        h.mon.set_threshold(250)
        h.feed(300.0, level=P.LEVEL_MID)
        h.mon._over_since -= DEBOUNCE_SEC + 0.1
        evt = h.feed(300.0, level=P.LEVEL_MID)
        self.assertEqual(evt.target_level, P.LEVEL_LOW)
        self.assertEqual(h.sent, [P.LEVEL_LOW])

    def test_low_only_reminds_never_auto_off(self):
        h = _Harness()
        h.mon.set_threshold(250)
        h.feed(300.0, level=P.LEVEL_LOW)
        h.mon._over_since -= DEBOUNCE_SEC + 0.1
        evt = h.feed(300.0, level=P.LEVEL_LOW)
        self.assertEqual(evt.action, "manual_only")
        self.assertEqual(h.sent, [], "小火档位绝不能自动下发关火")

    def test_flame_off_never_reignites(self):
        """关火状态下温度仍高，绝不能下发档位（那等于远程点火）。"""
        h = _Harness()
        h.mon.set_threshold(250)
        h.feed(300.0, level=0x00)
        h.mon._over_since -= DEBOUNCE_SEC + 0.1
        evt = h.feed(300.0, level=0x00)
        self.assertEqual(evt.action, "already_off")
        self.assertEqual(h.sent, [], "关火状态不得下发任何档位")

    def test_single_action_per_event(self):
        h = _Harness()
        h.mon.set_threshold(250)
        h.feed(300.0, level=P.LEVEL_HIGH)
        h.mon._over_since -= DEBOUNCE_SEC + 0.1
        h.feed(300.0, level=P.LEVEL_HIGH)
        h.feed(310.0, level=P.LEVEL_HIGH)
        h.feed(320.0, level=P.LEVEL_HIGH)
        self.assertEqual(len(h.sent), 1, "同一超限事件只能动作一次")

    def test_clear_after_fall(self):
        h = _Harness()
        h.mon.set_threshold(250)
        h.feed(300.0, level=P.LEVEL_HIGH)
        h.mon._over_since -= DEBOUNCE_SEC + 0.1
        h.feed(300.0, level=P.LEVEL_HIGH)
        h.mon._last_action -= 10.0                   # 越过冷却窗口
        h.feed(200.0, level=P.LEVEL_HIGH)
        self.assertTrue(h.cleared >= 1)
        self.assertFalse(h.mon.in_alarm)

    def test_invalid_temp_is_ignored(self):
        h = _Harness()
        h.mon.set_threshold(250)
        h.feed(999.0, valid=False, level=P.LEVEL_HIGH)
        h.mon._over_since = None
        self.assertEqual(h.events, [])


if __name__ == "__main__":
    unittest.main()
