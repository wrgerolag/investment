/**
 * 组合回测（全市场资本驱动 /api/bt/*）。
 *
 * 与「单标回测」的分工：那边是同一条均线/定投在单只标的上的执行复盘，
 * 这边是策略池 × 全市场宇宙的逐日撮合，产出 bt_run 五表与准入结论。
 *
 * 两条硬约束：
 * 1. 回测写库是重操作，启动走后台任务 + 轮询（BtJob 单例），页面不做同步等待；
 * 2. 2025-01-01~2026-10-15 是已消费 holdout，接口直接拒绝，页面不提供「放行」开关。
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError } from "../lib/api";
import { btApi, settingsEditApi, type BtStartRequest } from "../lib/apiBt";
import { AsyncBlock } from "../components/AsyncBlock";
import { Badge, SideBadge } from "../components/Badge";
import { DataTable, type Column } from "../components/DataTable";
import { Delta, Money } from "../components/Delta";
import { useToast } from "../components/Toast";
import { fmtDate, fmtNum } from "../lib/format";
import type {
  BtAdmission,
  BtEquityPoint,
  BtMetrics,
  BtRunDetail,
  BtRunRow,
} from "../types/bt";

const CURVE_W = 900;
const CURVE_H = 240;
const CURVE_PAD = { t: 12, r: 16, b: 24, l: 64 };

const DEFAULT_FORM = {
  policy: "etf_rotation_dynamic",
  start: "2015-01-05",
  end: "2024-12-31",
  cash: 1000000,
  benchmark: "510300",
  name: "",
  params: "",
  participation: 0.05,
  etfPlanDefaults: true,
  allowHoldout: false,
  purpose: "",
};

type FormState = typeof DEFAULT_FORM;

const STRATEGY_LABEL: Record<string, string> = {
  etf_rotation: "ETF 轮动（固定 K）",
  etf_rotation_dynamic: "ETF 轮动（动态 K）",
  stock_momentum: "个股动量",
  mixed_risk_budget: "股票 + ETF 混合",
};

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function pctCell(value: unknown): React.ReactNode {
  const numeric = num(value);
  if (numeric == null) return <span className="tnum">—</span>;
  return <Delta value={numeric} />;
}

function ratioCell(value: unknown, digits = 2): React.ReactNode {
  const numeric = num(value);
  if (numeric == null) return <span className="tnum">—</span>;
  return <span className="tnum">{fmtNum(numeric, digits)}</span>;
}

function text(value: unknown): string {
  return value == null ? "" : String(value);
}

/** 年度收益在后端是 {year: 小数} 的字典，不是数组。 */
function yearRows(metrics: BtMetrics): Array<{ year: string; strategy: number | null; benchmark: number | null }> {
  const strategy = (metrics.yearly ?? {}) as Record<string, unknown>;
  const benchmark = (metrics.benchmark?.yearly ?? {}) as Record<string, unknown>;
  const years = Array.from(new Set([...Object.keys(strategy), ...Object.keys(benchmark)])).sort();
  return years.map((year) => ({
    year,
    strategy: num(strategy[year]),
    benchmark: num(benchmark[year]),
  }));
}

function BtCurve({ points }: { points: BtEquityPoint[] }) {
  const rows = points.filter((point) => Number.isFinite(point.equity));
  if (rows.length < 2) return <div className="hint-line">没有可用的净值序列。</div>;

  const equity = rows.map((point) => point.equity);
  const base = equity[0];
  const benchRaw = rows.map((point) => num(point.benchmark));
  // 基准在 bt_equity 里是指数点位，先归一到策略起点，否则两条线没有可比口径。
  const benchStart = benchRaw.find((value) => value != null) ?? null;
  const bench = benchRaw.map((value) =>
    value != null && benchStart ? (value / benchStart) * base : null,
  );

  const values = [...equity, ...bench.filter((value): value is number => value != null)];
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const innerW = CURVE_W - CURVE_PAD.l - CURVE_PAD.r;
  const plotH = CURVE_H - CURVE_PAD.t - CURVE_PAD.b;
  const slot = innerW / rows.length;
  const xOf = (index: number) => CURVE_PAD.l + slot * (index + 0.5);
  const yOf = (value: number) => CURVE_PAD.t + plotH - ((value - min) / span) * plotH;

  const pathOf = (values: Array<number | null>) =>
    values
      .map((value, index) => (value == null ? null : (index === 0 || values[index - 1] == null ? "M" : "L") + xOf(index).toFixed(1) + " " + yOf(value).toFixed(1)))
      .filter((piece): piece is string => piece != null)
      .join(" ");

  const lastIndex = rows.length - 1;
  const step = Math.max(1, Math.ceil(rows.length / 6));
  const tickSet = new Set<number>([0, lastIndex]);
  for (let i = step; i < lastIndex; i += step) {
    if (lastIndex - i >= step / 2) tickSet.add(i);
  }
  const ticks = [...tickSet].sort((a, b) => a - b);

  return (
    <svg
      viewBox={"0 0 " + CURVE_W + " " + CURVE_H}
      role="img"
      aria-label="组合回测净值曲线"
      style={{ width: "100%", height: "auto" }}
    >
      <line
        x1={CURVE_PAD.l}
        x2={CURVE_W - CURVE_PAD.r}
        y1={yOf(base)}
        y2={yOf(base)}
        stroke="var(--chart-baseline)"
        strokeDasharray="3 3"
      />
      <path d={pathOf(equity)} fill="none" stroke="var(--chart-line)" strokeWidth={1.6} />
      <path d={pathOf(bench)} fill="none" stroke="var(--chart-line-2)" strokeWidth={1.2} strokeDasharray="4 3" />
      <text x={2} y={CURVE_PAD.t + 10} className="chart-tick">{fmtNum(max, 0)}</text>
      <text x={2} y={CURVE_PAD.t + plotH} className="chart-tick">{fmtNum(min, 0)}</text>
      {ticks.map((index) => (
        <text key={index} x={xOf(index)} y={CURVE_H - 6} textAnchor="middle" className="chart-tick">
          {String(rows[index].trade_date).slice(5, 10)}
        </text>
      ))}
    </svg>
  );
}

const VERDICT_TONE: Record<string, "green" | "red" | "gray"> = {
  pass: "green",
  reject: "red",
  insufficient: "gray",
};

export function PortfolioBacktestPanel() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const [form, setForm] = useState<FormState>(DEFAULT_FORM);
  const [cashTouched, setCashTouched] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [admission, setAdmission] = useState<BtAdmission | null>(null);
  const [recordAdmission, setRecordAdmission] = useState(false);
  const [compareOpen, setCompareOpen] = useState(false);

  const settingsQuery = useQuery({ queryKey: ["settings", "editable"], queryFn: settingsEditApi.load });
  const policiesQuery = useQuery({ queryKey: ["bt", "policies"], queryFn: () => btApi.policies() });
  const runsQuery = useQuery({ queryKey: ["bt", "runs"], queryFn: () => btApi.runs(20) });

  useEffect(() => {
    if (cashTouched || !settingsQuery.data) return;
    const total = num(settingsQuery.data.values["budget.total_capital"]);
    if (total != null && total > 0) setForm((prev) => ({ ...prev, cash: total }));
  }, [settingsQuery.data, cashTouched]);

  const statusQuery = useQuery({
    queryKey: ["bt", "status"],
    queryFn: () => btApi.runStatus(),
    refetchInterval: (query) => (query.state.data?.running ? 3000 : false),
  });
  const status = statusQuery.data;
  const wasRunning = useRef(false);

  useEffect(() => {
    if (status?.running) {
      wasRunning.current = true;
      return;
    }
    if (!wasRunning.current) return;
    wasRunning.current = false;
    void queryClient.invalidateQueries({ queryKey: ["bt", "runs"] });
    if (status?.error) {
      toast.push({ tone: "error", message: "回测失败：" + status.error });
      return;
    }
    const runId = text((status?.result as Record<string, unknown> | null | undefined)?.run_id);
    toast.push({ tone: "success", message: "回测完成" + (runId ? "：" + runId.slice(0, 8) : "") });
    if (runId) {
      setSelected(runId);
      setAdmission(null);
    }
  }, [status, queryClient, toast]);

  const start = useMutation({
    mutationFn: (body: BtStartRequest) => btApi.start(body),
    onSuccess: () => {
      toast.push({ tone: "info", message: "已提交后台回测，进度见下方状态" });
      void statusQuery.refetch();
    },
    onError: (error: unknown) => {
      toast.push({
        tone: "error",
        message: error instanceof ApiError ? error.message : "回测启动失败",
      });
    },
  });

  const detailQuery = useQuery({
    queryKey: ["bt", "detail", selected],
    queryFn: () => btApi.detail(selected ?? "", 500),
    enabled: Boolean(selected),
  });
  const detail: BtRunDetail | undefined = detailQuery.data;

  const report = useMutation({
    mutationFn: (runId: string) => btApi.report(runId),
    onSuccess: (payload) => {
      toast.push({ tone: "success", message: "报告已导出：" + payload.files.join("、") });
    },
    onError: (error: unknown) => {
      toast.push({ tone: "error", message: error instanceof ApiError ? error.message : "导出失败" });
    },
  });

  const admit = useMutation({
    mutationFn: (runId: string) => btApi.admit(runId, { record: recordAdmission }),
    onSuccess: (payload) => {
      setAdmission(payload);
      toast.push({ tone: "info", message: "准入判定：" + text(payload.verdict_label) });
      if (payload.trial?.created) void queryClient.invalidateQueries({ queryKey: ["bt", "runs"] });
    },
    onError: (error: unknown) => {
      toast.push({ tone: "error", message: error instanceof ApiError ? error.message : "准入计算失败" });
    },
  });

  const compareQuery = useQuery({
    queryKey: ["bt", "compare"],
    queryFn: () => btApi.compare([], 5),
    enabled: compareOpen,
  });

  const policyInfo = useMemo(
    () => (policiesQuery.data ?? []).find((item) => item.name === form.policy),
    [policiesQuery.data, form.policy],
  );

  const summary = detail?.meta.summary as { data_audit?: {
    execution_mode?: string; price_basis?: string; effective_end?: string;
    missing_marks?: string[]; missing_actions?: string[];
  } } | undefined;
  const executionAudit = summary?.data_audit;
  const years = useMemo(() => (detail ? yearRows(detail.metrics) : []), [detail]);

  function submit() {
    if (start.isPending || status?.running) return;
    if (!form.start || !form.end || form.start > form.end) {
      toast.push({ tone: "error", message: "起始日必须早于（或等于）结束日" });
      return;
    }
    if (!Number.isFinite(form.cash) || form.cash <= 0) {
      toast.push({ tone: "error", message: "初始资金必须大于 0" });
      return;
    }
    if (form.params.trim()) {
      try {
        const parsed = JSON.parse(form.params);
        if (parsed == null || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error();
      } catch {
        toast.push({ tone: "error", message: "参数不是合法 JSON" });
        return;
      }
    }
    start.mutate({
      start: form.start,
      end: form.end,
      policy: form.policy,
      params: form.params,
      cash: form.cash,
      benchmark: form.benchmark,
      name: form.name,
      participation: form.participation,
      etfPlanDefaults: form.etfPlanDefaults && form.policy === "etf_rotation_dynamic",
      allowHoldout: form.allowHoldout,
      purpose: form.purpose,
    });
  }

  const runColumns: Column<BtRunRow>[] = [
    {
      key: "name",
      header: "运行",
      cell: (row) => (
        <button
          type="button"
          className="link-btn"
          onClick={() => {
            setSelected(text(row.run_id));
            setAdmission(null);
            setCompareOpen(false);
          }}
        >
          {text(row.name) || text(row.run_id).slice(0, 8)}
        </button>
      ),
    },
    {
      key: "policy",
      header: "策略",
      cell: (row) => <span className="cell-sub">{STRATEGY_LABEL[text(row.policy)] ?? text(row.policy)}</span>,
    },
    {
      key: "window",
      header: "区间",
      cell: (row) => (
        <span className="cell-sub mono">
          {fmtDate(text(row.start_date))} → {fmtDate(text(row.end_date))}
        </span>
      ),
    },
    { key: "total_return", header: "总收益", numeric: true, cell: (row) => pctCell(row.total_return) },
    { key: "sharpe", header: "夏普", numeric: true, cell: (row) => ratioCell(row.sharpe) },
    { key: "max_drawdown", header: "最大回撤", numeric: true, cell: (row) => pctCell(row.max_drawdown) },
    {
      key: "status",
      header: "状态",
      cell: (row) => <span className="cell-sub">{text(row.status) || "ok"}</span>,
    },
  ];

  const tradeColumns: Column<BtRunDetail["trades"][number]>[] = [
    { key: "trade_date", header: "日期", cell: (row) => <span className="mono">{fmtDate(text(row.trade_date))}</span> },
    { key: "code", header: "代码", cell: (row) => <span className="mono">{text(row.code)}</span> },
    { key: "side", header: "方向", cell: (row) => <SideBadge side={row.side} /> },
    { key: "price", header: "成交价", numeric: true, cell: (row) => <span className="tnum">{fmtNum(row.price, 3)}</span> },
    { key: "shares", header: "股数", numeric: true, cell: (row) => <span className="tnum">{fmtNum(row.shares, 0)}</span> },
    { key: "amount", header: "成交额", numeric: true, cell: (row) => <Money value={row.amount} digits={0} /> },
    { key: "total_fee", header: "费用", numeric: true, cell: (row) => <Money value={row.total_fee} digits={2} /> },
    {
      key: "reason",
      header: "理由",
      wrap: true,
      cell: (row) => <span className="cell-sub">{text(row.reason)}</span>,
    },
  ];

  const metricPairs: Array<[string, React.ReactNode]> = detail
    ? [
        ["累计收益", pctCell(detail.metrics.total_return)],
        ["年化收益", pctCell(detail.metrics.cagr)],
        ["年化波动", ratioCell(num(detail.metrics.volatility) == null ? null : (detail.metrics.volatility as number) * 100, 2)],
        ["夏普", ratioCell(detail.metrics.sharpe)],
        ["Sortino", ratioCell(detail.metrics.sortino)],
        ["最大回撤", pctCell(detail.metrics.max_drawdown)],
        ["Calmar", ratioCell(detail.metrics.calmar)],
        ["月胜率", pctCell(detail.metrics.monthly_win_rate)],
        ["年换手（倍）", ratioCell(detail.metrics.turnover_annual, 1)],
        ["平均持仓数", ratioCell(detail.metrics.avg_positions, 1)],
        ["平均仓位", pctCell(detail.metrics.avg_exposure)],
        ["成交笔数", ratioCell(detail.metrics.n_filled, 0)],
        ["费用（bps）", ratioCell(detail.metrics.fee_bps, 2)],
        ["平均持有（天）", ratioCell(detail.metrics.avg_holding_days, 1)],
        ["期末权益", detail.metrics.equity_final == null ? "—" : <Money value={detail.metrics.equity_final} digits={0} />],
        ["区间", <span className="mono">{fmtDate(text(detail.metrics.start))} → {fmtDate(text(detail.metrics.end))}</span>],
      ]
    : [];

  return (
    <div className="stack">
      <div className="hint-line">
        组合回测按交易日逐日撮合全市场标的，产出 bt_run / bt_equity / bt_trade 等五表。
        2025-01-01~2026-10-15 是已消费的 holdout：接口直接拒绝该区间，页面不提供放行开关；
        干净区间是 2026-10-16 之后。
      </div>

      <section className="card">
        <div className="card-head">
          <h2 className="card-title">新建回测</h2>
          {status?.running ? <Badge tone="blue">后台运行中</Badge> : null}
        </div>
        <div className="card-body">
          <div className="form-grid">
            <label className="field">
              <span>策略</span>
              <select
                className="input"
                value={form.policy}
                onChange={(event) => setForm((prev) => ({ ...prev, policy: event.target.value }))}
              >
                {(policiesQuery.data ?? []).map((item) => (
                  <option key={item.name} value={item.name}>
                    {STRATEGY_LABEL[item.name] ?? item.name}
                  </option>
                ))}
                {policiesQuery.isLoading ? <option value={form.policy}>加载策略…</option> : null}
              </select>
            </label>
            <label className="field">
              <span>起始日</span>
              <input
                className="input"
                type="date"
                value={form.start}
                onChange={(event) => setForm((prev) => ({ ...prev, start: event.target.value }))}
              />
            </label>
            <label className="field">
              <span>结束日</span>
              <input
                className="input"
                type="date"
                value={form.end}
                onChange={(event) => setForm((prev) => ({ ...prev, end: event.target.value }))}
              />
            </label>
            <label className="field">
              <span>初始资金</span>
              <input
                className="input tnum"
                type="number"
                min={1000}
                step={10000}
                value={form.cash}
                onChange={(event) => {
                  setCashTouched(true);
                  setForm((prev) => ({ ...prev, cash: Number(event.target.value) }));
                }}
              />
            </label>
            <label className="field">
              <span>基准</span>
              <input
                className="input mono"
                value={form.benchmark}
                onChange={(event) => setForm((prev) => ({ ...prev, benchmark: event.target.value }))}
              />
            </label>
            <label className="field">
              <span>名称（可选）</span>
              <input
                className="input"
                value={form.name}
                placeholder="例如 动态 K 全窗口"
                onChange={(event) => setForm((prev) => ({ ...prev, name: event.target.value }))}
              />
            </label>
            <label className="field">
              <span>参与率（ADV 上限）</span>
              <input
                className="input tnum"
                type="number"
                min={0.001}
                max={0.5}
                step={0.01}
                value={form.participation}
                onChange={(event) => setForm((prev) => ({ ...prev, participation: Number(event.target.value) }))}
              />
            </label>
          </div>

          {form.policy === "etf_rotation_dynamic" && <label>
            <input type="checkbox" checked={form.etfPlanDefaults}
              onChange={(e) => setForm((prev) => ({ ...prev, etfPlanDefaults: e.target.checked }))} />
            使用当前 ETF 计划参数与单日限价回放
          </label>}
          <label>
            <input type="checkbox" checked={form.allowHoldout}
              onChange={(e) => setForm((prev) => ({ ...prev, allowHoldout: e.target.checked }))} />
            登记访问已保留的验证区间
          </label>
          {form.allowHoldout && <label>用途 <input className="input" value={form.purpose}
            onChange={(e) => setForm((prev) => ({ ...prev, purpose: e.target.value }))} /></label>}
          <label className="field" style={{ marginTop: 12 }}>
            <span>策略参数（JSON，留空用默认值）</span>
            <textarea
              className="input mono"
              rows={3}
              value={form.params}
              placeholder='例如 {"vol_target": 0.15, "pool_top": 12}'
              onChange={(event) => setForm((prev) => ({ ...prev, params: event.target.value }))}
            />
          </label>

          <div className="hint-line" style={{ marginTop: 8 }}>
            默认参数：
            <span className="mono"> {JSON.stringify(policyInfo?.params ?? {})}</span>
          </div>

          <div style={{ display: "flex", gap: 8, marginTop: 12, flexWrap: "wrap" }}>
            <button
              type="button"
              className="btn primary"
              disabled={start.isPending || Boolean(status?.running)}
              onClick={submit}
            >
              {start.isPending ? "提交中…" : status?.running ? "已有回测在跑" : "运行组合回测"}
            </button>
            <button type="button" className="btn ghost" onClick={() => void runsQuery.refetch()}>
              刷新运行列表
            </button>
          </div>
        </div>
      </section>

      {status?.running ? (
        <div className="card">
          <div className="card-body" role="status">
            <span className="spinner" aria-hidden="true" /> 正在跑「{status.name || status.policy}」：
            {status.started_at ? " 开始于 " + status.started_at : ""}，可离开本页，完成后自动刷新列表。
          </div>
        </div>
      ) : null}

      <section className="card">
        <div className="card-head">
          <h2 className="card-title">运行历史</h2>
          <button type="button" className="btn ghost sm" onClick={() => setCompareOpen((prev) => !prev)}>
            {compareOpen ? "收起对比" : "对比最近 5 次"}
          </button>
        </div>
        <div className="card-body">
          <AsyncBlock
            isLoading={runsQuery.isLoading}
            isError={runsQuery.isError}
            error={runsQuery.error}
            isEmpty={!runsQuery.isLoading && (runsQuery.data ?? []).length === 0}
            empty="还没有组合回测记录：先在上面跑一次。"
            skeletonRows={5}
            onRetry={() => void runsQuery.refetch()}
          >
            <DataTable
              rows={runsQuery.data ?? []}
              columns={runColumns}
              rowKey={(row, index) => text(row.run_id) || String(index)}
              hint="点运行名称查看细节；同一 run_id 可重复打开，指标与成交来自 bt_* 表。"
            />
          </AsyncBlock>

          {compareOpen ? (
            <div style={{ marginTop: 12 }}>
              {compareQuery.isLoading ? (
                <div className="hint-line">读取对比…</div>
              ) : (compareQuery.data ?? []).length === 0 ? (
                <div className="hint-line">没有可对比的运行。</div>
              ) : (
                <DataTable
                  rows={compareQuery.data ?? []}
                  columns={[
                    { key: "name", header: "运行", cell: (row) => <span>{text(row.name) || text(row.run_id).slice(0, 8)}</span> },
                    { key: "policy", header: "策略", cell: (row) => <span className="cell-sub">{STRATEGY_LABEL[text(row.policy)] ?? text(row.policy)}</span> },
                    { key: "total_return", header: "总收益", numeric: true, cell: (row) => pctCell(row.total_return) },
                    { key: "cagr", header: "年化", numeric: true, cell: (row) => pctCell(row.cagr) },
                    { key: "sharpe", header: "夏普", numeric: true, cell: (row) => ratioCell(row.sharpe) },
                    { key: "max_drawdown", header: "最大回撤", numeric: true, cell: (row) => pctCell(row.max_drawdown) },
                    { key: "n_trades", header: "成交", numeric: true, cell: (row) => ratioCell(row.n_trades, 0) },
                  ]}
                  rowKey={(row, index) => text(row.run_id) || String(index)}
                  hint="compare_runs 返回的汇总：同口径逐列可比，勿跨参数窗口直接排名。"
                />
              )}
            </div>
          ) : null}
        </div>
      </section>

      {selected ? (
        <AsyncBlock
          isLoading={detailQuery.isLoading}
          isError={detailQuery.isError}
          error={detailQuery.error}
          isEmpty={false}
          skeletonRows={6}
          onRetry={() => void detailQuery.refetch()}
        >
          {detail ? (
            <div className="stack">
              <section className="card">
                <div className="card-head">
                  <div>
                    <h2 className="card-title">{text(detail.meta.name) || text(detail.meta.run_id).slice(0, 8)}</h2>
                    <div className="card-sub mono">
                      {text(detail.meta.run_id)} · {STRATEGY_LABEL[text(detail.meta.policy)] ?? text(detail.meta.policy)} ·{" "}
                      {fmtDate(text(detail.metrics.start))} → {fmtDate(text(detail.metrics.end))} ·{" "}
                      {executionAudit?.execution_mode === "conditional_conservative" ? "单日限价保守回放 · " : "历史或开盘撮合 · "}
                      {text(detail.metrics.days)} 个交易日
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                    <button
                      type="button"
                      className="btn secondary sm"
                      disabled={report.isPending}
                      onClick={() => report.mutate(text(detail.meta.run_id))}
                    >
                      {report.isPending ? "导出中…" : "导出报告"}
                    </button>
                    <button
                      type="button"
                      className="btn ghost sm"
                      disabled={admit.isPending}
                      onClick={() => admit.mutate(text(detail.meta.run_id))}
                    >
                      {admit.isPending ? "计算中…" : "计算准入（DSR）"}
                    </button>
                  </div>
                </div>
                <div className="card-body">
                  <dl className="kv-list">
                    {metricPairs.map(([label, value]) => (
                      <div key={label}>
                        <dt>{label}</dt>
                        <dd>{value}</dd>
                      </div>
                    ))}
                  </dl>
                </div>
              </section>

              <div className="grid-main">
                <section className="card">
                  <div className="card-head">
                    <h2 className="card-title">净值与基准</h2>
                    <span className="cell-sub">实线为策略，虚线为复权基准。缺值处断线。</span>
                  </div>
                  <div className="card-body">
                    <BtCurve points={detail.equity} />
                  </div>
                </section>

                <section className="card">
                  <div className="card-head">
                    <h2 className="card-title">准入（DSR 多重检验）</h2>
                  </div>
                  <div className="card-body">
                    <div className="hint-line">
                      阈值 0.95：考虑族规模（当前试验台账）后，夏普仍显著高于噪声才判 pass。
                    </div>
                    <label className="field" style={{ marginTop: 8 }}>
                      <span style={{ display: "inline-flex", gap: 6, alignItems: "center" }}>
                        <input
                          type="checkbox"
                          checked={recordAdmission}
                          onChange={(event) => setRecordAdmission(event.target.checked)}
                        />
                        把这次判定登记为试验（防止重复计数）
                      </span>
                    </label>
                    {executionAudit && <p className="hint-line">
                      {executionAudit.price_basis === "raw" ? "按不复权价成交" : "前复权研究口径"} · 行情截止 {executionAudit.effective_end}
                      {" · "}未核实公司行动 {executionAudit.missing_actions?.length ?? 0} 项
                      {" · "}持仓缺价 {executionAudit.missing_marks?.length ?? 0} 项
                    </p>}
                    {admission ? (
                      <div className="stack" style={{ marginTop: 10, gap: 6 }}>
                        <div>
                          <Badge tone={VERDICT_TONE[text(admission.verdict)] ?? "gray"}>
                            {text(admission.verdict_label) || text(admission.verdict)}
                          </Badge>
                        </div>
                        <div className="kv-list">
                          <div><dt>夏普</dt><dd className="tnum">{fmtNum(admission.sharpe, 3)}</dd></div>
                          <div>
                            <dt>DSR</dt>
                            <dd className="tnum">
                              {admission.dsr == null
                                ? "不适用（样本 < 5 年）"
                                : fmtNum(admission.dsr, 3)}
                            </dd>
                          </div>
                          <div><dt>PSR（未校正）</dt><dd className="tnum">{fmtNum(admission.psr, 3)}</dd></div>
                          <div><dt>SR0（期望最大）</dt><dd className="tnum">{fmtNum(admission.sr0, 3)}</dd></div>
                          <div><dt>该窗口 DSR 上限</dt><dd className="tnum">{fmtNum(admission.max_dsr, 3)}</dd></div>
                          <div>
                            <dt>试验数 N</dt>
                            <dd className="tnum">
                              {text(admission.n_trials)}
                              {admission.n_trials_source ? " · " + admission.n_trials_source : null}
                            </dd>
                          </div>
                          <div><dt>年数</dt><dd className="tnum">{fmtNum(admission.n_years, 2)}</dd></div>
                        </div>
                        {admission.execution_evidence?.map((line) => <p className="hint-line" key={line}>{line}</p>)}
                        {(admission.reasons ?? []).length ? (
                          <ul className="hint-line" style={{ paddingLeft: 18 }}>
                            {(admission.reasons ?? []).map((reason) => (
                              <li key={reason}>{reason}</li>
                            ))}
                          </ul>
                        ) : null}
                      </div>
                    ) : (
                      <div className="hint-line" style={{ marginTop: 8 }}>
                        尚未计算。DSR 只是准入的必要条件之一，不替代样本外与容量检验。
                      </div>
                    )}
                  </div>
                </section>
              </div>

              <section className="card">
                <div className="card-head">
                  <h2 className="card-title">年度收益</h2>
                </div>
                <div className="card-body">
                  <DataTable
                    rows={years}
                    columns={[
                      { key: "year", header: "年份", cell: (row) => <span className="mono">{row.year}</span> },
                      { key: "strategy", header: "策略", numeric: true, cell: (row) => pctCell(row.strategy) },
                      { key: "benchmark", header: "基准", numeric: true, cell: (row) => pctCell(row.benchmark) },
                    ]}
                    rowKey={(row) => row.year}
                    empty="没有年度数据（区间不足一年或基准缺失）"
                  />
                </div>
              </section>

              <section className="card">
                <div className="card-head">
                  <h2 className="card-title">成交明细</h2>
                  <span className="cell-sub">
                    共 {text(detail.trade_count)} 笔；页面最多展示 500 笔
                  </span>
                </div>
                <div className="card-body">
                  <DataTable
                    rows={detail.trades}
                    columns={tradeColumns}
                    rowKey={(row, index) => text(row.trade_date) + "-" + text(row.code) + "-" + String(index)}
                    empty="区间内没有成交"
                    hint="价格与费用是回测撮合口径（D+1 开盘、固定/ADV 滑点），与模拟仓实际成交可能不同。"
                  />
                </div>
              </section>
            </div>
          ) : null}
        </AsyncBlock>
      ) : null}
    </div>
  );
}
