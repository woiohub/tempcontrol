"""设备状态层单测：温度解释与检火推断（纯 Python，不依赖 Qt / 网络）。

回归背景（E-036）：温控模块只发 9 字节帧，`byte7` 是摄氏度温度（1 字节，0~255℃），
`byte6` 恒为 0x00（**没有检火位**）。下位机是纯转发层，只把这些字节原样上抛；
"温度是否超量程回绕""现在到底有没有火"必须在上位机判断——本文件就是把这套判断钉死。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.device_state import (  # noqa: E402
    FLAME_OFF,
    FLAME_ON,
    FLAME_UNKNOWN,
    NTC_ADC_BITS,
    TEMP_BYTE_MAX,
    TEMP_SRC_BYTE,
    TEMP_SRC_NTC,
    DeviceState,
    ntc_raw_to_c,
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
    """喂一帧遥测：0.2.3 起设备只发原始值 + 来源，不再发换算好的摄氏度。"""
    st.apply_telemetry({
        Tag.TEMP_RAW: int(temp),
        Tag.TEMP_SRC: TEMP_SRC_BYTE,
        Tag.TEMP_VALID: 1,
        Tag.LEVEL: level,
        Tag.FLAME: flame,
    })
    return st.temp_c


def test_normal_rise():
    """实测曲线：27 → 76 → 190 → 250，量程内必须原样通过。"""
    st = DeviceState()
    got = [feed(st, v) for v in (27, 76, 190, 250)]
    check("量程内温度原样透传", got == [27.0, 76.0, 190.0, 250.0], got)
    check("量程内不算饱和", st.temp_capped is False)


def test_wrap_holds_max():
    """烧到超过 255℃ 时模块回绕到 0，必须保持在 255，不能显示 0。"""
    st = DeviceState()
    got = [feed(st, v) for v in (250, 252, 255, 4, 6, 8)]
    check("回绕后保持 255℃", got == [250.0, 252.0, 255.0, 255.0, 255.0, 255.0], got)
    check("标记为量程饱和", st.temp_capped is True)


def test_recovers_after_cooling():
    """关火降温落回量程内，连续 5 帧确认后恢复真实读数。"""
    st = DeviceState()
    for v in (255, 4):                       # 烧到顶 → 回绕
        feed(st, v)
    seq = [feed(st, 140) for _ in range(5)]
    check("回落前 4 帧仍报饱和", seq[:4] == [TEMP_BYTE_MAX] * 4, seq)
    check("第 5 帧恢复真实值", seq[4] == 140.0, seq)
    check("恢复后清除饱和标记", st.temp_capped is False)


def test_no_false_wrap_on_normal_cooling():
    """正常降温（250 → 200 → 150）不该被误判成回绕。"""
    st = DeviceState()
    got = [feed(st, v) for v in (250, 200, 150, 90, 40)]
    check("正常降温不误判回绕", got == [250.0, 200.0, 150.0, 90.0, 40.0], got)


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


def test_invalid_temp_ignored():
    st = DeviceState()
    st.apply_telemetry({Tag.TEMP_C: 9999.0, Tag.TEMP_VALID: 1})
    check("超范围温度判为无效", st.temp_valid is False)
    st.apply_telemetry({Tag.TEMP_C: 100.0, Tag.TEMP_VALID: 0})
    check("valid=0 时不采信", st.temp_valid is False)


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


def test_temp_raw_only():
    """设备发原始值 + 来源，摄氏度换算完全在上位机（E-038）。"""
    st = DeviceState()
    st.apply_telemetry({Tag.TEMP_RAW: 76, Tag.TEMP_SRC: TEMP_SRC_BYTE, Tag.TEMP_VALID: 1})
    check("byte7 原值 76 → 76℃", st.temp_c == 76.0, st.temp_c)
    check("记录原始值", st.temp_raw == 76, st.temp_raw)
    check("记录来源", st.temp_src == TEMP_SRC_BYTE, st.temp_src)


def test_temp_ntc_converted_on_host():
    """NTC ADC 原始值也由上位机换算，设备不再做 Beta 公式。"""
    half = (1 << NTC_ADC_BITS) // 2          # 分压两侧等阻 → 25℃
    check("ADC 半量程 ≈ 25℃", abs(ntc_raw_to_c(half) - 25.0) < 0.5, ntc_raw_to_c(half))

    st = DeviceState()
    st.apply_telemetry({Tag.TEMP_RAW: half, Tag.TEMP_SRC: TEMP_SRC_NTC, Tag.TEMP_VALID: 1})
    check("NTC 来源走换算而不是直读", abs(st.temp_c - 25.0) < 0.5, st.temp_c)
    check("NTC 值不受 8 位量程约束", st.temp_capped is False)


def test_legacy_temp_c_accepted():
    """升级期间旧固件（≤0.2.2）仍发 TAG_TEMP_C，必须继续能显示。"""
    st = DeviceState()
    st.apply_telemetry({Tag.TEMP_C: 190.0, Tag.TEMP_VALID: 1})
    check("旧固件的 TEMP_C 直接采信", st.temp_c == 190.0, st.temp_c)

    st2 = DeviceState()
    st2.apply_telemetry({Tag.TEMP_RAW: 190, Tag.TEMP_C: 190.0, Tag.TEMP_VALID: 1})
    check("同时有 raw 和 C 时不重复换算", st2.temp_c == 190.0, st2.temp_c)


def main():
    for fn in (test_normal_rise, test_wrap_holds_max, test_recovers_after_cooling,
               test_no_false_wrap_on_normal_cooling, test_flame_inferred_from_temp,
               test_flame_level_zero, test_flame_unknown_before_data,
               test_invalid_temp_ignored, test_level_prefers_host_command,
               test_close_fire_resets_level, test_temp_raw_only,
               test_temp_ntc_converted_on_host, test_legacy_temp_c_accepted):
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
