"""配网触发状态机 + 配网指示灯的**规格仿真**测试（纯标准库，无需 ESP-IDF / 硬件）。

说明：固件由用户手动编译烧录，本机无法跑 C 单元测试。本脚本把
`main/app_main.c` 里的判定逻辑用 Python 等价复刻，验证：

1. 上位机连续不可达自动开配网：默认 30 s、可由 Kconfig 改值、0 = 关闭、
   一次失联周期只触发一次、恢复/保持超时后重新武装；
2. 配网期间板载 LED 按可配置频率闪烁（默认 3 Hz）、配网关闭立即熄灭；
3. EN 连按 / GPIO 长按两种触发已彻底删除，Kconfig / sdkconfig / C 代码一致；
4. **E-062**：保持模式期间上位机重新连上，配网必须提前退出（连续在线防抖、
   不影响 WiFi 失败路径、不与启动任务并发）。

C 侧语法与 CONFIG_ 一致性由同目录 `check_static.py` 负责。

运行：
    D:/Anaconda/envs/tempcontrol/python.exe firmware_heater/tests/test_prov_trigger_spec.py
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
DEFAULT_HOST_TIMEOUT_MS = 30_000
DEFAULT_LED_HZ = 3

REMOVED = [
    "APP_PROV_RESET_SEQ_COUNT", "APP_PROV_RESET_SEQ_WINDOW_SEC",
    "APP_PROV_BUTTON_ENABLE", "APP_PROV_BUTTON_GPIO",
    "APP_PROV_BUTTON_HOLD_SEC", "APP_PROV_BUTTON_ACTIVE_LOW",
]


def read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def kconfig_block(text: str, name: str) -> str:
    """取出某个 config 块（到下一个同级 config/menu/endmenu 为止）。"""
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
    """独立 LED 任务的等价模型：配网开 → 半周期翻转；配网关 → 熄灭。

    配网关闭时任务以 100 ms 轮询，不做任何电平翻转；
    配网刚开启的第一次循环直接点亮，之后每 half_ms 翻转一次。
    """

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
                self.level = False       # 配网关闭：熄灭，不留下常亮
            self.was_active = False
            return self.level
        if not self.was_active:
            self.was_active = True
            self.level = True           # 刚进配网立刻点亮
            self.high_count += 1
        else:
            self.level = not self.level
            self.toggles += 1
            if self.level:
                self.high_count += 1
        return self.level

    def high_count_on(self, duration_ms: int) -> int:
        """把 duration_ms 内的闪烁按半周期推演，返回点亮次数。"""
        for _ in range(duration_ms // self.half_ms):
            self.step(True)
        return self.high_count


def led_physical(on: bool, active_low: bool) -> int:
    """#ifdef CONFIG_APP_PROV_LED_ACTIVE_LOW 的反相语义。"""
    return int(on != active_low)


class ProvAutoClose:
    """E-062：保持模式期间上位机恢复 → 自动退出配网（连续在线防抖）。

    `ProvGuard` 管「WiFi 事件 / 超时」两条退出路径，本类管第三条
    「控制通道重新连上」。上位机在配网期间重启成功时，设备已连上 8888，
    NimBLE 和 LED 就不该再白占几百秒。
    """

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
        self.ble_on = True          # 模拟 prov_start_task 完成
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
        self.led_on = False         # ble_prov_stop() 同步置 s_running=false
        self.ok_ticks = 0
        self.closed_by_host += 1
        return True


class ProvGuard:
    """保持模式：自动兜底开的配网不被 WiFi 连上事件关掉，超时才回收。"""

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
        self.ble_on = True              # 模拟 prov_start_task 完成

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


class CtrlTarget:
    """配网写入后连接目标热更新（旧实现：永不更新）。"""

    def __init__(self, host: str, port: int):
        self.host, self.port = host, port
        self.connected_fd = -1
        self.shutdown_fd = None

    def set_target(self, host: str, port: int) -> bool:
        changed = (host != self.host or port != self.port)
        if not changed:
            return False
        self.host, self.port = host, port
        if self.connected_fd >= 0:
            self.shutdown_fd = self.connected_fd  # 只 shutdown，close 由 serve_client 负责
        return True


class TestHostTimeout(unittest.TestCase):
    def test_default_is_30_seconds(self):
        h = HostTimeout()
        for _ in range(59):             # 29.5 s
            self.assertFalse(h.tick(False))
        self.assertTrue(h.tick(False), "默认 30 s 到点必须触发")
        self.assertEqual(h.triggers, 1)

    def test_configured_timeout_is_honoured(self):
        h = HostTimeout(10_000)
        for _ in range(19):
            self.assertFalse(h.tick(False))
        self.assertTrue(h.tick(False))

    def test_triggers_once_per_outage(self):
        h = HostTimeout()
        fired = False
        for _ in range(300):            # 150 s 一直连不上
            fired |= h.tick(False)
        self.assertTrue(fired)
        self.assertEqual(h.triggers, 1, "不能每 500 ms 重复请求开配网")

    def test_reconnect_rearms(self):
        h = HostTimeout()
        for _ in range(60):
            h.tick(False)
        self.assertEqual(h.triggers, 1)
        h.tick(True)
        fired = False
        for _ in range(60):
            fired |= h.tick(False)
        self.assertTrue(fired, "恢复后再次失联应能重新触发")
        self.assertEqual(h.triggers, 2)

    def test_hold_expiry_rearms_after_wrong_ip(self):
        h = HostTimeout()
        for _ in range(60):
            h.tick(False)
        self.assertEqual(h.triggers, 1)
        h.prov_expired()                # 配网保持到期，仍连不上
        fired = False
        for _ in range(60):
            fired |= h.tick(False)
        self.assertTrue(fired, "写错新 IP 后必须还有下一次自救窗口")
        self.assertEqual(h.triggers, 2)

    def test_disabled_by_zero(self):
        h = HostTimeout(0)
        for _ in range(1000):
            h.tick(False)
        self.assertEqual(h.triggers, 0)

    def test_short_outage_is_ignored(self):
        h = HostTimeout()
        for _ in range(40):             # 20 s < 30 s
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
        for _ in range(6):              # 6 * 166 ms = 996 ms ≈ 1 s
            led.step(True)
        self.assertEqual(led.high_count, 3)
        self.assertFalse(led.level, "一个周期后应回到熄灭相")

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
        self.assertEqual(led.level, False)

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


class TestKconfigSpec(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kc = read(KCONFIG)
        cls.app = read(APP_MAIN)
        cls.sdk = read(SDKCONFIG)

    def test_host_timeout_default_30_and_range(self):
        self.assertEqual(block_default(self.kc, "APP_PROV_HOST_TIMEOUT_SEC"), "30")
        self.assertRegex(kconfig_block(self.kc, "APP_PROV_HOST_TIMEOUT_SEC"),
                         r"range\s+0\s+3600")

    def test_led_defaults_and_ranges(self):
        self.assertEqual(block_default(self.kc, "APP_PROV_LED_GPIO"), "2")
        self.assertEqual(block_default(self.kc, "APP_PROV_LED_BLINK_HZ"), "3")
        self.assertRegex(kconfig_block(self.kc, "APP_PROV_LED_BLINK_HZ"),
                         r"range\s+1\s+20")
        self.assertRegex(kconfig_block(self.kc, "APP_PROV_LED_GPIO"),
                         r"range\s+0\s+33")
        self.assertEqual(block_default(self.kc, "APP_PROV_LED_ACTIVE_LOW"), "n")

    def test_removed_triggers_absent_in_kconfig(self):
        for name in REMOVED:
            self.assertNotIn("config " + name, self.kc, "%s 不该还在菜单里" % name)
        self.assertIn('menu "5. 自动配网触发与配网指示灯"', self.kc)

    def test_removed_triggers_absent_in_c_code(self):
        for token in ("CONFIG_APP_PROV_BUTTON_ENABLE", "prov_button_task",
                      "PROV_SEQ_MAGIC", "s_seq_count", "复位序列计数"):
            self.assertNotIn(token, self.app, "%s 是旧触发残留" % token)
        for token in ("prov_led_init", "prov_led_task", "ble_prov_active()",
                      "CONFIG_APP_PROV_LED_BLINK_HZ"):
            self.assertIn(token, self.app)

    def test_sdkconfig_has_no_stale_keys(self):
        # sdkconfig 是本地生成文件，用户跑过 menuconfig 后可以合法覆盖 Kconfig 默认值
        # （例如把超时改成 15 s、勾选低电平点亮），因此只校验「键」，不校验取值。
        for key in ("CONFIG_APP_PROV_HOST_TIMEOUT_SEC=",
                    "CONFIG_APP_PROV_LED_GPIO=",
                    "CONFIG_APP_PROV_LED_BLINK_HZ="):
            self.assertIn(key, self.sdk, "sdkconfig 缺少 %s" % key)
        for name in REMOVED:
            self.assertNotIn("CONFIG_" + name, self.sdk)


class TestProvAutoClose(unittest.TestCase):
    """E-062：配网期间上位机恢复 → 自动退出，不必等 APP_PROV_HOLD_SEC。"""

    def test_recovery_closes_prov_and_led(self):
        p = ProvAutoClose()
        p.open_prov()
        self.assertFalse(p.tick(False))
        self.assertFalse(p.tick(True), "第 1 拍只做防抖，不关")
        self.assertTrue(p.tick(True), "连续 1 s 在线必须关")
        self.assertFalse(p.ble_on)
        self.assertFalse(p.led_on, "BLE 关了 LED 必须熄灭")
        self.assertFalse(p.hold)
        self.assertEqual(p.closed_by_host, 1)

    def test_single_online_tick_does_not_close(self):
        p = ProvAutoClose()
        p.open_prov()
        self.assertFalse(p.tick(True))
        self.assertTrue(p.ble_on, "瞬连瞬断不该把配网关掉")

    def test_offline_resets_debounce(self):
        p = ProvAutoClose()
        p.open_prov()
        p.tick(True)
        p.tick(False)               # 中途断开，防抖计数清零
        self.assertFalse(p.tick(True))
        self.assertTrue(p.ble_on)
        self.assertTrue(p.tick(True))
        self.assertFalse(p.ble_on)

    def test_wifi_failure_path_not_closed_by_host_recovery(self):
        p = ProvAutoClose()
        p.open_prov(hold=False)     # WiFi 失败路径：由 on_wifi_connected 回收
        for _ in range(10):
            self.assertFalse(p.tick(True))
        self.assertTrue(p.ble_on, "这条路径不能被引擎顺手关掉")
        self.assertEqual(p.closed_by_host, 0)

    def test_no_close_while_prov_start_task_running(self):
        p = ProvAutoClose()
        p.open_prov(starting=True)  # ble_prov_start() 尚未返回，stop/start 会并发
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
        for _ in range(60):         # 失联 30 s → 自动开配网
            h.tick(False)
        self.assertEqual(h.triggers, 1)
        p.open_prov()
        p.tick(True)                # 上位机在配网期间恢复
        p.tick(True)                # → 提前退出配网
        self.assertFalse(p.ble_on)
        h.tick(True)                # 主循环 online 分支重新武装超时
        fired = False
        for _ in range(60):         # 再次失联 30 s，应能重新自救
            fired |= h.tick(False)
        self.assertTrue(fired, "退出配网后再次失联仍要能重新开配网")
        self.assertEqual(h.triggers, 2)

    def test_e062_present_in_c_code(self):
        app = read(APP_MAIN)
        for token in ("prov_maybe_close_on_link", "s_link_ok_ticks",
                      "prov_maybe_close_on_link(online)", "ble_prov_stop();"):
            self.assertIn(token, app, "app_main.c 缺少 %s" % token)


class TestProvGuard(unittest.TestCase):
    def test_wifi_event_does_not_close_auto_prov(self):
        g = ProvGuard(hold_ms=600_000)
        g.request("上位机连续 30 s 不可达", hold=True)
        self.assertTrue(g.ble_on)
        g.wifi_connected_event()
        self.assertTrue(g.ble_on, "旧逻辑会在这里把刚开的配网关掉")

    def test_wifi_failure_path_still_closes(self):
        g = ProvGuard()
        g.request("WiFi 连续失败", hold=False)
        g.wifi_connected_event()
        self.assertFalse(g.ble_on)

    def test_hold_expires_and_releases_ble(self):
        g = ProvGuard(hold_ms=600_000)
        g.request("上位机超时", hold=True)
        g.advance(600_000)
        self.assertFalse(g.hold)
        self.assertFalse(g.ble_on)

    def test_zero_hold_means_never_auto_close(self):
        g = ProvGuard(hold_ms=0)
        g.request("上位机超时", hold=True)
        g.advance(86_400_000)
        self.assertTrue(g.ble_on)


class TestCtrlTarget(unittest.TestCase):
    def test_new_host_applies_without_reboot(self):
        t = CtrlTarget("10.246.1.195", 8888)
        self.assertTrue(t.set_target("10.246.1.200", 8888))
        self.assertEqual(t.host, "10.246.1.200")

    def test_same_target_is_noop(self):
        t = CtrlTarget("10.246.1.195", 8888)
        self.assertFalse(t.set_target("10.246.1.195", 8888))

    def test_existing_connection_is_awakened(self):
        t = CtrlTarget("10.246.1.195", 8888)
        t.connected_fd = 42
        t.set_target("10.246.1.200", 8889)
        self.assertEqual(t.shutdown_fd, 42)
        self.assertEqual((t.host, t.port), ("10.246.1.200", 8889))


if __name__ == "__main__":
    unittest.main(verbosity=1)
