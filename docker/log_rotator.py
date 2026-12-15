#!/usr/bin/env python3
"""Docker 运行期控制台日志轮转分流脚本（零第三方依赖）。

核心特性：
1. 逐行读取 stdin 并实时镜像输出到 stdout，保持 `docker compose logs -f` 零延迟可见；
2. 运行期自动按天（UTC / 容器本地日期）切换 `console-YYYY-MM-DD.log`，无需重启容器；
3. 当日单文件超过 `LOG_MAX_BYTES`（默认 50MB）时自动按序号分片 `console-YYYY-MM-DD.1.log`；
4. 启动与每次触发轮转时自动清理超过 `LOG_RETENTION_DAYS`（默认 30 天）的历史日志文件；
5. 忽略 SIGINT / SIGTERM，等待主进程优雅退出关闭管道（EOF）后再 flush 落盘，防止丢尾部日志。
"""

from __future__ import annotations

import os
import signal
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

DEFAULT_MAX_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_RETENTION_DAYS = 30
LOG_PREFIX = "console-"
LOG_SUFFIX = ".log"


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _fits_in_file(path: Path, incoming_len: int, max_bytes: int) -> bool:
    if max_bytes <= 0 or not path.exists():
        return True
    size = path.stat().st_size
    return size == 0 or (size + incoming_len) <= max_bytes


def _next_available_path(
    log_dir: Path, date_str: str, max_bytes: int, incoming_len: int = 0
) -> Path:
    """为指定日期定位当前应追加写入的日志文件（满额则顺延至 .1/.2... 分片）。"""
    base_path = log_dir / f"{LOG_PREFIX}{date_str}{LOG_SUFFIX}"
    if _fits_in_file(base_path, incoming_len, max_bytes):
        return base_path
    index = 1
    while True:
        candidate = log_dir / f"{LOG_PREFIX}{date_str}.{index}{LOG_SUFFIX}"
        if _fits_in_file(candidate, incoming_len, max_bytes):
            return candidate
        index += 1


def cleanup_old_logs(log_dir: Path, retention_days: int, now_ts: float | None = None) -> int:
    """清理超过保留天数的 console-*.log 旧日志文件，返回清理数量。"""
    if retention_days <= 0 or not log_dir.is_dir():
        return 0
    cutoff = (time.time() if now_ts is None else now_ts) - retention_days * 86400
    removed = 0
    for entry in log_dir.iterdir():
        if not entry.is_file():
            continue
        if not (entry.name.startswith(LOG_PREFIX) and entry.name.endswith(LOG_SUFFIX)):
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
                removed += 1
        except OSError:
            continue
    return removed


class RotatingLogTee:
    """支持运行期按天 + 按体积上限自动切分与过期清理的流式分流器。"""

    def __init__(
        self,
        log_dir: Path,
        max_bytes: int = DEFAULT_MAX_BYTES,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        now_provider: Callable[[], datetime] = datetime.now,
        retry_cooldown_seconds: float = 30.0,
    ) -> None:
        self.log_dir = log_dir
        self.max_bytes = max_bytes
        self.retention_days = retention_days
        self._now_provider = now_provider
        self._retry_cooldown_seconds = retry_cooldown_seconds
        self._current_date: str | None = None
        self._current_path: Path | None = None
        self._current_size: int = 0
        self._file: BinaryIO | None = None
        self._next_retry_at: float = 0.0

    def _open_for_date(self, date_str: str, incoming_len: int = 0) -> None:
        self.close()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        cleanup_old_logs(self.log_dir, self.retention_days, now_ts=self._now_provider().timestamp())
        target = _next_available_path(self.log_dir, date_str, self.max_bytes, incoming_len)
        self._file = target.open("ab")
        self._current_date = date_str
        self._current_path = target
        self._current_size = target.stat().st_size if target.exists() else 0

    def _ensure_ready(self, incoming_len: int) -> None:
        today = self._now_provider().strftime("%Y-%m-%d")
        need_date_rotate = self._file is None or today != self._current_date
        need_size_rotate = (
            not need_date_rotate
            and self.max_bytes > 0
            and self._current_size > 0
            and (self._current_size + incoming_len) > self.max_bytes
        )
        if need_date_rotate or need_size_rotate:
            self._open_for_date(today, incoming_len)

    def write_line(self, line: bytes, mirror_out: BinaryIO | None = None) -> None:
        if mirror_out is not None:
            try:
                mirror_out.write(line)
                mirror_out.flush()
            except BrokenPipeError:
                pass
        now_mono = time.monotonic()
        if self._file is None and now_mono < self._next_retry_at:
            return
        try:
            self._ensure_ready(len(line))
            assert self._file is not None
            self._file.write(line)
            self._file.flush()
            self._current_size += len(line)
            self._next_retry_at = 0.0
        except OSError:
            # 磁盘满或权限异常时降级保 stdout 输出，绝不崩溃断管波及主进程
            self.close()
            self._next_retry_at = now_mono + self._retry_cooldown_seconds

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.flush()
                self._file.close()
            except OSError:
                pass
            self._file = None


def _install_signal_guards() -> None:
    """忽略停机信号，保证主进程退完并刷新末尾输出后随 stdin EOF 自然退出。"""
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, signal.SIG_IGN)
        except (OSError, ValueError):
            pass


def main() -> None:
    _install_signal_guards()
    log_dir = Path(os.environ.get("LOG_DIR", "/app/logs"))
    max_bytes = _parse_int_env("LOG_MAX_BYTES", DEFAULT_MAX_BYTES)
    retention_days = _parse_int_env("LOG_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)

    tee = RotatingLogTee(log_dir=log_dir, max_bytes=max_bytes, retention_days=retention_days)
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    try:
        for line in stdin_buf:
            tee.write_line(line, mirror_out=stdout_buf)
    finally:
        tee.close()


if __name__ == "__main__":
    main()
