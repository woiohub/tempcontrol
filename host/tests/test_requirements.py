"""依赖清单一致性：防止「pip install 成功，python main.py 却起不来」（E-059）。

背景
----
`app/core/usb_camera.py` 引入 `import cv2` 之后没有同步 `requirements.txt`，
现场 `pip install -r requirements.txt` 一路 Successfully installed，
但启动第一行 `from app.bridge import Bridge` 就 ModuleNotFoundError。
问题不在 pip，而在「代码 import 集合」与「依赖清单」没有任何自动校验。

这个测试做两件事：
1. 用 AST 静态扫描 `app/**/*.py` 与 `main.py` 的全部第三方 import，
   断言每个都能在 requirements.txt 里找到对应 pip 包（不依赖是否真的安装）；
2. 断言清单里的每个包在本环境可解析，失败时给出明确的安装指引。

以后新增 `import xxx` 却忘了改清单，这里会立刻失败，而不是等现场启动才发现。
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import sys
import unittest

HOST = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# import 名 → PyPI 包名（只有不一样的才需要列）
PIP_NAME = {
    "pil": "pillow",
    "cv2": "opencv-python",
}
# PyPI 包名 → import 名（反向，用于「能不能 import」检查）
IMPORT_NAME = {
    "pillow": "PIL",
    "opencv-python": "cv2",
    "pyside6": "PySide6",     # 包名归一化成小写后，import 名必须还原大小写
}
# 工程内部顶层模块名（不是第三方包）
LOCAL = {"app", "core", "ui", "tests", "tools", "main", "video_provider"}


def scan_third_party() -> dict:
    """返回 {pip 包名: [出现过的源文件, ...]}。"""
    found: dict = {}
    paths = [os.path.join(HOST, "main.py")]
    for base, dirs, files in os.walk(os.path.join(HOST, "app")):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "build", "dist")]
        for f in files:
            if f.endswith(".py"):
                paths.append(os.path.join(base, f))

    for path in paths:
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=path)
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    names.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
        for name in names:
            if name in sys.stdlib_module_names or name in LOCAL or name.startswith("_"):
                continue
            pkg = PIP_NAME.get(name.lower(), name).lower()
            rel = os.path.relpath(path, HOST).replace("\\", "/")
            found.setdefault(pkg, []).append(rel)
    return found


def declared_packages() -> set:
    """解析 requirements.txt，忽略注释、空行、版本约束与环境标记。"""
    out = set()
    with open(os.path.join(HOST, "requirements.txt"), encoding="utf-8") as fh:
        for raw in fh:
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            m = re.match(r"^([A-Za-z0-9_.-]+)", line)
            if m:
                out.add(m.group(1).lower())
    return out


class TestRequirements(unittest.TestCase):
    def test_every_import_is_declared(self):
        used = scan_third_party()
        declared = declared_packages()
        missing = sorted(set(used) - declared)
        self.assertFalse(
            missing,
            "代码 import 了但 requirements.txt 没写：%s\n"
            "  出现位置：%s\n"
            "  现场表现：pip install 全部成功，python main.py 却 ModuleNotFoundError（E-059）"
            % (missing, {k: used[k] for k in missing}),
        )
        # 反向也查一次：清单里留着没人用的包会让环境越装越胖，且容易掩盖真依赖
        unused = sorted(declared - set(used))
        self.assertFalse(unused, "requirements.txt 有代码不再使用的包：%s" % unused)

    def test_core_packages_are_importable(self):
        """本环境能不能解析这些包；失败时给可执行的修复命令，而不是裸 ModuleNotFoundError。"""
        for pkg in sorted(declared_packages()):
            mod = IMPORT_NAME.get(pkg, pkg)
            self.assertIsNotNone(
                importlib.util.find_spec(mod),
                "缺少依赖 %s（import %s）。请在该环境执行：\n"
                "    python -m pip install -r requirements.txt" % (pkg, mod),
            )

    def test_cv2_has_windows_backends(self):
        """USB 采集依赖 MSMF/DSHOW；headless 版缺后端会退化到 CAP_ANY（E-057）。"""
        cv2 = sys.modules.get("cv2")
        if cv2 is None:
            try:
                import cv2 as cv2  # noqa: PLC0415
            except ImportError:
                self.skipTest("cv2 未安装，由 test_core_packages_are_importable 负责报错")
        for backend in ("CAP_MSMF", "CAP_DSHOW"):
            self.assertIsNotNone(getattr(cv2, backend, None),
                                 "cv2 缺少 %s，可能装成了 opencv-python-headless" % backend)


if __name__ == "__main__":
    # verbosity=1：批量回归脚本用 `grep -iE "FAIL|Traceback|Error"` 判结果，
    # verbosity=2 会把 docstring 里的 "ModuleNotFoundError" 打出来造成**误报**。
    unittest.main(verbosity=1)
