"""
灶台火力功能测试脚本（带实时温度输出）

用法：
    python test_fire_level.py

输入：
    1 = 大火
    2 = 中火
    3 = 小火
    q = 退出

说明：
    - 设备连接成功后，每秒打印一次左/右灶温度。
    - 温度来自 reader.get_current_temp()，设备固件已完成 255℃ 回绕补偿，
      返回值为真实摄氏度。
"""

import threading
import time
from datetime import datetime

from cooktop_wifi import CooktopReader, protocol as P

PRINT_INTERVAL = 1.0  # 温度打印间隔（秒）


def wait_until_connected(reader: CooktopReader, interval: float = 1.0) -> None:
    """阻塞等待设备连接成功。"""
    print("等待设备连接...")
    while not reader.get_status()["connected"]:
        time.sleep(interval)
    print("设备已连接")


def _fmt_temp(v) -> str:
    return "N/A" if v is None else f"{v:.1f}℃"


def read_temps(reader: CooktopReader):
    """读取左右灶温度，兼容仅返回 left 的情况。"""
    temps = reader.get_current_temp()
    return temps.get("left"), temps.get("right")


def temp_loop(reader: CooktopReader, stop_event: threading.Event) -> None:
    """周期打印温度。"""
    while not stop_event.is_set():
        ts = datetime.now().strftime("%H:%M:%S")
        if not reader.get_status()["connected"]:
            print(f"[{ts}] [温度] 设备未连接")
        else:
            try:
                left, right = read_temps(reader)
                print(f"[{ts}] [温度] 左灶: {_fmt_temp(left)}  右灶: {_fmt_temp(right)}")
            except Exception as exc:
                print(f"[{ts}] [温度] 读取异常: {exc!r}")
        stop_event.wait(PRINT_INTERVAL)


def input_loop(reader: CooktopReader, stop_event: threading.Event) -> None:
    """处理终端命令。"""
    level_map = {
        "1": (P.LEVEL_HIGH, "大火"),
        "2": (P.LEVEL_MID, "中火"),
        "3": (P.LEVEL_LOW, "小火"),
    }

    while not stop_event.is_set():
        try:
            cmd = input("命令> ").strip().lower()
        except EOFError:
            stop_event.set()
            break

        if cmd in ("q", "quit", "exit"):
            stop_event.set()
            break

        if cmd not in level_map:
            print("无效输入，请输入 1、2、3 或 q")
            continue

        level, name = level_map[cmd]
        try:
            res = reader.set_level(level)
            print(f"[命令] {name}: ok={res.ok}, text={res.text}")
        except Exception as exc:
            print(f"[命令] {name} 设置失败，异常: {exc!r}")


def main() -> None:
    reader = CooktopReader()
    stop_event = threading.Event()

    try:
        print("监听地址:", reader.get_status()["listen"])
        wait_until_connected(reader)

        print("输入 1=大火, 2=中火, 3=小火, q=退出")

        temp_thread = threading.Thread(
            target=temp_loop, args=(reader, stop_event), daemon=True
        )
        input_thread = threading.Thread(
            target=input_loop, args=(reader, stop_event), daemon=True
        )

        temp_thread.start()
        input_thread.start()

        # 主线程等待退出信号
        while not stop_event.is_set():
            time.sleep(0.2)

        temp_thread.join(timeout=2)
        input_thread.join(timeout=2)

    except KeyboardInterrupt:
        print("\n用户中断，退出测试")
    finally:
        stop_event.set()
        reader.close()
        print("已关闭 reader")


if __name__ == "__main__":
    main()