"""日志服务：内存环形缓冲 + 落盘 + 导出。

日志面板只显示最近 200 条，但落盘保留完整历史，便于事后排查。
"""

from __future__ import annotations

import datetime as _dt
import os
from collections import deque
from typing import Deque, List, Tuple

from PySide6.QtCore import QObject, Signal

LEVEL_ORDER = {"ERROR": 3, "WARN": 2, "INFO": 1, "DEBUG": 0}


class LogService(QObject):
    appended = Signal(str, str, str, str)   # time, level, module, message
    cleared = Signal()

    def __init__(self, log_dir: str = "", parent=None) -> None:
        super().__init__(parent)
        self._items: Deque[Tuple[str, str, str, str]] = deque(maxlen=5000)
        self._log_dir = log_dir
        self._file = None
        self._file_date = ""
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)

    # ------------------------------------------------------------ 写入
    def log(self, level: str, module: str, message: str) -> None:
        level = level.upper()
        if level not in LEVEL_ORDER:
            level = "INFO"
        ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        item = (ts, level, module or "-", message or "")
        self._items.append(item)
        self._write_disk(item)
        self.appended.emit(*item)

    def info(self, module: str, message: str) -> None:
        self.log("INFO", module, message)

    def warn(self, module: str, message: str) -> None:
        self.log("WARN", module, message)

    def error(self, module: str, message: str) -> None:
        self.log("ERROR", module, message)

    # ------------------------------------------------------------ 落盘
    def _write_disk(self, item: Tuple[str, str, str, str]) -> None:
        if not self._log_dir:
            return
        today = _dt.date.today().strftime("%Y%m%d")
        if today != self._file_date or self._file is None:
            try:
                if self._file:
                    self._file.close()
                path = os.path.join(self._log_dir, f"app-{today}.log")
                self._file = open(path, "a", encoding="utf-8")
                self._file_date = today
            except OSError:
                self._file = None
                return
        try:
            self._file.write(f"{item[0]}\t{item[1]}\t{item[2]}\t{item[3]}\n")
            self._file.flush()
        except OSError:
            pass

    # ------------------------------------------------------------ 导出
    def export(self, path: str, level_min: str = "DEBUG") -> int:
        threshold = LEVEL_ORDER.get(level_min.upper(), 0)
        n = 0
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            f.write("时间\t级别\t模块\t消息\n")
            for ts, level, module, msg in self._items:
                if LEVEL_ORDER.get(level, 0) >= threshold:
                    f.write(f"{ts}\t{level}\t{module}\t{msg}\n")
                    n += 1
        return n

    def clear(self) -> None:
        self._items.clear()
        self.cleared.emit()

    def snapshot(self) -> List[Tuple[str, str, str, str]]:
        return list(self._items)

    def close(self) -> None:
        if self._file:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None
