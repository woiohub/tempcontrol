"""保存目录规划单测（纯函数，不依赖 Qt / 文件对话框）。

回归背景（E-032）：旧实现把文件平铺在保存根目录，用完即散；用户要求
"每次保存单独一个文件夹，文件夹名 = 记录时间 + 模块"。这里验证命名规则、
唯一化与创建行为，确保两次保存不会落进同一个目录（覆盖用户上一次数据）。
"""

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import paths as P  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILED.append(name)


WHEN = time.strptime("2026-11-03 00:37:04", "%Y-%m-%d %H:%M:%S")


def test_module_labels():
    check("单模块", P.module_label(1) == "视频")
    check("多模块按固定顺序", P.module_label(8 | 1 | 4) == "视频+灶台+帧率",
          P.module_label(8 | 1 | 4))
    check("全选", P.module_label(15) == "视频+温度+灶台+帧率")
    check("空掩码有兜底", P.module_label(0) == "无模块")
    check("非法入参不抛异常", P.module_label("x") == "无模块")


def test_dirname():
    name = P.session_dirname(P.KIND_RECORD, 1 | 2, WHEN)
    check("目录名含时间与模块", name == "20261103_003704_录制_视频+温度", name)
    shot = P.session_dirname(P.KIND_SHOT, 0, WHEN)
    check("截图不带模块后缀", shot == "20261103_003704_截图", shot)
    check("目录名无非法字符",
          all(ch not in P._BAD_CHARS for ch in P.session_dirname(P.KIND_RECORD, 15, WHEN)))


def test_make_unique():
    root = tempfile.mkdtemp(prefix="paths_")
    a = P.make_session_dir(root, P.KIND_RECORD, 1, WHEN)
    b = P.make_session_dir(root, P.KIND_RECORD, 1, WHEN)
    c = P.make_session_dir(root, P.KIND_RECORD, 1, WHEN)
    check("目录真的创建", os.path.isdir(a))
    check("同秒第二次不覆盖", a != b and b != c, f"{a} / {b} / {c}")
    check("按 _2/_3 递增", os.path.basename(b).endswith("_2")
          and os.path.basename(c).endswith("_3"), f"{b} / {c}")
    check("都落在同一根目录", all(os.path.dirname(p) == root for p in (a, b, c)))
    check("父目录不存在也会建", os.path.isdir(
        P.make_session_dir(os.path.join(root, "sub", "deep"), P.KIND_SHOT, 0, WHEN)))


def test_preview_does_not_create():
    root = tempfile.mkdtemp(prefix="paths_")
    target = P.preview_dir(root, P.KIND_RECORD, 3)
    check("预览不创建目录", not os.path.exists(target), target)
    check("预览名与真实名一致",
          os.path.basename(target) == P.session_dirname(P.KIND_RECORD, 3))


def test_default_root():
    check("默认根目录非空", bool(P.default_root()))
    check("默认根目录指向用户目录下的 StoveVision",
          "StoveVision" in P.default_root(), P.default_root())


def main():
    for fn in (test_module_labels, test_dirname, test_make_unique,
               test_preview_does_not_create, test_default_root):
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
