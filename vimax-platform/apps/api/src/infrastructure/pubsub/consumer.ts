import type { Redis } from "ioredis";
import { getRedisSubscriber } from "../redis/client.js";
import { handleJobEvent } from "../../domain/job/job-event.service.js";
import { replayStoredJobResults } from "../../domain/job/job-stall.js";
import { createSerialQueue } from "./serial-queue.js";

// 同一时刻只处理一个事件：补放的终态事件与实时事件可能指向同一任务，
// 并发处理会把 completed 的副作用执行两次。
const dispatch = createSerialQueue();
let subscriber: Redis | null = null;
let onMessage: ((pattern: string, channel: string, message: string) => void) | null = null;

export async function startJobEventConsumer(): Promise<void> {
  if (subscriber) {
    return;
  }

  const sub = getRedisSubscriber();
  await sub.psubscribe("events:job:*");

  onMessage = (_pattern: string, _channel: string, message: string) => {
    void dispatch(() => handleJobEvent(message)).catch((err) => {
      console.error("Failed to handle job event:", err);
    });
  };
  sub.on("pmessage", onMessage);
  subscriber = sub;

  console.log("Job event consumer subscribed to events:job:*");
}

/** Replays terminal events that were published while no API instance was subscribed. */
export function replayMissedJobEvents(): Promise<number> {
  return dispatch(replayStoredJobResults);
}

/** Stops consuming and resolves once the event being handled has finished. */
export async function stopJobEventConsumer(): Promise<void> {
  const sub = subscriber;
  subscriber = null;
  if (!sub) {
    return;
  }
  await sub.punsubscribe("events:job:*");
  if (onMessage) {
    sub.off("pmessage", onMessage);
    onMessage = null;
  }
  await dispatch(() => Promise.resolve());
}
