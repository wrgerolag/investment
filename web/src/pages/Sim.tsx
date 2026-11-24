import { useState, type ReactNode } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../lib/api";
import type { SimAccount } from "../types/pages";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock, InlineError } from "../components/AsyncBlock";
import { DataTable, type Column } from "../components/DataTable";
import { Badge } from "../components/Badge";
import { Delta, Money } from "../components/Delta";
import { BasisSegmented } from "../components/BasisSegmented";
import { GateBanner } from "../components/evidence/GateCard";
import { AuditFindings, auditSummary } from "../components/evidence/AuditFindings";
import { AdviceFollowCard } from "../components/evidence/AdviceFollowCard";
import { LabCard } from "../components/evidence/LabCard";
import { OosVerdictNote } from "../components/evidence/ValidationCard";
import { fmtDate, fmtNum } from "../lib/format";
import { basisNote, metricForBasis, unitNavAvailable, type ReturnBasis } from "../lib/simBasis";
import { METRIC_METHOD_NOTE } from "../lib/metricMethod";

function metric(account: SimAccount, key: string): number | null {
  const value = (account.metrics ?? {})[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** 收益类字段按当前口径取值（单位净值口径缺失时返回 null，不回落含分红值）。 */
function returnMetric(account: SimAccount, basis: ReturnBasis, key: string): number | null {
  return metricForBasis(account.metrics, basis, key);
}

function isNewsAccount(account: SimAccount): boolean {
  return account.account_id.toLowerCase().includes("news") || String(account.name ?? "").includes("事件");
}

/** 状态页的池子摘要：动态池给「几只 · 来源」，手写 universe / 条件单跟单分开说。 */
function poolLabel(account: SimAccount): string {
  const pool = account.pool as Record<string, unknown> | null | undefined;
  if (!pool || typeof pool !== "object") {
    return String(account.strategy ?? "") === "advice-follow" ? "条件单跟单" : "手写 universe";
  }
  const size = typeof pool.size === "number" ? pool.size : null;
  const source = pool.source == null ? "" : String(pool.source);
  return size == null ? source || "—" : `${size} 只${source ? ` · ${source}` : ""}`;
}

/** 后端 metrics 里已返回、但主表放不下的字段，收进折叠区，缺失一律显示「—」。 */
type MetricKind = "pct" | "ratio" | "int" | "money" | "text";

/** 其中这几项随收益口径变化（含分红 vs 单位净值），其余与口径无关。 */
const RETURN_EXTRA = new Set(["volatility", "calmar", "win_days_rate"]);
const EXTRA_METRICS: Array<{ key: string; label: string; kind: MetricKind }> = [
  { key: "volatility", label: "年化波动", kind: "pct" },
  { key: "calmar", label: "卡玛比率", kind: "ratio" },
  { key: "win_rate", label: "胜率（按平仓）", kind: "pct" },
  { key: "win_days_rate", label: "盈利天数占比", kind: "pct" },
  { key: "profit_factor", label: "盈亏因子", kind: "ratio" },
  // ADR-5：累计现金分红（仅场外基金）。单位净值口径 = 权益 − 这一笔。
  { key: "dividend_total", label: "累计现金分红", kind: "money" },
  { key: "total_fee", label: "总费用", kind: "money" },
  { key: "fee_ratio", label: "费用占比", kind: "pct" },
  { key: "initial_cash", label: "初始资金", kind: "money" },
  { key: "final_equity", label: "期末权益", kind: "money" },
  { key: "final_cash", label: "期末现金", kind: "money" },
  { key: "position_count", label: "持仓数", kind: "int" },
  { key: "trade_count", label: "成交笔数", kind: "int" },
  { key: "closed_trades", label: "平仓笔数", kind: "int" },
  { key: "days", label: "样本天数", kind: "int" },
  { key: "start", label: "起始日", kind: "text" },
  { key: "end", label: "截止日", kind: "text" },
  { key: "label", label: "账户标签", kind: "text" },
];

function extraValue(
  account: SimAccount,
  key: string,
  kind: MetricKind,
  basis: ReturnBasis,
): ReactNode {
  if (kind === "text") {
    const raw = (account.metrics ?? {})[key];
    if (key === "start" || key === "end") return <span>{fmtDate(raw == null ? null : String(raw))}</span>;
    return <span>{raw == null || raw === "" ? "—" : String(raw)}</span>;
  }
  // 波动 / 卡玛 / 盈利天数占比都是收益类指标 → 跟随口径；费用 / 笔数不跟随。
  // 单位净值口径缺失时**不回落**含分红值（回落等于假切换）。
  const value = RETURN_EXTRA.has(key) ? returnMetric(account, basis, key) : metric(account, key);
  if (value == null) return <span className="tnum">—</span>;
  switch (kind) {
    case "pct":
      return <span className="tnum">{fmtNum(value * 100, 2)}%</span>;
    case "ratio":
      return <span className="tnum">{fmtNum(value, 3)}</span>;
    case "int":
      return <span className="tnum">{fmtNum(value, 0)}</span>;
    case "money":
      return <Money value={value} />;
  }
}

export function Sim() {
  const freshness = useFreshness();
  const navigate = useNavigate();
  const accounts = useQuery({ queryKey: ["sim", "accounts"], queryFn: api.simAccounts, staleTime: 30_000 });
  const audit = useQuery({ queryKey: ["sim", "audit", 30], queryFn: () => api.audit(30), staleTime: 5 * 60_000 });
  const validation = useQuery({ queryKey: ["validation"], queryFn: api.validation, staleTime: 5 * 60_000 });
  const paper = useQuery({ queryKey: ["paper", "status"], queryFn: api.paperStatus, staleTime: 60_000 });
  const catchUp = useMutation({
    mutationFn: api.paperCatchUp,
    onSuccess: () => {
      void paper.refetch();
      void accounts.refetch();
    },
  });

  const rows = accounts.data?.accounts ?? [];
  const gate = accounts.data?.gate;
  const findings = audit.data?.findings ?? [];
  const high = findings.filter((item) => item.severity === "high");

  // ADR-5：默认含分红口径（更接近"实际赚了多少钱"）；单位净值口径要后端有
  // 逐日分红记录才能切，否则保持第一档并说明原因。
  const [basis, setBasis] = useState<ReturnBasis>("equity");
  const allMetrics = rows.map((row) => row.metrics ?? null);
  const available = allMetrics.some((metrics) => unitNavAvailable(metrics));
  const effectiveBasis: ReturnBasis = basis === "unit_nav" && available ? "unit_nav" : "equity";
  const note =
    allMetrics.map((metrics) => basisNote(metrics)).find((text) => text.length > 0) ?? "";

  const columns: Column<SimAccount>[] = [
    {
      key: "account_id",
      header: "账户",
      width: 220,
      cell: (row) => (
        <span>
          <span className="name-cell">{row.name ?? row.account_id}</span>
          <div className="text-3" style={{ fontSize: 11 }}>{row.account_id}</div>
        </span>
      ),
    },
    { key: "strategy", header: "策略", width: 140, cell: (row) => <span className="text-3">{String(row.strategy ?? "—")}</span> },
    {
      key: "pool",
      header: "标的池",
      width: 130,
      cell: (row) => (
        <span className="text-3" title="池化账户的成员在建仓日冻结，点开账户可看完整成员">
          {poolLabel(row)}
        </span>
      ),
    },    {
      key: "enabled",
      header: "状态",
      width: 100,
      cell: (row) =>
        row.enabled === false ? (
          <Badge tone="gray" title={isNewsAccount(row) ? "闸门未过线，未装配" : "已停用"}>
            {isNewsAccount(row) ? "未开启" : "已停用"}
          </Badge>
        ) : (
          <Badge tone="green">运行中</Badge>
        ),
    },
    // 权益/费用为金额：统一走 Money（带 ¥ 与 tabular-nums），不再手写 ¥。
    // 后端费用字段是 total_fee（不是 fees），此前取错键导致「费用」列恒为「—」。
    { key: "equity", header: "权益", numeric: true, width: 110, cell: (row) => (
      <Money value={typeof row.equity === "number" ? row.equity : null} digits={0} />
    ) },
    // 后端比率是小数（0.111 = 11.1%）；Delta 默认 percent=false 会自行 *100，
    // 所以这里传原始小数，不要重复乘 100。
    { key: "total_return", header: "总收益", numeric: true, width: 100, cell: (row) => (
      <Delta value={returnMetric(row, effectiveBasis, "total_return")} />
    ) },
    { key: "annual_return", header: "年化", numeric: true, width: 90, cell: (row) => (
      <Delta value={returnMetric(row, effectiveBasis, "annual_return")} />
    ) },
    { key: "max_drawdown", header: "最大回撤", numeric: true, width: 100, cell: (row) => (
      <Delta value={returnMetric(row, effectiveBasis, "max_drawdown")} />
    ) },
    { key: "sharpe", header: "夏普", numeric: true, width: 70, cell: (row) => {
      const value = returnMetric(row, effectiveBasis, "sharpe");
      return <span className="tnum">{value != null ? fmtNum(value, 2) : "—"}</span>;
    } },
    { key: "turnover", header: "换手", numeric: true, width: 70, cell: (row) => {
      const value = metric(row, "turnover");
      return <span className="tnum">{value != null ? fmtNum(value, 2) : "—"}</span>;
    } },
    { key: "total_fee", header: "费用", numeric: true, width: 90, cell: (row) => (
      <Money value={metric(row, "total_fee")} digits={0} />
    ) },
  ];

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">模拟仓</h1>
          <p className="page-desc">A / B / C 固定池 · S / F 按策略动态选池 · E 条件单跟单 · 模拟盘，不碰真钱</p>
          <BasisSegmented
            value={effectiveBasis}
            onChange={setBasis}
            available={available}
            note={note}
          />
        </div>
        <div className="page-actions">
          <Link className="btn ghost" to="/sim/journal">
            操作台账
          </Link>
          <button type="button" className="btn secondary" onClick={() => void accounts.refetch()} disabled={accounts.isFetching}>
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void accounts.refetch()} refreshing={accounts.isFetching} />

      {gate && <GateBanner gate={gate} />}

      <section className="card" style={{ marginTop: 12 }}>
        <div className="card-head">
          <div>
            <h2 className="card-title">纸面台账 · 前向跟踪</h2>
            <div className="card-sub">
              程序不常驻时，开机按交易日补齐；补记带 backfilled 标记，不是当日实时冻结。
            </div>
          </div>
          <button
            type="button"
            className="btn secondary"
            onClick={() => catchUp.mutate()}
            disabled={catchUp.isPending}
          >
            {catchUp.isPending ? "补齐中…" : "一键补齐"}
          </button>
        </div>
        <div className="card-body">
          {paper.isError ? (
            <InlineError error={paper.error} label="纸面台账" onRetry={() => void paper.refetch()} />
          ) : !paper.data ? (
            <div className="text-3">读取中…</div>
          ) : (
            <div style={{ display: "flex", gap: 24, flexWrap: "wrap" }}>
              <span>最后快照：<b>{paper.data.last_snapshot ?? "—"}</b></span>
              <span>最新行情日：<b>{paper.data.latest_data_day ?? "—"}</b></span>
              <span>落后：<b>{paper.data.lag_trading_days}</b> 个交易日</span>
              <span>可补：<b>{paper.data.fillable_days.length}</b> 天</span>
              <span>可结算到：<b>{paper.data.settle_horizon ?? "—"}</b></span>
              <span>
                缺口：
                <b>{paper.data.gaps.length}</b> 天
                {paper.data.gaps.length > 0 ? `（${paper.data.gaps.join("、")}）` : ""}
              </span>
            </div>
          )}
          {paper.data?.blocked_laggards ? (
            <div className="text-3" style={{ marginTop: 6 }}>
              拖住结算：{paper.data.blocked_laggards}
            </div>
          ) : null}
          {catchUp.data && (
            <div className="text-3" style={{ marginTop: 8 }}>
              本次补记 {catchUp.data.filled_days.length} 天
              {catchUp.data.filled_days.length > 0 ? `：${catchUp.data.filled_days.join("、")}` : ""}
              ；补齐后仍落后 {catchUp.data.lag_after} 天
              {catchUp.data.gaps.length > 0 ? `；缺行情未补 ${catchUp.data.gaps.length} 天` : ""}
            </div>
          )}
          {catchUp.isError && (
            <div style={{ marginTop: 8 }}>
              <InlineError error={catchUp.error} label="补齐" onRetry={() => catchUp.mutate()} />
            </div>
          )}
        </div>
      </section>

      {high.length > 0 && (
        <section className="card" style={{ marginTop: 12 }}>
          <div className="card-head">
            <div>
              <h2 className="card-title">决策审计 · 高危</h2>
              <div className="card-sub">意图与成交方向相反，或目标上调却完全没动作</div>
            </div>
            <Link className="btn ghost sm" to="/sim/journal">
              全部发现
            </Link>
          </div>
          <div className="card-body">
            <AuditFindings findings={high} />
          </div>
        </section>
      )}

      <section className="card">
        <div className="card-head">
          <div>
            <h2 className="card-title">账户绩效对比</h2>
            <div className="card-sub">
              收益率口径：<b>{effectiveBasis === "unit_nav" ? "单位净值（剔除现金分红）" : "含分红（权益法）"}</b>
              ——收益 / 年化 / 回撤 / 夏普随口径切换，费用与换手来自成交记录、不随口径变化。{" "}
              {audit.isError ? "决策审计读取失败" : audit.data ? auditSummary(findings) : "审计读取中"}
            </div>
            {audit.isError && (
              <div style={{ marginTop: 6 }}>
                <InlineError error={audit.error} label="决策审计" onRetry={() => void audit.refetch()} />
              </div>
            )}
          </div>
          {accounts.data && (
            <Badge tone={accounts.data.event_account_blocked ? "amber" : "green"}>
              D 账户 {accounts.data.event_account_blocked ? "未装配" : "已装配"}
            </Badge>
          )}
        </div>
        <div className="card-body">
          <AsyncBlock
            isLoading={accounts.isLoading}
            isError={accounts.isError}
            error={accounts.error}
            isEmpty={rows.length === 0}
            empty="还没有模拟账户。运行 afc sim run 后这里会出现 A / B / C，以及采纳了条件单推荐的 E。"
            skeletonRows={4}
            onRetry={() => void accounts.refetch()}
          >
            <DataTable
              rows={rows}
              columns={columns}
              rowKey={(row) => row.account_id}
              onRowClick={(row) => navigate(`/sim/account/${encodeURIComponent(row.account_id)}`)}
              hint="点任意一行打开该账户：冻结标的池、当前持仓、最近成交/决策与权益曲线。"
            />
            <div className="hint-line" style={{ marginTop: 8 }}>{METRIC_METHOD_NOTE}</div>
            <details className="chart-data" style={{ marginTop: 10 }}>
              <summary>查看全部后端指标（metrics 原始字段，缺失显示「—」）</summary>
              <div className="stack" style={{ marginTop: 8 }}>
                {rows.map((row) => {
                  const rawNotes = (row.metrics ?? {}).notes;
                  const notes = Array.isArray(rawNotes) ? rawNotes.map((item) => String(item)) : [];
                  return (
                    <div key={row.account_id} className="card" style={{ padding: "10px 12px" }}>
                      <div className="card-sub" style={{ fontWeight: 600, marginBottom: 6 }}>
                        {row.name ?? row.account_id} · <span className="mono">{row.account_id}</span>
                      </div>
                      <dl className="kv-list">
                        {EXTRA_METRICS.map((item) => (
                          <div key={item.key} style={{ display: "contents" }}>
                            <dt>{item.label}</dt>
                            <dd>{extraValue(row, item.key, item.kind, effectiveBasis)}</dd>
                          </div>
                        ))}
                      </dl>
                      {notes.length > 0 && (
                        <div className="hint-line" style={{ marginTop: 8 }}>后端备注：{notes.join("；")}</div>
                      )}
                    </div>
                  );
                })}
              </div>
            </details>
          </AsyncBlock>
        </div>
      </section>

      <LabCard />

      <AdviceFollowCard />

      <div className="hint-line" style={{ marginTop: 10 }}>
        本页不做「策略显著有效」的判断；模拟成交按 T+1、涨跌停与手续费规则撮合，收益率未扣除滑点之外的隐性成本；
        <b>D 账户在因子通过预登记否决线前不装配</b>，未装配时绩效一律显示「—」而不是 0。
        <b>E 账户按冻结的条件单撮合</b>，过期未触发不算亏损、拒单不算矛盾，短板判定见上方卡片。
      </div>
      <OosVerdictNote data={validation.data} />
    </>
  );
}
