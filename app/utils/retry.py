"""重试与限流工具。

统一约束（对应需求第十四节）
--------------------------
* 所有网络请求必须有**超时**、**重试**、**随机 sleep**。
* 重试采用指数退避 + 抖动（jitter），避免多标的同时失败后同时重试打爆数据源。
* 全局限流器保证任意两次外部请求之间至少间隔 N 秒（默认 0.5s），避免封 IP。
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

from loguru import logger

T = TypeVar("T")


class RateLimiter:
    """线程安全的令牌间隔限流器。

    保证同一进程内两次 `acquire()` 之间至少间隔 `interval` 秒。
    调度器是多线程的，因此必须加锁。
    """

    def __init__(self, interval: float = 0.5) -> None:
        self.interval = max(0.0, float(interval))
        self._lock = threading.Lock()
        self._last = 0.0

    def acquire(self) -> None:
        """阻塞到允许发起下一次请求。"""
        if self.interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            wait = self.interval - (now - self._last)
            if wait > 0:
                # 抖动 ±30%，避免固定节奏被识别为爬虫
                wait *= random.uniform(0.7, 1.3)
                time.sleep(wait)
            self._last = time.monotonic()

    def configure(self, interval: float) -> None:
        """热更新间隔（调度器改了配置时用）。"""
        with self._lock:
            self.interval = max(0.0, float(interval))


# 进程级默认限流器：数据源层共用，保证「所有外部请求」共享同一节奏
GLOBAL_LIMITER = RateLimiter(0.5)


class SourceError(RuntimeError):
    """数据源异常基类：可重试的失败都抛它（或其子类）。

    `transport_failed` / `instrument_failed` 只用于**熔断归因**：
    * transport_failed=True 才能计入「源/端点不可用」；
    * instrument_failed=True 表示这一次载荷是单只标的的问题，不熔断。
    """

    transport_failed: bool = True
    instrument_failed: bool = False


class NoDataError(SourceError):
    """请求成功但没有数据（停牌 / 未上市 / 基金未更新）。

    这是**预期的业务状态**，不该无限重试：调用方可据此决定是否推进 sync_state。
    """

    transport_failed: bool = False


class InstrumentError(SourceError):
    """源正常应答，但这一只标的的数据为空/不可解析。

    与 `NoDataError` 的区别：它不是"确认没有这只标的"，而是"这次载荷不可用"。
    同步层仍按失败处理（no_data=False、保留水位）；但**不计入端点熔断**——
    退市股经常返回 200 + 空 body（`JSONDecodeError: No value to decode`），
    如果把这种单只失败算进熔断，一批退市股就能让整个源停摆。
    """

    transport_failed = False
    instrument_failed = True


class AllSourcesFailed(SourceError):
    """所有数据源都失败，附带每个源的失败原因，便于写 last_error。"""

    def __init__(self, what: str, errors: dict[str, str]) -> None:
        self.what = what
        self.errors = dict(errors)
        detail = "; ".join(f"{k}: {v}" for k, v in self.errors.items()) or "无可用数据源"
        super().__init__(f"所有数据源均失败 [{what}] -> {detail}")


def no_data_or_failure(transport_failed: bool, message: str) -> SourceError:
    """按「请求是否真的成功过」选择异常类型。

    这两类必须分开，否则同步层会把网络故障当成「源没有这只标的」而推进水位，
    那一段数据从此不再被请求（永久缺失）：

    * 所有链路都**成功返回但为空** -> `NoDataError`（停牌/未上市/尚未披露），
      同步层可以推进水位并留痕；
    * 任一链路**抛异常**（超时、登录失败、接口报错） -> `SourceError`，
      同步层记失败、保留水位、下轮重试。
    """
    return SourceError(message) if transport_failed else NoDataError(message)


def retry_call(
    func: Callable[..., T],
    *args: Any,
    max_retries: int = 3,
    base_delay: float = 0.8,
    max_delay: float = 8.0,
    limiter: RateLimiter | None = GLOBAL_LIMITER,
    retry_on: tuple[type[BaseException], ...] = (Exception,),
    swallow: tuple[type[BaseException], ...] = (NoDataError,),
    what: str = "",
    **kwargs: Any,
) -> T:
    """带指数退避重试地调用 `func`。

    Args:
        max_retries: 最多重试次数（不含首次调用）。
        retry_on: 触发重试的异常类型。
        swallow: 命中这些异常时**立即抛出、不重试**（如"没有数据"）。
        limiter: 调用前的限流器，None 表示不限流。

    Raises:
        最后一次的原始异常；若重试耗尽则抛出该异常本身。
    """
    label = what or getattr(func, "__name__", "call")
    last_exc: BaseException | None = None

    for attempt in range(max_retries + 1):
        if limiter is not None:
            limiter.acquire()
        try:
            return func(*args, **kwargs)
        except swallow:
            raise  # 业务性"无数据"，不重试
        except retry_on as exc:  # noqa: PERF203
            last_exc = exc
            if attempt >= max_retries:
                break
            delay = min(max_delay, base_delay * (2**attempt))
            delay *= random.uniform(0.6, 1.4)  # 抖动
            logger.warning(
                f"{label} 第 {attempt + 1}/{max_retries} 次失败：{type(exc).__name__}: {exc}；"
                f"{delay:.1f}s 后重试"
            )
            time.sleep(delay)

    assert last_exc is not None
    logger.error(f"{label} 重试 {max_retries} 次后仍然失败：{type(last_exc).__name__}: {last_exc}")
    raise last_exc


def chunked(seq: list[Any], size: int) -> list[list[Any]]:
    """把列表切成固定大小的批次（长事务拆分用，默认每 500 行提交一次）。"""
    if size <= 0:
        raise ValueError("size 必须为正整数")
    return [seq[i : i + size] for i in range(0, len(seq), size)]


__all__ = [
    "RateLimiter",
    "GLOBAL_LIMITER",
    "SourceError",
    "NoDataError",
    "AllSourcesFailed",
    "no_data_or_failure",
    "retry_call",
    "chunked",
]
