import assert from "node:assert/strict";
import { test } from "node:test";
import { createSerialQueue } from "./serial-queue.js";

test("createSerialQueue runs tasks one at a time in submission order", async () => {
  const dispatch = createSerialQueue();
  const order: string[] = [];
  let active = 0;
  let maxActive = 0;

  const task = (name: string, ms: number) => async () => {
    active += 1;
    maxActive = Math.max(maxActive, active);
    await new Promise((resolve) => setTimeout(resolve, ms));
    order.push(name);
    active -= 1;
    return name;
  };

  const results = await Promise.all([
    dispatch(task("first", 20)),
    dispatch(task("second", 1)),
    dispatch(task("third", 1)),
  ]);

  assert.deepEqual(order, ["first", "second", "third"]);
  assert.deepEqual(results, ["first", "second", "third"]);
  assert.equal(maxActive, 1);
});

test("a failed task rejects for its caller without blocking later tasks", async () => {
  const dispatch = createSerialQueue();

  const failure = dispatch(async () => {
    throw new Error("boom");
  });
  const later = dispatch(async () => "recovered");

  await assert.rejects(failure, /boom/);
  assert.equal(await later, "recovered");
});

test("a task that throws synchronously is still isolated to its caller", async () => {
  const dispatch = createSerialQueue();

  await assert.rejects(
    dispatch(() => {
      throw new Error("sync boom");
    }),
    /sync boom/,
  );
  assert.equal(await dispatch(async () => 42), 42);
});
