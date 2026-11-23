"""日志配置：loguru，按天滚动写入 ./logs/。

设计要点
--------
* 控制台输出人类可读，文件输出带完整上下文（便于事后排查数据源问题）。
* 按天滚动 + 保留 30 天 + 自动压缩，长期挂机不会撑爆磁盘。
* 第三方库（urllib3/akshare 等）日志噪声大，统一降级到 WARNING。
* setup_logger() 幂等：重复调用不会重复添加 sink。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from loguru import logger

# 标记位：确保只初始化一次
_CONFIGURED = False

# 这些库的 DEBUG/INFO 输出对排查无益，反而淹没关键日志
_NOISY_LOGGERS = (
    "urllib3",
    "requests",
    "akshare",
    "matplotlib",
    "apscheduler.executors.default",
    "asyncio",
)

_CONSOLE_FORMAT = (
    "<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan> - <level>{message}</level>"
)

_FILE_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {process.name}:{thread.name} | "
    "{name}:{function}:{line} - {message}"
)


def setup_logger(
    log_dir: str | Path = "./logs",
    level: str = "INFO",
    *,
    rotation: str = "00:00",
    retention: str = "30 days",
    console: bool = True,
    enqueue: bool | None = None,
) -> Any:
    """初始化 loguru。幂等，可安全重复调用。

    Args:
        log_dir: 日志目录，不存在会自动创建。
        level: 控制台与文件的最小日志级别。
        rotation: 滚动策略，默认每天 0 点切分。
        retention: 保留时长。
        console: 是否输出到控制台（后台服务可关掉）。
        enqueue: 文件写入是否走后台线程。默认自动判断：
            **测试环境下关闭** —— pytest 会在用例结束后关闭捕获的 stderr，
            而后台线程可能还在往那个流里写，导致
            `ValueError: I/O operation on closed file` 刷屏并掩盖真正的失败。
            常驻服务（调度器）下开启，多线程写日志才安全。

    Returns:
        loguru 的 logger 对象。
    """
    global _CONFIGURED
    if _CONFIGURED:
        return logger

    if enqueue is None:
        enqueue = not _running_under_pytest()

    logger.remove()

    if console:
        logger.add(
            sys.stderr,
            level=level,
            format=_CONSOLE_FORMAT,
            colorize=True,
            backtrace=False,
            diagnose=False,
            enqueue=False,
        )

    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    logger.add(
        directory / "app_{time:YYYY-MM-DD}.log",
        level=level,
        format=_FILE_FORMAT,
        rotation=rotation,
        retention=retention,
        compression="zip",
        encoding="utf-8",
        enqueue=enqueue,  # 常驻服务下走后台线程，多线程/调度器并发写日志才安全
        backtrace=True,
        diagnose=False,  # 不打印变量值，避免把配置里的口令写进日志
    )
    # 错误单独留一份，方便快速定位
    logger.add(
        directory / "error_{time:YYYY-MM-DD}.log",
        level="ERROR",
        format=_FILE_FORMAT,
        rotation=rotation,
        retention="90 days",
        encoding="utf-8",
        enqueue=enqueue,
        backtrace=True,
        diagnose=False,
    )

    _silence_noisy()

    _CONFIGURED = True
    return logger


def _running_under_pytest() -> bool:
    """当前进程是否跑在 pytest 里（用于自动关掉异步日志写入）。"""
    import os

    return "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules


def reset_logger() -> None:
    """注销所有 sink 并允许重新配置（测试用）。"""
    global _CONFIGURED
    logger.remove()
    _CONFIGURED = False


def _silence_noisy() -> None:
    """把噪声大的第三方 logger 调到 WARNING。"""
    import logging

    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def get_logger(name: str | None = None) -> Any:
    """取一个带模块名上下文的 logger（绑定 name 字段）。

    只为统一调用风格：`log = get_logger(__name__)`。
    """
    if name:
        return logger.bind(module=name)
    return logger


__all__ = ["setup_logger", "get_logger"]
