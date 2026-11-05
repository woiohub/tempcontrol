"""最新帧 JPEG 持有者 + QML 图像提供者。

requestImage 在渲染线程被调用，因此这里只做「取锁 → 拷贝 → 解码」，
编码/网络线程通过 set_jpeg 更新，二者互不阻塞。
"""

from __future__ import annotations

import threading
from typing import Optional

from PySide6.QtCore import QSize
from PySide6.QtGui import QImage
from PySide6.QtQuick import QQuickImageProvider


class VideoImageProvider(QQuickImageProvider):
    def __init__(self) -> None:
        super().__init__(QQuickImageProvider.Image)
        self._lock = threading.Lock()
        self._jpeg: Optional[bytes] = None
        self._placeholder = QImage(16, 9, QImage.Format_RGB32)
        self._placeholder.fill(0x00000000)

    def set_jpeg(self, data: bytes) -> None:
        with self._lock:
            self._jpeg = data

    def clear(self) -> None:
        with self._lock:
            self._jpeg = None

    def has_frame(self) -> bool:
        with self._lock:
            return self._jpeg is not None

    def latest(self) -> Optional[bytes]:
        """取最新一帧 JPEG 原始字节（截图用）。"""
        with self._lock:
            return self._jpeg

    def requestImage(self, image_id: str, size: QSize, requested: QSize) -> QImage:  # noqa: N802
        with self._lock:
            data = self._jpeg
        if not data:
            img = QImage(self._placeholder)
        else:
            img = QImage.fromData(data, "JPG")
            if img.isNull():
                img = QImage(self._placeholder)
        if size is not None:
            size.setWidth(img.width())
            size.setHeight(img.height())
        return img
