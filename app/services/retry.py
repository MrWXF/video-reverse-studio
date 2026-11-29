"""Shared retry classification and bounded exponential-backoff helpers."""

import logging
import subprocess
import time
from collections.abc import Callable
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


class RetryableServiceError(RuntimeError):
    """An expected transient service failure that is safe to retry."""


def is_retryable_exception(exc: BaseException) -> bool:
    """Classify transient provider, timeout, and process errors as retryable."""
    # 显式类型：自定义可重试错误、超时、连接错误、子进程超时（如 ffmpeg）
    if isinstance(
        exc,
        (RetryableServiceError, TimeoutError, ConnectionError, subprocess.TimeoutExpired),
    ):
        return True
    # 各家 SDK 没有公共基类，退化为按异常类名匹配常见的瞬时错误
    name = type(exc).__name__.lower()
    return any(
        marker in name
        for marker in (
            "apiconnectionerror",
            "apitimeouterror",
            "internalservererror",
            "ratelimiterror",
            "serviceunavailable",
            "readtimeout",
        )
    )


def retry_delay(attempt: int, base_delay: float, max_delay: float) -> float:
    """Return an exponential backoff delay for a 1-based attempt."""
    # 指数退避：base * 2^(attempt-1)，并用 max_delay 封顶
    return min(max_delay, base_delay * (2 ** max(0, attempt - 1)))


def retry_call(
    operation: Callable[[], T],
    *,
    attempts: int = 3,
    base_delay: float = 0.8,
    max_delay: float = 8.0,
    retry_if: Callable[[BaseException], bool] = is_retryable_exception,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Run an operation with bounded exponential-backoff retries."""
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except Exception as exc:
            # 最后一次尝试、或异常判定为不可重试：原样抛出，不吞错
            if attempt >= attempts or not retry_if(exc):
                raise
            delay = retry_delay(attempt, base_delay, max_delay)
            # 调用方未提供回调时记 warning 日志
            if on_retry is not None:
                on_retry(attempt, exc, delay)
            else:
                logger.warning(
                    "retrying transient failure attempt=%s delay=%.2fs error=%s",
                    attempt,
                    delay,
                    exc,
                )
            sleep(delay)
    # 循环内必 return 或 raise，这里仅为满足类型检查的兜底
    raise AssertionError("unreachable")
