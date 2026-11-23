import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import { api, type Plan } from "../lib/api";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { KpiCard } from "../components/KpiCard";
import { Badge } from "../components/Badge";
import { TrendChart } from "../components/TrendChart";
import { ErrorState } from "../components/States";
import { Delta, Money } from "../components/Delta";
import { KpiSkeleton, InlineError } from "../components/AsyncBlock";
import { ValidationCard } from "../components/evidence/ValidationCard";
import { TailRiskCard, riskMethodLabel } from "../components/evidence/TailRiskCard";
import type { TradeSuggestion } from "../types/pages";
import { ASSET_LABEL, fmtDate, fmtDelta, fmtMoney, fmtNum } from "../lib/format";

const STATUS: Record<string, { text: string; tone: "amber" | "green" | "gray" | "red" }> = {
  pending: { text: "待执行", tone: "amber" },
  filled: { text: "已执行", tone: "green" },
  executed: { text: "已执行", tone: "green" },
  done: { text: "已完成", tone: "green" },
  expired: { text: "已过期", tone: "gray" },
  cancelled: { text: "已取消", tone: "gray" },
  blocked: { text: "已拦截", tone: "red" },
};

const ACTION: Record<string, { text: string; tone: "red" | "green" | "gray" }> = {
  buy: { text: "买入", tone: "red" },
  add: { text: "加仓", tone: "red" },
  hold: { text: "持有", tone: "gray" },
  reduce: { text: "减仓", tone: "green" },
  exit: { text: "清仓", tone: "green" },
  watch: { text: "观察", tone: "gray" },
  sell: { text: "卖出", tone: "green" },
};

function PlanRow({ plan }: { plan: Plan }) {
  const action = ACTION[plan.action] ?? { text: plan.action, tone: "gray" as const };
  const status = STATUS[plan.status] ?? { text: plan.status, tone: "gray" as const };
  return (
    <div className="plan-row">
      <Badge tone={action.tone}>{action.text}</Badge>
      <div className="grow" style={{ minWidth: 0 }}>
        <div className="plan-name">
          {plan.code} {plan.name}
        </div>
        <div className="plan-meta">
          {plan.entry_trigger != null ? `触发 ${plan.entry_trigger}` : "触发价 —"}
          {plan.stop_price != null ? ` · 止损 ${plan.stop_price}` : ""}
          {plan.shares != null ? ` · ${plan.shares} 股` : ""}
          {plan.expires_on ? ` · 有效至 ${plan.expires_on.slice(5)}` : ""}
        </div>
      </div>
      <Badge tone={status.tone}>{status.text}</Badge>
    </div>
  );
}

/**
 * 权重类字段后端都是小数比率（0.0385 = 3.85%）。
 * 缺失 / null 一律显示「—」，绝不把「没数据」伪装成 0.0%（诚实标注）。
 */
const pct = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) ? "—" : `${(v * 100).toFixed(1)}%`;

/** 权重差额用百分点（pt）+ 显式正负号双向编码；不用红涨绿跌——这不是价格涨跌。 */
const signedPct = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) ? "—" : `${v > 0 ? "+" : ""}${(v * 100).toFixed(1)}pt`;

/**
 * 调仓建议行：/api/portfolio-advice 的 suggestions 逐条「只展示、不下单」。
 * CTA 心态：这里没有任何「买入 / 卖出」按钮，金额与权重只是给你去平台核对的参数。
 */
function SuggestionRow({ s }: { s: TradeSuggestion }) {
  const action = ACTION[s.action ?? ""] ?? { text: s.action ?? "—", tone: "gray" as const };
  return (
    <div
      style={{
        border: "1px solid var(--border-default)",
        borderRadius: 10,
        padding: 12,
        background: "var(--bg-surface)",
      }}
    >
      <div className="row-between">
        <div style={{ minWidth: 0 }}>
          <div className="plan-name">
            {s.code} {s.name ?? ""}
          </div>
          <div className="plan-meta">
            {s.asset_type ? ASSET_LABEL[s.asset_type] ?? s.asset_type : "标的"}
          </div>
        </div>
        <Badge tone={action.tone}>{action.text}</Badge>
      </div>
      <div className="mini-stats" style={{ marginTop: 8 }}>
        <div className="mini-stat">
          <div className="k">建议金额</div>
          <div className="v"><Money value={s.amount} /></div>
        </div>
        <div className="mini-stat">
          <div className="k">权重差额</div>
          <div className="v tnum">{signedPct(s.weight_gap)}</div>
        </div>
        <div className="mini-stat">
          <div className="k">当前 → 目标</div>
          <div className="v tnum">{pct(s.current_weight)} → {pct(s.target_weight)}</div>
        </div>
        <div className="mini-stat">
          <div className="k">参考价</div>
          <div className="v tnum">{s.price != null ? `¥${fmtNum(s.price, 3)}` : "—"}</div>
        </div>
      </div>
      {s.reason && <div className="text-3" style={{ fontSize: 12, marginTop: 8 }}>{s.reason}</div>}
      <div className="hint-line" style={{ marginTop: 6 }}>
        仅展示，不自动下单；执行请去券商 / 基金平台自行确认。
      </div>
    </div>
  );
}

export function Overview() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const freshness = useFreshness();

  const positionsQuery = useQuery({ queryKey: ["positions"], queryFn: api.positions });
  const scoreQuery = useQuery({ queryKey: ["score-history", 250], queryFn: () => api.scoreHistory(250) });
  // 阈值以后端为准（与温度详情页共用同一缓存键，不新增接口）
  const scoreDetailQuery = useQuery({ queryKey: ["score-detail"], queryFn: api.scoreDetail, staleTime: 5 * 60_000 });
  const plansQuery = useQuery({ queryKey: ["plans"], queryFn: () => api.plans() });
  const calendarQuery = useQuery({ queryKey: ["calendar-today"], queryFn: api.calendarToday });
  const trackingQuery = useQuery({
    queryKey: ["tracking"],
    queryFn: api.tracking,
    staleTime: 60_000,
  });
  const portfolioQuery = useQuery({
    queryKey: ["portfolio-advice"],
    queryFn: api.portfolioAdvice,
    staleTime: 120_000,
  });
  const validationQuery = useQuery({
    queryKey: ["validation"],
    queryFn: api.validation,
    staleTime: 5 * 60_000,
  });
  // 参数一致性闸门：披露「训练段最优参数是否回接生产」与「标的池是否小到
  // 参数不可识别」。只读，不自动改配置。
  const paramQuery = useQuery({
    queryKey: ["param-consistency"],
    queryFn: api.paramConsistency,
    staleTime: 5 * 60_000,
  });

  const positions = positionsQuery.data?.positions ?? [];
  const totalValue = positionsQuery.data?.total_value ?? 0;
  const totalCost = positions.reduce((sum, item) => sum + item.shares * item.cost_price, 0);
  // 取不到行情的持仓按成本价估值，浮动盈亏会被算成 0。必须从汇总里剔除并披露有几只，
  // 否则「盈亏 0.00」看起来像"今天没涨跌"，而实际是"根本没拿到价"。
  const priced = positions.filter((item) => !item.price_source || item.price_source === "现价");
  const costValued = positions.length - priced.length;
  const pricedCost = priced.reduce((sum, item) => sum + item.shares * item.cost_price, 0);
  const totalProfit = priced.reduce((sum, item) => sum + (item.profit || 0), 0);
  const profitPct = pricedCost > 0 ? (totalProfit / pricedCost) * 100 : 0;

  const scores = scoreQuery.data ?? [];
  const latestScore = scores.length > 0 ? scores[scores.length - 1] : undefined;
  const recentScores = scores.slice(-60);
  const attack = scoreDetailQuery.data?.thresholds?.attack ?? 70;
  const defend = scoreDetailQuery.data?.thresholds?.defend ?? 40;

  const plans = plansQuery.data ?? [];
  const planDate = plans.length > 0 ? plans[0].plan_date : null;

  // 持仓跟踪：标记已执行的条件单 + 实际持仓的后续建议。
  // 「紧急」以后端 urgency 为唯一真相源（与 /plan 跟踪页一致），不再用 action 硬编码。
  const trackedItems = trackingQuery.data?.items ?? [];
  const trackedUrgent = trackedItems.filter((it) => it.urgency === "high");
  const trackedByPlan = trackedItems.filter((it) => it.source === "plan").length;
  const trackedByHolding = trackedItems.filter((it) => it.source === "holding").length;

  // F-TB2：组合层风控（波动率目标 + 回撤硬止损）
  const advice = portfolioQuery.data ?? null;
  const pVol = advice?.portfolio_vol_annualized ?? null;
  const pDD = advice?.portfolio_drawdown ?? null;
  const tail = advice?.tail_risk ?? null;

  // 参数一致性：有未回接参数或池子不足才提示，避免每天一条噪音。
  const paramGuard = paramQuery.data ?? null;
  const paramIssues =
    paramGuard != null &&
    (paramGuard.n_mismatches > 0 || paramGuard.pool_warnings.length > 0);
  const poolText =
    paramGuard?.pool_warnings.map((w) => `${w.account} ${w.universe_size} 只`).join("、") ?? "";

  const refreshing =
    freshness.isFetching ||
    positionsQuery.isFetching ||
    scoreQuery.isFetching ||
    scoreDetailQuery.isFetching ||
    plansQuery.isFetching ||
    trackingQuery.isFetching ||
    portfolioQuery.isFetching ||
    paramQuery.isFetching ||
    validationQuery.isFetching;

  const refreshAll = () => {
    void freshness.refetch();
    void queryClient.invalidateQueries({ queryKey: ["positions"] });
    void queryClient.invalidateQueries({ queryKey: ["score-history", 250] });
    void queryClient.invalidateQueries({ queryKey: ["score-detail"] });
    void queryClient.invalidateQueries({ queryKey: ["plans"] });
    void queryClient.invalidateQueries({ queryKey: ["tracking"] });
    void queryClient.invalidateQueries({ queryKey: ["portfolio-advice"] });
    void queryClient.invalidateQueries({ queryKey: ["param-consistency"] });
    void queryClient.invalidateQueries({ queryKey: ["calendar-today"] });
    void queryClient.invalidateQueries({ queryKey: ["validation"] });
  };

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">总览</h1>
          <p className="page-desc">
            今日判断与行动入口 · 数据截至 {fmtDate(freshness.data?.latest_trade_date ?? null)}
          </p>
        </div>
        <div className="page-actions">
          <button type="button" className="btn secondary" onClick={refreshAll} disabled={refreshing}>
            {refreshing ? <span className="spinner" aria-hidden="true" /> : null}
            重新读取
          </button>
          <Link className="btn ghost" to="/positions?trade=1">
            录入成交
          </Link>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={refreshAll} refreshing={refreshing} />

      {paramGuard && paramIssues && (
        <div
          className={`banner ${paramGuard.severity === "blocking" ? "stale" : "warn"}`}
          role="status"
        >
          <span className="banner-icon">
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <circle cx="8" cy="8" r="6.2" stroke="currentColor" strokeWidth="1.4" />
              <path d="M8 5.1v3.6" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
              <circle cx="8" cy="11.1" r="0.8" fill="currentColor" />
            </svg>
          </span>
          <span className="banner-text">
            {paramGuard.severity === "blocking"
              ? `已验证通过的参数有 ${paramGuard.n_mismatches} 处未回接生产——验证结论没有生效，必须处理或说明原因。`
              : `训练段最优参数 ${paramGuard.n_mismatches} 处未回接生产：准入结论「${paramGuard.admission_label ?? "不可判定"}」，未准入不回接属预期。${paramGuard.promotion?.message ?? ""}`}
            {poolText ? ` 标的池偏小：${poolText}（参数档位差异不可当作有效结论）。` : ""}
          </span>
        </div>
      )}

      {advice?.drawdown_protect && (
        <div className="banner stale" role="alert" aria-live="assertive">
          <span className="banner-icon">
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M8 2.6l5.6 10.2H2.4L8 2.6z" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
              <path d="M8 6.4v3.1" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
              <circle cx="8" cy="11.4" r="0.8" fill="currentColor" />
            </svg>
          </span>
          <span className="banner-text">
            组合已触发回撤硬止损保护（自高点回撤 {pDD != null ? `${(pDD * 100).toFixed(1)}%` : "—"}，硬止损线 −15%）：权益仓位已压到防御档，建议只减仓、不加仓、不新开仓。
          </span>
        </div>
      )}

      <div className="hint-line" style={{ marginTop: 10 }}>
        三类数据分开更新：行情同步在本页横幅「立即刷新」；基金 / ETF 自选池过期请去「设置 → 同步」刷新；
        当日消息面在「消息面」页抓取。
      </div>

      {/* KPI 行：加载中显示骨架，不把 0 伪装成 ¥0.00 / 0 个标的；失败给行内错误 + 重试。 */}
      {positionsQuery.isLoading ? (
        <KpiSkeleton count={4} />
      ) : positionsQuery.isError ? (
        <div className="card">
          <InlineError
            error={positionsQuery.error}
            onRetry={() => void positionsQuery.refetch()}
            label="持仓汇总 KPI"
          />
        </div>
      ) : (
        <div className="kpi-row">
          <KpiCard
            label="持仓市值"
            value={fmtMoney(totalValue)}
            sub={
              costValued > 0
                ? `${positions.length} 个标的 · ${costValued} 只按成本价估`
                : `${positions.length} 个标的 · 不含现金`
            }
          />
          <KpiCard
            label="浮动盈亏 · 市值 − 成本"
            value={priced.length === 0 ? "—" : <Delta value={totalProfit} kind="money" />}
            sub={
              priced.length === 0
                ? `${costValued} 只全部缺行情，盈亏未知`
                : costValued > 0
                  ? `${fmtDelta(profitPct)} · 仅 ${priced.length} 只有行情`
                  : fmtDelta(profitPct)
            }
            subTone={priced.length === 0 ? "neutral" : totalProfit > 0 ? "up" : totalProfit < 0 ? "down" : "neutral"}
          />
          <KpiCard
            label="持仓成本 · 加权平均"
            value={fmtMoney(totalCost)}
            sub={costValued > 0 ? `含买入手续费 · 全部 ${positions.length} 只` : "含买入手续费"}
          />
          <KpiCard
            label="市场温度 · 五因子加权"
            value={latestScore?.total_score != null ? `${latestScore.total_score.toFixed(1)} / 100` : "— / 100"}
            sub={
              latestScore
                ? `${latestScore.position_advice ?? "—"} · ${fmtDate(latestScore.trade_date)}`
                : "尚未生成评分"
            }
            subTone="warn"
          />
        </div>
      )}

      <div className="kpi-row risk">
        <KpiCard
          label="组合波动 · 年化"
          value={pVol != null ? `${(pVol * 100).toFixed(1)}%` : "—"}
          sub={
            pVol != null
              ? `目标 ≤ 12% · ${riskMethodLabel(advice?.portfolio_vol_method)}`
              : "目标 ≤ 12%（当前不可估计）"
          }
          subTone={pVol != null && pVol > 0.12 ? "warn" : "neutral"}
        />
        <KpiCard
          label="组合回撤 · 近一年"
          value={pDD != null ? `${(pDD * 100).toFixed(1)}%` : "—"}
          sub={
            pDD != null
              ? `硬止损线 −15% · ${riskMethodLabel(advice?.portfolio_drawdown_method)}`
              : "硬止损线 −15%（当前不可估计）"
          }
          subTone={pDD != null && pDD <= -0.15 ? "warn" : "neutral"}
        />
        <KpiCard
          label="日 VaR · 95%"
          value={tail?.var_95_daily != null ? `${(tail.var_95_daily * 100).toFixed(2)}%` : "—"}
          sub="历史模拟 · 正常交易日的尾部边界"
          subTone="neutral"
        />
        <KpiCard
          label="日 CVaR · 95%"
          value={tail?.cvar_95_daily != null ? `${(tail.cvar_95_daily * 100).toFixed(2)}%` : "—"}
          sub="超过 VaR 那 5% 交易日的平均亏损"
          subTone="neutral"
        />
      </div>

      <TailRiskCard data={tail} />

      {/* 样本外检验结论：把已有的 p 值 / verdict 摆上台面，未显著就如实说未显著。 */}
      <ValidationCard
        data={validationQuery.data}
        isLoading={validationQuery.isLoading}
        isError={validationQuery.isError}
        error={validationQuery.error}
        onRetry={() => void validationQuery.refetch()}
      />

      {/* 组合调整建议：/api/portfolio-advice 的 17 字段完整呈现，只建议、不下单。 */}
      <section className="card" style={{ marginTop: 14 }}>
        <div className="card-head">
          <div>
            <h2 className="card-title">组合调整建议</h2>
            <div className="card-sub">
              {advice
                ? `数据日 ${fmtDate(advice.trade_date)} · 市场温度 ${fmtNum(advice.total_score, 1)} / 100 · ${advice.advice || "—"}`
                : "尚未生成组合调整建议"}
            </div>
          </div>
          {advice && (
            <Badge tone={advice.rebalance_triggered ? "amber" : "gray"}>
              {advice.rebalance_triggered ? "已触发再平衡" : "未触发再平衡"}
            </Badge>
          )}
        </div>
        <div className="card-body stack" style={{ gap: 12 }}>
          {portfolioQuery.isLoading ? (
            <div className="stack">
              <div className="skeleton" style={{ height: 16 }} />
              <div className="skeleton" style={{ height: 16 }} />
              <div className="skeleton" style={{ height: 16 }} />
            </div>
          ) : !advice ? (
            <div className="hint-line" style={{ padding: "10px 0" }}>
              {portfolioQuery.isError
                ? "组合建议本次读取失败，详见下方错误提示；这不代表「从未生成」或「组合已达标」。"
                : "接口本次返回空建议：当前没有生成调仓建议，不代表组合已达标。"}
            </div>
          ) : (
            <>
              {/* 再平衡触发状态 + 触发原因 + 组合市值 */}
              <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
                <span className="text-3" style={{ fontSize: 13 }}>
                  再平衡 {advice.rebalance_triggered ? "已触发" : "未触发"}
                  {advice.trigger_reason ? ` · ${advice.trigger_reason}` : ""}
                </span>
                <span className="text-3" style={{ fontSize: 13 }}>
                  组合市值 <Money value={advice.total_value} />
                </span>
              </div>

              {/* 当前 vs 目标股票 / 基金权重 + 建议 + 评分 / 交易日 */}
              <div className="mini-stats">
                <div className="mini-stat">
                  <div className="k">股票权重 · 当前 → 目标</div>
                  <div className="v tnum">{pct(advice.current_stock_weight)} → {pct(advice.target_stock_weight)}</div>
                </div>
                <div className="mini-stat">
                  <div className="k">基金权重 · 当前 → 目标</div>
                  <div className="v tnum">{pct(advice.current_fund_weight)} → {pct(advice.target_fund_weight)}</div>
                </div>
                <div className="mini-stat">
                  <div className="k">组合建议</div>
                  <div className="v" style={{ fontSize: 13 }}>{advice.advice || "—"}</div>
                </div>
                <div className="mini-stat">
                  <div className="k">评分 / 交易日</div>
                  <div className="v tnum" style={{ fontSize: 13 }}>
                    {fmtNum(advice.total_score, 1)} / 100 · {fmtDate(advice.trade_date)}
                  </div>
                </div>
              </div>

              {/* 逐条调仓建议：空 suggestions 给明确空态，不静默留白。 */}
              <div>
                <div className="card-sub" style={{ marginBottom: 8, fontWeight: 600 }}>
                  调仓明细 · {advice.suggestions.length} 条（仅建议，程序不自动下单）
                </div>
                {advice.suggestions.length === 0 ? (
                  <div className="hint-line" style={{ padding: "10px 0" }}>
                    本次没有需要调整的标的：各标的权重均在目标区间内，或后端未产出逐条建议。
                  </div>
                ) : (
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "repeat(auto-fill, minmax(280px, 1fr))",
                      gap: 10,
                    }}
                  >
                    {advice.suggestions.map((s) => (
                      <SuggestionRow key={`${s.code}-${s.action}`} s={s} />
                    ))}
                  </div>
                )}
              </div>

              {/* advice 文案 / risks / notes：诚实标注，缺失显示「—」而非 0 / 空字符串。 */}
              <div className="divider" />
              <div className="stack" style={{ gap: 6 }}>
                <div>
                  <span className="text-3" style={{ fontSize: 12 }}>建议说明：</span>
                  <span style={{ fontSize: 13 }}>{advice.advice || "—"}</span>
                </div>
                <div>
                  <span className="text-3" style={{ fontSize: 12 }}>风险提示：</span>
                  <span style={{ fontSize: 13 }}>{advice.risks.length ? advice.risks.join("；") : "—"}</span>
                </div>
                <div>
                  <span className="text-3" style={{ fontSize: 12 }}>备注：</span>
                  <span style={{ fontSize: 13 }}>{advice.notes.length ? advice.notes.join("；") : "—"}</span>
                </div>
              </div>
            </>
          )}
          {/* 二级查询失败不静默吞掉：行内错误放卡片底部，绝不把「查询失败」说成「从未核查」。 */}
          {portfolioQuery.isError && (
            <InlineError
              error={portfolioQuery.error}
              onRetry={() => void portfolioQuery.refetch()}
              label="组合建议"
            />
          )}
        </div>
      </section>

      <div className="grid-main">
        <div className="col">
          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">市场温度趋势 · 近 60 个交易日</h2>
                <div className="card-sub">
                  均衡区间 {defend}–{attack} · 进攻 &gt;{attack} · 防守 &lt;{defend}
                </div>
              </div>
              <Link className="btn ghost sm" to="/score">
                温度详情
              </Link>
            </div>
            <div className="card-body">
              {scoreQuery.isLoading ? (
                <div className="skeleton" style={{ height: 200 }} />
              ) : scoreQuery.isError ? (
                <ErrorState message={(scoreQuery.error as Error).message} onRetry={() => void scoreQuery.refetch()} />
              ) : (
                <TrendChart points={recentScores} thresholds={{ attack, defend }} />
              )}
            </div>
          </section>

          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">最新交易计划</h2>
                <div className="card-sub">
                  {planDate ? `计划日 ${planDate} · 共 ${plans.length} 条` : "尚未生成"}
                </div>
              </div>
              <Link className="btn ghost sm" to="/plan">
                查看全部
              </Link>
            </div>
            <div className="card-body" style={{ paddingTop: 8, paddingBottom: 8 }}>
              {plansQuery.isLoading ? (
                <div className="stack">
                  <div className="skeleton" style={{ height: 34 }} />
                  <div className="skeleton" style={{ height: 34 }} />
                  <div className="skeleton" style={{ height: 34 }} />
                </div>
              ) : plansQuery.isError ? (
                <ErrorState message={(plansQuery.error as Error).message} onRetry={() => void plansQuery.refetch()} />
              ) : plans.length === 0 ? (
                <div className="hint-line" style={{ padding: "10px 0" }}>
                  暂无交易计划。运行 <code>afc plan</code> 生成后，这里会显示最新一版条件单参数（接口
                  /api/plans 已就绪）。
                </div>
              ) : (
                plans.slice(0, 4).map((plan) => <PlanRow key={plan.id} plan={plan} />)
              )}
            </div>
          </section>

          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">持仓跟踪</h2>
                <div className="card-sub">
                  标记已执行的条件单 + 实际持仓的持续建议（卖出 / 减仓 / 加仓 / 持有）
                </div>
              </div>
              <Link className="btn ghost sm" to="/plan?tab=track">
                查看全部
              </Link>
            </div>
            <div className="card-body" style={{ paddingTop: 8, paddingBottom: 8 }}>
              {trackingQuery.isLoading ? (
                <div className="skeleton" style={{ height: 34 }} />
              ) : trackingQuery.isError ? (
                <ErrorState message={(trackingQuery.error as Error).message} onRetry={() => void trackingQuery.refetch()} />
              ) : trackedItems.length === 0 ? (
                <div className="hint-line" style={{ padding: "10px 0" }}>
                  暂无跟踪标的。在「交易计划 · 条件单」点「标记已执行」，或在「持仓」页录入持仓后，
                  这里会持续给出后续操作建议。
                </div>
              ) : (
                <div className="stack" style={{ gap: 8 }}>
                  <div className="row-between">
                    <span className="text-3" style={{ fontSize: 13 }}>
                      跟踪中（条件单 {trackedByPlan} · 持仓 {trackedByHolding}）
                    </span>
                    {/* 警示计数用 danger 色，不复用红涨绿跌的跌色（text-down），避免语义串味。 */}
                    <span
                      className="tnum"
                      style={{
                        fontWeight: 600,
                        color: trackedUrgent.length > 0 ? "var(--danger-text)" : undefined,
                      }}
                    >
                      紧急 {trackedUrgent.length} 项
                    </span>
                  </div>
                  {trackedUrgent.length > 0 ? (
                    <div className="stack" style={{ gap: 6 }}>
                      {trackedUrgent.slice(0, 4).map((it) => (
                        <Link
                          key={`${it.source}-${it.code}`}
                          to={`/plan?tab=track&code=${encodeURIComponent(it.code)}`}
                          className="plan-row"
                          style={{ textDecoration: "none" }}
                        >
                          <Badge tone={it.tone === "red" ? "red" : "amber"}>{it.action_label}</Badge>
                          <div className="grow" style={{ minWidth: 0 }}>
                            <div className="plan-name">
                              {it.code} {it.name ?? ""}
                            </div>
                            <div className="plan-meta">{it.reason}</div>
                          </div>
                        </Link>
                      ))}
                    </div>
                  ) : (
                    <div className="hint-line" style={{ padding: "2px 0" }}>
                      暂无紧急项，继续按计划持有。
                    </div>
                  )}
                </div>
              )}
            </div>
          </section>
        </div>

        <div className="col">
          <section className="card">
            <div className="card-head">
              <h2 className="card-title">数据状态</h2>
              <Badge tone={freshness.data?.level === "ok" ? "green" : freshness.data?.level === "stale" ? "red" : "amber"}>
                {freshness.data?.level === "ok"
                  ? "最新"
                  : freshness.data?.level === "warn"
                    ? "滞后"
                    : freshness.data?.level === "stale"
                      ? "过期"
                      : "未知"}
              </Badge>
            </div>
            <div className="card-body stack" style={{ gap: 10 }}>
              <div className="row-between">
                <span className="text-3" style={{ fontSize: 13 }}>最新交易日</span>
                <span className="tnum">{fmtDate(freshness.data?.latest_trade_date ?? null)}</span>
              </div>
              <div className="row-between">
                <span className="text-3" style={{ fontSize: 13 }}>应有交易日</span>
                <span className="tnum">{fmtDate(freshness.data?.expected_trade_date ?? null)}</span>
              </div>
              <div className="row-between">
                <span className="text-3" style={{ fontSize: 13 }}>落后交易日</span>
                <span className="tnum">{freshness.data?.lag_trading_days ?? "—"} 天</span>
              </div>
              <div className="row-between">
                <span className="text-3" style={{ fontSize: 13 }}>今日是否交易日</span>
                {/* 查询失败时显示「—」，绝不把失败静默显示成「否」（非交易日）。 */}
                <span className="tnum">
                  {calendarQuery.isError
                    ? "—"
                    : calendarQuery.data
                      ? calendarQuery.data.is_trading_day
                        ? "是"
                        : "否"
                      : "—"}
                </span>
              </div>
              <div className="divider" />
              <div className="hint-line">
                全量数据体检（870 万行）请运行 <code>afc quality</code>；本卡只读单条 max(trade_date)，不扫全表。
              </div>
              {/* calendar 二级查询失败：行内错误放卡片底部，不吞错、不伪装成「从未核查」。 */}
              {calendarQuery.isError && (
                <InlineError
                  error={calendarQuery.error}
                  onRetry={() => void calendarQuery.refetch()}
                  label="交易日历"
                />
              )}
            </div>
          </section>

          <section className="card">
            <div className="card-head">
              <h2 className="card-title">快捷操作</h2>
            </div>
            <div className="card-body stack">
              <button type="button" className="btn secondary" style={{ width: "100%" }} onClick={() => navigate("/positions?trade=1")}>
                录入一笔成交
              </button>
              <Link className="btn secondary" style={{ width: "100%" }} to="/plan">
                查看交易计划
              </Link>
              <button type="button" className="btn ghost" style={{ width: "100%" }} onClick={refreshAll} disabled={refreshing}>
                重新读取全部数据
              </button>
              <div className="hint-line" style={{ marginTop: 2 }}>
                程序只生成建议、不自动下单；所有买卖由你在券商 / 基金平台自行执行。
              </div>
            </div>
          </section>
        </div>
      </div>
    </>
  );
}
