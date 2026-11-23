import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import type { Freshness } from "../lib/api";
import { SNAPSHOT_MODE } from "../lib/snapshot";
import type { TrackingPayload } from "../types/pages";

/**
 * 实时更新通道：SSE 优先，连不上降级轮询（设计规范 9.3「长任务 SSE 优先 + 2s 轮询降级」的全局数据版）。
 *
 * 为什么需要它
 * ------------
 * 后端跑 `afc sync` / `afc news fetch` 的时候页面是开着的，
 * 没有推送通道的话，用户必须手动刷新浏览器才能看到新数据——
 * 而"数据没变"和"通道坏了"在页面上长得一模一样，都是静止。
 *
 * 通道契约（app/web/events.py 是权威）
 * ---------------------------------
 * `hello`        连接即全量快照 → 直接写新鲜度缓存，不额外发请求
 * `data_updated` 行情水位变了（sync 之后）→ 全量失效，各页面自行重取
 * `news_updated` 消息面水位变了（抓新闻/抽事件/物化因子之后）→ 只失效消息面
 * `task`         补深状态变化 → 失效设置页（补深卡在那里）
 * `ping`         15s 心跳，不需要动作（新鲜度查询自己有 60s 兜底轮询）
 *
 * 降级策略
 * --------
 * EventSource 自带 3s 重连；连续 `ERROR_LIMIT` 次都没连上就判定端点不可用
 * （例如服务是改动前的旧进程），转为轮询：每 15s 问一次 `/api/freshness`
 * （一次 max(trade_date) 查询，本地库无压力），水位变了才全量失效；
 * 消息面每 60s 单独刷一次。轮询期间每 60s 试探一次 SSE，恢复即回到实时。
 */

/** 连接状态：正在连接 / 实时（SSE）/ 降级轮询 / 只读快照。顶栏状态点按这个渲染。 */
export type LiveState = "connecting" | "live" | "polling" | "snapshot";

/** 降级轮询间隔（毫秒）。只问新鲜度，一次 max(trade_date)。 */
const POLL_MS = 15_000;
/** 降级轮询时消息面的刷新间隔（毫秒）。没有 SSE 时新闻也得动。 */
const NEWS_POLL_MS = 60_000;
/** 连续这么多次连不上就降级。EventSource 自己会重连，给它两次机会。 */
const ERROR_LIMIT = 2;
/** 降级期间每隔这么久试探一次 SSE 是否恢复（毫秒）。 */
const PROBE_MS = 60_000;

function freshnessKey(fresh: Freshness): string {
  // 执行层水位也要进 key：只同步持仓/在途标的时排名层众数可能纹丝不动，
  // 但「生成计划」按钮的禁用判据已经变了，必须触发失效让它恢复。
  const exec = fresh.execution;
  return (
    `${fresh.latest_trade_date ?? ""}|${fresh.level ?? ""}|${fresh.lag_trading_days ?? 0}` +
    `|${exec?.level ?? ""}|${exec?.lag_trading_days ?? 0}`
  );
}

function parsePayload(raw: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

export function useServerEvents(onTracking?: (payload: TrackingPayload) => void): LiveState {
  const queryClient = useQueryClient();
  const [state, setState] = useState<LiveState>(SNAPSHOT_MODE ? "snapshot" : "connecting");

  useEffect(() => {
    // 只读快照站点没有后端事件源，不发起 SSE 也不轮询（数据本身不会变）
    if (SNAPSHOT_MODE) return;

    let source: EventSource | null = null;
    let pollTimer: number | undefined;
    let probeTimer: number | undefined;
    let errors = 0;
    let disposed = false;
    let pollCount = 0;
    // 用当前缓存初值，避免降级第一轮把"没变"误判成"变了"
    const cached = queryClient.getQueryData<Freshness>(["freshness"]);
    let lastKey = cached ? freshnessKey(cached) : "";

    const invalidateAll = () => {
      void queryClient.invalidateQueries();
    };
    const invalidateNews = () => {
      void queryClient.invalidateQueries({ queryKey: ["news"] });
    };
    const invalidateSettings = () => {
      void queryClient.invalidateQueries({ queryKey: ["settings"] });
    };
    const invalidateTracking = () => {
      void queryClient.invalidateQueries({ queryKey: ["tracking"] });
    };

    const stopPolling = () => {
      if (pollTimer !== undefined) {
        window.clearInterval(pollTimer);
        pollTimer = undefined;
      }
      if (probeTimer !== undefined) {
        window.clearInterval(probeTimer);
        probeTimer = undefined;
      }
    };

    const startPolling = () => {
      if (pollTimer !== undefined || disposed) return;
      setState("polling");
      const tick = async () => {
        try {
          const fresh = await api.freshness();
          const key = freshnessKey(fresh);
          if (key !== lastKey) {
            lastKey = key;
            invalidateAll();
          }
        } catch {
          // 服务没起来（或旧进程没这个端点）：静默，下一轮再试。
          // 页面本身有错误态，这里不再叠一层报错。
        }
        pollCount += 1;
        if (pollCount % Math.max(1, Math.round(NEWS_POLL_MS / POLL_MS)) === 0) {
          invalidateNews();
        }
      };
      void tick();
      pollTimer = window.setInterval(tick, POLL_MS);
      probeTimer = window.setInterval(connect, PROBE_MS);
    };

    function connect(): void {
      if (disposed) return;
      source?.close();
      // 必须用绝对路径：SPA 挂在 /app/ 下，相对路径会拼成 /app/api/events
      const next = new EventSource("/api/events");
      source = next;

      next.addEventListener("open", () => {
        errors = 0;
        stopPolling();
        setState("live");
      });

      next.addEventListener("error", () => {
        errors += 1;
        // EventSource 自带 3s 重连；连着失败才说明端点不可用
        if (errors >= ERROR_LIMIT) startPolling();
      });

      next.addEventListener("hello", (event) => {
        const payload = parsePayload((event as MessageEvent).data);
        const fresh = payload?.freshness as Freshness | undefined;
        if (fresh?.latest_trade_date !== undefined || fresh?.level !== undefined) {
          queryClient.setQueryData(["freshness"], fresh);
          lastKey = freshnessKey(fresh);
        }
      });

      next.addEventListener("data_updated", () => invalidateAll());
      next.addEventListener("news_updated", () => invalidateNews());
      next.addEventListener("task", () => invalidateSettings());
      // 持仓跟踪：紧急项集合变化（止损卖出 / 止盈减仓）时，刷新角标与跟踪页，
      // 并把变更交给上层（AppShell）决定是否弹提醒——这就是"合适的时间给建议"。
      next.addEventListener("tracking_updated", (event) => {
        invalidateTracking();
        if (onTracking) {
          const payload = parsePayload((event as MessageEvent).data);
          if (payload) onTracking(payload as unknown as TrackingPayload);
        }
      });
      // ping / close 不需要处理：前者只是心跳，后者服务端到点收工，EventSource 自动重连
    }

    connect();

    return () => {
      disposed = true;
      stopPolling();
      source?.close();
    };
  }, [queryClient]);

  return state;
}
