import { desc, eq } from "drizzle-orm";
import type { ServerWsMessage } from "@vimax/contracts";
import { getDb } from "../../infrastructure/db/client.js";
import {
  pipelineRuns,
  type PipelineRun,
  type PipelineRunStatus,
} from "../../infrastructure/db/schema.js";

type RunSummary = Extract<ServerWsMessage, { type: "pipeline.finished" }>["summary"];
export type RunOutcome = Exclude<PipelineRunStatus, "running" | "interrupted">;

// 运行记录是出片的附属数据：写不进去（如尚未执行迁移）只告警，不能拖垮出片本身。
async function write(op: () => Promise<unknown>): Promise<void> {
  try {
    await op();
  } catch (err) {
    console.warn("[pipeline-run] write failed:", (err as Error).message);
  }
}

export function recordRunStarted(runId: string, canvasId: string): Promise<void> {
  return write(() => getDb().insert(pipelineRuns).values({ id: runId, canvasId }));
}

export function recordRunStage(runId: string, stage: string): Promise<void> {
  return write(() =>
    getDb().update(pipelineRuns).set({ stage }).where(eq(pipelineRuns.id, runId)),
  );
}

export function recordRunFinished(runId: string, status: RunOutcome, summary: RunSummary): Promise<void> {
  return write(() =>
    getDb()
      .update(pipelineRuns)
      .set({
        status,
        succeeded: summary.succeeded,
        failed: summary.failed,
        skipped: summary.skipped ?? 0,
        message: summary.message ?? null,
        finishedAt: new Date(),
      })
      .where(eq(pipelineRuns.id, runId)),
  );
}

/** 运行只活在进程内存里：启动时仍是 running 的记录必然是上一个进程中断留下的。 */
export function markInterruptedPipelineRuns(): Promise<void> {
  return write(() =>
    getDb()
      .update(pipelineRuns)
      .set({
        status: "interrupted",
        message: "服务重启导致出片中断，已完成的结果保留在画布上，可重新出片或重试失败项",
        finishedAt: new Date(),
      })
      .where(eq(pipelineRuns.status, "running")),
  );
}

/** 画布最近一次运行；运行记录不可用时按没有记录处理。 */
export async function latestPipelineRun(canvasId: string): Promise<PipelineRun | null> {
  try {
    const [run] = await getDb()
      .select()
      .from(pipelineRuns)
      .where(eq(pipelineRuns.canvasId, canvasId))
      .orderBy(desc(pipelineRuns.startedAt))
      .limit(1);
    return run ?? null;
  } catch (err) {
    console.warn("[pipeline-run] read failed:", (err as Error).message);
    return null;
  }
}
