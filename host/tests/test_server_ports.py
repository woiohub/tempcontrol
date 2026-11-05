"""监听端口自检：视频端口必须恒为「控制端口 + 1」。

回归的 bug（E-029）：`startServer()` 曾优先取**设备快照里的 video_port**，
而 `_configLoadedApply()` 还会在收到 CONFIG_SNAPSHOT 后把监听端口热改成设备报的值。
一旦控制端口恰好等于快照里的视频端口（例如都是 8081），两个通道就抢同一个端口：
视频线程 bind 成功并接上设备，控制端每 3 秒 EADDRINUSE ——
现场表现是"视频有画面、主机永远离线、日志刷屏"。这个用例把它钉死。

运行：cd host && python tests/test_server_ports.py
"""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from PySide6.QtCore import QCoreApplication, QSettings  # noqa: E402

from app.bridge import Bridge                                   # noqa: E402
from app.core.config_store import APP, ORG, ConfigStore        # noqa: E402

_fails: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        _fails.append(msg)
        print(f"[FAIL] {msg}")
    else:
        print(f"[ok]   {msg}")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="ports_")
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, tmp)

    app = QCoreApplication(sys.argv)  # noqa: F841  （QTimer/Signal 需要事件循环对象）

    store = ConfigStore(
        QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORG, APP))
    # 模拟"设备快照里存着旧端口 8080/8081"
    store.save_device_config({"ctrl_port": 8080, "video_port": 8081})

    bridge = Bridge(object(), store)

    ctrl_port = 18020
    bridge.startServer("127.0.0.1", ctrl_port)

    check(bridge._ctrl._port == ctrl_port,                      # noqa: SLF001
          f"控制通道使用 {ctrl_port}（实际 {bridge._ctrl._port}）")   # noqa: SLF001
    check(bridge._video._port == ctrl_port + 1,                  # noqa: SLF001
          f"视频通道 = 控制+1 = {ctrl_port + 1}，未被设备快照 8081 带偏"
          f"（实际 {bridge._video._port}）")                       # noqa: SLF001
    check(bridge._video_port == ctrl_port + 1,                   # noqa: SLF001
          f"对外暴露的 videoPort = {ctrl_port + 1}（实际 {bridge._video_port}）")  # noqa: SLF001

    # 收到设备快照（video_port=8081）后，监听端口不能被热改
    bridge._configLoadedApply({"ctrl_port": 8080, "video_port": 8081})  # noqa: SLF001
    check(bridge._video._port == ctrl_port + 1,                  # noqa: SLF001
          "收到 CONFIG_SNAPSHOT 后视频监听端口保持不变"
          f"（实际 {bridge._video._port}）")                       # noqa: SLF001

    # 重复 startServer（用户点两次「重连」、或配置变更后重新监听）必须仍然在监听。
    # 旧实现会 cancel 掉主任务 → 线程直接退出 → 端口静默消失（E-030）
    def port_open(p: int, timeout: float = 0.6) -> bool:
        try:
            socket.create_connection(("127.0.0.1", p), timeout=timeout).close()
            return True
        except OSError:
            return False

    restart_port = 18030
    bridge.stopServer()
    bridge.startServer("127.0.0.1", restart_port)
    time.sleep(0.9)
    check(port_open(restart_port), f"首次监听 {restart_port} 可连接")

    bridge.startServer("127.0.0.1", restart_port)   # 二次调用 = _restart
    time.sleep(0.9)
    check(port_open(restart_port),
          f"重复 startServer 后 {restart_port} 仍在监听（旧实现此处会永久失效）")

    bridge.stopServer()
    time.sleep(0.5)
    check(not port_open(restart_port, 0.3), "stopServer 后端口已关闭")

    # 换端口（不先 stopServer）：控制与视频都必须切到新端口，旧端口释放。
    # 旧 `VideoServer.start_server()` 在"已运行"时只改字段、不重建 socket，
    # 结果控制换了端口、视频还钉在旧端口，设备两条连接必有一条连不上（E-034）。
    switch_from, switch_to = 18040, 18050
    bridge.startServer("127.0.0.1", switch_from)
    time.sleep(0.9)
    check(port_open(switch_from) and port_open(switch_from + 1),
          f"{switch_from} / {switch_from + 1} 均在监听")

    bridge.startServer("127.0.0.1", switch_to)
    time.sleep(1.4)
    check(port_open(switch_to), f"换端口后控制 {switch_to} 在监听")
    check(port_open(switch_to + 1), f"换端口后视频 {switch_to + 1} 在监听")
    check(not port_open(switch_from, 0.3), f"旧控制端口 {switch_from} 已释放")
    check(not port_open(switch_from + 1, 0.3), f"旧视频端口 {switch_from + 1} 已释放")

    # 控制端口 65535 时没有 +1 可用，必须拒绝而不是绑到 65536
    bridge.startServer("127.0.0.1", restart_port)
    before = bridge._ctrl._port                                    # noqa: SLF001
    bridge.startServer("127.0.0.1", 65535)
    check(bridge._ctrl._port == before,
          "端口 65535 被拒绝（不会派生出非法的 65536）")

    bridge.shutdown()

    if _fails:
        print(f"\nFAILED: {len(_fails)} 项")
        return 1
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
