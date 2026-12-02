"""Publish job lifecycle events to Redis Pub/Sub."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import redis

RESULT_KEY_PREFIX = "vimax:job:result:"
# 终态结果保留 24h：覆盖 API 最长重启窗口，且远长于僵尸任务清扫阈值（2h）。
RESULT_TTL_SECONDS = 24 * 3600

# 长任务（最长 30 分钟）执行期间空闲连接可能被服务端/NAT 断开：终态上报做短
# 重试——失败会把「已完成」误变成重试（重复生成计费）。重试的下一跳命令会
# 让 redis-py 的连接池重建连接。
TERMINAL_PUBLISH_ATTEMPTS = 3


def result_key(job_id: str) -> str:
    return f"{RESULT_KEY_PREFIX}{job_id}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobReporter:
    def __init__(self, client: redis.Redis, channel: str, job_id: str):
        self._client = client
        self._channel = channel
        self._job_id = job_id

    @property
    def job_id(self) -> str:
        return self._job_id

    def _publish(self, event: dict) -> None:
        self._client.publish(self._channel, json.dumps(event))

    def _terminal(self, event: dict) -> None:
        # 先落盘再通知：Pub/Sub 没有订阅者时直接丢弃，API 重启窗口内完成的
        # 任务只能靠这条持久化结果在对账时补回。
        payload = json.dumps(event)
        key = result_key(self._job_id)
        for attempt in range(TERMINAL_PUBLISH_ATTEMPTS):
            try:
                self._client.set(key, payload, ex=RESULT_TTL_SECONDS)
                self._client.publish(self._channel, payload)
                return
            except redis.RedisError:
                if attempt == TERMINAL_PUBLISH_ATTEMPTS - 1:
                    raise
                time.sleep(2**attempt)

    def requeue(self, queue_key: str, payload: dict) -> None:
        self._client.lpush(queue_key, json.dumps(payload))

    async def started(self) -> None:
        self._publish({"type": "started", "ts": _now(), "job_id": self._job_id})

    async def progress(self, percent: int, message: str) -> None:
        self._publish(
            {
                "type": "progress",
                "ts": _now(),
                "job_id": self._job_id,
                "percent": percent,
                "message": message,
            }
        )

    async def completed(self, output: dict) -> None:
        self._terminal(
            {
                "type": "completed",
                "ts": _now(),
                "job_id": self._job_id,
                "output": output,
            }
        )

    async def failed(self, *, error_code: str, error_message: str, retryable: bool) -> None:
        self._terminal(
            {
                "type": "failed",
                "ts": _now(),
                "job_id": self._job_id,
                "error_code": error_code,
                "error_message": error_message,
                "retryable": retryable,
            }
        )
