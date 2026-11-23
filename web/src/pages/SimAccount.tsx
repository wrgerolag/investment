import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api } from "../lib/api";
import type {
  SimAccountDecisionRow,
  SimAccountEquityPoint,
  SimAccountPositionRow,
  SimAccountTradeRow,
  SimPoolMember,
} from "../types/pages";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock, InlineError, KpiSkeleton } from "../components/AsyncBlock";
import { DataTable, type Column } from "../components/DataTable";
import { AssetBadge, Badge, SideBadge } from "../components/Badge";
import { Delta, Money } from "../components/Delta";
import { KpiCard } from "../components/KpiCard";
import { EmptyState } from "../components/States";
import { fmtDate, fmtNum } from "../lib/format";
/** metrics 字段面未定型：取数一律做类型守卫，null 显示「—」而不是 0。 */
function metricsNum(metrics: Record<string, unknown> | null | undefined, key: string): number | null {
  const value = metrics?.[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function pctText(value: number | null, digits = 2): string {
  return value == null ? "—" : `${fmtNum(value * 100, digits)}%`;
}

const BASE = 720;
const HEIGHT = 220;
const PAD = { left: 58, right: 18, top: 16, bottom: 28 };

/**
 * 权益曲线：内联 SVG（项目不引图表库）。
 *
 * 两个诚实性约束：
 * 1. 纵轴同时覆盖「初始资金」这条基准线——只按权益 min/max 缩放会把
 *    1% 的波动画成过山车，看着像爆仓；
 * 2. 缺行情导致权益未重估的日子照实画，不做插值。
 */
function EquityChart({ points, initialCash }: { points: SimAccountEquityPoint[]; initialCash: number | null }) {
  const usable = points.filter((point) => Number.isFinite(point.equity));
  if (usable.length < 2) {
    return (
      <EmptyState
        title="还没有权益曲线"
        desc="至少要有两个交易日的结算记录才能画曲线。新开的池化账户从建仓日起累积。"
      />
    );
  }

  const values = usable.map((point) => point.equity);
  const base = initialCash ?? values[0];
  const low = Math.min(...values, base);
  const high = Math.max(...values, base);
  const span = high - low || Math.max(1, Math.abs(high) * 0.01);
  const first = usable[0];
  const mid = usable[Math.floor(usable.length / 2)];
  const last = usable[usable.length - 1];
  const innerW = BASE - PAD.left - PAD.right;
  const innerH = HEIGHT - PAD.top - PAD.bottom;
  const x = (index: number) => PAD.left + (index / (usable.length - 1)) * innerW;
  const y = (value: number) => PAD.top + (1 - (value - low) / span) * innerH;

  const linePath = usable
    .map((point, index) => `${index === 0 ? "M" : "L"}${x(index).toFixed(1)},${y(point.equity).toFixed(1)}`)
    .join(" ");
  const areaPath = `${linePath} L${x(usable.length - 1).toFixed(1)},${(PAD.top + innerH).toFixed(1)} L${PAD.left},${(PAD.top + innerH).toFixed(1)} Z`;
  const baseY = base >= low && base <= high ? y(base) : null;
  const lastX = x(usable.length - 1);
  const lastY = y(last.equity);
  const titleId = "sim-equity-title";
  const descId = "sim-equity-desc";

  return (
    <div>
      <svg
        className="trend-svg"
        viewBox={`0 0 ${BASE} ${HEIGHT}`}
        role="img"
        aria-labelledby={`${titleId} ${descId}`}
      >
        <title id={titleId}>账户权益曲线</title>
        <desc id={descId}>
          {`从 ${first.trade_date} 的 ${fmtNum(first.equity, 0)} 元变化到 ${last.trade_date} 的 ${fmtNum(last.equity, 0)} 元，共 ${usable.length} 个交易日；虚线为初始资金 ${fmtNum(base, 0)} 元。`}
        </desc>
        {[0, 0.25, 0.5, 0.75, 1].map((ratio) => {
          const value = high - span * ratio;
          const tickY = PAD.top + innerH * ratio;
          return (
            <g key={ratio}>
              <line
                x1={PAD.left}
                x2={BASE - PAD.right}
                y1={tickY}
                y2={tickY}
                stroke="var(--chart-grid)"
                strokeWidth="1"
              />
              <text className="chart-tick" x={PAD.left - 6} y={tickY + 4} textAnchor="end">
                {fmtNum(value, 0)}
              </text>
            </g>
          );
        })}
        {baseY != null && (
          <line
            x1={PAD.left}
            x2={BASE - PAD.right}
            y1={baseY}
            y2={baseY}
            stroke="var(--warning-border)"
            strokeWidth="1"
            strokeDasharray="4 4"
          />
        )}
        <path d={areaPath} fill="var(--brand-600)" fillOpacity="0.06" />
        <path d={linePath} fill="none" stroke="var(--brand-600)" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
        <circle cx={lastX} cy={lastY} r="3.5" fill="var(--brand-600)" />
        <text
          className="chart-tick"
          x={Math.min(lastX + 7, BASE - 42)}
          y={lastY - 8}
          fill="var(--brand-600)"
          fontSize="11"
          fontWeight="600"
        >
          {fmtNum(last.equity, 0)}
        </text>
        <text className="chart-tick" x={PAD.left} y={HEIGHT - 6}>
          {first.trade_date.slice(5)}
        </text>
        <text className="chart-tick" x={BASE / 2} y={HEIGHT - 6} textAnchor="middle">
          {mid.trade_date.slice(5)}
        </text>
        <text className="chart-tick" x={BASE - PAD.right} y={HEIGHT - 6} textAnchor="end">
          {last.trade_date.slice(5)}
        </text>
      </svg>
      <div className="trend-legend" style={{ marginTop: 8 }}>
        <span>
          <i className="legend-dot" style={{ background: "var(--brand-600)" }} />
          账户权益
        </span>
        <span>
          <i className="legend-dot" style={{ background: "var(--warning-border)" }} />
          初始资金 {fmtNum(base, 0)}
        </span>
        <span style={{ marginLeft: "auto" }}>共 {usable.length} 个交易日</span>
      </div>
      <details style={{ marginTop: 8 }}>
        <summary className="link-sm" style={{ cursor: "pointer", fontSize: 12 }}>
          查看数据表（最近 10 个交易日）
        </summary>
        <div className="table-wrap" style={{ marginTop: 8 }}>
          <table className="data-table">
            <caption className="sr-only">账户权益最近十个交易日</caption>
            <thead>
              <tr>
                <th scope="col">交易日</th>
                <th scope="col" className="num">权益</th>
                <th scope="col" className="num">现金</th>
                <th scope="col" className="num">回撤</th>
                <th scope="col" className="num">持仓</th>
              </tr>
            </thead>
            <tbody>
              {usable.slice(-10).reverse().map((point) => (
                <tr key={point.trade_date}>
                  <td className="mono">{point.trade_date}</td>
                  <td className="num tnum">{fmtNum(point.equity, 0)}</td>
                  <td className="num tnum">{point.cash == null ? "—" : fmtNum(point.cash, 0)}</td>
                  <td className="num tnum">{pctText(point.drawdown ?? null)}</td>
                  <td className="num tnum">{point.position_count ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  );
}

function PoolCard({
  universe,
}: {
  universe: NonNullable<import("../types/pages").SimAccountDetail["universe"]>;
}) {
  const dynamic = universe.kind === "dynamic";
  const spec = universe.spec ?? {};
  const stats = universe.stats ?? {};
  const kindBadge =
    universe.kind === "dynamic" ? (
      <Badge tone="blue" title="建仓日冻结全市场可交易标的，之后不漂移">
        动态建池
      </Badge>
    ) : universe.kind === "advice" ? (
      <Badge tone="amber" title="标的来自采纳的条件单，不是策略选池">
        条件单跟单
      </Badge>
    ) : (
      <Badge tone="gray" title="配置里手写的固定标的，不做池内排序">
        手写固定池
      </Badge>
    );

  const columns: Column<SimPoolMember>[] = [
    {
      key: "code",
      header: "代码",
      width: 90,
      cell: (row) => <span className="mono">{row.code}</span>,
    },
    {
      key: "name",
      header: "名称",
      cell: (row) => <span className="name-cell">{row.name ?? "—"}</span>,
    },
    {
      key: "asset_type",
      header: "类型",
      width: 100,
      cell: (row) => (row.asset_type ? <AssetBadge type={row.asset_type} /> : <span className="text-3">—</span>),
    },
    {
      key: "category",
      header: "类别",
      width: 110,
      cell: (row) => <span className="text-3">{row.category || "未分类"}</span>,
    },
    {
      key: "amount_avg",
      header: "日均成交额",
      numeric: true,
      width: 120,
      cell: (row) =>
        typeof row.amount_avg === "number" && Number.isFinite(row.amount_avg) ? (
          <span className="tnum">{fmtNum(row.amount_avg / 1e8, 2)} 亿</span>
        ) : (
          <span className="text-3">—</span>
        ),
    },
    {
      key: "bars",
      header: "样本",
      numeric: true,
      width: 90,
      cell: (row) =>
        typeof row.bars === "number" ? <span className="tnum">{row.bars} 根</span> : <span className="text-3">—</span>,
    },
    {
      key: "last_date",
      header: "最新行情",
      width: 110,
      cell: (row) => <span className="mono text-3">{row.last_date ? fmtDate(row.last_date) : "—"}</span>,
    },
  ];

  return (
    <section className="card">
      <div className="card-head">
        <div>
          <h2 className="card-title">
            标的池 {kindBadge}
          </h2>
          <div className="card-sub">
            {dynamic
              ? `冻结于 ${fmtDate(universe.as_of)} · 来源 ${String(spec.source ?? "—")} · 全市场口径 · 实际 ${
                  universe.member_count ?? universe.members.length
                } 只`
              : universe.kind === "advice"
                ? "该账户交易的是采纳的条件单标的，没有「从池中选」这一步"
                : "配置里手写的固定标的；本页只展示，不参与排序"}
          </div>
        </div>
        {dynamic && (
          <span className="text-3">
            {Number(spec.size ?? 0) === 0
              ? "口径：全市场可交易标的，不按流动性截断"
              : `排序口径：近 ${String(spec.liquidity_window ?? 20)} 日日均成交额，截至冻结日`}
          </span>
        )}
      </div>
      <div className="card-body">
        {dynamic && (
          <div className="hint-line" style={{ marginBottom: 8 }}>
            过滤链：
            {String(stats.universe_candidates ?? "—")} 只候选 → 满足可交易条件（有行情/存续/非 ST/非停牌）
            {String(stats.after_bars_listing ?? "—")}
            {Number(stats.otc ?? 0) > 0 ? ` → 场外基金补 ${String(stats.otc)}` : ""} → 冻结{" "}
            {universe.member_count ?? universe.members.length} 只
            {Number(stats.otc_collisions ?? 0) > 0
              ? `（另有 ${String(stats.otc_collisions)} 只场外基金与股票代码重码，引擎无法同时装载，已剔除）`
              : ""}
            。只剔不可交易标的，不做「流动性前 N」预筛——选股/选基由策略按动量完成。
            {universe.members_truncated
              ? ` 页面仅展示前 ${universe.members.length} 只（按冻结时的排序）。`
              : ""}
          </div>
        )}
        <AsyncBlock isLoading={false} isEmpty={universe.members.length === 0} empty="该账户没有可展示的标的池。">
          <DataTable
            rows={universe.members}
            columns={columns}
            rowKey={(row) => row.code}
            hint="成员来自冻结快照：详情页看到的池子就是账户实际交易的池子。"
          />
        </AsyncBlock>
      </div>
    </section>
  );
}

export function SimAccount() {
  const { accountId = "" } = useParams<{ accountId: string }>();
  const navigate = useNavigate();
  const freshness = useFreshness();
  const query = useQuery({
    queryKey: ["sim", "account", accountId],
    queryFn: () => api.simAccount(accountId),
    enabled: Boolean(accountId),
    staleTime: 60_000,
  });
  const data = query.data;
  const account = data?.account;
  const metrics = data?.metrics ?? null;
  const name = account?.name || accountId;
  const enabled = account?.enabled !== false;
  const positions = data?.positions ?? [];
  const trades = data?.trades ?? [];
  const decisions = data?.decisions ?? [];
  const universe = data?.universe ?? null;
  const strategy = data?.strategy ?? null;
  // 后端 params_effective = 策略类默认值 + 账户 params_json 覆写；只有它才是本账户
  // 真正在跑的参数。strategy.params 是无参构造出来的类默认值，不能当账户参数展示。
  const effectiveParams = strategy?.params_effective ?? strategy?.params ?? null;
  const overriddenKeys = new Set(strategy?.overrides ?? []);
  const equitySeries = data?.equity_series ?? [];
  const totalEquity = typeof account?.equity === "number" ? account.equity : null;
  const initialCash = typeof account?.initial_cash === "number" ? account.initial_cash : null;
  const cash = typeof account?.cash === "number" ? account.cash : null;

  // 持仓市值只统计有真实行情的（price_source=market）：cost_fallback 的市值
  // 是「按成本价」的占位，加进总额会把缺行情说成没亏没赚。
  const pricedPositions = positions.filter((row) => row.price_source === "market" && row.market_value != null);
  const marketValue = pricedPositions.reduce((sum, row) => sum + Number(row.market_value), 0);
  const costFallback = positions.length - pricedPositions.length;

  const tradeColumns: Column<SimAccountTradeRow>[] = [
    { key: "trade_date", header: "日期", width: 110, cell: (row) => <span className="mono">{fmtDate(row.trade_date)}</span> },
    {
      key: "code",
      header: "标的",
      width: 160,
      cell: (row) => (
        <Link className="link-sm" to={`/sim/position/${row.code}?account=${encodeURIComponent(accountId)}`}>
          <span className="name-cell">{row.name ?? row.code}</span>
          <div className="text-3 mono" style={{ fontSize: 11 }}>{row.code}</div>
        </Link>
      ),
    },
    { key: "side", header: "方向", width: 70, cell: (row) => <SideBadge side={row.side} /> },
    { key: "price", header: "成交价", numeric: true, width: 100, cell: (row) => <Money value={row.price} digits={3} /> },
    { key: "shares", header: "份额", numeric: true, width: 100, cell: (row) => <span className="tnum">{row.shares == null ? "—" : fmtNum(row.shares, 2)}</span> },
    { key: "amount", header: "金额", numeric: true, width: 110, cell: (row) => <Money value={row.amount} digits={0} /> },
    { key: "total_fee", header: "费用", numeric: true, width: 90, cell: (row) => <Money value={row.total_fee} digits={2} /> },
    {
      key: "pnl",
      header: "已实现盈亏",
      numeric: true,
      width: 120,
      cell: (row) => (row.side === "sell" ? <Delta value={row.pnl} kind="money" /> : <span className="text-3">—</span>),
    },
    { key: "reason", header: "依据", wrap: true, cell: (row) => <span className="text-3">{row.reason || "—"}</span> },
  ];

  const positionColumns: Column<SimAccountPositionRow>[] = [
    {
      key: "code",
      header: "标的",
      width: 160,
      cell: (row) => (
        <Link className="link-sm" to={`/sim/position/${row.code}?account=${encodeURIComponent(accountId)}`}>
          <span className="name-cell">{row.name ?? row.code}</span>
          <div className="text-3 mono" style={{ fontSize: 11 }}>{row.code}</div>
        </Link>
      ),
    },
    { key: "asset_type", header: "类型", width: 90, cell: (row) => (row.asset_type ? <AssetBadge type={row.asset_type} /> : <span className="text-3">—</span>) },
    { key: "shares", header: "份额", numeric: true, width: 110, cell: (row) => <span className="tnum">{fmtNum(row.shares, 2)}</span> },
    { key: "cost_price", header: "成本价", numeric: true, width: 100, cell: (row) => <Money value={row.cost_price} digits={3} /> },
    {
      key: "last_price",
      header: "最新价",
      numeric: true,
      width: 100,
      cell: (row) =>
        row.price_source === "market" ? <Money value={row.last_price} digits={3} /> : <span className="text-3">缺行情</span>,
    },
    {
      key: "market_value",
      header: "市值",
      numeric: true,
      width: 110,
      cell: (row) =>
        row.price_source === "market" ? <Money value={row.market_value} digits={0} /> : <span className="text-3">—</span>,
    },
    {
      key: "unrealized",
      header: "浮动盈亏",
      numeric: true,
      width: 120,
      cell: (row) =>
        row.price_source === "market" ? <Delta value={row.unrealized} kind="money" /> : <span className="text-3">—</span>,
    },
    {
      key: "price_date",
      header: "行情日",
      width: 110,
      cell: (row) => <span className="mono text-3">{row.price_date ? fmtDate(row.price_date) : "—"}</span>,
    },
  ];

  const decisionColumns: Column<SimAccountDecisionRow>[] = [
    { key: "trade_date", header: "日期", width: 110, cell: (row) => <span className="mono">{fmtDate(row.trade_date)}</span> },
    { key: "regime", header: "市场状态", width: 110, cell: (row) => <span className="text-3">{row.regime_label ?? row.regime ?? "—"}</span> },
    { key: "equity", header: "当日权益", numeric: true, width: 110, cell: (row) => <Money value={row.equity} digits={0} /> },
    { key: "drawdown", header: "回撤", numeric: true, width: 90, cell: (row) => <Delta value={row.drawdown} /> },
    {
      key: "targets",
      header: "目标",
      numeric: true,
      width: 80,
      cell: (row) => <span className="tnum">{Object.keys(row.targets ?? {}).length}</span>,
    },
    {
      key: "skipped",
      header: "未成交",
      numeric: true,
      width: 80,
      cell: (row) => <span className="tnum">{(row.skipped ?? []).length}</span>,
    },
    { key: "notes", header: "自述", wrap: true, cell: (row) => <span className="text-3">{row.notes || "—"}</span> },
  ];

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">模拟仓 · {name}</h1>
          <p className="page-desc">
            <span className="mono">{accountId}</span> · 策略 {String(account?.strategy ?? "—")} ·{" "}
            {enabled ? "运行中" : "已停用"} · 最近结算 {fmtDate(account?.last_settle_date as string | null | undefined)}
          </p>
        </div>
        <div className="page-actions">
          <select
            className="select"
            value={accountId}
            onChange={(event) => navigate(`/sim/account/${encodeURIComponent(event.target.value)}`)}
            aria-label="切换账户"
          >
            {(data?.accounts ?? []).map((item) => (
              <option key={item.id} value={item.id}>
                {item.name ?? item.id}
              </option>
            ))}
            {!data && accountId ? <option value={accountId}>{accountId}</option> : null}
          </select>
          <Link className="btn ghost" to={`/sim/journal?account=${encodeURIComponent(accountId)}`}>
            操作台账
          </Link>
          <button type="button" className="btn secondary" onClick={() => void query.refetch()} disabled={query.isFetching}>
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void query.refetch()} refreshing={query.isFetching} />

      {query.isLoading ? (
        <KpiSkeleton count={8} />
      ) : query.isError ? (
        <InlineError error={query.error} label="账户详情" onRetry={() => void query.refetch()} />
      ) : (
        <>
          <div className="kpi-row">
            <KpiCard
              label="账户权益"
              value={<Money value={totalEquity} digits={0} />}
              sub={`初始 ${initialCash == null ? "—" : fmtNum(initialCash, 0)} · 现金 ${cash == null ? "—" : fmtNum(cash, 0)}`}
            />
            <KpiCard
              label="总收益 · 含分红"
              value={<Delta value={metricsNum(metrics, "total_return")} />}
              sub={`年化 ${pctText(metricsNum(metrics, "annual_return"))}`}
              subTone={(metricsNum(metrics, "total_return") ?? 0) > 0 ? "up" : (metricsNum(metrics, "total_return") ?? 0) < 0 ? "down" : "neutral"}
            />
            <KpiCard
              label="最大回撤"
              value={<Delta value={metricsNum(metrics, "max_drawdown")} />}
              sub={`夏普 ${metricsNum(metrics, "sharpe") == null ? "—" : fmtNum(metricsNum(metrics, "sharpe"), 2)}`}
            />
            <KpiCard
              label="持仓市值"
              value={<Money value={positions.length === 0 ? 0 : marketValue} digits={0} />}
              sub={
                positions.length === 0
                  ? "当前空仓"
                  : `${positions.length} 个标的${costFallback > 0 ? ` · ${costFallback} 只缺行情未计入` : ""}`
              }
            />
            <KpiCard
              label="成交笔数"
              value={<span className="tnum">{metricsNum(metrics, "trade_count") ?? "—"}</span>}
              sub={`全周期 · 最近 ${data?.window_days ?? 40} 天 ${trades.length} 笔`}
            />
            <KpiCard
              label="胜率 · 按平仓"
              value={<span className="tnum">{pctText(metricsNum(metrics, "win_rate"))}</span>}
              sub={`平仓 ${metricsNum(metrics, "closed_trades") ?? "—"} 笔 · 盈亏因子 ${metricsNum(metrics, "profit_factor") == null ? "—" : fmtNum(metricsNum(metrics, "profit_factor"), 2)}`}
            />
            <KpiCard
              label="总费用"
              value={<Money value={metricsNum(metrics, "total_fee")} digits={0} />}
              sub={`费用占比 ${pctText(metricsNum(metrics, "fee_ratio"))}`}
            />
            <KpiCard
              label="样本区间"
              value={`${metricsNum(metrics, "days") ?? "—"} 天`}
              sub={`${fmtDate(metrics?.start as string | null | undefined)} ~ ${fmtDate(metrics?.end as string | null | undefined)}`}
            />
          </div>

          <div className="grid-main" style={{ marginTop: 16 }}>
            <div className="col">
              <section className="card">
                <div className="card-head">
                  <div>
                    <h2 className="card-title">权益曲线</h2>
                    <div className="card-sub">
                      现金 + 持仓市值（含分红入账）· 最多展示最近 400 个结算日
                      {data && data.equity_points > equitySeries.length ? `（共 ${data.equity_points} 天，仅显示最近 ${equitySeries.length} 天）` : ""}
                    </div>
                  </div>
                </div>
                <div className="card-body">
                  <EquityChart points={equitySeries} initialCash={initialCash} />
                </div>
              </section>

              <section className="card">
                <div className="card-head">
                  <h2 className="card-title">当前持仓</h2>
                  <div className="card-sub">市值与浮动盈亏只统计有真实行情的标的；缺行情按「—」显示，不按成本价伪装成盈亏 0</div>
                </div>
                <div className="card-body">
                  <AsyncBlock
                    isLoading={false}
                    isEmpty={positions.length === 0}
                    empty={
                      <EmptyState
                        title="当前空仓"
                        desc={
                          universe?.kind === "dynamic"
                            ? "池化账户在趋势/波动闸门未过时允许空仓等待，空仓是策略行为，不是故障。"
                            : "该账户目前没有持仓。"
                        }
                      />
                    }
                  >
                    <DataTable rows={positions} columns={positionColumns} rowKey={(row) => row.code} />
                  </AsyncBlock>
                </div>
              </section>

              {universe && <PoolCard universe={universe} />}
            </div>

            <div className="col">
              <section className="card">
                <div className="card-head">
                  <h2 className="card-title">策略</h2>
                  {account?.strategy ? <Badge tone="outline">{String(account.strategy)}</Badge> : null}
                </div>
                <div className="card-body">
                  <dl className="kv-list">
                    <dt>策略族</dt>
                    <dd>{strategy?.label ?? "—"}</dd>
                    <dt>说明</dt>
                    <dd>{strategy?.description ?? "—"}</dd>
                    <dt>来源</dt>
                    <dd>{strategy?.source_note ?? "—"}</dd>
                  </dl>
                  {effectiveParams && Object.keys(effectiveParams).length > 0 && (
                    <>
                      <div className="card-sub" style={{ margin: "10px 0 6px" }}>
                        账户实际生效参数（策略默认值 + 账户覆写；标「覆写」的是本账户改过的）
                      </div>
                      <dl className="kv-list">
                        {Object.entries(effectiveParams).map(([key, value]) => (
                          <div key={key} style={{ display: "contents" }}>
                            <dt className="mono">
                              {key}
                              {overriddenKeys.has(key) ? (
                                <Badge tone="amber" title="该参数由账户配置覆写，不是策略默认值">
                                  覆写
                                </Badge>
                              ) : null}
                            </dt>
                            <dd className="tnum">{typeof value === "object" ? JSON.stringify(value) : String(value)}</dd>
                          </div>
                        ))}
                      </dl>
                    </>
                  )}
                </div>
              </section>

              <section className="card">
                <div className="card-head">
                  <h2 className="card-title">账户信息</h2>
                </div>
                <div className="card-body">
                  <dl className="kv-list">
                    <dt>账户 ID</dt>
                    <dd className="mono">{accountId}</dd>
                    <dt>状态</dt>
                    <dd>{enabled ? <Badge tone="green">运行中</Badge> : <Badge tone="gray">已停用</Badge>}</dd>
                    <dt>最近结算</dt>
                    <dd>{fmtDate(account?.last_settle_date as string | null | undefined)}</dd>
                    <dt>市场状态</dt>
                    <dd>{String(account?.regime ?? "—")}</dd>
                    <dt>标的池</dt>
                    <dd>
                      {universe
                        ? universe.kind === "dynamic"
                          ? `动态建池 · ${universe.members.length} 只 · 冻结于 ${fmtDate(universe.as_of)}`
                          : universe.kind === "advice"
                            ? `条件单跟单 · ${universe.members.length} 只`
                            : `固定池 · ${universe.members.length} 只`
                        : "—"}
                    </dd>
                    <dt>备注</dt>
                    <dd>{account?.notes ? String(account.notes) : "—"}</dd>
                  </dl>
                </div>
              </section>
            </div>
          </div>

          <section className="card" style={{ marginTop: 16 }}>
            <div className="card-head">
              <div>
                <h2 className="card-title">最近成交</h2>
                <div className="card-sub">最近 {data?.window_days ?? 40} 个有台账的交易日 · 每笔都能追到当日决策</div>
              </div>
              <Link className="btn ghost sm" to={`/sim/journal?account=${encodeURIComponent(accountId)}`}>
                逐日台账
              </Link>
            </div>
            <div className="card-body">
              <AsyncBlock
                isLoading={false}
                isEmpty={trades.length === 0}
                empty={
                  decisions.length > 0
                    ? "窗口内没有成交——账户可能因市场状态闸门空仓，或目标与当前持仓一致。"
                    : "这个账户还没有台账记录。"
                }
              >
                <DataTable rows={trades} columns={tradeColumns} rowKey={(row, index) => `${row.trade_date}-${row.code}-${row.side}-${index}`} />
              </AsyncBlock>
            </div>
          </section>

          <section className="card" style={{ marginTop: 16 }}>
            <div className="card-head">
              <div>
                <h2 className="card-title">最近决策</h2>
                <div className="card-sub">每日目标权重、被拒原因与策略自述（最近 {data?.window_days ?? 40} 个台账日，倒序）</div>
              </div>
            </div>
            <div className="card-body">
              <AsyncBlock
                isLoading={false}
                isEmpty={decisions.length === 0}
                empty="这个账户还没有决策记录。"
              >
                <DataTable rows={decisions} columns={decisionColumns} rowKey={(row) => row.trade_date} />
              </AsyncBlock>
            </div>
          </section>

          <div className="hint-line" style={{ marginTop: 12, lineHeight: 1.7 }}>
            口径：收益 / 回撤 / 夏普来自 <span className="mono">summarize_account</span> 的含分红（权益法）口径，
            <b>不在此页切换单位净值口径</b>（切换器在
            <Link to="/sim" className="link-sm">模拟仓</Link> 页头）。
            {universe?.kind === "dynamic" && (
              <>
                {" "}
                标的池在建仓日按<b>流动性</b>从全市场冻结，之后不再漂移——详情页看到的池子就是账户实际交易的池子；
                池化账户从 <span className="mono">{fmtDate(universe.as_of)}</span> 起前向记录，不回填 HOLDOUT 区间。
              </>
            )}
            {" "}
            当前持仓的市值按本地行情库最新收盘价（场外基金用单位净值）计算；缺行情时市值与浮动盈亏显示「—」，
            不会按成本价伪装成 0 盈亏。
          </div>
        </>
      )}
    </>
  );
}
