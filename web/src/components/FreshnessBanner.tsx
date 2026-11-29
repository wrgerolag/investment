import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { Freshness, RefreshAllStep } from "../lib/api";
import { useJob, useSyncJob } from "../hooks/useSyncJob";
import { useFreshness } from "../hooks/useFreshness";
import { useToast } from "./Toast";
import { fmtDate, fmtNum, STEP_STATUS_LABEL } from "../lib/format";
import { SNAPSHOT_MODE } from "../lib/snapshot";
import { plainText } from "../lib/text";

const ICONS: Record<string, ReactNode> = {
  ok: (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <circle cx="8" cy="8" r="6.5" stroke="currentColor" strokeWidth="1.4" />
      <path d="M5.4 8.2l1.8 1.8 3.5-3.8" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  ),
  warn: (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <path d="M8 2.6l5.6 10.2H2.4L8 2.6z" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
      <path d="M8 6.4v3.1" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      <circle cx="8" cy="11.4" r="0.8" fill="currentColor" />
    </svg>
  ),
  stale: (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <path d="M8 2.6l5.6 10.2H2.4L8 2.6z" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
      <path d="M8 6.4v3.1" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      <circle cx="8" cy="11.4" r="0.8" fill="currentColor" />
    </svg>
  ),
  unknown: (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <circle cx="8" cy="8" r="6.5" stroke="currentColor" strokeWidth="1.4" />
      <path d="M6.3 6.2a1.8 1.8 0 113 1.4c-.6.5-1.3.8-1.3 1.6" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
      <circle cx="8" cy="11.6" r="0.8" fill="currentColor" />
    </svg>
  ),
};

const CLASS: Record<string, string> = {
  ok: "banner info",
  warn: "banner warn",
  stale: "banner stale",
  unknown: "banner unknown",
};

const SOURCES: Array<{
  key: string;
  affects: string;
  job: "sync" | "universe" | "refreshAll";
  payload?: unknown;
  action: string;
  hint: string;
}> = [
  {
    key: "行情",
    affects: "K 线、均线、ATR、买卖点",
    job: "sync",
    payload: "market",
    action: "同步行情",
    hint: "补齐全市场约 5,500 只个股的日线，约 1~1.5 小时；后台运行、可离开页面",
  },
  {
    key: "收益快照",
    affects: "选股 / 选基的候选排序、反追高",
    job: "universe",
    action: "刷新标的池",
    hint: "重抓基金 / ETF 名录与区间收益（分钟级网络任务）",
  },
  {
    key: "基金净值",
    affects: "基金精算：年化、夏普、最大回撤",
    job: "sync",
    payload: "fund",
    action: "补基金净值",
    hint: "只补 8 只自选基金，约 10 秒；会先重置连续失败退避",
  },
  {
    key: "同类排名",
    affects: "4433 判定（同类前 40% / 33%）",
    job: "refreshAll",
    payload: "peer",
    action: "更新同类排名",
    hint: "需要同花顺密钥；无密钥或限流会明确提示失败原因",
  },
];

interface Props {
  freshness?: Freshness;
  onRefresh?: () => void;
  refreshing?: boolean;
}

/**
 * 全站唯一横幅宿主，挂在 AppShell 的内容区顶部。
 *
 * 019：此前 16 个页面各自渲染一次横幅，404 页则完全没有——「每页常驻」
 * 靠人工复制维持，新增页面极易漏掉。这里改为 Provider 注入一次：
 * 页面里保留的旧 `<FreshnessBanner />` 调用会自动变成 no-op（不会渲染
 * 第二条，也不会重复轮询状态端点），刷新结束时用 queryClient 让**所有**
 * 页面数据失效重取，比原来只 refetch 当前页更彻底。
 */
const FreshnessHostContext = createContext(false);

export function FreshnessProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const freshness = useFreshness();
  return (
    <FreshnessHostContext.Provider value={true}>
      <FreshnessBannerCore
        freshness={freshness.data}
        onRefresh={() => void queryClient.invalidateQueries()}
        refreshing={freshness.isFetching}
      />
      {children}
    </FreshnessHostContext.Provider>
  );
}

/** 页面内的兼容入口：宿主已注入时不再渲染，避免重复横幅。 */
export function FreshnessBanner(props: Props) {
  const hosted = useContext(FreshnessHostContext);
  if (hosted) return null;
  return <FreshnessBannerCore {...props} />;
}

function FreshnessBannerCore({ freshness, onRefresh, refreshing = false }: Props) {
  const sync = useSyncJob();
  const universe = useJob("universe");
  const refreshAll = useJob("refreshAll");
  const toast = useToast();
  const [starting, setStarting] = useState<string>("");
  const wasRunning = useRef(false);

  const anyRunning = Boolean(
    sync.status?.running || universe.status?.running || refreshAll.status?.running,
  );
  const steps: RefreshAllStep[] = refreshAll.status?.steps ?? [];
  const summary = refreshAll.status?.summary ?? null;
  const currentStepLabel =
    steps.find((step) => step.key === refreshAll.status?.current_step)?.label ?? "";

  // 任一刷新任务结束（运行中 → 空闲）时报一次结果并重取页面数据
  useEffect(() => {
    if (wasRunning.current && !anyRunning) {
      const message =
        refreshAll.status?.message ||
        sync.status?.message ||
        universe.status?.message ||
        "刷新已结束";
      const failed = Boolean(
        refreshAll.status?.error || sync.status?.error || universe.status?.error,
      );
      toast.push({ tone: failed ? "error" : "success", message });
      onRefresh?.();
    }
    wasRunning.current = anyRunning;
  }, [anyRunning, refreshAll.status, sync.status, universe.status, toast, onRefresh]);

  const run = async (
    key: string,
    job: "sync" | "universe" | "refreshAll",
    payload?: unknown,
  ) => {
    const handle = job === "sync" ? sync : job === "universe" ? universe : refreshAll;
    setStarting(key);
    try {
      const result = await handle.start(payload);
      if (!result.ok) toast.push({ tone: "error", message: result.message });
    } finally {
      setStarting("");
    }
  };

  if (!freshness) {
    return (
      <div className="banner unknown" role="status">
        <span className="banner-icon">{ICONS.unknown}</span>
        <span className="banner-text">正在读取数据新鲜度…</span>
      </div>
    );
  }

  const level = CLASS[freshness.level] ? freshness.level : "unknown";
  const sourceEntries = SOURCES.map((meta) => ({
    meta,
    src: freshness.sources?.[meta.key],
  })).filter((item) => item.src);
  const totalSeconds = summary && typeof summary.seconds === "number" ? summary.seconds : null;

  return (
    <div
      className={`${CLASS[level]} freshness-banner`}
      role={level === "stale" ? "alert" : "status"}
      aria-live={level === "stale" ? "assertive" : "polite"}
      style={{ flexDirection: "column", alignItems: "stretch", gap: 8 }}
    >
      <div className="freshness-main">
        <span className="banner-icon">{ICONS[level]}</span>
        <span className="banner-text" style={{ flex: 1 }}>
          {anyRunning ? (
            <>
              {sync.status?.running
                ? `正在同步行情：${sync.status.done ?? 0}/${sync.status.total ?? 0}${
                    sync.status.current_code ? ` · ${sync.status.current_code}` : ""
                  }`
                : universe.status?.running
                  ? "正在刷新标的池（基金 / ETF 名录与收益）…"
                  : `正在刷新数据…${currentStepLabel ? `当前步骤：${currentStepLabel}` : ""}`}
            </>
          ) : (
            <>
              {plainText(freshness.message)}
              {freshness.latest_trade_date && (
                <span style={{ opacity: 0.8 }}>
                  （最新交易日 {fmtDate(freshness.latest_trade_date)}）
                </span>
              )}
            </>
          )}
        </span>
        <div className="banner-actions" style={SNAPSHOT_MODE ? { display: "none" } : undefined}>
          {sync.status?.running && (
            <button
              type="button"
              className="btn ghost sm"
              onClick={() => {
                void sync.stop().then((result) => {
                  if (!result.ok) toast.push({ tone: "info", message: result.message });
                });
              }}
              title="在当前这只标的抓完后停下，已写入的数据保留"
            >
              停止同步
            </button>
          )}
          {onRefresh && (
            <button type="button" className="btn ghost sm" onClick={onRefresh} disabled={refreshing}>
              {refreshing ? <span className="spinner" aria-hidden="true" /> : null}
              重新读取
            </button>
          )}
          <button
            type="button"
            className="btn secondary sm"
            onClick={() => void run("__all__", "refreshAll")}
            disabled={anyRunning || starting !== ""}
            title="依次刷新：行情 → 股票收益快照 → 基金/ETF 收益快照 → 同类排名"
          >
            {starting === "__all__" ? <span className="spinner" aria-hidden="true" /> : null}
            一键刷新全部
          </button>
        </div>
      </div>

      {sourceEntries.length > 0 && (
        <details className="freshness-details">
          <summary>数据源详情</summary>
          <div className="fresh-sources">
          {sourceEntries.map(({ meta, src }) => {
            if (!src) return null;
            // stale 是数据严重度，不是股价涨跌：用 danger/warning 色，
            // 不能拿红涨绿跌的 --up-600 来表达。
            const tone =
              src.level === "ok"
                ? "var(--text-tertiary)"
                : src.level === "stale"
                  ? "var(--danger-text)"
                  : src.level === "warn"
                    ? "var(--warning-text)"
                    : "var(--text-secondary)";
            const busy = anyRunning || starting !== "";
            return (
              <div key={meta.key} className="fresh-row">
                <span className="fresh-source-name" style={{ fontWeight: 600 }}>
                  {meta.key}
                </span>
                <span className="tnum" style={{ color: tone }}>
                  {src.date ? fmtDate(src.date) : "未取到"}
                </span>
                <span className="tnum" style={{ color: tone }}>
                  {src.date ? (src.lag > 0 ? `落后 ${src.lag} 个交易日` : "最新") : "—"}
                </span>
                <span style={{ color: "var(--text-tertiary)" }}>影响：{meta.affects}</span>
                <button
                  type="button"
                  className="btn ghost sm"
                  disabled={busy}
                  title={meta.hint}
                  onClick={() => void run(meta.key, meta.job, meta.payload)}
                  style={SNAPSHOT_MODE ? { display: "none" } : undefined}
                >
                  {starting === meta.key ? <span className="spinner" aria-hidden="true" /> : null}
                  {meta.action}
                </button>
              </div>
            );
          })}
          </div>
        </details>
      )}

      {steps.length > 0 && (
        <div className="fresh-steps">
          {steps.map((step) => (
            <span
              key={step.key}
              style={{
                color:
                  step.status === "failed"
                    ? "var(--danger-text)"
                    : step.status === "ok"
                      ? "var(--success-text)"
                      : "var(--text-secondary)",
              }}
            >
              {step.label}：{STEP_STATUS_LABEL[step.status] ?? step.status}
              {step.message ? `（${step.message}）` : ""}
            </span>
          ))}
          {totalSeconds != null && (
            <span className="tnum" style={{ color: "var(--text-tertiary)" }}>
              累计 {fmtNum(totalSeconds, 1)} 秒
            </span>
          )}
        </div>
      )}
    </div>
  );
}
