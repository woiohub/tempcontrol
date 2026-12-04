"""摄像头节点固件静态自检（不编译、不需要 ESP-IDF，纯标准库）。

用途：本项目约定「设备由用户手动编译烧录」，改完固件没法在本机 build 时，
先用这个脚本挡掉最容易出现的低级错误：

1. 代码引用的 CONFIG_APP_* 必须都在 Kconfig 定义；Kconfig 定义的项必须被读取
   （choice 默认项 / 历史遗留日志级别见 KNOWN_EXEMPT）。
2. bool 型 Kconfig 被当成数值用（只能 #ifdef / defined）。
3. 新增 API 的声明 / 定义 / 调用是否成套。
4. 括号、花括号配平（剔除字符串与注释后粗检）。
5. app_main.c 用 gpio.h 时 main/CMakeLists.txt 必须 REQUIRES driver。
6. 菜单 5 规格（E-063）：超时默认 15 s、LED 默认 GPIO2 / 3 Hz、HOLD 600 s，
   且都带 range 可在 menuconfig 里改；旧版 `static bool spawned` 已删除。
7. E-062 护栏：保持模式必须能被「上位机恢复」提前关掉（防抖 + 并发保护）；
   ble_prov 必须回调双通道热更新、STA 文本带 note=。

运行：
    D:/Anaconda/envs/tempcontrol/python.exe firmware/tests/check_static.py
"""

from __future__ import annotations

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KCONFIG = os.path.join(ROOT, "main", "Kconfig.projbuild")
CMAKE = os.path.join(ROOT, "main", "CMakeLists.txt")
APP_MAIN = os.path.join(ROOT, "main", "app_main.c")

KNOWN_EXEMPT = {
    "APP_CAM_FRAMESIZE_QVGA",     # choice 默认项，代码用 QQVGA/CIF/VGA/else 分支
    "APP_CAM_SENSOR_OV2640",      # choice 分支，默认 SC030IOT
    "APP_LOG_LEVEL_ERROR",        # 历史遗留：choice 定义了但代码从未读取
    "APP_LOG_LEVEL_WARN",
    "APP_LOG_LEVEL_INFO",
    "APP_LOG_LEVEL_DEBUG",
}


def read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def collect_sources() -> list:
    out = []
    for top in ("main", "components"):
        for base, _dirs, files in os.walk(os.path.join(ROOT, top)):
            for fn in sorted(files):
                if fn.endswith((".c", ".h")):
                    out.append(os.path.join(base, fn))
    return out


def parse_kconfig(text: str):
    """返回 {name: {'type':...}}。"""
    out, cur = {}, None
    for raw in text.split("\n"):
        m = re.match(r"^\s*config\s+(APP_[A-Z0-9_]+)", raw)
        if m:
            cur = m.group(1)
            out[cur] = {"type": "?"}
            continue
        if cur is None:
            continue
        m = re.match(r"^\s*(bool|int|string|choice|hex)\b", raw)
        if m and out[cur]["type"] == "?":
            out[cur]["type"] = m.group(1)
    return out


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


def strip_literals(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"//[^\n]*", " ", text)
    text = re.sub(r'"(?:\\.|[^"\\])*"', '""', text)
    text = re.sub(r"'(?:\\.|[^'\\])*'", "''", text)
    return text


def main() -> int:
    problems = []
    kc_text = read(KCONFIG)
    kc = parse_kconfig(kc_text)
    sources = collect_sources()
    all_text = {p: read(p) for p in sources}
    joined = "\n".join(all_text.values())
    clean = strip_literals(joined)
    app_main = read(APP_MAIN)

    # --- 1) CONFIG_ 双向一致 ---
    used = set(re.findall(r"\bCONFIG_(APP_[A-Z0-9_]+)\b", clean))
    known = set(kc)
    ghost = sorted(used - known)
    if ghost:
        problems.append("代码引用了 Kconfig 未定义的符号：%s" % ghost)
    unused = sorted((known - used) - KNOWN_EXEMPT)
    if unused:
        problems.append("Kconfig 定义但代码从未读取（E-052）：%s" % unused)
    exempt_hit = sorted((known - used) & KNOWN_EXEMPT)
    if exempt_hit:
        print("已知豁免 %d 项（choice 默认项 / 历史遗留）：%s"
              % (len(exempt_hit), exempt_hit))

    # --- 2) bool 不能当数值用 ---
    bools = {k for k, v in kc.items() if v["type"] == "bool"}
    for name in bools:
        bad = re.findall(
            r"\bif\s*\(\s*CONFIG_%s\s*\)|=\s*CONFIG_%s\b|\bCONFIG_%s\s*[+\-*/]"
            % (name, name, name), clean)
        if bad:
            problems.append("bool 配置 %s 被当数值用（E-002）：%s" % (name, bad[:2]))

    # --- 3) 新增 API 声明/定义/调用成套 ---
    apis = ["ctrl_srv_set_target", "video_srv_set_target",
            "ble_prov_set_applied_cb", "ble_prov_set_reason"]
    hdrs = [p for p in sources if p.endswith(".h")]
    csrc = [p for p in sources if p.endswith(".c")]
    for api in apis:
        decl = sum(1 for p in hdrs if re.search(r"\b%s\s*\(" % api, read(p)))
        defn = sum(1 for p in csrc
                   if re.search(r"^\s*(?:void|esp_err_t|bool|int)\s+%s\s*\(" % api,
                                read(p), re.M))
        calls = len(re.findall(r"\b%s\s*\(" % api, clean)) - decl - defn
        if decl < 1 or defn < 1 or calls < 1:
            problems.append("API %s 不成套：声明=%d 定义=%d 调用=%d"
                            % (api, decl, defn, calls))

    # --- 4) 括号 / 花括号配平 ---
    for p, txt in all_text.items():
        c = strip_literals(txt)
        for op, cl, label in (("(", ")", "圆括号"), ("{", "}", "花括号")):
            d = c.count(op) - c.count(cl)
            if d != 0:
                problems.append("%s %s 不配平（差 %d）"
                                % (os.path.relpath(p, ROOT), label, d))

    # --- 5) gpio.h 需要 driver ---
    cmake = read(CMAKE)
    if "driver/gpio.h" in app_main and not re.search(r"\bdriver\b", cmake):
        problems.append("app_main.c 用 gpio.h 但 main/CMakeLists.txt 没 REQUIRES driver")

    # --- 6) 菜单 5 规格（E-063） ---
    for name, want in (("APP_PROV_HOST_TIMEOUT_SEC", "15"),
                       ("APP_PROV_LED_GPIO", "2"),
                       ("APP_PROV_LED_BLINK_HZ", "3"),
                       ("APP_PROV_LED_ACTIVE_LOW", "n"),
                       ("APP_PROV_HOLD_SEC", "600")):
        blk = kconfig_block(kc_text, name)
        if not blk:
            problems.append("菜单 5 缺少配置项 %s" % name)
            continue
        m = re.search(r"^\s*default\s+(\S+)", blk, re.M)
        if not m or m.group(1) != want:
            problems.append("%s 默认值应为 %s，实际 %s"
                            % (name, want, m.group(1) if m else "缺失"))
        if name != "APP_PROV_LED_ACTIVE_LOW" and \
                not re.search(r"^\s*range\s+-?\d+\s+\d+", blk, re.M):
            problems.append("%s 缺少 range，menuconfig 里无法配置取值" % name)
        if ("CONFIG_" + name) not in clean:
            problems.append("%s 定义了但代码没读取（E-052）" % name)
    if 'menu "5. 自动配网触发与配网指示灯"' not in kc_text:
        problems.append("Kconfig 缺少菜单 5")
    # 只匹配真正的声明，别把注释里「替代旧版 static bool spawned」算成残留
    if re.search(r"^\s*static\s+bool\s+spawned\s*;", app_main, re.M):
        problems.append("on_need_prov 仍用一次性 spawned 标志，二次触发会被吞")

    # --- 7) 保持模式提前退出 + 双通道热更新 + LED ---
    for token in ("prov_maybe_close_on_link", "s_link_ok_ticks",
                  "prov_maybe_close_on_link(online)"):
        if token not in app_main:
            problems.append("app_main.c 缺少 E-062 自动退出配网逻辑：%s" % token)
    m = re.search(r"static void prov_maybe_close_on_link\(bool online\)([\s\S]*?)\n\}",
                  app_main)
    if not m:
        problems.append("找不到 prov_maybe_close_on_link() 定义")
    else:
        body = m.group(1)
        for token in ("s_prov_hold", "s_prov_starting", "s_link_ok_ticks",
                      "ble_prov_stop()", "s_prov_hold_until_us = 0"):
            if token not in body:
                problems.append("自动退出配网函数缺少 %s" % token)
        if not re.search(r"\+\+\s*s_link_ok_ticks\s*<\s*2", body):
            problems.append("自动退出配网缺少连续在线防抖")

    for token in ("prov_led_init", "prov_led_task", "prov_led_write",
                  "ble_prov_active()", "CONFIG_APP_PROV_LED_ACTIVE_LOW",
                  "xTaskCreate(prov_led_task"):
        if token not in app_main:
            problems.append("app_main.c 缺少配网指示灯实现：%s" % token)

    ble_c = read(os.path.join(ROOT, "components", "ble_prov", "ble_prov.c"))
    if "note=%s" not in ble_c:
        problems.append("ble_prov.c 的 STA 状态文本缺少 note=")
    if not re.search(r"s_applied_cb\(now\.host_ip,\s*now\.ctrl_port,\s*now\.video_port\)",
                     ble_c):
        problems.append("ble_prov.c 没有把 host/ctrl/video 一起回调给上层热更新")
    if not re.search(r"ctrl_srv_set_target\(host_ip,\s*ctrl_port\)", app_main) or \
            not re.search(r"video_srv_set_target\(host_ip,\s*video_port\)", app_main):
        problems.append("app_main.c 没有同时热更新控制与视频目标")

    print("扫描 %d 个源文件 / %d 个 Kconfig 项，代码引用 %d 个 CONFIG_ 符号"
          % (len(sources), len(kc), len(used)))
    if problems:
        print("\n发现 %d 个问题：" % len(problems))
        for x in problems:
            print("  - " + x)
        return 1
    print("静态自检全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
