"""固件静态自检（不编译、不需要 ESP-IDF，纯标准库）。

用途：本项目约定「设备由用户手动编译烧录」，改完固件没法在本机 build 时，
先用这个脚本挡掉最容易出现的低级错误：

1. E-052 类问题：Kconfig 里定义了但代码从没读取的「调了没用」配置项；
   以及代码引用了 Kconfig 里根本不存在的 CONFIG_ 符号。
2. E-002 类问题：bool 型 Kconfig 被当成数值用（只能 #ifdef / defined）。
3. 带 depends on 的配置项被引用到条件编译块之外（未启用时 sdkconfig.h 不定义，
   编译直接报 undeclared）。
4. 新增函数的声明 / 定义 / 调用是否成套。
5. 括号、花括号配平（剔除字符串与注释后粗检）。
6. main 用了 gpio.h 时 REQUIRES 必须含 driver。
7. 菜单 5 规格：EN 连按 / GPIO 长按已彻底删除；超时默认 30 s、
   LED 默认 3 Hz / GPIO2，且这些项都可在 menuconfig 里改（有 range）。
8. E-062：保持模式必须能被「上位机恢复」提前关掉，且带在线防抖与并发保护。

运行：
    D:/Anaconda/envs/tempcontrol/python.exe firmware_heater/tests/check_static.py
"""

from __future__ import annotations

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KCONFIG = os.path.join(ROOT, "main", "Kconfig.projbuild")

SOURCES = [os.path.join(ROOT, "main", "app_main.c")]
for comp in sorted(os.listdir(os.path.join(ROOT, "components"))):
    d = os.path.join(ROOT, "components", comp)
    if not os.path.isdir(d):
        continue
    for fn in sorted(os.listdir(d)):
        if fn.endswith(".c"):
            SOURCES.append(os.path.join(d, fn))
    inc = os.path.join(d, "include")
    if os.path.isdir(inc):
        for fn in sorted(os.listdir(inc)):
            if fn.endswith(".h"):
                SOURCES.append(os.path.join(inc, fn))


def read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def parse_kconfig(text: str):
    """返回 {name: {'type':..., 'depends': set()}}。"""
    out = {}
    cur = None
    for raw in text.split("\n"):
        m = re.match(r"^\s*config\s+(APP_[A-Z0-9_]+)", raw)
        if m:
            cur = m.group(1)
            out[cur] = {"type": "?", "depends": set()}
            continue
        if cur is None:
            continue
        m = re.match(r'^\s*(bool|int|string|choice|hex)\b', raw)
        if m and out[cur]["type"] == "?":
            out[cur]["type"] = m.group(1)
        m = re.match(r"^\s*depends on\s+([A-Za-z0-9_]+)", raw)
        if m:
            out[cur]["depends"].add(m.group(1))
    return out


def kconfig_block(text: str, name: str) -> str:
    """取出某个 config 块的原文（到下一个同级 config/menu/endmenu 为止）。"""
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


def strip_literals(text: str) -> str:
    """去掉字符串、字符常量与注释，避免把里面的括号/单词算进来。"""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"//[^\n]*", " ", text)
    text = re.sub(r'"(?:\\.|[^"\\])*"', '""', text)
    text = re.sub(r"'(?:\\.|[^'\\])*'", "''", text)
    return text


def guarded_ranges(text: str, macro: str) -> list:
    """找出 #ifdef/#if defined(macro) ... #endif 覆盖的行号区间。

    用完整的条件编译栈，避免块内嵌套的 #ifdef 把外层 #endif 提前消费掉。
    """
    lines = text.split("\n")
    ranges, stack = [], []
    for i, line in enumerate(lines, 1):
        s = line.strip()
        if s.startswith("#if"):
            is_target = (macro in s and
                         (s.startswith("#ifdef " + macro) or "defined" in s))
            stack.append((is_target, i))
        elif s.startswith("#endif") and stack:
            is_target, start = stack.pop()
            if is_target:
                ranges.append((start, i))
    return ranges


def main() -> int:
    problems = []
    kc_text = read(KCONFIG)
    kc = parse_kconfig(kc_text)

    all_text = {p: read(p) for p in SOURCES}
    joined = "\n".join(all_text.values())
    clean = strip_literals(joined)

    # --- 1) 代码引用的 CONFIG_APP_* 必须都在 Kconfig 定义 ---
    used = set(re.findall(r"\bCONFIG_(APP_[A-Z0-9_]+)\b", clean))
    known = set(kc)
    ghost = sorted(used - known)
    if ghost:
        problems.append("代码引用了 Kconfig 未定义的符号：%s" % ghost)

    # choice 默认项走 else 分支、日志级别 choice 是历史遗留（见故障排查未闭环表）
    known_exempt = {
        "APP_HEATER_RX_LAYOUT_AUTO",     # choice 默认项，代码用 SHORT/EXT/else 三分支
        "APP_LOG_LEVEL_ERROR",           # 既有遗留：choice 定义了但代码从未读取
        "APP_LOG_LEVEL_WARN",
        "APP_LOG_LEVEL_INFO",
        "APP_LOG_LEVEL_DEBUG",
    }
    unused = sorted((known - used) - known_exempt)
    if unused:
        problems.append("Kconfig 定义但代码从未读取（E-052）：%s" % unused)
    exempt_hit = sorted((known - used) & known_exempt)
    if exempt_hit:
        print("已知豁免 %d 项（历史遗留，已登记）：%s" % (len(exempt_hit), exempt_hit))

    # --- 2) bool 不能当数值用 ---
    # 注意：`#if CONFIG_BOOL` 是合法的预处理条件包含（未定义按 0），不算「当值用」；
    # 真正危险的是赋值/比较/算术上下文（E-002 指的是后者）。
    bools = {k for k, v in kc.items() if v["type"] == "bool"}
    for name in bools:
        bad = re.findall(
            r"\bif\s*\(\s*CONFIG_%s\s*\)|=\s*CONFIG_%s\b|\bCONFIG_%s\s*[+\-*/]"
            % (name, name, name), clean)
        if bad:
            problems.append("bool 配置 %s 被当数值用（E-002）：%s" % (name, bad[:2]))

    # --- 3) depends on 的项只能在对应的 #ifdef 块里引用 ---
    for name, meta in kc.items():
        for dep in meta["depends"]:
            macro = "CONFIG_" + dep
            ranges = []
            for p, txt in all_text.items():
                ranges += [(r, p) for r in guarded_ranges(txt, macro)]
            if not ranges and ("CONFIG_" + name) in clean:
                problems.append("%s 依赖 %s，但代码里找不到 %s 的条件编译块"
                                % (name, dep, macro))
                continue
            for p, txt in all_text.items():
                for i, line in enumerate(txt.split("\n"), 1):
                    if ("CONFIG_" + name) not in line or line.strip().startswith("/*"):
                        continue
                    if not any(lo <= i <= hi and pp == p
                               for (lo, hi), pp in ranges):
                        problems.append(
                            "%s:%d 在 %s 块外引用了 %s（未启用时不定义）"
                            % (os.path.relpath(p, ROOT), i, macro, name))

    # --- 4) 新增 API 声明/定义/调用成套 ---
    apis = ["ctrl_srv_set_target", "ble_prov_set_applied_cb", "ble_prov_set_reason"]
    hdr_paths = [p for p in SOURCES if p.endswith(".h")]
    c_paths = [p for p in SOURCES if p.endswith(".c")]
    for api in apis:
        decl = sum(1 for p in hdr_paths
                   if re.search(r"\b%s\s*\(" % api, read(p)))
        defn = sum(1 for p in c_paths      # 定义只在 .c 里找，别把 .h 声明算两遍
                   if re.search(r"^\s*(?:void|esp_err_t|bool|int)\s+%s\s*\(" % api,
                                read(p), re.M))
        calls = len(re.findall(r"\b%s\s*\(" % api, clean)) - decl - defn
        if decl < 1 or defn < 1 or calls < 1:
            problems.append("API %s 不成套：声明=%d 定义=%d 调用=%d"
                            % (api, decl, defn, calls))

    # --- 5) 括号/花括号配平 ---
    for p, txt in all_text.items():
        c = strip_literals(txt)
        for op, cl, label in (("(", ")", "圆括号"), ("{", "}", "花括号")):
            d = c.count(op) - c.count(cl)
            if d != 0:
                problems.append("%s %s 不配平（差 %d）"
                                % (os.path.relpath(p, ROOT), label, d))

    # --- 6) main 的 REQUIRES 必须含 driver（gpio.h） ---
    cmake = read(os.path.join(ROOT, "main", "CMakeLists.txt"))
    if "driver/gpio.h" in read(os.path.join(ROOT, "main", "app_main.c")) \
            and not re.search(r"\bdriver\b", cmake):
        problems.append("app_main.c 用 gpio.h 但 main/CMakeLists.txt 没 REQUIRES driver")

    # --- 7) 菜单 5 规格：删除两种按键触发 + 新默认值 + 可配置范围 ---
    removed = [
        "APP_PROV_RESET_SEQ_COUNT", "APP_PROV_RESET_SEQ_WINDOW_SEC",
        "APP_PROV_BUTTON_ENABLE", "APP_PROV_BUTTON_GPIO",
        "APP_PROV_BUTTON_HOLD_SEC", "APP_PROV_BUTTON_ACTIVE_LOW",
    ]
    app_main_txt = read(os.path.join(ROOT, "main", "app_main.c"))
    for name in removed:
        if ("config " + name) in kc_text or ("CONFIG_" + name) in clean:
            problems.append("已删除的配网触发方式仍残留：%s" % name)
    for token in ("prov_button_task", "s_seq_magic", "PROV_SEQ_MAGIC"):
        if token in app_main_txt:
            problems.append("app_main.c 仍有旧按键/连按触发代码：%s" % token)

    for name, want in (("APP_PROV_HOST_TIMEOUT_SEC", "30"),
                       ("APP_PROV_LED_GPIO", "2"),
                       ("APP_PROV_LED_BLINK_HZ", "3")):
        blk = kconfig_block(kc_text, name)
        if not blk:
            problems.append("菜单 5 缺少配置项 %s" % name)
            continue
        m = re.search(r"^\s*default\s+(\S+)", blk, re.M)
        if not m or m.group(1) != want:
            problems.append("%s 默认值应为 %s，实际 %s"
                            % (name, want, m.group(1) if m else "缺失"))
        if not re.search(r"^\s*range\s+\d+\s+\d+", blk, re.M):
            problems.append("%s 缺少 range，menuconfig 里无法配置取值" % name)
        if ("CONFIG_" + name) not in clean:
            problems.append("%s 定义了但代码没读取（E-052）" % name)

    for token in ("prov_led_init", "prov_led_task", "prov_led_write",
                  "ble_prov_active()", "CONFIG_APP_PROV_LED_ACTIVE_LOW",
                  "xTaskCreate(prov_led_task"):
        if token not in app_main_txt:
            problems.append("app_main.c 缺少配网指示灯实现：%s" % token)

    # --- 8) E-062：配网期间上位机恢复 → 自动退出，不能只等 HOLD_SEC 超时 ---
    for token in ("prov_maybe_close_on_link", "s_link_ok_ticks",
                  "prov_maybe_close_on_link(online)"):
        if token not in app_main_txt:
            problems.append("app_main.c 缺少 E-062 自动退出配网逻辑：%s" % token)
    m = re.search(r"static void prov_maybe_close_on_link\(bool online\)([\s\S]*?)\n\}",
                  app_main_txt)
    if not m:
        problems.append("找不到 prov_maybe_close_on_link() 定义")
    else:
        body = m.group(1)
        for token in ("s_prov_hold", "s_prov_starting", "s_link_ok_ticks",
                      "ble_prov_stop()", "s_prov_hold_until_us = 0"):
            if token not in body:
                problems.append("自动退出配网函数缺少 %s" % token)
        if not re.search(r"\+\+\s*s_link_ok_ticks\s*<\s*2", body):
            problems.append("自动退出配网缺少连续在线防抖（< 2 拍不关）")
        if "prov_hold_arm" in app_main_txt:
            arm = re.search(r"static void prov_hold_arm\(void\)([\s\S]*?)\n\}",
                            app_main_txt)
            if arm and "s_link_ok_ticks = 0" not in arm.group(1):
                problems.append("开启新一轮保持模式时没清零在线防抖计数")

    print("扫描 %d 个源文件 / %d 个 Kconfig 项，代码引用 %d 个 CONFIG_ 符号"
          % (len(SOURCES), len(kc), len(used)))
    if problems:
        print("\n发现 %d 个问题：" % len(problems))
        for x in problems:
            print("  - " + x)
        return 1
    print("静态自检全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
