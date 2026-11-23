import { useCallback, useEffect, useRef, useState } from "react";
import { api, type NewsJobStatus, type RefreshAllJobStatus, type SyncJobStatus, type UniverseJobStatus } from "../lib/api";

/**
 * 后台长任务（一键同步 / 标的池刷新 / 消息面抓取）的通用消费 hook。
 *
 * 轮询策略：**只在运行中**以 2s 轮询状态端点；空闲时一次都不轮询——
 * 完成时刻由 SSE（`data_updated` / `news_updated`）和各页自己的查询失效兜底。
 * 挂载时先读一次状态：任务跑到一半刷新页面，UI 要能接着显示"进行中"，
 * 而不是假装什么都没发生。
 *
 * 三种任务的差异只有端点与"能否停止"：标的池刷新与消息面抓取的底层请求
 * 都**没有逐批 / 逐源回调**，停止按钮按下去不会有任何效果，所以它们没有停止
 * 能力，`stop()` 直接返回原因（详见 app/web/universe_job.py、app/web/news_job.py）。
 */

const POLL_MS = 2_000;

export type JobKind = "sync" | "universe" | "news" | "refreshAll";
export type JobStatus = SyncJobStatus | UniverseJobStatus | NewsJobStatus | RefreshAllJobStatus;

/** 任务类型 → 状态类型的映射（泛型 hook 用，避免联合类型把字段窄化没）。 */
type StatusOf<K extends JobKind> = K extends "sync"
  ? SyncJobStatus
  : K extends "universe"
    ? UniverseJobStatus
    : K extends "refreshAll"
      ? RefreshAllJobStatus
      : NewsJobStatus;

export interface JobHandle<S extends JobStatus = JobStatus> {
  status: S | null;
  /** 启动任务。被拒绝（互斥/已在跑）时 ok=false，message 是给用户看的原因。 */
  start: (payload?: unknown) => Promise<{ ok: boolean; message: string }>;
  stop: () => Promise<{ ok: boolean; message: string }>;
}

const ENDPOINTS: Record<
  JobKind,
  {
    start: (payload?: unknown) => Promise<{ running: boolean; message: string }>;
    status: () => Promise<JobStatus>;
    stop: (() => Promise<{ stopping?: boolean; message: string }>) | null;
  }
> = {
  sync: {
    // payload === "fund" 时只补自选基金净值，其余走全市场
    start: (payload?: unknown) =>
      api.startSync(payload === "fund" ? "fund" : payload === "watchlist" ? "watchlist" : "market"),
    status: api.syncStatus,
    stop: api.stopSync,
  },
  universe: { start: api.startUniverseRefresh, status: api.universeRefreshStatus, stop: null },
  news: { start: api.startNewsRefresh, status: api.newsRefreshStatus, stop: null },
  refreshAll: {
    // payload === "peer" 时只跑同类排名那一步，其余走全量
    start: (payload?: unknown) =>
      payload === "peer" ? api.startFundRankRefresh() : api.startRefreshAll(),
    status: api.refreshAllStatus,
    stop: null,
  },
};

export function useJob<K extends JobKind>(kind: K): JobHandle<StatusOf<K>> {
  const [status, setStatus] = useState<JobStatus | null>(null);
  const runningRef = useRef(false);

  const refresh = useCallback(async () => {
    try {
      const next = await ENDPOINTS[kind].status();
      runningRef.current = next.running;
      setStatus(next);
    } catch {
      // 服务没起来（或旧进程没这个端点）：保持上一个状态，页面自己有错误态
    }
  }, [kind]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      if (runningRef.current) void refresh();
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const start = useCallback(async (payload?: unknown) => {
    try {
      const result = await ENDPOINTS[kind].start(payload);
      await refresh();
      return { ok: true, message: result.message };
    } catch (error) {
      return { ok: false, message: error instanceof Error ? error.message : "启动失败" };
    }
  }, [kind, refresh]);

  const stop = useCallback(async () => {
    const endpoint = ENDPOINTS[kind].stop;
    if (!endpoint) {
      return {
        ok: false,
        message:
          kind === "news"
            ? "消息面抓取启动后无法中途停止（逐源抓取没有中断回调），请等它跑完（通常几十秒）。"
            : "该任务启动后无法中途停止（抓取没有分批回调），请等它跑完（约几分钟）。",
      };
    }
    try {
      const result = await endpoint();
      await refresh();
      return { ok: true, message: result.message };
    } catch (error) {
      return { ok: false, message: error instanceof Error ? error.message : "停止失败" };
    }
  }, [kind, refresh]);

  return { status: status as StatusOf<K> | null, start, stop };
}

/** 横幅「立即刷新数据」按钮用的薄包装（保持原引用点不变）。 */
export function useSyncJob(): JobHandle<SyncJobStatus> {
  return useJob("sync");
}

/** 消息面页「更新消息面」按钮用的薄包装（只抓新闻，不动行情）。 */
export function useNewsJob(): JobHandle<NewsJobStatus> {
  return useJob("news");
}
