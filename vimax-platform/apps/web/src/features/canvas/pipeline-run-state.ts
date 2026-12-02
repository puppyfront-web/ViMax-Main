import type { PipelineStage } from "@vimax/contracts";

export const STAGE_ORDER: PipelineStage[] = ["storyboard", "shot", "image", "video", "concat"];

export interface PipelineStageState {
  stage: PipelineStage;
  status: "pending" | "running" | "done" | "failed";
  done: number;
  total: number;
}

export interface AutoPipelineState {
  runId: string | null;
  status: "idle" | "running" | "done" | "failed" | "cancelled";
  stages: PipelineStageState[];
  summary: { succeeded: number; failed: number; skipped?: number; message?: string } | null;
}

/** A `canvas.getPipelineRun` result — the server-side record of one run. */
export interface PipelineRunSnapshot {
  run_id: string;
  status: "running" | "done" | "failed" | "cancelled" | "interrupted";
  stage: string | null;
  succeeded: number;
  failed: number;
  skipped: number;
  message: string | null;
}

export function initialStages(): PipelineStageState[] {
  return STAGE_ORDER.map((stage) => ({ stage, status: "pending", done: 0, total: 0 }));
}

export function idleState(): AutoPipelineState {
  return { runId: null, status: "idle", stages: initialStages(), summary: null };
}

export function stateFromRun(run: PipelineRunSnapshot): AutoPipelineState {
  if (run.status === "running") {
    const current = STAGE_ORDER.indexOf(run.stage as PipelineStage);
    return {
      runId: run.run_id,
      status: "running",
      stages: STAGE_ORDER.map((stage, index) => ({
        stage,
        status: index < current ? "done" : index === current ? "running" : "pending",
        done: 0,
        total: 0,
      })),
      summary: null,
    };
  }
  return {
    runId: run.run_id,
    status: run.status === "interrupted" ? "failed" : run.status,
    stages: initialStages().map((stage) =>
      run.status === "done" ? { ...stage, status: "done" } : stage,
    ),
    summary: {
      succeeded: run.succeeded,
      failed: run.failed,
      skipped: run.skipped,
      message: run.message ?? undefined,
    },
  };
}

/**
 * 用服务端运行记录对齐本地状态。本地状态由 WS 实时事件驱动、带节点级进度；
 * 服务端记录不带，所以只在本地缺失（刷新/重连后）或能推动终态时采纳：
 * - 本地已终态时拒绝被同 run 的 `running` 覆盖——终态先落库再广播，查询响应
 *   滞后于 WS 事件时会把已结束的运行拉回转圈
 * - 双方都在跑同一 run 时保留本地 stages，避免把实时进度清零
 */
export function reconcileRunSnapshot(
  prev: AutoPipelineState,
  run: PipelineRunSnapshot,
): AutoPipelineState {
  if (prev.runId !== run.run_id) {
    // 刚点「出片」、runId 还没回来时不采纳，避免被上一轮的记录覆盖
    const adoptable =
      prev.status !== "running" && (run.status === "running" || run.status === "interrupted");
    return adoptable ? stateFromRun(run) : prev;
  }
  if (prev.status !== "running") return prev;
  return run.status === "running" ? prev : stateFromRun(run);
}
