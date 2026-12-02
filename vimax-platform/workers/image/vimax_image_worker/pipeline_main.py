"""Pipeline worker — BRPOP from q.pipeline.full and dispatch."""
import json
import os
import sys
import logging
from pathlib import Path

import redis
from dotenv import load_dotenv

from vimax_image_worker.reporter import JobReporter
from vimax_image_worker.pipeline_handler import handle_pipeline_job
from vimax_image_worker.reliable_queue import acknowledge, claim, recover_inflight
from vimax_image_worker.worker_retry import run_with_deadline

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pipeline-worker")

QUEUE_KEY = "vimax:queue:q.pipeline.full"


def setup() -> None:
    # Agent 桥接要从 VIMAX_ROOT 导入 agents/tools 包；.env 提供 VIMAX_ROOT
    # 与 REDIS_URL（与 video_main 一致的自举，宿主启动不依赖 shell 环境）。
    load_dotenv()
    vimax_root = os.environ.get("VIMAX_ROOT", "..")
    resolved = Path(vimax_root).resolve()
    if str(resolved) not in sys.path:
        sys.path.insert(0, str(resolved))
    log.info("VIMAX_ROOT=%s", resolved)


def main():
    setup()
    REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
    # redis-py 8.x defaults socket_timeout to 5s — a blocking BRPOP with a
    # matching command timeout races it, so keep the socket deadline wider
    # than the BRPOP timeout (same shape as main.py's image worker loop).
    def connect() -> redis.Redis:
        # health_check_interval：长任务期间空闲连接可能被断开，命令前探活重建。
        return redis.Redis.from_url(
            REDIS_URL, socket_timeout=10, socket_connect_timeout=5, health_check_interval=30
        )

    r = connect()
    recover_inflight(r, QUEUE_KEY)
    log.info("Pipeline worker started, waiting on %s", QUEUE_KEY)

    while True:
        try:
            raw = claim(r, QUEUE_KEY)
        except redis.exceptions.RedisError:
            # A blocking BRPOP can die on a transient socket error; rebuild
            # the connection instead of taking the worker down.
            log.warning("Redis connection error on %s, reconnecting", QUEUE_KEY, exc_info=True)
            r = connect()
            continue
        if raw is None:
            continue
        try:
            payload = json.loads(raw)
            job_id = payload["job_id"]
            job_type = payload.get("job_type", "unknown")
            log.info("Received %s job: %s", job_type, job_id)
            reporter = JobReporter(r, payload["callback"]["event_channel"], job_id)
            run_with_deadline(handle_pipeline_job(payload, reporter), reporter)
        except Exception:
            log.exception("Failed to process pipeline queue item")
        finally:
            try:
                acknowledge(r, QUEUE_KEY, raw)
            except redis.exceptions.RedisError:
                # 断线时不能让 worker 崩溃：任务留在 processing 列表，由下次
                # 启动的 recover_inflight 回队。
                log.warning(
                    "acknowledge failed; job stays in processing for startup recovery",
                    exc_info=True,
                )


if __name__ == "__main__":
    main()
