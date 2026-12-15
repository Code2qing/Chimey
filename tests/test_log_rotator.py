"""测试 Docker 运行期日志轮转分流器（按天切割、超体积分片、过期自动清理与 stdout 透传）。"""

import io
import os
from datetime import datetime, timedelta
from pathlib import Path

from docker.log_rotator import RotatingLogTee, cleanup_old_logs


def test_rotating_log_tee_rotates_by_day_and_size_and_cleans_old(tmp_path: Path):
    current_dt = [datetime(2026, 12, 10, 23, 59, 50)]

    old_file = tmp_path / "console-2026-10-01.log"
    old_file.write_text("ancient\n", encoding="utf-8")
    old_ts = (current_dt[0] - timedelta(days=40)).timestamp()
    os.utime(old_file, (old_ts, old_ts))

    mirror = io.BytesIO()
    tee = RotatingLogTee(
        log_dir=tmp_path,
        max_bytes=20,
        retention_days=30,
        now_provider=lambda: current_dt[0],
    )
    try:
        # 1. 第 1 天第一行写入基础文件，同时清理 40 天前旧日志
        tee.write_line(b"line-one-12345\n", mirror_out=mirror)
        assert not old_file.exists()
        assert (tmp_path / "console-2026-12-10.log").read_bytes() == b"line-one-12345\n"

        # 2. 同日第二行超 20 字节上限，无需重启即切到 .1.log
        tee.write_line(b"line-two-12345\n", mirror_out=mirror)
        assert (tmp_path / "console-2026-12-10.1.log").read_bytes() == b"line-two-12345\n"

        # 3. 跨午夜进入次日，无需重启即切到次日文件
        current_dt[0] = datetime(2026, 12, 11, 0, 0, 5)
        tee.write_line(b"next-day-line\n", mirror_out=mirror)
        assert (tmp_path / "console-2026-12-11.log").read_bytes() == b"next-day-line\n"
    finally:
        tee.close()

    assert mirror.getvalue() == b"line-one-12345\nline-two-12345\nnext-day-line\n"


def test_cleanup_old_logs_ignores_non_console_files(tmp_path: Path):
    now_ts = datetime(2026, 12, 16, 12, 0, 0).timestamp()
    other = tmp_path / "keep.txt"
    other.write_text("do not delete", encoding="utf-8")
    old_ts = now_ts - 60 * 86400
    os.utime(other, (old_ts, old_ts))

    removed = cleanup_old_logs(tmp_path, retention_days=30, now_ts=now_ts)
    assert removed == 0
    assert other.exists()


def test_rotating_log_tee_degrades_gracefully_on_disk_oserror(tmp_path: Path, monkeypatch):
    """M5 回归：写盘抛 OSError（如磁盘满）时不崩溃，仍持续镜像输出到 stdout。"""
    mirror = io.BytesIO()
    tee = RotatingLogTee(log_dir=tmp_path, max_bytes=1024, retention_days=30, retry_cooldown_seconds=60.0)
    monkeypatch.setattr(tee, "_open_for_date", lambda *a, **kw: (_ for _ in ()).throw(OSError("ENOSPC")))

    tee.write_line(b"line-a\n", mirror_out=mirror)
    tee.write_line(b"line-b\n", mirror_out=mirror)
    assert mirror.getvalue() == b"line-a\nline-b\n"
    tee.close()

