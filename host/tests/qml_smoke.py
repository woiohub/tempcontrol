"""QML 离屏冒烟：不弹窗口也能把 QML 的类型/语法/绑定错误一次性扫出来。

用法（需已 `pip install -r requirements.txt`）：

    python tests/qml_smoke.py

退出码 0 = 加载成功；2 = 有 QML 错误（stderr 会给出文件与行号）。
脚本会把 QSettings 重定向到临时目录，不污染真实配置。
"""

from __future__ import annotations

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMetaObject, QObject, QSettings, Qt, QTimer, QUrl, qInstallMessageHandler
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from app.bridge import Bridge              # noqa: E402
from app.core import protocol as P        # noqa: E402
from app.core.config_store import APP, ORG, ConfigStore  # noqa: E402
from app.core.safety import AlarmEvent    # noqa: E402
from app.video_provider import VideoImageProvider  # noqa: E402

_messages: list[str] = []


def _handler(mode, context, message):
    _messages.append(message)
    print(message, file=sys.stderr)


def _telemetry(i: int) -> dict:
    """构造一帧遥测，喂给 Bridge 以触发全部数据绑定（温度曲线、档位、FPS…）。"""
    return {
        P.Tag.TEMP_RAW: 1500 + i * 3,
        P.Tag.TEMP_C: 180.0 + i * 1.5,
        P.Tag.TEMP_VALID: 1,
        P.Tag.FLAME: 1,
        P.Tag.LEVEL: P.LEVEL_MID,
        P.Tag.FPS_ACTUAL: 14.2,
        P.Tag.CFG_FPS: 15,
        P.Tag.RSSI: -44,
        P.Tag.WIFI_SSID: "woio",
        P.Tag.IP_ADDR: "10.246.1.45",
        P.Tag.UART_ERR: 0,
        P.Tag.DROP_COUNT: 0,
        P.Tag.SEND_ERR: 0,
        P.Tag.UPTIME_MS: 5000 + i * 100,
        P.Tag.BOOT_MS: 5000 + i * 100,
        P.Tag.UNIX_MS: 1790000000000 + i * 100,
    }


def _check_flat_buttons() -> list[str]:
    """禁止在 FlatButton / FlatCheckBox 之外裸用 `flat: true` 与 `CheckBox`。

    Qt Quick Controls 的 Basic 样式对 flat 按钮沿用调色板默认文字色（深灰），
    复选框的指示器则是纯白方块 + 深色字——深色主题下就是"深字压深底"，
    整排操作按钮和选项几乎不可见（E-031、E-034）。
    要做扁平按钮请用 `FlatButton { th: theme }`，复选框用 `FlatCheckBox { th: theme }`。
    """
    import re

    bad: list[str] = []
    qml_root = os.path.join(BASE, "app", "ui", "qml")
    for root, _dirs, files in os.walk(qml_root):
        for name in files:
            if not name.endswith(".qml"):
                continue
            if name in ("FlatButton.qml", "FlatCheckBox.qml"):
                continue
            path = os.path.join(root, name)
            with open(path, encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    code = line.split("//")[0]
                    rel = os.path.relpath(path, BASE)
                    if "flat: true" in code:
                        bad.append(f"{rel}:{lineno} 裸用 flat:true，请改用 FlatButton")
                    if re.search(r"(^|[^.\w])CheckBox\s*\{", code):
                        bad.append(f"{rel}:{lineno} 裸用 CheckBox，请改用 FlatCheckBox")
    return bad


def _check_dark_surface_text() -> list[str]:
    """视频区底色恒为深色，里面不能再用主题文字色。

    `VideoPane.qml` 的画面区/参数角标背景是黑或半透明黑（与主题无关）。
    浅色主题下 `theme.text` 是深灰，压上去就是"深字压黑底"，
    中断提示与参数标签几乎读不出来（E-039）。
    """
    import re

    path = os.path.join(BASE, "app", "ui", "qml", "components", "VideoPane.qml")
    bad: list[str] = []
    if not os.path.exists(path):
        return bad
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            code = line.split("//")[0]
            if re.search(r"color:\s*theme\.(text2?|disabled|warning)\b", code):
                bad.append(f"VideoPane.qml:{lineno} 深色画面上用了主题文字色，请改用固定浅色")
    return bad


def _check_backend_bindings(bridge: Bridge) -> list[str]:
    """扫描 QML 里所有 `backend.xxx`，校验它在 Bridge 上真实存在。

    这类残留最阴险：重命名/删除 Slot 后 QML 不会在加载期报错，只有用户点到那个
    按钮时才抛 `AttributeError`（或 `backend.xxx is not a function`）。
    典型例子见 E-026：架构反转后 `main.py` 仍在调已删除的 connectDevice。
    """
    import re

    pattern = re.compile(r"\bbackend\.([A-Za-z_]\w*)")
    missing: list[str] = []
    qml_root = os.path.join(BASE, "app", "ui", "qml")
    for root, _dirs, files in os.walk(qml_root):
        for name in files:
            if not name.endswith(".qml"):
                continue
            path = os.path.join(root, name)
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            for attr in sorted(set(pattern.findall(text))):
                if not hasattr(bridge, attr):
                    rel = os.path.relpath(path, BASE)
                    missing.append(f"{rel}: backend.{attr} 在 Bridge 上不存在")
    return missing


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="qml_smoke_")
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, tmp)

    app = QGuiApplication(sys.argv)
    app.setApplicationName("qml-smoke")
    app.setOrganizationName("StoveVisionSmoke")
    qInstallMessageHandler(_handler)

    QQuickStyle.setStyle("Basic")

    engine = QQmlApplicationEngine()
    provider = VideoImageProvider()
    engine.addImageProvider("video", provider)

    # QSettings 必须显式构造为 IniFormat + UserScope：PySide6 的
    # `QSettings(org, app)` 走 NativeFormat，会无视上面的 setPath，
    # 导致冒烟把临时端口写进真实注册表（E-028）。
    store = ConfigStore(
        QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORG, APP))
    settings_file = store._s.fileName()  # noqa: SLF001
    # Qt 返回的路径可能是正斜杠，比较前统一分隔符与大小写
    norm = lambda p: os.path.normcase(str(p).replace("\\", "/"))  # noqa: E731
    if not norm(settings_file).startswith(norm(tmp)):
        print(f"[fail] 配置未隔离：QSettings 落在 {settings_file}，本应在 {tmp}", file=sys.stderr)
        return 2
    bridge = Bridge(provider, store)

    # 静态检查：QML 引用的每一个 backend 成员都必须存在
    binding_errors = _check_backend_bindings(bridge)
    for msg in binding_errors:
        print(f"[fail] {msg}", file=sys.stderr)

    # 静态检查：扁平按钮必须走主题化组件（否则深色主题下文字看不见）
    style_errors = _check_flat_buttons()
    # 静态检查：深色画面里不能反向使用主题文字色（浅色主题下会变成黑底黑字）
    style_errors += _check_dark_surface_text()
    for msg in style_errors:
        print(f"[fail] {msg}", file=sys.stderr)

    engine.rootContext().setContextProperty("backend", bridge)

    engine.load(QUrl.fromLocalFile(os.path.join(BASE, "app", "ui", "qml", "Main.qml")))
    ok = bool(engine.rootObjects())

    # 喂数据：让温度曲线、档位按钮、FPS 与告警卡片的数据绑定真正求值一次
    for i in range(8):
        QTimer.singleShot(100 + i * 100, lambda i=i: bridge._on_telemetry(_telemetry(i)))  # noqa: SLF001
    QTimer.singleShot(900, lambda: bridge._on_alarm(  # noqa: SLF001
        AlarmEvent(275.5, 250.0, P.LEVEL_HIGH, "downgraded", P.LEVEL_MID)))
    QTimer.singleShot(1000, lambda: bridge._on_alarm(  # noqa: SLF001
        AlarmEvent(288.0, 250.0, P.LEVEL_LOW, "manual_only", None)))
    QTimer.singleShot(1100, bridge._on_alarm_clear)  # noqa: SLF001

    # 蓝牙配网抽屉：注入两条扫描结果，强制 delegate 的表达式求值
    # （含"未广播名称 + 服务匹配"与"有名字 + 旧固件"两种分支，见 E-019）
    QTimer.singleShot(1200, lambda: bridge._on_ble_scan([  # noqa: SLF001
        {"name": "camera-tempdetect-7B3C", "address": "28:84:85:45:7B:3E",
         "rssi": -38, "matched": "name"},
        {"name": "(未广播名称)", "address": "3E:0E:91:B4:DA:C3",
         "rssi": 0, "matched": "service"},
    ]))

    # 走一遍 main.py 的启动路径：开始监听 → 停止监听。
    # 端口用 127.0.0.1 + 高位端口，不触发防火墙弹窗、不与真实实例抢 8080。
    runtime_errors: list[str] = []

    def _roundtrip() -> None:
        try:
            bridge.startServer("127.0.0.1", 18099)
            bridge.stopServer()
        except Exception as exc:  # noqa: BLE001
            runtime_errors.append(f"startServer/stopServer 抛异常：{type(exc).__name__}: {exc}")

    QTimer.singleShot(1300, _roundtrip)

    def _open_panels() -> None:
        """打开录制对话框与设置抽屉，让"保存目录"相关绑定真正求值。

        这类面板的绑定只在用户点开时求值——不主动打开就等于没测（E-032）。
        """
        roots = engine.rootObjects()
        if not roots:
            runtime_errors.append("没有根对象，无法验证面板")
            return
        root = roots[0]

        def panel(name: str):
            obj = root.findChild(QObject, name)
            if obj is None:
                runtime_errors.append(f"找不到面板 {name}（objectName 是否丢失？）")
            return obj

        for name in ("recordDialog", "settingsDrawer"):
            obj = panel(name)
            if obj is None:
                continue
            try:
                QMetaObject.invokeMethod(obj, "open", Qt.ConnectionType.DirectConnection)
            except Exception as exc:  # noqa: BLE001
                runtime_errors.append(f"{name}.open 失败：{type(exc).__name__}: {exc}")

        # 目录预览必须算得出来，且预览阶段不能顺手建目录
        probe_root = os.path.join(tempfile.gettempdir(), "stove_preview_probe")
        for mask in (1, 2, 3, 15):
            try:
                got = bridge.previewRecordDir(probe_root, mask)
                if not got or not got.startswith(probe_root):
                    runtime_errors.append(f"previewRecordDir({mask}) 结果异常：{got}")
            except Exception as exc:  # noqa: BLE001
                runtime_errors.append(f"previewRecordDir({mask}) 抛异常：{exc}")
        if os.path.exists(probe_root):
            runtime_errors.append("previewRecordDir 不该创建目录")

        # file:/// URL 里的中文必须解码回来，否则目录名会带 %E7%81%B6
        try:
            local = bridge.toLocalPath("file:///E:/a%20b/%E7%81%B6%E5%8F%B0")
            if "%" in local:
                runtime_errors.append(f"toLocalPath 未解码百分号：{local}")
        except Exception as exc:  # noqa: BLE001
            runtime_errors.append(f"toLocalPath 抛异常：{exc}")

        for name in ("recordDialog", "settingsDrawer"):
            obj = root.findChild(QObject, name)
            if obj is not None:
                try:
                    QMetaObject.invokeMethod(obj, "close", Qt.ConnectionType.DirectConnection)
                except Exception:  # noqa: BLE001
                    pass

    QTimer.singleShot(1350, _open_panels)

    # 让绑定、定时器、动画跑一小会儿，暴露运行期错误（如未定义属性）
    QTimer.singleShot(1600, app.quit)
    app.exec()

    bridge.shutdown()

    for msg in runtime_errors:
        print(f"[fail] {msg}", file=sys.stderr)

    fatal = [m for m in _messages
             if ("is not a type" in m or "ReferenceError" in m or "Cannot assign" in m
                 or "is not defined" in m or "Unable to assign" in m
                 or "Binding loop" in m)]      # 绑定环路会让属性"看起来生效其实没生效" 
    if not ok or fatal or binding_errors or style_errors or runtime_errors:
        print(f"[fail] QML 冒烟失败：QML {len(fatal)} 条致命告警 / "
              f"绑定 {len(binding_errors)} 处 / 样式 {len(style_errors)} 处 / "
              f"运行期 {len(runtime_errors)} 处", file=sys.stderr)
        return 2
    print(f"[ok] QML 加载成功，{len(_messages)} 条提示（无致命项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
