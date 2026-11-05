"""高温安全监控：防抖 → 自动降档 → 小火仅提醒。

规则（按已确认的需求）
- 阈值默认 250℃，用户可配 0~1000；
- 超过阈值需持续 1 秒才触发（防抖），避免瞬时抖动误报；
- 每次超限事件只动作一次，事件在温度回落到阈值以下时清除并重新武装；
- 自动降一档：大→中→小；已是小火时不再下发关火，只提示用户手动关火；
- 不实现自动恢复（用户手动控制火力）。

本模块不直接发网络包，通过回调注入 `send_level` / `notify`，便于单测。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional

from .protocol import LEVEL_HIGH, LEVEL_LOW, LEVEL_MID

DEBOUNCE_SEC = 1.0
REARM_COOLDOWN_SEC = 3.0


@dataclass
class AlarmEvent:
    temp_c: float
    threshold: float
    level: int
    action: str             # "downgraded" | "manual_only" | "already_off"
    target_level: Optional[int] = None


class SafetyMonitor:
    def __init__(
        self,
        send_level: Callable[[int], None],
        notify: Callable[[AlarmEvent], None],
        on_clear: Optional[Callable[[], None]] = None,
    ) -> None:
        self._send_level = send_level
        self._notify = notify
        self._on_clear = on_clear
        self.threshold = 250.0
        self._over_since: Optional[float] = None
        self._armed = True
        self._in_alarm = False
        self._last_action = 0.0

    # ------------------------------------------------------------ 配置
    def set_threshold(self, value: float) -> None:
        self.threshold = max(0.0, min(1000.0, float(value)))

    @property
    def in_alarm(self) -> bool:
        return self._in_alarm

    # ------------------------------------------------------------ 主判定
    def update(self, temp_c: float, valid: bool, level: int) -> Optional[AlarmEvent]:
        now = time.time()

        if not valid:
            self._over_since = None
            return None

        if temp_c > self.threshold:
            if self._over_since is None:
                self._over_since = now
            over_for = now - self._over_since
            if self._armed and over_for >= DEBOUNCE_SEC:
                return self._fire(temp_c, level, now)
            if self._in_alarm:
                return None
            return None

        # 回落到阈值以下：清除事件并重新武装（带冷却，避免临界抖动反复降档）
        self._over_since = None
        if self._in_alarm and now - self._last_action > REARM_COOLDOWN_SEC:
            self._in_alarm = False
            self._armed = True
            if self._on_clear:
                self._on_clear()
        elif not self._in_alarm and now - self._last_action > REARM_COOLDOWN_SEC:
            self._armed = True
        return None

    def _fire(self, temp_c: float, level: int, now: float) -> AlarmEvent:
        self._armed = False
        self._in_alarm = True
        self._last_action = now

        # 关火状态（level=0x00）绝不能"降档"——那等于远程重新点火。
        # 小火同样不动作，只提示人工处理。
        if level == 0x00:
            evt = AlarmEvent(temp_c, self.threshold, level, "already_off", None)
        elif level == LEVEL_LOW:
            evt = AlarmEvent(temp_c, self.threshold, level, "manual_only", None)
        else:
            target = LEVEL_MID if level == LEVEL_HIGH else LEVEL_LOW
            self._send_level(target)
            evt = AlarmEvent(temp_c, self.threshold, level, "downgraded", target)

        self._notify(evt)
        return evt

    def reset(self) -> None:
        self._over_since = None
        self._armed = True
        self._in_alarm = False
        self._last_action = 0.0
