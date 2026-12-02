import "dotenv/config";
import { createServer } from "node:http";
import { serve, type ServerType } from "@hono/node-server";
import { trpcServer } from "@hono/trpc-server";
import { Hono } from "hono";
import { cors } from "hono/cors";
import { config, validateProductionConfig } from "./config/env.js";
import { closeDb, getDb } from "./infrastructure/db/client.js";
import { sql } from "drizzle-orm";
import { closeRedis, getRedisQueue } from "./infrastructure/redis/client.js";
import { closeQueue, startAllBridgeWorkers } from "./infrastructure/queue/bullmq.js";
import {
  replayMissedJobEvents,
  startJobEventConsumer,
  stopJobEventConsumer,
} from "./infrastructure/pubsub/consumer.js";
import { jobSseHandler } from "./realtime/job-sse.route.js";
import { createWebSocketServer, handleUpgrade } from "./realtime/websocket.js";
import { initVendorRegistry } from "./domain/vendor/vendor-registry.js";
import { initSkillRegistry } from "./domain/skill/skill-registry.js";
import { seedModels } from "./domain/model/model.service.js";
import { sweepGeneratedAssets } from "./domain/asset/asset-offload.js";
import { sweepStalledJobs } from "./domain/job/job-stall.js";
import { markInterruptedPipelineRuns } from "./domain/canvas/pipeline-run.store.js";
import { appRouter } from "./trpc/router.js";
import { createContext } from "./trpc/trpc.js";

const app = new Hono();
let ready = false;
let httpServer: ServerType | null = null;

app.use(
  "*",
  cors({
    origin: config.corsOrigins(),
    allowMethods: ["GET", "POST", "OPTIONS"],
  }),
);

app.get("/health", (c) => c.json({ ok: ready, service: "vimax-api" }, ready ? 200 : 503));

app.get("/sse/jobs/:jobId", jobSseHandler);

app.use(
  "/trpc/*",
  trpcServer({
    router: appRouter,
    createContext: (opts) => createContext(opts),
  }),
);

const port = config.apiPort();
const host = config.apiHost();

async function bootstrap() {
  validateProductionConfig();
  await getDb().execute(sql`select 1`);
  await getRedisQueue().ping();
  console.log("Database and Redis connections are ready");

  try {
    const seeded = await seedModels();
    if (seeded > 0) console.log(`Seeded ${seeded} default models`);
  } catch (err) {
    if (process.env.NODE_ENV === "production") throw err;
    console.warn("Model seeding skipped:", (err as Error).message);
  }

  await startAllBridgeWorkers();
  console.log("BullMQ bridge workers started (image/video/concat/audio/pipeline)");

  await startJobEventConsumer();
  // 上个进程退出期间 worker 照常出结果，那些事件没有订阅者——启动即补放。
  const replayed = await replayMissedJobEvents().catch((err: unknown) => {
    console.warn("[job-replay] startup replay failed:", (err as Error).message);
    return 0;
  });
  if (replayed > 0) console.log(`[job-replay] replayed ${replayed} terminal events missed while offline`);
  // 出片运行只活在进程内存里：上一个进程遗留的运行在此标记为中断。
  await markInterruptedPipelineRuns();

  // Create WebSocket server
  createWebSocketServer();

  // Initialize vendor plugin system
  initVendorRegistry();

  // Initialize skill system
  initSkillRegistry();

  // ── 本地化存储 TTL 清扫 ──────────────────────────────────────
  // 未被客户端认领的 generated 资产二进制超过 TTL 后删除（元数据行保留）。
  // 每 6 小时跑一轮；ASSET_SWEEP_TTL_HOURS=0 可关闭。
  const sweepTtlHours = config.assetSweepTtlHours();
  if (sweepTtlHours > 0) {
    const runSweep = async () => {
      try {
        const { swept } = await sweepGeneratedAssets(sweepTtlHours);
        if (swept > 0) console.log(`[asset-sweep] offloaded ${swept} stale generated assets`);
      } catch (err) {
        console.warn("[asset-sweep] failed:", (err as Error).message);
      }
    };
    const sweepTimer = setInterval(() => void runSweep(), 6 * 3600 * 1000);
    sweepTimer.unref();
    // 启动后延迟 2 分钟跑首轮，避开启动高峰
    const firstRun = setTimeout(() => void runSweep(), 2 * 60 * 1000);
    firstRun.unref();
  }

  // ── 任务收敛（每 15 分钟）────────────────────────────────────
  // 先补放漏掉的终态事件，再清理僵尸任务：顺序反了会把已完成的任务误判为
  // 超时。僵尸是 worker/宿主崩溃后遗留的 queued/running 行，它们占着节点
  // 的在途锁，标记失败才能让重试重新可行。
  const runJobSweep = async () => {
    try {
      const replayed = await replayMissedJobEvents();
      if (replayed > 0) console.log(`[job-replay] replayed ${replayed} terminal events`);
      const { swept } = await sweepStalledJobs();
      if (swept > 0) console.log(`[job-stall] marked ${swept} stalled jobs as failed`);
    } catch (err) {
      console.warn("[job-sweep] failed:", (err as Error).message);
    }
  };
  const jobSweepTimer = setInterval(() => void runJobSweep(), 15 * 60 * 1000);
  jobSweepTimer.unref();
  const jobSweepFirst = setTimeout(() => void runJobSweep(), 60 * 1000);
  jobSweepFirst.unref();

  // Start Hono HTTP server — serve() returns the underlying http.Server
  httpServer = serve({ fetch: app.fetch, port, hostname: host }, (info) => {
    ready = true;
    console.log(`ViMax API listening on http://${info.address}:${info.port}`);
    console.log(`SSE endpoint: http://${info.address}:${info.port}/sse/jobs/:jobId`);
    console.log(`WebSocket endpoint: ws://${info.address}:${info.port}/ws`);
  });

  // Handle WebSocket upgrades on the same HTTP server
  httpServer.on("upgrade", (req, socket, head) => {
    handleUpgrade(req, socket, head);
  });
}

// Docker 停容器时先发 SIGTERM、10s 后 SIGKILL：在宽限期内停止接收新请求，
// 并等正在处理的事件写完库——半路被杀会留下「任务已成功、节点还在运行」。
const SHUTDOWN_GRACE_MS = 8_000;

let shuttingDown = false;

async function shutdown(signal: NodeJS.Signals): Promise<void> {
  // 编排器可能重发信号（Docker stop 超时 / 手动 Ctrl-C 双击），重入会并发关停两次。
  if (shuttingDown) return;
  shuttingDown = true;
  console.log(`Received ${signal}, shutting down`);
  ready = false;
  httpServer?.close();
  setTimeout(() => process.exit(1), SHUTDOWN_GRACE_MS).unref();
  try {
    await stopJobEventConsumer();
    await closeQueue();
  } finally {
    await Promise.allSettled([closeRedis(), closeDb()]);
    process.exit(0);
  }
}

bootstrap();
for (const signal of ["SIGTERM", "SIGINT"] as const) {
  process.on(signal, () => void shutdown(signal));
}
