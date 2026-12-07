"""档位回显判据的世代防串扰自检（E-066）。

现场日志 app-20261205.log 里 8 条「模块没有采用这一帧」全是误判：
`_check_level_echo()` 在 ACK 后 1.6 s 读**当时**的回显，而用户 0.5~2 s
就连点下一档，于是把后一档的回显算到前一档头上。修复是给每次下发编一个
世代 token，定时器触发时世代变了就作废本次判据。

本测试不实例化 Bridge（会起网络线程），而是把未绑定方法挂到轻量 Stub 上，
只验证判据逻辑；同时静态核对 setLevel / _auto_downgrade 都会递增世代。
"""
from __future__ import annotations

import inspect
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.bridge import STATUS_CONNECTED, STATUS_DISCONNECTED, Bridge  # noqa: E402


class LogStub:
    def __init__(self):
        self.infos: list[str] = []
        self.warns: list[str] = []

    def info(self, module: str, msg: str) -> None:
        self.infos.append(msg)

    def warn(self, module: str, msg: str) -> None:
        self.warns.append(msg)


class StateStub:
    level = 0x0E


class EchoStub:
    _check_level_echo = Bridge._check_level_echo

    def __init__(self, status=STATUS_CONNECTED, token: int = 1, echo: int = 0x0E):
        self._status = status
        self._echo_check_token = token
        self._state = StateStub()
        self._state.level = echo
        self._log = LogStub()


class TestEchoGeneration(unittest.TestCase):
    def test_stale_token_is_discarded(self):
        """期间又下发过新档位：旧判据作废，既不报成功也不报失败。"""
        s = EchoStub(token=2, echo=0x09)
        s._check_level_echo(0x0E, token=1)
        self.assertEqual(s._log.warns, [])
        self.assertEqual(len(s._log.infos), 1)
        self.assertIn("跳过", s._log.infos[0])

    def test_fresh_token_confirms_acceptance(self):
        s = EchoStub(token=3, echo=0x01)
        s._check_level_echo(0x01, token=3)
        self.assertEqual(s._log.warns, [])
        self.assertIn("被模块接受了", s._log.infos[0])

    def test_high_fire_echo_is_ambiguous_not_a_failure(self):
        s = EchoStub(token=1, echo=0x0E)
        s._check_level_echo(0x0E, token=1)
        self.assertEqual(s._log.warns, [])
        self.assertIn("无法区分", s._log.infos[0])

    def test_mismatch_warns_and_points_to_device_resend(self):
        s = EchoStub(token=1, echo=0x0E)
        s._check_level_echo(0x01, token=1)
        self.assertEqual(len(s._log.warns), 1)
        msg = s._log.warns[0]
        self.assertIn("补发", msg)
        self.assertIn("dev/heat/heater", msg)
        # E-064 明确警告过的错误建议：改校验和会把本来正确的帧改坏
        self.assertNotIn("校验和跳过帧头（E-047）", msg)
        self.assertNotIn("模块没有采用这一帧", msg)

    def test_disconnected_does_nothing(self):
        s = EchoStub(status=STATUS_DISCONNECTED, token=1, echo=0x0E)
        s._check_level_echo(0x01, token=1)
        self.assertEqual(s._log.warns, [])
        self.assertEqual(s._log.infos, [])


class TestGenerationBumps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = inspect.getsource(Bridge)

    def test_set_level_bumps_generation(self):
        body = inspect.getsource(Bridge.setLevel)
        self.assertIn("self._echo_check_token += 1", body)

    def test_auto_downgrade_bumps_generation(self):
        body = inspect.getsource(Bridge._auto_downgrade)
        self.assertIn("self._echo_check_token += 1", body)

    def test_ack_captures_token_before_timer(self):
        body = inspect.getsource(Bridge._on_ack)
        self.assertIn("token = self._echo_check_token", body)
        self.assertIn("self._check_level_echo(lvl, token)", body)

    def test_stale_assumption_removed_from_docstring(self):
        """T-6 的「回显恒为 0x0E」已被 CH340 抓包证伪，不能留在注释里误导人。"""
        doc = inspect.getdoc(Bridge._check_level_echo) or ""
        self.assertIn("会跟着命令变", doc)
        self.assertNotIn("已知它平时恒为", doc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
