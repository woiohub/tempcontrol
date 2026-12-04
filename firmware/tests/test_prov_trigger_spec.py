"""摄像头节点配网触发 / 指示灯 / 自动退出 / 双通道热更新的**规格仿真**测试。

纯标准库，不需要 ESP-IDF / 硬件。固件由用户手动编译烧录，本机无法跑 C 单元测试，
本脚本把 `firmware/main/app_main.c` 的判定逻辑用 Python 等价复刻，验证：

1. 上位机连续不可达 **默认 15 s** 自动开配网、可由 Kconfig 改值、0 = 关闭、
   一次失联周期只触发一次、恢复/保持到期后重新武装；
2. 配网期间板载 LED 按可配置频率闪烁（默认 3 Hz）、配网关闭立即熄灭；
3. **E-062**：保持模式期间上位机重新连上，配网提前退出（在线防抖、
   不影响 WiFi 失败路径、不与启动任务并发）；
4. **E-063**：配网写入后控制(8888)与视频(8889)两条通道一起热更新目标；
5. Kconfig / sdkconfig / C 代码三方一致。

C 侧语法与 CONFIG_ 一致性由同目录 `check_static.py` 负责。

运行：
    D:/Anaconda/envs/tempcontrol/python.exe firmware/tests/test_prov_trigger_spec.py
"""

from __future__ import annotations

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KCONFIG = os.path.join(ROOT, "main", "Kconfig.projbuild")
APP_MAIN = os.path.join(ROOT, "main", "app_main.c")
SDKCONFIG = os.path.join(ROOT, "sdkconfig")

MAIN_LOOP_MS = 500
DEFAULT_HOST_TIMEOUT_MS = 15_000
DEFAULT_LED_HZ = 3


def read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def kconfig_block(text: str, name: str) -> str:
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if not re.match(r"^\s*config\s+%s\s*$" % re.escape(name), line):
            continue
        indent = len(line) - len(line.lstrip())
        for j in range(i + 1, len(lines)):
            nxt = lines[j]
            if not nxt.strip():
                continue
            if (len(nxt) - len(nxt.lstrip())) <= indent and \
                    re.match(r"^\s*(config|menu|endmenu|choice|endchoice|if|endif|source)\b", nxt):
                return "\n".join(lines[i:j])
        return "\n".join(lines[i:])
    return ""


def block_default(text: str, name: str):
    m = re.search(r"^\s*default\s+(\S+)", kconfig_block(text, name), re.M)
    return m.group(1) if m else None


class HostTimeout:
    """上位机久连不上：一次失联周期只触发一次；恢复或配网保持到期后重新武装。"""

    def __init__(self, timeout_ms: int = DEFAULT_HOST_TIMEOUT_MS):
        self.timeout_ms = timeout_ms
        self.since_ms = 0
        self.fired = False
        self.triggers = 0

    def tick(self, online: bool, dt_ms: int = MAIN_LOOP_MS) -> bool:
        if online:
            self.since_ms = 0
            self.fired = False
            return False
        self.since_ms += dt_ms
        if not self.fired and self.timeout_ms > 0 and self.since_ms >= self.timeout_ms:
            self.fired = True
            self.triggers += 1
            return True
        return False

    def prov_expired(self) -> None:
        """配网保持到期、仍连不上（例如写了错的 IP）→ 重新计时。"""
        self.since_ms = 0
        self.fired = False


class ProvLed:
    """独立 LED 任务：配网开 → 半周期翻转；配网关 → 熄灭。"""

    def __init__(self, hz: int = DEFAULT_LED_HZ):
        self.hz = hz
        self.half_ms = 1000 // (2 * hz)
        self.level = False
        self.was_active = False
        self.high_count = 0
        self.toggles = 0

    def step(self, active: bool, dt_ms: int | None = None) -> bool:
        if not active:
            if self.was_active or self.level:
                self.level = False
            self.was_active = False
            return self.level
        if not self.was_active:
            self.was_active = True
            self.level = True
            self.high_count += 1
        else:
            self.level = not self.level
            self.toggles += 1
            if self.level:
                self.high_count += 1
        return self.level

    def high_count_on(self, duration_ms: int) -> int:
        for _ in range(duration_ms // self.half_ms):
            self.step(True)
        return self.high_count


def led_physical(on: bool, active_low: bool) -> int:
    """#ifdef CONFIG_APP_PROV_LED_ACTIVE_LOW 的反相语义。"""
    return int(on != active_low)


class ProvAutoClose:
    """E-062：保持模式期间上位机恢复 → 自动退出配网（连续在线防抖）。"""

    def __init__(self, need_ticks: int = 2):
        self.need_ticks = need_ticks
        self.ok_ticks = 0
        self.hold = False
        self.ble_on = False
        self.led_on = False
        self.starting = False
        self.closed_by_host = 0

    def open_prov(self, hold: bool = True, starting: bool = False) -> None:
        self.hold = hold
        self.ble_on = True
        self.led_on = True
        self.starting = starting
        self.ok_ticks = 0

    def tick(self, online: bool) -> bool:
        if not online or not self.hold or self.starting or not self.ble_on:
            self.ok_ticks = 0
            return False
        self.ok_ticks += 1
        if self.ok_ticks < self.need_ticks:
            return False
        self.hold = False
        self.ble_on = False
        self.led_on = False
        self.ok_ticks = 0
        self.closed_by_host += 1
        return True


class ProvGuard:
    """保持模式：自动兜底开的配网不被 WiFi 连上事件关掉，最长 HOLD_SEC 回收。"""

    def __init__(self, hold_ms: int = 600_000):
        self.hold_ms = hold_ms
        self.hold = False
        self.until_ms = 0
        self.ble_on = False
        self.now_ms = 0

    def request(self, reason: str, hold: bool) -> None:
        if self.ble_on:
            if hold:
                self.arm()
            return
        if hold:
            self.arm()
        self.ble_on = True

    def arm(self) -> None:
        self.hold = True
        self.until_ms = 0 if self.hold_ms <= 0 else self.now_ms + self.hold_ms

    def wifi_connected_event(self) -> None:
        if self.hold:
            return
        self.ble_on = False

    def advance(self, ms: int) -> None:
        self.now_ms += ms
        if self.hold and self.until_ms and self.now_ms >= self.until_ms:
            self.hold = False
            self.until_ms = 0
            self.ble_on = False


class DualTarget:
    """E-063：配网写入后控制(8888)与视频(8889)目标必须一起热更新。"""

    def __init__(self, host: str, ctrl_port: int, video_port: int):
        self.host, self.ctrl_port, self.video_port = host, ctrl_port, video_port
        self.ctrl_fd = -1
        self.video_fd = -1
        self.shutdown_ctrl = None
        self.shutdown_video = None

    def set_target(self, host: str, ctrl_port: int, video_port: int) -> bool:
        changed = (host != self.host or ctrl_port != self.ctrl_port or
                   video_port != self.video_port)
        if not changed:
            return False
        self.host, self.ctrl_port, self.video_port = host, ctrl_port, video_port
        if self.ctrl_fd >= 0:
            self.shutdown_ctrl = self.ctrl_fd      # 只 shutdown，close 由 serve_client 负责
        if self.video_fd >= 0:
            self.shutdown_video = self.video_fd
        return True


class TestHostTimeout(unittest.TestCase):
    def test_default_is_15_seconds(self):
        h = HostTimeout()
        for _ in range(29):             # 14.5 s
            self.assertFalse(h.tick(False))
        self.assertTrue(h.tick(False), "摄像头节点默认 15 s 到点必须触发")
        self.assertEqual(h.triggers, 1)

    def test_configured_timeout_is_honoured(self):
        h = HostTimeout(30_000)         # menuconfig 改成 30 s
        for _ in range(59):
            self.assertFalse(h.tick(False))
        self.assertTrue(h.tick(False))

    def test_triggers_once_per_outage(self):
        h = HostTimeout()
        fired = False
        for _ in range(300):
            fired |= h.tick(False)
        self.assertTrue(fired)
        self.assertEqual(h.triggers, 1)

    def test_reconnect_rearms(self):
        h = HostTimeout()
        for _ in range(30):
            h.tick(False)
        self.assertEqual(h.triggers, 1)
        h.tick(True)
        fired = False
        for _ in range(30):
            fired |= h.tick(False)
        self.assertTrue(fired)
        self.assertEqual(h.triggers, 2)

    def test_hold_expiry_rearms_after_wrong_ip(self):
        h = HostTimeout()
        for _ in range(30):
            h.tick(False)
        self.assertEqual(h.triggers, 1)
        h.prov_expired()
        fired = False
        for _ in range(30):
            fired |= h.tick(False)
        self.assertTrue(fired)
        self.assertEqual(h.triggers, 2)

    def test_disabled_by_zero(self):
        h = HostTimeout(0)
        for _ in range(1000):
            h.tick(False)
        self.assertEqual(h.triggers, 0)

    def test_short_outage_is_ignored(self):
        h = HostTimeout()
        for _ in range(20):             # 10 s < 15 s
            self.assertFalse(h.tick(False))
        h.tick(True)
        self.assertEqual(h.triggers, 0)


class TestProvLed(unittest.TestCase):
    def test_default_half_period_is_166ms(self):
        led = ProvLed()
        self.assertEqual(led.hz, 3)
        self.assertEqual(led.half_ms, 166)

    def test_three_hz_blinks_three_times_per_second(self):
        led = ProvLed(3)
        for _ in range(6):
            led.step(True)
        self.assertEqual(led.high_count, 3)
        self.assertFalse(led.level)

    def test_frequency_is_configurable(self):
        self.assertEqual(ProvLed(1).high_count_on(1000), 1)
        self.assertEqual(ProvLed(10).high_count_on(1000), 10)

    def test_turns_off_immediately_when_prov_closes(self):
        led = ProvLed()
        for _ in range(4):
            led.step(True)
        self.assertEqual(led.high_count, 2)
        self.assertFalse(led.step(False, 100))
        for _ in range(10):
            self.assertFalse(led.step(False, 100))

    def test_no_blink_before_provisioning(self):
        led = ProvLed()
        for _ in range(20):
            led.step(False, 100)
        self.assertEqual(led.high_count, 0)
        self.assertFalse(led.level)

    def test_active_low_inverts_output(self):
        self.assertEqual(led_physical(True, False), 1)
        self.assertEqual(led_physical(False, False), 0)
        self.assertEqual(led_physical(True, True), 0)
        self.assertEqual(led_physical(False, True), 1)


class TestProvAutoClose(unittest.TestCase):
    """用户场景：配网期间上位机重启，设备连上后必须自动退出配网。"""

    def test_recovery_closes_prov_and_led(self):
        p = ProvAutoClose()
        p.open_prov()
        self.assertFalse(p.tick(False))
        self.assertFalse(p.tick(True))
        self.assertTrue(p.tick(True))
        self.assertFalse(p.ble_on)
        self.assertFalse(p.led_on)
        self.assertEqual(p.closed_by_host, 1)

    def test_single_online_tick_does_not_close(self):
        p = ProvAutoClose()
        p.open_prov()
        self.assertFalse(p.tick(True))
        self.assertTrue(p.ble_on)

    def test_offline_resets_debounce(self):
        p = ProvAutoClose()
        p.open_prov()
        p.tick(True)
        p.tick(False)
        self.assertFalse(p.tick(True))
        self.assertTrue(p.ble_on)
        self.assertTrue(p.tick(True))
        self.assertFalse(p.ble_on)

    def test_wifi_failure_path_not_closed_by_host_recovery(self):
        p = ProvAutoClose()
        p.open_prov(hold=False)
        for _ in range(10):
            self.assertFalse(p.tick(True))
        self.assertTrue(p.ble_on)
        self.assertEqual(p.closed_by_host, 0)

    def test_no_close_while_prov_start_task_running(self):
        p = ProvAutoClose()
        p.open_prov(starting=True)
        for _ in range(5):
            self.assertFalse(p.tick(True))
        self.assertTrue(p.ble_on)
        p.starting = False
        self.assertFalse(p.tick(True))
        self.assertTrue(p.tick(True))
        self.assertFalse(p.ble_on)

    def test_host_timeout_can_reopen_after_auto_close(self):
        h = HostTimeout()
        p = ProvAutoClose()
        for _ in range(30):
            h.tick(False)
        self.assertEqual(h.triggers, 1)
        p.open_prov()
        p.tick(True)
        p.tick(True)
        self.assertFalse(p.ble_on)
        h.tick(True)
        fired = False
        for _ in range(30):
            fired |= h.tick(False)
        self.assertTrue(fired)
        self.assertEqual(h.triggers, 2)


class TestDualTarget(unittest.TestCase):
    def test_new_host_updates_both_channels(self):
        t = DualTarget("10.246.1.195", 8888, 8889)
        self.assertTrue(t.set_target("10.246.1.200", 8888, 8889))
        self.assertEqual(t.host, "10.246.1.200")

    def test_same_target_is_noop(self):
        t = DualTarget("10.246.1.195", 8888, 8889)
        self.assertFalse(t.set_target("10.246.1.195", 8888, 8889))

    def test_existing_connections_are_awakened(self):
        t = DualTarget("10.246.1.195", 8888, 8889)
        t.ctrl_fd, t.video_fd = 42, 43
        t.set_target("10.246.1.200", 8890, 8891)
        self.assertEqual((t.shutdown_ctrl, t.shutdown_video), (42, 43))
        self.assertEqual((t.host, t.ctrl_port, t.video_port),
                         ("10.246.1.200", 8890, 8891))

    def test_video_port_change_alone_is_not_missed(self):
        t = DualTarget("10.246.1.195", 8888, 8889)
        self.assertTrue(t.set_target("10.246.1.195", 8888, 8890))
        self.assertEqual(t.video_port, 8890)


class TestKconfigSpec(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kc = read(KCONFIG)
        cls.app = read(APP_MAIN)
        cls.sdk = read(SDKCONFIG)

    def test_host_timeout_default_15_and_range(self):
        self.assertEqual(block_default(self.kc, "APP_PROV_HOST_TIMEOUT_SEC"), "15")
        self.assertRegex(kconfig_block(self.kc, "APP_PROV_HOST_TIMEOUT_SEC"),
                         r"range\s+0\s+3600")

    def test_led_defaults_and_ranges(self):
        self.assertEqual(block_default(self.kc, "APP_PROV_LED_GPIO"), "2")
        self.assertEqual(block_default(self.kc, "APP_PROV_LED_BLINK_HZ"), "3")
        self.assertEqual(block_default(self.kc, "APP_PROV_LED_ACTIVE_LOW"), "n")
        self.assertRegex(kconfig_block(self.kc, "APP_PROV_LED_BLINK_HZ"),
                         r"range\s+1\s+20")
        self.assertRegex(kconfig_block(self.kc, "APP_PROV_LED_GPIO"),
                         r"range\s+0\s+48")
        self.assertEqual(block_default(self.kc, "APP_PROV_HOLD_SEC"), "600")

    def test_menu5_exists(self):
        self.assertIn('menu "5. 自动配网触发与配网指示灯"', self.kc)

    def test_no_legacy_spawned_flag(self):
        self.assertNotRegex(self.app, r"^\s*static\s+bool\s+spawned\s*;")
        for token in ("request_prov", "ble_prov_active()", "s_prov_starting"):
            self.assertIn(token, self.app)

    def test_e062_and_e063_present_in_c_code(self):
        for token in ("prov_maybe_close_on_link", "s_link_ok_ticks",
                      "prov_maybe_close_on_link(online)", "ble_prov_stop();",
                      "ctrl_srv_set_target", "video_srv_set_target",
                      "ble_prov_set_applied_cb", "prov_led_task"):
            self.assertIn(token, self.app, "app_main.c 缺少 %s" % token)

    def test_sdkconfig_keys_present(self):
        # sdkconfig 是本地生成文件，用户可在 menuconfig 里改值，因此只校验「键」
        for key in ("CONFIG_APP_PROV_HOST_TIMEOUT_SEC=",
                    "CONFIG_APP_PROV_LED_GPIO=",
                    "CONFIG_APP_PROV_LED_BLINK_HZ=",
                    "CONFIG_APP_PROV_HOLD_SEC="):
            self.assertIn(key, self.sdk, "sdkconfig 缺少 %s" % key)


class TestProvGuard(unittest.TestCase):
    def test_wifi_event_does_not_close_auto_prov(self):
        g = ProvGuard()
        g.request("上位机连续 15 s 不可达", hold=True)
        g.wifi_connected_event()
        self.assertTrue(g.ble_on)

    def test_wifi_failure_path_still_closes(self):
        g = ProvGuard()
        g.request("WiFi 连续失败", hold=False)
        g.wifi_connected_event()
        self.assertFalse(g.ble_on)

    def test_hold_expires_and_releases_ble(self):
        g = ProvGuard()
        g.request("上位机超时", hold=True)
        g.advance(600_000)
        self.assertFalse(g.hold)
        self.assertFalse(g.ble_on)

    def test_zero_hold_means_never_auto_close(self):
        g = ProvGuard(hold_ms=0)
        g.request("上位机超时", hold=True)
        g.advance(86_400_000)
        self.assertTrue(g.ble_on)


if __name__ == "__main__":
    unittest.main(verbosity=1)
