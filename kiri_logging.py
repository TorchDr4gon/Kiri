"""可选的队列日志与文件轮转；不修改全局 logging 配置。"""

from __future__ import annotations

import logging
import logging.handlers
import os
import queue
from pathlib import Path

ROTATION_BACKUPS = 3


class _FileHandler(logging.handlers.RotatingFileHandler):
    def __init__(self, path, owner, **kwargs):
        self.owner = owner
        super().__init__(path, encoding="utf-8", **kwargs)

    def _open(self):
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        flags |= getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.baseFilename, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, self.mode, encoding=self.encoding)
        except BaseException:
            os.close(fd)
            raise

    def handleError(self, record):
        import sys

        self.owner.error = f"日志写入失败：{sys.exception()}"


class _QueueHandler(logging.handlers.QueueHandler):
    def __init__(self, owner):
        super().__init__(owner._queue)
        self.owner = owner

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            self.owner.dropped += 1


class _Listener(logging.handlers.QueueListener):
    def enqueue_sentinel(self):
        # 仅在退出时等待队列腾出位置，日常转发不等待文件线程。
        self.queue.put(self._sentinel)


class LogRecorder:
    """可直接作为 RelayManager 的 log_sink，关闭时排空待写日志。"""

    def __init__(self, path: str | Path, *, max_bytes=5 * 1024 * 1024,
                 backups=ROTATION_BACKUPS, capacity=4096):
        if max_bytes < 1 or backups < 1 or capacity < 1:
            raise ValueError("日志大小、备份数和队列容量必须为正数")
        self.path = Path(path).absolute()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.error = ""
        self.dropped = 0
        self._closed = False
        self._queue = queue.Queue(maxsize=capacity)
        self._file = _FileHandler(
            self.path, self, maxBytes=max_bytes, backupCount=backups)
        self._handler = _QueueHandler(self)
        self._listener = _Listener(self._queue, self._file)
        self._listener.start()

    def __call__(self, event):
        if self._closed:
            return
        record = logging.LogRecord(
            "kiri", logging.ERROR if event.level == "ERROR" else logging.INFO,
            "", 0, str(event), (), None)
        self._handler.handle(record)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._listener.stop()
        finally:
            self._handler.close()
            try:
                self._file.close()
            except OSError as exc:
                self.error = self.error or f"日志关闭失败：{exc}"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
