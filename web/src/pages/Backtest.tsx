import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock } from "../components/AsyncBlock";
import { EmptyState } from "../components/States";
import { ObjectTable } from "../components/ObjectTable";
import { Delta, Money } from "../components/Delta";
import { OosVerdictNote } from "../components/evidence/ValidationCard";
import { PortfolioBacktestPanel } from "../components/PortfolioBacktestPanel";
import { fmtDate, fmtNum } from "../lib/format";
import { METRIC_METHOD_NOTE } from "../lib/metricMethod";
import type { BacktestPayload } from "../types/pages";

const W = 900;
const H = 220;
const PAD = { t: 12, r: 16, b: 24, l: 56 };

const STRATEGY_LABEL: Record<string, string> = { "dual-ma": "双均线", dca: "定投", grid: "网格" };

/** 指标口径：比率字段都是小数（0.1437 = 14.37%），sharpe 是比值，金额是元。 */
type MetricFormat = "pct" | "pctSigned" | "ratio" | "int" | "money" | "drawdown";

const METRIC_ROWS: Array<{ key: string; label: string; format: MetricFormat }> = [
  { key: "total_return", label: "总收益", format: "pctSigned" },
  { key: "annual_return", label: "年化收益", format: "pctSigned" },
  { key: "max_drawdown", label: "最大回撤", format: "drawdown" },
  { key: "volatility", label: "年化波动", format: "pct" },
  { key: "win_rate", label: "胜率（按平仓）", format: "pct" },
  { key: "sharpe", label: "夏普比率", format: "ratio" },
  { key: "trade_count", label: "成交笔数", format: "int" },
  { key: "final_value", label: "期末资产", format: "money" },
  { key: "benchmark_return", label: "同期买入持有", format: "pctSigned" },
];

/** result 指标是平铺的、字段面未定型，取数一律做类型守卫，缺失显示「—」而不是 0。 */
function metricValue(result: BacktestPayload["result"], key: string): number | null {
  if (!result) return null;
  const value = result[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** 复用 ../lib/format 的 fmtNum 与共享 Delta / Money，不再自写五套口径。 */
function renderMetric(result: BacktestPayload["result"], key: string, format: MetricFormat): ReactNode {
  const numeric = metricValue(result, key);
  if (numeric == null) return <span className="tnum">—</span>;
  switch (format) {
    case "pct":
      return <span className="tnum">{fmtNum(numeric * 100, 2)}%</span>;
    case "pctSigned":
      // 后端是小数（0.1437 = 14.37%）；Delta 默认 percent=false 自行 *100，
      // 并带 ▲▼ + 红涨绿跌，不能只靠颜色区分涨跌。
      return <Delta value={numeric} />;
    case "drawdown":
      // 回撤一律显示为「▼ -X%」，与模拟仓 / 样本外检验同口径：后端 dual-ma/grid
      // 存正数幅度、dca 存负数，这里取 -abs 归一，避免同一列因策略不同而正负跳变。
      return <Delta value={-Math.abs(numeric)} />;
    case "ratio":
      return <span className="tnum">{fmtNum(numeric, 2)}</span>;
    case "int":
      return <span className="tnum">{fmtNum(numeric, 0)}</span>;
    case "money":
      return <Money value={numeric} digits={0} />;
  }
}

type CurveRow = { date: string; equity: number; close: number | null; position: number | null };

/** 曲线点字段是 `date`（不是 trade_date）：按 trade_date 取会把点全过滤掉，曲线永远空。 */
function normalizeCurve(points: Array<Record<string, unknown>>): CurveRow[] {
  return points
    .map((row) => ({
      date: String(row.date ?? row.trade_date ?? ""),
      equity: Number(row.equity ?? row.equity_curve ?? row.value ?? NaN),
      close: typeof row.close === "number" && Number.isFinite(row.close) ? row.close : null,
      position: typeof row.position === "number" && Number.isFinite(row.position) ? row.position : null,
    }))
    .filter((row) => row.date && Number.isFinite(row.equity));
}

function EquityCurve({ points }: { points: Array<Record<string, unknown>> }) {
  const rows = normalizeCurve(points);
  if (rows.length < 2) return <div className="hint-line">没有可用的净值序列。</div>;

  const values = rows.map((row) => row.equity);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const innerW = W - PAD.l - PAD.r;
  const plotH = H - PAD.t - PAD.b;
  const slot = innerW / rows.length;
  const xOf = (index: number) => PAD.l + slot * (index + 0.5);
  const yOf = (value: number) => PAD.t + plotH - ((value - min) / span) * plotH;
  const first = values[0];
  const last = values[values.length - 1];
  const up = last >= first;

  // x 轴刻度：等距取样，但**强制包含首末两端**（旧写法 index % step===0 会漏掉
  // 最后一个交易日，曲线右端永远没有日期标签）；靠近末端的常规刻度丢弃以免重叠。
  const lastIndex = rows.length - 1;
  const step = Math.max(1, Math.ceil(rows.length / 6));
  const tickSet = new Set<number>([0, lastIndex]);
  for (let i = step; i < lastIndex; i += step) {
    if (lastIndex - i >= step / 2) tickSet.add(i);
  }
  const ticks = [...tickSet].sort((a, b) => a - b);

  return (
    <svg
      viewBox={`0 0 ${W} ${H}`}
      role="img"
      aria-labelledby="bt-curve-title bt-curve-desc"
      style={{ width: "100%", height: "auto" }}
    >
      <title id="bt-curve-title">回测净值曲线（共 {rows.length} 个交易日）</title>
      <desc id="bt-curve-desc">
        起点权益 {fmtNum(first, 0)}，终点权益 {fmtNum(last, 0)}，终点{up ? "高于" : "低于"}起点；
        虚线为起点基准。逐日权益 / 收盘 / 仓位见下方「查看数据表」。
      </desc>
      <line x1={PAD.l} x2={W - PAD.r} y1={yOf(first)} y2={yOf(first)} stroke="var(--chart-baseline)" strokeDasharray="3 3" />
      <text x={2} y={PAD.t + 10} className="chart-tick">{fmtNum(max, 0)}</text>
      <text x={2} y={PAD.t + plotH + 4} className="chart-tick">{fmtNum(min, 0)}</text>
      <path
        d={values.map((value, index) => `${index === 0 ? "M" : "L"}${xOf(index).toFixed(1)},${yOf(value).toFixed(1)}`).join(" ")}
        fill="none"
        stroke={up ? "var(--up-600)" : "var(--down-600)"}
        strokeWidth={1.6}
      />
      {ticks.map((index) => (
        <text
          key={rows[index].date}
          x={xOf(index)}
          y={H - 6}
          className="chart-tick"
          textAnchor={index === 0 ? "start" : index === lastIndex ? "end" : "middle"}
        >
          {rows[index].date.slice(0, 7)}
        </text>
      ))}
    </svg>
  );
}

/** 净值曲线的文字等价物：读屏与核对用（TrendChart 同款折叠数据表）。 */
function CurveDataTable({ points }: { points: Array<Record<string, unknown>> }) {
  const rows = normalizeCurve(points).slice(-10).reverse();
  return (
    <details className="chart-data" style={{ marginTop: 8 }}>
      <summary>查看数据表（最近 {rows.length} 个交易日）</summary>
      <div className="table-wrap" style={{ marginTop: 8 }}>
        <table className="data-table">
          <caption className="sr-only">回测净值曲线最近交易日的权益 / 收盘 / 仓位</caption>
          <thead>
            <tr>
              <th scope="col">日期</th>
              <th scope="col" className="num">权益</th>
              <th scope="col" className="num">收盘</th>
              <th scope="col" className="num">仓位(0–1)</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.date}>
                <td className="mono">{fmtDate(row.date)}</td>
                <td className="num"><Money value={row.equity} digits={2} /></td>
                <td className="num"><Money value={row.close} digits={3} /></td>
                <td className="num"><span className="tnum">{row.position != null ? fmtNum(row.position, 2) : "—"}</span></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}

function SingleBacktest() {
  const freshness = useFreshness();
  // 表单状态（不是后端 payload.params）：payload 的 strategy 在**顶层**，
  // params 只有 {fast, slow, cash}；页面按 query string 把四个字段平铺发给后端。
  const [form, setForm] = useState({ code: "", strategy: "dual-ma", fast: 20, slow: 60, cash: 100000 });
  // 回测**只在提交时跑**。早先 queryKey 直接挂 form，每敲一个数字就换一个 key
  // 并自动发一次请求：把快线从 20 改成 5 会先跑一次 fast=2 的回测，
  // 既白烧后端（每次都要读几百根日线 + 三策略对比），也让结果区反复闪。
  // 首屏仍用默认参数跑一次，options 下拉才有内容。
  const [submitted, setSubmitted] = useState(form);
  const dirty =
    form.code !== submitted.code ||
    form.strategy !== submitted.strategy ||
    form.fast !== submitted.fast ||
    form.slow !== submitted.slow ||
    form.cash !== submitted.cash;
  const query = useQuery({
    queryKey: ["backtest", submitted],
    queryFn: () => api.backtest(submitted),
    staleTime: 60_000,
  });
  const validation = useQuery({ queryKey: ["validation"], queryFn: api.validation, staleTime: 5 * 60_000 });
  const data = query.data;
  const result = (data?.result ?? null) as BacktestPayload["result"];
  // 019：指标**平铺在 result 上**（total_return / sharpe / …），没有 result.metrics 这一层。
  const hasMetrics = result != null && METRIC_ROWS.some((row) => metricValue(result, row.key) != null);
  const curve = ((result?.equity_curve ?? []) as Array<Record<string, unknown>>);
  const trades = ((result?.trades ?? []) as Array<Record<string, unknown>>);
  const notes = Array.isArray(result?.notes) ? (result?.notes as string[]) : [];
  // 用后端确认过的顶层 strategy 标注，避免表单值与后端归一化后的值不一致。
  const strategyKey = data?.strategy ?? submitted.strategy;
  const strategyLabel = STRATEGY_LABEL[strategyKey] ?? strategyKey;
  const totalReturn = metricValue(result, "total_return");
  const hasResults = result != null || (data?.comparison?.length ?? 0) > 0;

  return (
    <>
      <FreshnessBanner freshness={freshness.data} onRefresh={() => void query.refetch()} refreshing={query.isFetching} />

      <section className="card backtest-config">
        <div className="card-head">
          <div>
            <h2 className="card-title">参数</h2>
            {dirty && <span className="card-sub">有尚未运行的参数修改</span>}
          </div>
          <button type="button" className="btn primary" onClick={() => setSubmitted({ ...form })} disabled={query.isFetching}>
            {query.isFetching && <span className="spinner" aria-hidden="true" />}
            运行回测
          </button>
        </div>
        <div className="card-body">
          <div className="form-grid">
            <label className="field">
              <span>标的</span>
              <select
                className="select"
                value={form.code}
                onChange={(event) => setForm((prev) => ({ ...prev, code: event.target.value }))}
              >
                <option value="">自动（自选池第一只）</option>
                {(data?.options ?? []).map((code) => (
                  <option key={code} value={code}>
                    {code}
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span>策略</span>
              <select
                className="select"
                value={form.strategy}
                onChange={(event) => setForm((prev) => ({ ...prev, strategy: event.target.value }))}
              >
                <option value="dual-ma">双均线</option>
                <option value="grid">网格</option>
                <option value="dca">定投</option>
              </select>
            </label>
            <label className="field">
              <span>快线</span>
              <input
                className="input tnum"
                type="number"
                value={form.fast}
                onChange={(event) => setForm((prev) => ({ ...prev, fast: Number(event.target.value) }))}
              />
            </label>
            <label className="field">
              <span>慢线</span>
              <input
                className="input tnum"
                type="number"
                value={form.slow}
                onChange={(event) => setForm((prev) => ({ ...prev, slow: Number(event.target.value) }))}
              />
            </label>
            <label className="field">
              <span>初始资金</span>
              <input
                className="input tnum"
                type="number"
                value={form.cash}
                onChange={(event) => setForm((prev) => ({ ...prev, cash: Number(event.target.value) }))}
              />
            </label>
          </div>
        </div>
      </section>

      {hasResults ? <div className="grid-main">
        <div className="col">
          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">净值曲线</h2>
                <div className="card-sub">
                  {result
                    ? (() => {
                        const code = String(result.code ?? data?.selected ?? "");
                        // 后端取不到中文名时会回退成代码本身，不要显示成「510300 · 510300」
                        const name = String(result.name ?? "");
                        const named = name && name !== code ? ` · ${name}` : "";
                        return `${code}${named} · ${strategyLabel}`;
                      })()
                    : "运行后有曲线"}
                  {/* 结论性文字标签：用后端真实 total_return，带 ▲▼ 而非只有曲线颜色 */}
                  {totalReturn != null && <> · 区间 <Delta value={totalReturn} /></>}
                </div>
              </div>
            </div>
            <div className="card-body">
              <AsyncBlock isLoading={query.isLoading} isError={query.isError} error={query.error} isEmpty={curve.length === 0} skeletonHeight={220} empty="还没有回测结果。选好参数后点「运行回测」。">
                <>
                  <EquityCurve points={curve} />
                  <CurveDataTable points={curve} />
                </>
              </AsyncBlock>
            </div>
          </section>

          <section className="card">
            <div className="card-head">
              <h2 className="card-title">成交明细</h2>
            </div>
            <div className="card-body">
              <AsyncBlock isLoading={query.isLoading} isError={query.isError} error={query.error} isEmpty={trades.length === 0} skeletonRows={5} empty="本次回测没有成交。">
                <ObjectTable rows={trades} />
              </AsyncBlock>
            </div>
          </section>
        </div>

        <div className="col">
          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">指标</h2>
                {result?.start && result?.end ? <div className="card-sub">{String(result.start)} ~ {String(result.end)}</div> : null}
              </div>
            </div>
            <div className="card-body">
              <AsyncBlock isLoading={query.isLoading} isError={query.isError} error={query.error} isEmpty={!hasMetrics} skeletonHeight={160} empty="还没有回测结果。">
                <dl className="kv-list">
                  {METRIC_ROWS.filter((row) => metricValue(result, row.key) != null).map((row) => (
                    <div key={row.key} style={{ display: "contents" }}>
                      <dt>{row.label}</dt>
                      <dd className="tnum">{renderMetric(result, row.key, row.format)}</dd>
                    </div>
                  ))}
                </dl>
                <div className="hint-line" style={{ marginTop: 8 }}>{METRIC_METHOD_NOTE}</div>
              </AsyncBlock>
              {notes.length > 0 && (
                <div className="stack" style={{ gap: 4, marginTop: 10 }}>
                  {notes.map((note) => (
                    <div key={note} className="hint-line">
                      {note}
                    </div>
                  ))}
                </div>
              )}
            </div>
          </section>

          <section className="card">
            <div className="card-head">
              <h2 className="card-title">策略对照</h2>
            </div>
            <div className="card-body">
              <AsyncBlock isLoading={query.isLoading} isError={query.isError} error={query.error} isEmpty={(data?.comparison?.length ?? 0) === 0} skeletonRows={4} empty="同一标的没有可对照的策略结果。">
                <ObjectTable rows={(data?.comparison ?? []) as Array<Record<string, unknown>>} />
              </AsyncBlock>
            </div>
          </section>
        </div>
      </div> : <section className="card" aria-label="回测结果">
        <AsyncBlock isLoading={query.isLoading} isError={query.isError} error={query.error}
          skeletonHeight={180} onRetry={() => void query.refetch()}>
          <EmptyState title="暂无回测结果" desc="选择有历史行情的标的和策略，再运行回测查看指标与成交记录。" />
        </AsyncBlock>
      </section>}

      <div className="hint-line" style={{ marginTop: 10 }}>
        回测不含未来函数，但也不保证未来有效；本页是单标的参数复盘，未对这组参数做统计显著性检验，
        换一组参数收益可能完全不同；回测收益不等于未来收益。
      </div>
      <OosVerdictNote data={validation.data} />
    </>
  );
}

type BacktestMode = "single" | "portfolio";

/** 回测页两个口径：单标的执行复盘（旧接口）与全市场组合回测（/api/bt/*）。 */
export function Backtest() {
  const [mode, setMode] = useState<BacktestMode>("single");
  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">回测</h1>
          <p className="page-desc">比较历史策略表现、成本、回撤与撮合明细。</p>
        </div>
        <div className="page-actions">
          <div className="tabs" role="tablist" aria-label="回测类型">
            <button
              type="button"
              role="tab"
              aria-selected={mode === "single"}
              onClick={() => setMode("single")}
            >
              单标的
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "portfolio"}
              onClick={() => setMode("portfolio")}
            >
              组合策略
            </button>
          </div>
        </div>
      </div>
      {mode === "single" ? <SingleBacktest /> : <PortfolioBacktestPanel />}
    </>
  );
}
