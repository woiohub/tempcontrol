"""设备状态层单测：温度只接收、检火推断、档位决策（纯 Python，不依赖 Qt / 网络）。

回归背景（E-065）：温控节点固件现在负责 1 字节温度的 255 回绕补偿与换算，
只上报一个 `TAG_TEMP_C`（真实摄氏度）。上位机**不再**持有换算、回绕识别、
饱和保持、`temp_raw` / `temp_src` / `temp_capped`——本文件把这些字段钉死为不存在。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import device_state as DS  # noqa: E402
from app.core.device_state import (  # noqa: E402
    FLAME_OFF,
    FLAME_ON,
    FLAME_UNKNOWN,
    DeviceState,
)
from app.core.protocol import Tag  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILED.append(name)


def feed(st: DeviceState, temp: float, level: int = 0x0E, flame: int = 0) -> float:
    """喂一帧遥测：设备只发补偿后的 temp_c + 有效位。"""
    st.apply_telemetry({
        Tag.TEMP_C: int(temp),
        Tag.TEMP_VALID: 1,
        Tag.LEVEL: level,
        Tag.FLAME: flame,
    })
    return st.temp_c


def test_temp_c_is_passthrough():
    """量程内与超过 255℃ 的补偿值都必须原样采信，上位机不做任何处理。"""
    st = DeviceState()
    got = [feed(st, v) for v in (27, 76, 190, 250, 255, 260, 300)]
    check("温度原样透传（含 >255 的补偿值）",
          got == [27.0, 76.0, 190.0, 250.0, 255.0, 260.0, 300.0], got)


def test_no_wrap_or_saturation_logic():
    """上位机不得再出现回绕/饱和/换算相关的字段与函数。"""
    removed = ("temp_raw", "temp_src", "temp_capped", "_temp_wrapped",
               "_temp_prev_c", "_recover_n", "_explain_temp", "_raw_to_c",
               "ntc_raw_to_c", "TEMP_BYTE_MAX", "TEMP_SRC_BYTE", "TEMP_SRC_NTC")
    left = [name for name in removed if hasattr(DS, name) or hasattr(DeviceState(), name)]
    check("补偿/换算字段已清空", left == [], left)


def test_valid_flag_only():
    """TEMP_VALID 只控制有效性，不参与任何换算。"""
    st = DeviceState()
    st.apply_telemetry({Tag.TEMP_C: 100.0, Tag.TEMP_VALID: 0})
    check("valid=0 时不采信", st.temp_valid is False)
    check("valid=0 时读数仍原样保留", st.temp_c == 100.0, st.temp_c)
    st.apply_telemetry({Tag.TEMP_C: 260.0, Tag.TEMP_VALID: 1})
    check("valid=1 时采信", st.temp_valid is True and st.temp_c == 260.0)


def test_missing_temp_field_keeps_state():
    st = DeviceState()
    feed(st, 88)
    st.apply_telemetry({Tag.LEVEL: 0x0E})
    check("没有温度字段时保留上次读数", st.temp_c == 88.0 and st.temp_valid is True)


def test_flame_inferred_from_temp():
    """模块没有检火位：设备上报 flame=0 也不能直接当"关火"。"""
    st = DeviceState()
    feed(st, 27)
    check("室温 → 无火", st.flame == FLAME_OFF, st.flame)
    feed(st, 76)
    check("76℃ → 有火（设备上报的 0 被忽略）", st.flame == FLAME_ON, st.flame)
    feed(st, 250)
    check("250℃ → 有火", st.flame == FLAME_ON, st.flame)
    feed(st, 40)
    check("降到 40℃ → 无火", st.flame == FLAME_OFF, st.flame)


def test_flame_level_zero():
    """档位 0x00 是明确的关火信号，不必等锅冷却。"""
    st = DeviceState()
    feed(st, 250)
    check("高温时先是有火", st.flame == FLAME_ON)
    feed(st, 250, level=0x00)
    check("档位归 0 → 立即判关火", st.flame == FLAME_OFF, st.flame)


def test_flame_unknown_before_data():
    st = DeviceState()
    check("没有温度时未知", st.flame == FLAME_UNKNOWN, st.flame)
    st2 = DeviceState()
    st2.apply_telemetry({Tag.LEVEL: 0x0E})
    check("只有档位没有温度仍未知", st2.flame == FLAME_UNKNOWN, st2.flame)


def test_level_prefers_host_command():
    """档位显示必须用本机下发值，不能采信设备回显（E-037）。

    实测模块 byte2 在手动切大火/中火/小火时恒为 0x0E，界面若直接用回显，
    档位会永远停在"大火"；超温降档也会基于错误档位判断。
    """
    st = DeviceState()
    feed(st, 100)                        # 模块回显 0x0E
    check("未下发前退回回显", st.level_display() == 0x0E, st.level_display())
    st.set_level_cmd(0x01)
    check("下发小火后显示小火", st.level_display() == 0x01, st.level_display())
    feed(st, 120, level=0x0E)            # 回显仍是大火
    check("回显不覆盖下发值", st.level_display() == 0x01, st.level_display())
    check("档位名跟随下发值", st.level_name == "小火", st.level_name)
    check("回显仍保留（诊断用）", st.level == 0x0E, st.level)


def test_close_fire_resets_level():
    """关火后档位显示必须归 0，且检火立即判无火，不受余热影响。"""
    st = DeviceState()
    feed(st, 250)
    st.set_level_cmd(0x0E)
    check("大火 → 有火", st.flame == FLAME_ON, st.flame)
    st.set_level_cmd(0x00)
    check("关火后档位归 0", st.level_display() == 0x00, st.level_display())
    check("关火后立即判无火", st.flame == FLAME_OFF, st.flame)
    feed(st, 250, level=0x0E)            # 模块回显仍是大火
    check("余热高但已关火 → 仍显示关火", st.flame == FLAME_OFF, st.flame)


def main():
    for fn in (test_temp_c_is_passthrough, test_no_wrap_or_saturation_logic,
               test_valid_flag_only, test_missing_temp_field_keeps_state,
               test_flame_inferred_from_temp, test_flame_level_zero,
               test_flame_unknown_before_data, test_level_prefers_host_command,
               test_close_fire_resets_level):
        print(f"[{fn.__name__}]")
        fn()
    print()
    if FAILED:
        print(f"FAILED {len(FAILED)}: {FAILED}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
