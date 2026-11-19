"""日志配置：同时输出到 stdout（保留 docker logs / Jenkins 可见性）与落盘轮转文件。

设计要点：
- 全量写 app.<pid>.log，仅 ERROR 及以上写 error.<pid>.log，按 pid 分片避免多 worker 轮转互踩；
- 文件 handler 创建失败（如挂载目录权限不足）时降级为仅 stdout，绝不阻断服务启动；
- 把 uvicorn.* 的日志 propagate 到根 logger，从而 ASGI 异常 traceback 也能落盘。
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from pathlib import Path

from common.core.config import settings

_configured = False

_MAX_BYTES = 10 * 1024 * 1024  # 单文件 10MB
_BACKUP_COUNT = 5              # 轮转保留 5 份


def _make_file_handler(path: Path, level: int, fmt: logging.Formatter) -> logging.Handler | None:
    """创建轮转文件 handler；失败返回 None（调用方据此降级）。"""
    try:
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT, encoding="utf-8",
        )
    except OSError as exc:  # 目录不存在/无写权限等
        print(f"[logging] 无法写入日志文件 {path}: {exc}", file=sys.stderr)
        return None
    handler.setLevel(level)
    handler.setFormatter(fmt)
    return handler


def setup_logging() -> None:
    """初始化根 logger；幂等，重复调用只生效一次。"""
    global _configured
    if _configured:
        return

    log_dir = Path(settings.log_dir)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"[logging] 无法创建日志目录 {log_dir}: {exc}", file=sys.stderr)

    level = getattr(logging, str(settings.log_level).upper(), logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()  # 保证幂等，避免重复叠加 handler

    # 1) stdout：始终保留，docker logs / Jenkins 可直接看到
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    root.addHandler(stream)

    # 2) 文件：全量 + 仅错误（按 pid 分片）；不可写则自动降级为仅 stdout
    pid = os.getpid()
    for filename, file_level in ((f"app.{pid}.log", level), (f"error.{pid}.log", logging.ERROR)):
        handler = _make_file_handler(log_dir / filename, file_level, fmt)
        if handler is not None:
            root.addHandler(handler)

    # 让 uvicorn 日志（含 ASGI 异常 traceback）汇聚到根 logger 一起落盘
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True

    _configured = True
