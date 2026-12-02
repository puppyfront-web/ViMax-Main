import assert from "node:assert/strict";
import test from "node:test";
import { reconcileRunSnapshot, stateFromRun, idleState } from "./pipeline-run-state.js";

const base = { run_id: "run-1", stage: null, succeeded: 2, failed: 0, skipped: 0, message: null };

test("a running run restores the stepper at its persisted stage", () => {
  const state = stateFromRun({ ...base, status: "running", stage: "image" });

  assert.equal(state.status, "running");
  assert.equal(state.runId, "run-1");
  assert.deepEqual(
    state.stages.map((s) => `${s.stage}:${s.status}`),
    ["storyboard:done", "shot:done", "image:running", "video:pending", "concat:pending"],
  );
});

test("a running run with no persisted stage keeps every stage pending", () => {
  const state = stateFromRun({ ...base, status: "running", stage: null });

  assert.ok(state.stages.every((s) => s.status === "pending"));
});

test("an interrupted run surfaces as failed with the server message", () => {
  const state = stateFromRun({ ...base, status: "interrupted", message: "服务重启导致出片中断" });

  assert.equal(state.status, "failed");
  assert.deepEqual(state.summary, {
    succeeded: 2,
    failed: 0,
    skipped: 0,
    message: "服务重启导致出片中断",
  });
});

test("a completed run marks every stage done", () => {
  const state = stateFromRun({ ...base, status: "done", stage: "concat" });

  assert.equal(state.status, "done");
  assert.ok(state.stages.every((s) => s.status === "done"));
});

test("cancelled and failed runs keep their own status", () => {
  assert.equal(stateFromRun({ ...base, status: "cancelled" }).status, "cancelled");
  assert.equal(stateFromRun({ ...base, status: "failed" }).status, "failed");
});

// ── reconcileRunSnapshot：服务端记录与本地实时状态的对账 ──────────────────

test("an idle client adopts a running run after reload", () => {
  const next = reconcileRunSnapshot(idleState(), { ...base, status: "running", stage: "image" });
  assert.equal(next.runId, "run-1");
  assert.equal(next.status, "running");
});

test("a client that just started a run is not overwritten by the previous run's record", () => {
  const starting = { ...idleState(), status: "running" as const };
  const next = reconcileRunSnapshot(starting, { ...base, status: "done" });
  assert.equal(next, starting);
});

test("a running client keeps its live progress when the record is also running", () => {
  const live = stateFromRun({ ...base, status: "running", stage: "shot" });
  live.stages[1] = { stage: "shot", status: "running", done: 3, total: 5 };
  const next = reconcileRunSnapshot(live, { ...base, status: "running", stage: "shot" });
  assert.equal(next, live);
});

test("a terminal client is not dragged back to running by a stale record", () => {
  const finished = stateFromRun({ ...base, status: "done" });
  const next = reconcileRunSnapshot(finished, { ...base, status: "running", stage: "concat" });
  assert.equal(next, finished);
});

test("a running client adopts the terminal record when it missed the finish event", () => {
  const live = stateFromRun({ ...base, status: "running", stage: "concat" });
  const next = reconcileRunSnapshot(live, { ...base, status: "done" });
  assert.equal(next.status, "done");
  assert.equal(next.runId, "run-1");
});

test("an idle client ignores records of finished runs", () => {
  const idle = idleState();
  const next = reconcileRunSnapshot(idle, { ...base, status: "done" });
  assert.equal(next, idle);
});
