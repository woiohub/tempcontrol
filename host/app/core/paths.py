"""保存目录规划：**一次保存 = 一个独立目录**，目录名 = 记录时间 + 模块。

为什么不在根目录平铺文件
- 一次录制会同时产出 MP4 与 CSV，两者靠设备时钟对齐；平铺命名后用户挪走其中一个，
  对齐关系就断了，CSV 里的 t_device_ms 再也找不到对应画面；
- 录制与截图是不同"事件"，混在同一目录里无法按事件追溯，也无法整目录拷走。

命名示例（时间取本地时间，YYYYMMDD_HHMMSS）::

    <根目录>/20261103_003704_录制_视频+温度+灶台+帧率/video.mp4
    <根目录>/20261103_003704_录制_视频+温度+灶台+帧率/telemetry.csv
    <根目录>/20261103_003712_截图/snapshot.png

同一秒内重复保存时自动追加 `_2`/`_3`，不覆盖已有数据。
"""

from __future__ import annotations

import os
import time
from typing import List, Optional

# 与 bridge.MOD_* 位掩码一一对应；标签用于目录名与界面文案
MODULE_LABELS = ((1, "视频"), (2, "温度"), (4, "灶台"), (8, "帧率"))

KIND_RECORD = "录制"
KIND_SHOT = "截图"

VIDEO_NAME = "video.mp4"
CSV_NAME = "telemetry.csv"
SHOT_NAME = "snapshot.png"

# Windows 目录名禁用字符（含路径分隔符与通配符）
_BAD_CHARS = '<>:"/\\|?*'


def default_root() -> str:
    """默认保存根目录。用户可在设置抽屉里改成任意可写目录。"""
    return os.path.join(os.path.expanduser("~"), "StoveVision", "records")


def module_labels(mask: int) -> List[str]:
    """掩码 → 模块名列表，顺序固定（视频/温度/灶台/帧率）。"""
    try:
        m = int(mask)
    except (TypeError, ValueError):
        return []
    return [name for bit, name in MODULE_LABELS if m & bit]


def module_label(mask: int) -> str:
    labels = module_labels(mask)
    return "+".join(labels) if labels else "无模块"


def _sanitize(name: str) -> str:
    out = "".join("_" if (ch in _BAD_CHARS or ord(ch) < 32) else ch for ch in name)
    out = out.strip(" .")
    return out or "session"


def session_dirname(kind: str = KIND_RECORD, modules: int = 0,
                    when: Optional[time.struct_time] = None) -> str:
    """生成目录名（不创建）。`modules=0` 表示该类型不区分模块（如截图）。"""
    stamp = time.strftime("%Y%m%d_%H%M%S", when or time.localtime())
    name = f"{stamp}_{kind}"
    if modules:
        name += f"_{module_label(modules)}"
    return _sanitize(name)


def make_session_dir(root: str, kind: str = KIND_RECORD, modules: int = 0,
                     when: Optional[time.struct_time] = None) -> str:
    """在 `root` 下新建唯一子目录并返回绝对路径。

    用 `exist_ok=False` 做"探测-创建"原子操作：并发的两次保存不会撞进同一个目录
    （先检查再创建存在竞态窗口，见 E-032 的复盘）。
    """
    base = os.path.abspath(os.path.expanduser(root or default_root()))
    os.makedirs(base, exist_ok=True)

    name = session_dirname(kind, modules, when)
    candidate = os.path.join(base, name)
    n = 2
    while True:
        try:
            os.makedirs(candidate, exist_ok=False)
            return candidate
        except FileExistsError:
            candidate = os.path.join(base, f"{name}_{n}")
            n += 1


def preview_dir(root: str, kind: str, modules: int) -> str:
    """只算路径不创建，供界面在保存前展示"这次会存到哪"。"""
    base = os.path.abspath(os.path.expanduser(root or default_root()))
    return os.path.join(base, session_dirname(kind, modules))
