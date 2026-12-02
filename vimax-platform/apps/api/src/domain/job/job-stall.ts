import { and, eq, inArray, lt } from "drizzle-orm";
import { getDb } from "../../infrastructure/db/client.js";
import { canvasNodes, jobs } from "../../infrastructure/db/schema.js";
import { getRedisQueue, jobResultKey } from "../../infrastructure/redis/client.js";
import { broadcastNodeStatus } from "../canvas/node-status.js";
import { setNodeStatus } from "../canvas/canvas.service.js";
import { handleJobEvent } from "./job-event.service.js";

// ── 僵尸任务清扫 ────────────────────────────────────────────────
// worker/宿主崩溃会把 job 永远留在 queued/running：它占着节点的在途
// 锁（重试只会报 job_in_flight），也会误导节点状态。超过阈值仍未见
// 终态的任务判定为僵尸，标记失败并同步节点状态，让重试重新可行。
// 2 小时远大于合法上限（视频重试预算收紧后单 job ≤ ~15 分钟）。

export const JOB_STALL_HOURS = 2;

export async function sweepStalledJobs(batchSize = 200) {
  const db = getDb();
  const cutoff = new Date(Date.now() - JOB_STALL_HOURS * 3600 * 1000);
  const stalled = await db
    .select({ id: jobs.id, snapshot: jobs.inputSnapshot })
    .from(jobs)
    .where(and(inArray(jobs.status, ["queued", "running"]), lt(jobs.queuedAt, cutoff)))
    .limit(batchSize);

  let swept = 0;
  for (const job of stalled) {
    const message = "任务超时（worker 中断或长时间无进展），请重试";
    await db
      .update(jobs)
      .set({ status: "failed", errorCode: "job.stalled", errorMessage: message, finishedAt: new Date() })
      .where(eq(jobs.id, job.id));

    const meta = (job.snapshot as { _canvas?: { canvas_id?: string; node_id?: string } } | null)?._canvas;
    if (meta?.canvas_id && meta?.node_id) {
      await setNodeStatus(meta.canvas_id, meta.node_id, "failed");
      broadcastNodeStatus(meta.canvas_id, meta.node_id, "failed", null, job.id);
    }
    swept += 1;
  }
  return { swept };
}

// ── 漏掉的终态事件回放 ──────────────────────────────────────────
// worker 把终态结果先写 Redis 再发 Pub/Sub；API 重启窗口内发布的事件没有
// 订阅者，这里按在途任务对账补放。必须排在僵尸清扫之前，否则已完成的
// 任务会被误判为超时。

export async function replayStoredJobResults(batchSize = 500): Promise<number> {
  const db = getDb();
  const redis = getRedisQueue();
  const inflight = await db
    .select({ id: jobs.id })
    .from(jobs)
    .where(inArray(jobs.status, ["queued", "running"]))
    .limit(batchSize);
  if (inflight.length === 0) return 0;

  const stored = await redis.mget(...inflight.map((job) => jobResultKey(job.id)));
  let replayed = 0;
  for (const raw of stored) {
    if (raw === null) continue;
    await handleJobEvent(raw);
    replayed += 1;
  }
  return replayed;
}
