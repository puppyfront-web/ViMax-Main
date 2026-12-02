"""Bounded retry policy and wall-clock cap for Redis list workers behind the BullMQ bridge."""

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

from vimax_image_worker.reporter import JobReporter

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 2
RETRY_BACKOFF_SECONDS = 3.0

# 单次执行的墙钟上限（BullMQ 层 requeue 会重新计时），与编排器等待视频任务的
# 上限一致：卡死的供应商轮询或 ffmpeg 不能永久占住单线程的 worker。
JOB_MAX_SECONDS = 30 * 60

# Payload/validation bugs — pydantic's ValidationError subclasses ValueError.
# Retrying cannot fix them, so they fail fast instead of burning attempts.
DETERMINISTIC_ERRORS = (KeyError, ValueError)


def retry_backoff_seconds(attempt: int) -> float:
    return RETRY_BACKOFF_SECONDS * (2**attempt)


def should_retry(attempt: int, retryable: bool) -> bool:
    return retryable and attempt < MAX_ATTEMPTS


def run_with_deadline(job: Coroutine[Any, Any, Any], reporter: JobReporter) -> None:
    """Runs a job under the wall-clock cap; an overrun is a terminal timeout.

    业务自身抛出的 TimeoutError 与墙钟到期自 3.12 起是同一类型，不能凭异常
    类型区分：以 asyncio.timeout 的 expired() 判定，业务超时原样上抛、走各自
    handler 的重试/上报路径，不被误标成终态 worker.timeout。
    """
    wall_clock_expired = False

    async def _run() -> None:
        nonlocal wall_clock_expired
        try:
            async with asyncio.timeout(JOB_MAX_SECONDS) as cm:
                await job
        except TimeoutError:
            wall_clock_expired = cm.expired()
            raise

    try:
        asyncio.run(_run())
    except TimeoutError:
        if not wall_clock_expired:
            raise
        logger.warning(
            "job %s exceeded the %ss wall clock cap", reporter.job_id, JOB_MAX_SECONDS
        )
        asyncio.run(
            reporter.failed(
                error_code="worker.timeout", error_message="任务执行超时，请重试", retryable=False
            )
        )
