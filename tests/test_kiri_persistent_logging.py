"""队列日志、轮转、失败反馈及资源关闭；不创建网络连接。"""

import logging
import stat
import threading
from unittest.mock import patch

import pytest

from kiri_logging import LogRecorder


class Event:
    level = "INFO"

    def __init__(self, message):
        self.message = message

    def __str__(self):
        return self.message


def test_log_recorder_preserves_order_permissions_and_global_logging(config_dir):
    path = config_dir / "logs" / "kiri.log"
    handlers = tuple(logging.getLogger().handlers)
    recorder = LogRecorder(path)
    for index in range(40):
        recorder(Event(f"line-{index:03}"))
    recorder.close()
    recorder.close()
    recorder(Event("after-close"))
    assert path.read_text(encoding="utf-8").splitlines() == [
        f"line-{index:03}" for index in range(40)]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert tuple(logging.getLogger().handlers) == handlers
    assert not recorder.error and recorder.dropped == 0
    assert recorder._listener._thread is None


def test_rotation_is_bounded_and_preserves_latest_record(config_dir):
    path = config_dir / "kiri.log"
    with LogRecorder(path, max_bytes=100, backups=2) as recorder:
        for index in range(30):
            recorder(Event(f"{index:03}-" + "x" * 30))
    files = tuple(config_dir.glob("kiri.log*"))
    assert len(files) == 3
    assert "029-" in path.read_text(encoding="utf-8")
    assert all(stat.S_IMODE(item.stat().st_mode) == 0o600 for item in files)


def test_file_writes_happen_on_listener_thread_and_errors_are_reported(config_dir):
    recorder = LogRecorder(config_dir / "kiri.log")
    owner = threading.get_ident()
    observed = []

    def fail(record):
        observed.append(threading.get_ident())
        try:
            raise OSError("disk full")
        except OSError:
            recorder._file.handleError(record)

    with patch.object(recorder._file, "emit", side_effect=fail):
        recorder(Event("write-me"))
        recorder.close()
    assert observed and all(identity != owner for identity in observed)
    assert "disk full" in recorder.error


def test_full_queue_reports_dropped_records_without_blocking_producer(config_dir):
    recorder = LogRecorder(config_dir / "kiri.log", capacity=1)
    entered, release = threading.Event(), threading.Event()
    original = recorder._file.emit

    def blocked(record):
        entered.set()
        assert release.wait(3)
        original(record)

    try:
        with patch.object(recorder._file, "emit", side_effect=blocked):
            recorder(Event("first"))
            assert entered.wait(3)
            recorder(Event("second"))
            recorder(Event("overflow"))
            assert recorder.dropped == 1
            release.set()
            recorder.close()
    finally:
        release.set()
        recorder.close()
    assert (config_dir / "kiri.log").read_text(encoding="utf-8").splitlines() == [
        "first", "second"]


def test_close_io_failure_is_reported_without_replacing_original_exception(config_dir):
    recorder = LogRecorder(config_dir / "kiri.log")
    stream = recorder._file.stream
    with patch.object(recorder._file, "flush", side_effect=OSError("close disk full")):
        with pytest.raises(ValueError, match="original failure"):
            with recorder:
                raise ValueError("original failure")
    assert stream.closed
    assert "close disk full" in recorder.error
    recorder.close()
