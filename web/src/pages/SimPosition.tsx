import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { api } from "../lib/api";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock, InlineError } from "../components/AsyncBlock";
import { ObjectTable } from "../components/ObjectTable";
import { EmptyState } from "../components/States";
import { Delta, Money } from "../components/Delta";
import { ASSET_LABEL, fmtDate, fmtNum } from "../lib/format";

/** detail 字段面未定型：取数一律做类型守卫，缺失显示「—」，null 不显示成 0。 */
function numField(detail: Record<string, unknown>, key: string): number | null {
  const value = detail[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function textField(detail: Record<string, unknown>, key: string): string {
  const value = detail[key];
  return value == null || value === "" ? "—" : String(value);
}

/**
 * 「持仓与指标」右列：把后端 PositionDetail 的原始英文 key 翻成中文标签，
 * 并用它真实返回的字段做收益拆解。
 *
 * 后端 /api/sim/position 的 detail 是 dataclasses.asdict 风格的实例字段，
 * 只有 account_id / code / name / asset_type / shares / cost_price /
 * last_price / price_source / highest_price / open_date / trades / price_series。
 * 成本金额 / 市值 / 浮动盈亏是 PositionDetail 的 property（shares × 价），
 * 未随 detail 序列化，所以这里按后端同一公式从真实字段还原，并写明来源；
 * 账户权益、占比等 detail 里根本没有的口径一律不计算、不伪造。
 */
function PositionMetrics({ detail }: { detail: Record<string, unknown> }) {
  const shares = numField(detail, "shares");
  const costPrice = numField(detail, "cost_price");
  const lastPrice = numField(detail, "last_price");
  const highestPrice = numField(detail, "highest_price");
  const priceSource = String(detail.price_source ?? "");
  // L-11：cost_fallback 时后端把市值退化为成本价，浮动盈亏恒为 0 且不代表真实盈亏。
  // 此时必须不显示市值/浮动盈亏，而不是拿一个假的 0 充当盈亏。
  const hasMarketPrice = priceSource === "market" && lastPrice != null;
  const costAmount = shares != null && costPrice != null ? shares * costPrice : null;
  const marketValue = hasMarketPrice && shares != null && lastPrice != null ? shares * lastPrice : null;
  const unrealized = costAmount != null && marketValue != null ? marketValue - costAmount : null;
  const unrealizedPct = unrealized != null && costAmount ? unrealized / costAmount : null;
  const assetType = textField(detail, "asset_type");
  const openDate = typeof detail.open_date === "string" ? detail.open_date : null;
  const trades = Array.isArray(detail.trades) ? detail.trades : [];
  const priceSeries = Array.isArray(detail.price_series) ? detail.price_series : [];
  const priceSourceLabel =
    priceSource === "cost_fallback"
      ? "行情缺失，按成本价展示（不代表真实盈亏）"
      : priceSource === "market"
        ? "本地行情库最新收盘价"
        : "—";

  return (
    <>
      <dl className="kv-list">
        <dt>标的</dt>
        <dd>{textField(detail, "name")}（<span className="mono">{textField(detail, "code")}</span>）</dd>
        <dt>资产类型</dt>
        <dd>{ASSET_LABEL[assetType] ?? assetType}</dd>
        <dt>所属账户</dt>
        <dd className="mono">{textField(detail, "account_id")}</dd>
        <dt>持有份额</dt>
        <dd className="tnum">{shares != null ? fmtNum(shares, 2) : "—"}</dd>
        <dt>成本价</dt>
        <dd><Money value={costPrice} digits={3} /></dd>
        <dt>最新价</dt>
        <dd><Money value={lastPrice} digits={3} /></dd>
        <dt>持有期最高价</dt>
        <dd><Money value={highestPrice} digits={3} /></dd>
        <dt>建仓日</dt>
        <dd>{fmtDate(openDate)}</dd>
        <dt>价格来源</dt>
        <dd>{priceSourceLabel}</dd>
        <dt>成交记录</dt>
        <dd className="tnum">{trades.length} 笔</dd>
        <dt>价格序列</dt>
        <dd className="tnum">{priceSeries.length} 个交易日</dd>
      </dl>

      <div className="card-sub" style={{ marginTop: 12, marginBottom: 6 }}>收益拆解（按后端持仓字段还原）</div>
      <dl className="kv-list">
        <dt>成本金额</dt>
        <dd><Money value={costAmount} /></dd>
        <dt>持仓市值</dt>
        <dd>{marketValue != null ? <Money value={marketValue} /> : "—"}</dd>
        <dt>浮动盈亏</dt>
        <dd>{unrealized != null ? <Delta value={unrealized} kind="money" /> : "—"}</dd>
        <dt>浮动盈亏率</dt>
        <dd>{unrealizedPct != null ? <Delta value={unrealizedPct} /> : "—"}</dd>
      </dl>
      <div className="hint-line" style={{ marginTop: 10, lineHeight: 1.6 }}>
        成本金额 / 持仓市值 / 浮动盈亏按后端字段 <span className="mono">shares × cost_price</span>、{" "}
        <span className="mono">shares × last_price</span> 还原，公式与后端 PositionDetail 一致；
        行情缺失（<span className="mono">cost_fallback</span>）时不显示市值与浮动盈亏，避免把「按成本价」误当成真实盈亏。
        后端 detail 未返回账户权益或该标的占账户权益的比例，本页<b>不计算「占比」</b>，不伪造分母。
      </div>
    </>
  );
}

export function SimPosition() {
  const { code = "" } = useParams();
  const [search] = useSearchParams();
  const freshness = useFreshness();
  const account = search.get("account") ?? undefined;

  const query = useQuery({
    queryKey: ["sim", "position", code, account],
    queryFn: () => api.simPosition(code, account),
    enabled: Boolean(code),
    staleTime: 60_000,
  });
  const detail = (query.data?.detail ?? null) as Record<string, unknown> | null;
  const trades = (detail?.trades as Array<Record<string, unknown>>) ?? [];

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">标的详情 · {code}</h1>
          <p className="page-desc">该标的在模拟仓里的完整过程 · 每笔成交都能追到当日决策</p>
        </div>
        <div className="page-actions">
          <button type="button" className="btn secondary" onClick={() => void query.refetch()} disabled={query.isFetching}>
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void query.refetch()} refreshing={query.isFetching} />

      <div className="grid-main">
        <div className="col">
          <section className="card">
            <div className="card-head">
              <h2 className="card-title">成交过程</h2>
            </div>
            <div className="card-body">
              <AsyncBlock
                isLoading={query.isLoading}
                isError={query.isError}
                error={query.error}
                isEmpty={trades.length === 0}
                skeletonRows={5}
                empty="这个标的在所选账户里没有成交记录。"
                onRetry={() => void query.refetch()}
              >
                <ObjectTable rows={trades} />
              </AsyncBlock>
            </div>
          </section>
        </div>

        <div className="col">
          <section className="card">
            <div className="card-head">
              <h2 className="card-title">持仓与指标</h2>
            </div>
            <div className="card-body">
              {query.isLoading ? (
                <div className="skeleton" style={{ height: 140 }} />
              ) : query.isError ? (
                <InlineError error={query.error} label="持仓与指标" onRetry={() => void query.refetch()} />
              ) : detail ? (
                <PositionMetrics detail={detail} />
              ) : (
                <EmptyState
                  title="没有这份持仓"
                  desc="该标的在当前账户里没有持仓记录。换一个账户，或先到「操作台账」确认它是否曾被买入。"
                />
              )}
            </div>
          </section>
        </div>
      </div>

      <div className="hint-line" style={{ marginTop: 10, lineHeight: 1.6 }}>
        本页的浮动盈亏按<b>实际持仓成本与最新价</b>计算（场外基金用单位净值，分红已现金入账），
        是「这笔持仓赚了多少」，不是账户收益率；账户级的「含分红 / 单位净值」双口径在
        <Link to="/sim" className="link-sm">模拟仓</Link> 页头切换。
      </div>
    </>
  );
}
