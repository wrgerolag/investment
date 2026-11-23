import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api, type RefreshAllJobStatus, type UniverseGap, type UniverseReadiness, type UniverseReadinessPayload } from "../lib/api";
import { Badge } from "./Badge";
import { DataTable, type Column } from "./DataTable";
import { fmtDate, fmtNum } from "../lib/format";

/**
 * 全量池闸门面板。
 *
 * 进入选股 / 选基页时，后端返回 409 `universe_not_ready` 就渲染它：
 *   - 自动触发一次补齐（`useRef` 防重复，StrictMode 也只跑一次）；
 *   - 进度、步骤、缺口、预计耗时可看；
 *   - 自动补完仍有缺口时给「手动补齐缺口」；
 *   - 可停止（行情逐只检查，基金/ETF 快照步骤在本步骤结束后停止）；
 *   - 补齐前后对比：baseline vs 现在。
 *
 * 关键原则：这里只展示真实状态，不伪造进度；外部 CLI 同步进行中时
 * 不启动第二个任务，也不发送停止请求。
 */

const ASSET_LABEL: Record<string, string> = {
  stock: "股票",
  etf: "ETF",
  fund: "基金",
  all: "全部",
};

const STEP_LABEL: Record<string, string> = {
  market: "行情",
  universe_stock: "股票收益快照",
  universe_fund: "基金/ETF 收益快照",
  etf_history: "ETF 历史补数（手动）",
  peer_rank: "同类排名",
};

const STEP_MARK: Record<string, string> = {
  pending: "○",
  running: "…",
  ok: "✓",
  failed: "✕",
  cancelled: "■",
};

/** 逐标的状态（全集语义）：除 ok 外都是「已确认无数据」，只有 unknown 卡闸门。 */
const STATUS_LABEL: Record<string, string> = {
  ok: "有可用数据",
  insufficient: "历史不足一年",
  suspended: "停牌/疑似退市",
  unlisted: "未上市",
  no_source: "源不覆盖份额",
  unknown: "未确认",
};

const STATUS_ORDER = ["ok", "insufficient", "suspended", "unlisted", "no_source", "unknown"];

function describeGapKind(kind: UniverseGap["kind"]): string {
  return (
    {
      bars: "行情陈旧",
      returns: "收益快照陈旧",
      empty: "池为空",
      calendar: "交易日历缺口",
      database: "读取失败",
      coverage: "覆盖不足",
      unconfirmed: "状态未确认",
    }[kind] ?? kind
  );
}

function pctText(value: number | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return `${fmtNum(Math.max(0, Math.min(1, value)) * 100, 0)}%`;
}

function readinessSummary(row: UniverseReadiness): string {
  return `股票 ${fmtNum(row.counts.stock ?? 0, 0)} · ETF ${fmtNum(row.counts.etf ?? 0, 0)} · 基金 ${fmtNum(row.counts.fund ?? 0, 0)}`;
}

function asOfText(row: UniverseReadiness, asset: string): string {
  const value = row.returns_as_of?.[asset];
  return value ? fmtDate(value) : "—";
}

interface UniverseGateProps {
  assetTypes: string[];
  initialError?: ApiError | null;
  onReady: () => void;
}

export function UniverseGate({ assetTypes, initialError, onReady }: UniverseGateProps) {
  const [payload, setPayload] = useState<UniverseReadinessPayload | null>(null);
  const [baseline, setBaseline] = useState<UniverseReadiness | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState<string | null>(initialError?.message ?? null);
  const autoStarted = useRef(false);
  const readyNotified = useRef(false);

  const load = useCallback(async () => {
    try {
      const next = await api.universeReadiness(assetTypes);
      setPayload(next);
      setError(null);
      if (!next.readiness.ready) {
        // 第一次拿到的未就绪结果作为「补齐前」基线。
        setBaseline((prev) => prev ?? next.readiness);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, [assetTypes]);

  useEffect(() => {
    void load();
  }, [load]);

  // 自动触发一次：没有任务在跑、没有外部同步、且确实存在缺口。
  useEffect(() => {
    if (!payload || payload.readiness.ready || autoStarted.current) return;
    if (payload.refresh?.running || payload.external_sync.active) return;
    if (payload.readiness.gaps.length === 0) return;
    if (payload.readiness.refresh_steps.length === 0) {
      // 只剩手动步骤（例如 ETF 全市场补历史）：不自动开跑，避免一进页面就
      // 触发数十分钟的联网任务。
      autoStarted.current = true;
      setNotice("自动补齐没有可执行步骤；覆盖缺口需要点「手动补齐缺口」处理。");
      return;
    }
    autoStarted.current = true;
    void (async () => {
      setBusy(true);
      setNotice("已自动启动补齐，进度与缺口见下方。");
      try {
        const result = await api.ensureUniverse({ assetTypes, mode: "auto" });
        setNotice(result.message || "已自动启动补齐。");
        await load();
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) {
          // 409 = 已有任务 / 外部同步 / 无步骤，不是失败，如实展示。
          setNotice(e.message);
          await load();
        } else {
          setError(e instanceof Error ? e.message : String(e));
        }
      } finally {
        setBusy(false);
      }
    })();
  }, [assetTypes, load, payload]);

  // 有任务在跑或外部同步在写入时轮询；就绪后停止。
  useEffect(() => {
    if (!payload) return;
    const shouldPoll =
      Boolean(payload.refresh?.running) ||
      payload.external_sync.active ||
      !payload.readiness.ready;
    if (!shouldPoll) return;
    const timer = window.setInterval(() => void load(), 2000);
    return () => window.clearInterval(timer);
  }, [load, payload]);

  // 就绪后先让「补齐前后对比」显示一会儿，再通知父组件重新筛选。
  useEffect(() => {
    if (!payload?.readiness.ready || !baseline || readyNotified.current) return;
    readyNotified.current = true;
    const timer = window.setTimeout(() => onReady(), 1200);
    return () => window.clearTimeout(timer);
  }, [baseline, onReady, payload]);

  if (!payload) {
    return (
      <section className="card" style={{ marginTop: 12 }}>
        <div className="card-body">
          <div className="hint-line" role="status" aria-live="polite">
            {initialError ? initialError.message : "正在检查全量股票池 / 基金池是否最新……"}
          </div>
          {error && error !== initialError?.message ? (
            <div className="hint-line" style={{ color: "var(--danger)" }}>
              {error}
            </div>
          ) : null}
        </div>
      </section>
    );
  }

  const readiness = payload.readiness;
  const refresh: RefreshAllJobStatus | null = payload.refresh ?? null;
  const external = payload.external_sync;
  const running = Boolean(refresh?.running);
  const cancelled = Boolean(refresh?.cancelled);
  const jobSteps = refresh?.steps ?? [];
  const gapRows = readiness.gaps;
  const manualSteps = readiness.manual_steps ?? [];
  const allSteps = [...readiness.refresh_steps, ...manualSteps];
  type StatusRow = { asset: string; total: number; counts: Record<string, number> };
  const statusRows: StatusRow[] = Object.entries(readiness.status ?? {})
    .filter(([, counts]) => counts && Object.keys(counts).length > 0)
    .map(([asset, counts]) => ({
      asset,
      total: readiness.counts[asset] ?? 0,
      counts,
    }));
  const unconfirmedGaps = gapRows.filter((row) => row.kind === "unconfirmed");
  const unconfirmedTotal = unconfirmedGaps.reduce((sum, row) => sum + (row.count ?? 0), 0);
  const unconfirmedSamples = unconfirmedGaps.flatMap((row) => row.samples ?? []);
  const adjustNotes = Object.entries(readiness.coverage ?? {})
    .filter(([, item]) => item.adjust)
    .map(
      ([asset, item]) =>
        `${ASSET_LABEL[asset] ?? asset}：前复权 ${fmtNum(item.adjust!.qfq, 0)}、` +
        `仅不复权 ${fmtNum(item.adjust!.none_only, 0)}、无日线 ${fmtNum(item.adjust!.no_bars, 0)}`,
    );
  const progressWidth =
    typeof refresh?.progress === "number" ? pctText(refresh.progress) : "0%";

  const startManual = async () => {
    setBusy(true);
    setNotice("");
    try {
      const result = await api.ensureUniverse({ assetTypes, mode: "manual" });
      setNotice(result.message || "已启动手动补齐。");
      await load();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setNotice(e.message);
        await load();
      } else {
        setError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      setBusy(false);
    }
  };

  const stop = async () => {
    setBusy(true);
    try {
      const result = await api.cancelRefreshAll();
      setNotice(result.message);
      await load();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) setNotice(e.message);
      else setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const gapColumns: Column<UniverseGap>[] = [
    {
      key: "asset_type",
      header: "资产",
      width: 72,
      cell: (row) => <span>{ASSET_LABEL[row.asset_type] ?? row.asset_type}</span>,
    },
    {
      key: "kind",
      header: "缺口",
      width: 108,
      cell: (row) => <Badge tone={row.kind === "calendar" || row.kind === "database" ? "red" : "amber"}>{describeGapKind(row.kind)}</Badge>,
    },
    {
      key: "count",
      header: "数量",
      numeric: true,
      width: 84,
      cell: (row) => <span className="tnum">{typeof row.count === "number" ? fmtNum(row.count, 0) : "—"}</span>,
    },
    {
      key: "as_of",
      header: "截至",
      width: 96,
      cell: (row) => <span className="tnum">{row.as_of ? fmtDate(row.as_of) : "—"}</span>,
    },
    {
      key: "lag",
      header: "落后",
      numeric: true,
      width: 76,
      cell: (row) => (
        <span className="tnum">
          {typeof row.lag === "number" ? `${row.lag} 个交易日` : "—"}
        </span>
      ),
    },
    { key: "message", header: "说明", cell: (row) => <span className="text-3">{row.message}</span> },
  ];

  const baselineReady = baseline?.ready ?? false;
  const comparison = baseline
    ? [
        { metric: "是否就绪", before: baselineReady ? "是" : "否", now: readiness.ready ? "是" : "否" },
        { metric: "股票数", before: fmtNum(baseline.counts.stock ?? 0, 0), now: fmtNum(readiness.counts.stock ?? 0, 0) },
        { metric: "ETF 数", before: fmtNum(baseline.counts.etf ?? 0, 0), now: fmtNum(readiness.counts.etf ?? 0, 0) },
        { metric: "基金数", before: fmtNum(baseline.counts.fund ?? 0, 0), now: fmtNum(readiness.counts.fund ?? 0, 0) },
        { metric: "股票快照截至", before: asOfText(baseline, "stock"), now: asOfText(readiness, "stock") },
        { metric: "ETF 快照截至", before: asOfText(baseline, "etf"), now: asOfText(readiness, "etf") },
        { metric: "基金快照截至", before: asOfText(baseline, "fund"), now: asOfText(readiness, "fund") },
        { metric: "缺口数量", before: `${baseline.gaps.length} 项`, now: `${readiness.gaps.length} 项` },
      ]
    : [];

  return (
    <section className="card" style={{ marginTop: 12, borderColor: readiness.ready ? "var(--border)" : "var(--warning-border, #d9a441)" }}>
      <div className="card-head">
        <div>
          <h2 className="card-title">
            {readiness.ready ? "全量池已补齐" : "全量池未就绪，已停止筛选"}
          </h2>
          <div className="card-sub">
            {readiness.ready
              ? `全集且最新：${readinessSummary(readiness)}${readiness.expected_trade_date ? `（目标日 ${fmtDate(readiness.expected_trade_date)}）` : ""}`
              : "不会用旧池或自选子集出结果；补齐完成后自动重新筛选。"}
          </div>
        </div>
        <Badge tone={readiness.ready ? "green" : "amber"}>
          {readiness.ready ? "已就绪" : "未就绪"}
        </Badge>
      </div>
      <div className="card-body">
        {!readiness.ready && (
          <div className="banner warn" role="alert" style={{ marginBottom: 12 }}>
            <span className="banner-icon" aria-hidden="true">!</span>
            <span className="banner-text">{readiness.message}</span>
          </div>
        )}

        {error && (
          <div className="hint-line" style={{ color: "var(--danger)", marginBottom: 10 }}>
            检查 / 补齐失败：{error}
          </div>
        )}
        {notice && (
          <div className="hint-line" role="status" aria-live="polite" style={{ marginBottom: 10 }}>
            {notice}
          </div>
        )}

        {external.active && (
          <div className="banner warn" role="status" aria-live="polite" style={{ marginBottom: 12 }}>
            <span className="banner-icon" aria-hidden="true">…</span>
            <span className="banner-text">
              检测到外部全量同步正在写入（最近 {external.age_seconds ?? "—"} 秒前更新）。
              这里不会重复启动，也不会打断它；同步结束后会自动重新体检。
            </span>
          </div>
        )}

        {gapRows.length > 0 && (
          <div style={{ marginBottom: 14 }}>
            <div className="card-sub" style={{ marginBottom: 6 }}>
              缺口清单（如实列出，不缩小池子）
            </div>
            <DataTable rows={gapRows} columns={gapColumns} rowKey={(row) => `${row.asset_type}-${row.kind}`} />
          </div>
        )}

        {statusRows.length > 0 && (
          <div style={{ marginBottom: 14 }}>
            <div className="card-sub" style={{ marginBottom: 6 }}>
              池内逐标的状态（全集语义：每只都必须有确定状态，未确认一律不算达标）
            </div>
            <DataTable
              rows={statusRows}
              columns={[
                {
                  key: "asset",
                  header: "资产",
                  width: 72,
                  cell: (row) => <span>{ASSET_LABEL[row.asset] ?? row.asset}</span>,
                },
                {
                  key: "total",
                  header: "池总数",
                  numeric: true,
                  width: 84,
                  cell: (row) => <span className="tnum">{fmtNum(row.total, 0)}</span>,
                },
                ...STATUS_ORDER.map((key) => ({
                  key,
                  header: STATUS_LABEL[key],
                  numeric: true,
                  cell: (row: StatusRow) => {
                    const value = Number(row.counts[key] ?? 0);
                    return (
                      <span
                        className="tnum"
                        style={key === "unknown" && value > 0 ? { color: "var(--danger)" } : undefined}
                      >
                        {value > 0 ? fmtNum(value, 0) : "—"}
                      </span>
                    );
                  },
                })),
              ]}
              rowKey={(row) => row.asset}
            />
            {adjustNotes.length > 0 && (
              <div className="hint-line" style={{ marginTop: 6 }}>
                复权口径：{adjustNotes.join("；")}。「有数据」不等于「已统一前复权」。
              </div>
            )}
          </div>
        )}

        {unconfirmedSamples.length > 0 && (
          <div style={{ marginBottom: 14 }}>
            <div className="card-sub" style={{ marginBottom: 6 }}>
              未确认清单（样本，共 {fmtNum(unconfirmedTotal, 0)} 只）
            </div>
            <div className="hint-line" style={{ lineHeight: 1.9 }}>
              {unconfirmedSamples
                .map((row) => `${row.code}${row.name ? ` ${row.name}` : ""}`)
                .join(" · ")}
            </div>
          </div>
        )}

        {allSteps.length > 0 && (
          <div style={{ marginBottom: 14 }}>
            <div className="card-sub" style={{ marginBottom: 6 }}>
              需要补齐的步骤与预计耗时
            </div>
            <dl className="kv-list">
              {allSteps.map((step) => (
                <div key={step} style={{ display: "contents" }}>
                  <dt>
                    {STEP_LABEL[step] ?? step}
                    {manualSteps.includes(step) ? "（手动）" : ""}
                  </dt>
                  <dd className="tnum">{readiness.estimates[step] ?? "—"}</dd>
                </div>
              ))}
            </dl>
          </div>
        )}

        {(running || cancelled || jobSteps.length > 0) && (
          <div style={{ marginBottom: 14 }} role="status" aria-live="polite">
            <div className="card-sub" style={{ marginBottom: 6 }}>
              补齐进度{refresh?.trigger ? `（${refresh.trigger === "auto" ? "自动" : "手动"}触发）` : ""}
              {refresh?.cancelling ? " · 正在停止…" : ""}
              {cancelled ? " · 已停止" : ""}
            </div>
            <div
              aria-hidden="true"
              style={{
                height: 8,
                borderRadius: 4,
                background: "var(--surface-2, #ececec)",
                overflow: "hidden",
                marginBottom: 8,
              }}
            >
              <div
                style={{
                  width: progressWidth,
                  height: "100%",
                  background: cancelled ? "var(--warning, #d9a441)" : "var(--accent, #2f6feb)",
                  transition: "width 300ms ease",
                }}
              />
            </div>
            <div className="hint-line" style={{ marginBottom: 6 }}>
              {pctText(refresh?.progress)}
              {typeof refresh?.elapsed_seconds === "number" ? ` · 已运行 ${fmtNum(refresh.elapsed_seconds, 0)} 秒` : ""}
              {refresh?.message ? ` · ${refresh.message}` : ""}
            </div>
            <ul style={{ margin: 0, paddingLeft: 18, lineHeight: 1.9 }}>
              {jobSteps.map((step) => (
                <li key={step.key} className="tnum">
                  <span aria-hidden="true">{STEP_MARK[step.status] ?? "○"}</span> {step.label}
                  {typeof step.processed === "number" && step.total ? ` · ${fmtNum(step.processed, 0)}/${fmtNum(step.total, 0)}` : ""}
                  {step.message ? ` · ${step.message}` : ""}
                  {typeof step.seconds === "number" ? ` · ${fmtNum(step.seconds, 0)} 秒` : ""}
                </li>
              ))}
            </ul>
            {(refresh?.error || cancelled) && (
              <div className="hint-line" style={{ color: cancelled ? "var(--warning-text, #8a5a00)" : "var(--danger)" }}>
                {cancelled
                  ? "已停止：已完成的步骤结果保留；未执行 / 未跑完的部分需要重新补齐。基金/ETF 快照步骤无法中途停止，只会在该步骤结束后响应。"
                  : refresh?.error}
              </div>
            )}
          </div>
        )}

        {comparison.length > 0 && (
          <div style={{ marginBottom: 14 }}>
            <div className="card-sub" style={{ marginBottom: 6 }}>
              补齐前后对比
            </div>
            <DataTable
              rows={comparison}
              columns={[
                { key: "metric", header: "指标", width: 130, cell: (r) => <span>{String(r.metric)}</span> },
                { key: "before", header: "补齐前", cell: (r) => <span className="tnum text-3">{String(r.before)}</span> },
                { key: "now", header: "现在", cell: (r) => <span className="tnum">{String(r.now)}</span> },
              ]}
              rowKey={(r) => String(r.metric)}
            />
          </div>
        )}

        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          <button
            type="button"
            className="btn secondary"
            disabled={busy || !running}
            onClick={() => void stop()}
            title={running ? "行情逐只检查；基金/ETF 快照步骤无法中途停止" : "当前没有可停止的任务"}
          >
            停止补齐
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={busy || running || readiness.ready || external.active}
            onClick={() => void startManual()}
            title={
              external.active
                ? "外部全量同步正在写入，不能并发启动第二个任务"
                : readiness.ready
                  ? "全量池已就绪"
                  : "自动补齐后仍有缺口时，手动再执行一次补齐"
            }
          >
            手动补齐缺口
          </button>
          <button type="button" className="btn ghost" disabled={busy} onClick={() => void load()}>
            重新检查
          </button>
          {!readiness.ready && !running && (
            <span className="hint-line" style={{ alignSelf: "center" }}>
              {external.active ? "等待外部同步结束" : "自动补齐已结束但仍有缺口，可手动补齐"}
            </span>
          )}
        </div>
      </div>
    </section>
  );
}
