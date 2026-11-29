import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { request } from "../lib/api";
import { fmtDate, fmtMoney } from "../lib/format";
import { InlineError } from "./AsyncBlock";
import { WorkspaceIcon } from "./WorkspaceIcon";

type Selection = {
  long_days: number; short_days: number; vol_days: number;
  long_momentum: number | null; short_momentum: number | null; annual_volatility: number | null;
  as_of?: string; group?: string | null; sleeve?: string | null; peer_count?: number;
  ranking_score?: number | null;
  peers?: { code: string; score: number | null; reason: string }[];
};

type Exposure = { dimension: string; name: string; value: number; weight: number | null; cap: number; codes: string[]; over: boolean };
type RiskScenario = { cash: number; loss: number; equity: number; cash_floor: number; cash_below_floor: boolean;
  exposures: Exposure[]; unclassified: { code: string; value: number }[] };
type EtfRisk = { limits: { gap_loss_pct: number }; scenarios: Record<string, RiskScenario>;
  accepted_scenarios?: Record<string, RiskScenario>; blocked: Record<string, string[]> };

type EtfExecutionRow = {
  code: string; name?: string; action?: string;
  target_weight: number; rounded_weight: number; estimated_fee: number;
  fallback?: { code: string; name: string; confirmation?: string } | null;
  score?: number; selection?: Selection | null; adv20?: number | null; blocked?: string;
  risks?: string[]; shares?: number; side?: "buy" | "sell" | null; trigger?: number | null;
  trigger_operator?: ">=" | "<=" | null; limit?: number | null; limit_amount?: number | null; reference_stop?: number | null;
  sellable?: number | null;
};

type EtfExecution = {
  rows: EtfExecutionRow[]; remaining_cash: number;
  available_cash?: number; buy_cost?: number; sale_proceeds?: number; cash_after_buys?: number;
  risk?: EtfRisk;
};

export type EtfReport = {
  as_of: string; headline: string; scope: "model" | "real"; rebalance_day: boolean;
  execution_day?: string | null; regime?: string; gate?: string;
  coverage: { covered?: number; eligible?: number; ratio?: number };
  execution: EtfExecution;
};

type Readiness = {
  today: string; alias: string; aliases: string[]; default_alias: string;
  reconciled: boolean; ticket_valid: boolean;
  freshness: { level: string; message: string; expected_trade_date: string | null };
  last_sync: string | null;
  plan_issue: string | null;
  plan: { plan_date: string; report: EtfReport } | null;
  closing: { asset: "etf" | "stock"; day: string | null; status: string | null;
    execution_day: string | null; execution_status: string | null } | null;
  recovery: { verified_at: string } | null;
  unreconciled_trades: number;
};

export function PlanEstimate({ report }: { report: EtfReport }) {
  const percent = (value: number | null) => value == null ? "—" : `${(value * 100).toFixed(1)}%`;
  const { execution } = report;
  const orders = execution.rows.filter((row) => row.side != null);
  const real = report.scope === "real";
  return (
    <div className="stack">
      <p>{report.headline} · {report.as_of} · {real ? "真实账户" : "模型组合"}</p>
      {report.coverage.eligible != null && (
        <p>候选行情覆盖 {report.coverage.covered}/{report.coverage.eligible}
          {report.regime ? ` · 市场状态 ${report.regime}` : ""}</p>
      )}
      {execution.available_cash != null && (
        <dl className="readiness-grid">
          <div><dt>券商可用资金{real ? "" : "（模型）"}</dt><dd>{fmtMoney(execution.available_cash)}</dd></div>
          <div><dt>买单全部成交所需（含费）</dt><dd>{fmtMoney(execution.buy_cost)}</dd></div>
          {real && <div><dt>卖单全未成交时剩余现金</dt><dd>{fmtMoney(execution.cash_after_buys)}</dd></div>}
          <div><dt>全部买卖成交后预计现金</dt><dd>{fmtMoney(execution.remaining_cash)}</dd></div>
        </dl>
      )}
      {execution.risk && <RiskEstimate risk={execution.risk} />}
      {orders.length > 0 && <>
        <h3>限价条件单{report.execution_day ? ` · ${report.execution_day}` : ""}</h3>
        {real && <p>在券商选择单日有效，提交前核对实时价格、溢价、可用资金和已有挂单。
          调仓卖单在价格达到最低卖价时才触发。触发后的限价委托仍可能无法成交。参考保护价需按券商可卖份额单独核对。</p>}
        <div className="overflow-table" style={{ overflowX: "auto" }}>
          <table className="data-table">
            <thead><tr><th>标的</th><th>方向</th><th>触发条件</th><th>委托限价</th><th>份数</th><th>限价金额</th><th>预计佣金</th><th>参考保护价</th></tr></thead>
            <tbody>{orders.map((row) => (
              <tr key={row.code}>
                <td>{row.code} {row.name}</td><td>{row.side === "buy" ? "买入" : "卖出"}</td>
                <td>{row.trigger_operator === "<=" ? "≤" : "≥"} {row.trigger?.toFixed(3)}</td><td>{row.limit?.toFixed(3)}</td>
                <td>{row.shares}</td><td>{fmtMoney(row.limit_amount)}</td><td>{fmtMoney(row.estimated_fee)}</td>
                <td>{row.reference_stop?.toFixed(3) ?? "—"}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      </>}
      {execution.rows.length > 0 && (
        <details>
          <summary>查看推荐依据与未下单原因</summary>
          <div style={{ overflowX: "auto" }}>
            <table className="data-table">
              <thead><tr><th>标的</th><th>目标 / 整手后权重</th><th>排序依据</th><th>执行约束</th></tr></thead>
              <tbody>{execution.rows.map((row) => (
                <tr key={row.code}>
                  <td>{row.code} {row.name}</td>
                  <td>{percent(row.target_weight)} / {percent(row.rounded_weight)}</td>
                  <td>{row.selection ? <>
                    <div>综合相对排名分 {(row.selection.ranking_score === undefined ? row.score : row.selection.ranking_score)?.toFixed(2) ?? "—"}
                      {row.selection.as_of && ` · 数据日期 ${row.selection.as_of}`}</div>
                    <div>{row.selection.short_days} 日动量 {percent(row.selection.short_momentum)} · {row.selection.long_days} 日动量 {percent(row.selection.long_momentum)}</div>
                    <div>{row.selection.vol_days} 日窗口年化波动 {percent(row.selection.annual_volatility)}</div>
                    {row.selection.group && <div>同指数 {row.selection.group}{row.selection.sleeve && ` · 组合角色 ${row.selection.sleeve}`}</div>}
                    {row.selection.peers?.map((peer) => <div key={peer.code}>{peer.code} · {peer.reason}
                      {peer.score != null && ` · ${peer.score.toFixed(2)}`}</div>)}
                  </> : "—"}
                    {row.adv20 != null && <div>20 日典型日成交额 {fmtMoney(row.adv20, 0)} · 用于流动性和容量校验</div>}</td>
                  <td>{row.blocked && <div>{row.blocked}</div>}
                    {row.sellable != null && row.action !== "buy" && <div>对账可卖 {row.sellable} 份</div>}
                    {row.action === "hold" && !row.blocked && row.reference_stop != null && <div>持仓参考保护价 {row.reference_stop.toFixed(3)}</div>}
                    {row.risks?.map((risk) => <div key={risk}>{risk}</div>)}
                    {row.fallback && <div>{row.fallback.code} {row.fallback.name} · 费率与可申购状态待核验</div>}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        </details>
      )}
      {execution.available_cash == null && <p>预计剩余现金 {fmtMoney(execution.remaining_cash)}</p>}
    </div>
  );
}

function RiskEstimate({ risk }: { risk: EtfRisk }) {
  const names: Record<string, string> = { all: "买卖均成交", buys_only: "仅买单成交，卖单未成交",
    gap_no_sales: `卖单未成交，原有持仓同时下跌 ${(risk.limits.gap_loss_pct * 100).toFixed(1)}%` };
  const percent = (value: number | null) => value == null ? "待核对" : `${(value * 100).toFixed(1)}%`;
  return <details open={Object.keys(risk.blocked).length > 0}>
    <summary>整手成交后的组合风险</summary>
    {Object.entries(risk.blocked).map(([code, issues]) => <p key={code}>{code} 已拦截 · {issues.join(" · ")}</p>)}
    {Object.entries(risk.scenarios).map(([key, scenario]) => <div key={key} className="stack">
      <strong>{names[key]}</strong>
      <p>预计可用现金 {fmtMoney(scenario.cash)} · 下限 {fmtMoney(scenario.cash_floor)}
        {scenario.cash_below_floor && " · 低于下限"} · 跳空估算损失 {fmtMoney(scenario.loss)}
        {risk.accepted_scenarios?.[key] && ` · 拦截后现金 ${fmtMoney(risk.accepted_scenarios[key].cash)}`}</p>
      {scenario.exposures.length > 0 && <div className="overflow-table"><table className="data-table">
        <thead><tr><th>敞口</th><th>仓位 / 上限</th><th>相关标的</th></tr></thead>
        <tbody>{scenario.exposures.map((e) => <tr key={`${e.dimension}/${e.name}`}>
          <td>{({ symbol: "单只", index: "指数", category: "风险类别" })[e.dimension]} {e.name}</td>
          <td>{percent(e.weight)} / {percent(e.cap)}{e.over && " · 超限"}</td><td>{e.codes.join("、")}</td>
        </tr>)}</tbody>
      </table></div>}
      {scenario.unclassified.length > 0 && <p>分类待核实 {scenario.unclassified.map((e) => `${e.code} ${fmtMoney(e.value)}`).join("、")}</p>}
    </div>)}
  </details>;
}

export function DailyReadiness({ operations = false }: { operations?: boolean }) {
  const [alias, setAlias] = useState<string | null>(null);
  const query = useQuery({
    queryKey: ["daily-readiness", alias],
    queryFn: async () => (await request<Readiness>(alias == null ? "/api/daily-readiness"
      : `/api/daily-readiness?alias=${encodeURIComponent(alias)}`)).data,
    refetchInterval: 60_000,
  });
  if (query.isError) return <InlineError label="日常使用状态读取失败" error={query.error} onRetry={() => void query.refetch()} />;
  if (!query.data) return null;
  const { freshness, last_sync, plan, closing, recovery, unreconciled_trades, plan_issue, aliases, reconciled, ticket_valid } = query.data;
  const ready = !plan_issue && ticket_valid && (closing !== null || freshness.level === "ok");
  const closingStatus: Record<string, string> = { none: "无新增操作", account: "待对账", market: "待行情", failed: "生成失败",
    closed: "休市", missed: "历史补记", actions: "有建议，待复核" };
  return (
    <section className="card readiness-card" aria-label="日常使用状态">
      <div className="card-head">
        <h2 className="card-title">日常使用状态</h2>
        {aliases.length > 0 && <label>账本 <select value={query.data.alias} onChange={(e) => setAlias(e.target.value)}>
          {[...new Set([...aliases, "", query.data.alias])].map((value) => (
            <option key={value} value={value}>{value || "工作台账本"}</option>
          ))}
        </select></label>}
        <Link className="btn ghost sm" to={`/account?alias=${encodeURIComponent(query.data.alias)}`}>打开真实账本 <WorkspaceIcon name="arrow" size={14} /></Link>
      </div>
      <dl className="readiness-grid">
        <div><dt>行情</dt><dd>{freshness.level === "ok" ? "收盘日期已到位" : "待核验"}</dd></div>
        <div><dt>本账户对账</dt><dd>{reconciled ? "已经核对" : "待核对"}</dd></div>
        <div><dt>{closing ? "收盘日报" : "委托"}</dt><dd>{closing
          ? closingStatus[closing.status ?? ""] ?? "等待日报" : ready ? "当期计划有效" : "暂无有效计划"}</dd></div>
        {closing?.execution_day && <div><dt>{closing.execution_day} 委托</dt><dd>{ready ? "有建议，待盘中复核"
          : closing.execution_status === "actions" ? "暂停放行" : closingStatus[closing.execution_status ?? ""]}</dd></div>}
        <div><dt>最近成功同步</dt><dd>{fmtDate(last_sync)}</dd></div>
        <div><dt>未对账成交</dt><dd>{unreconciled_trades} 笔</dd></div>
        {operations && <div><dt>最近恢复验证</dt><dd>{fmtDate(recovery?.verified_at)}</dd></div>}
      </dl>
      <div className="readiness-note">{plan_issue || (closing ? "挂单前在对应日报复核券商快照及实时行情" : freshness.message)}
        {closing && <Link className="btn ghost sm" to={`/reports?asset=${closing.asset}`}>查看{closing.asset === "etf" ? "ETF" : "股票"}日报</Link>}</div>
      {!operations && ready && plan && <div className="card-body"><PlanEstimate report={plan.report} /></div>}
    </section>
  );
}
