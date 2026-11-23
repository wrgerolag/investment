import { useQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
import type { ScoreFactor } from "../types/pages";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { KpiCard } from "../components/KpiCard";
import { Badge } from "../components/Badge";
import { DataTable, type Column } from "../components/DataTable";
import { AsyncBlock, InlineError, KpiSkeleton } from "../components/AsyncBlock";
import { TrendChart } from "../components/TrendChart";
import { fmtDate, fmtNum } from "../lib/format";
import { plainText } from "../lib/text";

function adviceTone(advice: string | null): "up" | "down" | "warn" | "neutral" {
  if (!advice) return "neutral";
  if (advice.includes("进攻")) return "up";
  if (advice.includes("防守")) return "down";
  return "warn";
}

export function Score() {
  const freshness = useFreshness();
  const query = useQuery({ queryKey: ["score-detail"], queryFn: api.scoreDetail, staleTime: 5 * 60_000 });
  const data = query.data;
  const latest = data?.latest ?? null;
  const history = data?.history ?? [];
  const attack = data?.thresholds?.attack ?? 70;
  const defend = data?.thresholds?.defend ?? 40;
  // 019：诚实标注——被排除因子的权重加总是「权重空缺」，不能只靠置灰暗示。
  const excluded = latest?.factors.filter((factor) => factor.excluded) ?? [];
  const missingWeight = excluded.reduce((sum, factor) => sum + (factor.weight ?? 0), 0);
  const hasWeight = excluded.some((factor) => factor.weight != null);

  const columns: Column<ScoreFactor>[] = [
    {
      key: "name",
      header: "因子",
      cell: (row) =>
        row.excluded ? (
          <span className="name-cell">
            {row.name}
            <Badge tone="outline" title="样本不足，未计入总分">未计入总分</Badge>
          </span>
        ) : (
          <span className="name-cell">{row.name}</span>
        ),
    },
    { key: "score", header: "得分", numeric: true, width: 90, cell: (row) => fmtNum(row.score, 1) },
    {
      key: "weight",
      header: "权重",
      numeric: true,
      width: 90,
      cell: (row) => (row.weight != null ? `${(row.weight * 100).toFixed(0)}%` : "—"),
    },
    { key: "note", header: "依据", wrap: true, cell: (row) => <span className="text-3">{row.note ?? "—"}</span> },
  ];

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">市场温度</h1>
          <p className="page-desc">五因子加权评分 · 回答「仓位该多重」，不回答「买哪只」</p>
        </div>
        <div className="page-actions">
          <button type="button" className="btn secondary" onClick={() => void query.refetch()} disabled={query.isFetching}>
            {query.isFetching ? <span className="spinner" aria-hidden="true" /> : null}
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void query.refetch()} refreshing={query.isFetching} />

      {query.isError && (
        <div style={{ marginBottom: 10 }}>
          <InlineError error={query.error} onRetry={() => void query.refetch()} label="市场温度" />
        </div>
      )}
      {query.isLoading ? (
        <KpiSkeleton count={4} />
      ) : (
      <div className="kpi-row">
        <KpiCard
          label="综合评分 · 五因子加权"
          value={latest?.total_score != null ? `${latest.total_score.toFixed(1)} / 100` : "— / 100"}
          sub={latest ? fmtDate(latest.trade_date) : "尚未生成评分"}
        />
        <KpiCard
          label="仓位建议"
          value={latest?.position_advice ?? "—"}
          sub={`进攻 > ${attack} · 防守 < ${defend} · 均衡 ${defend}–${attack}`}
          subTone={adviceTone(latest?.position_advice ?? null)}
        />
        <KpiCard
          label="因子数"
          value={latest ? `${latest.factors.length} 个` : "—"}
          sub="趋势 / 量能 / 估值 / 资金 / 情绪"
        />
        <KpiCard
          label="历史样本"
          value={history.length > 0 ? `${history.length} 天` : "—"}
          sub={history.length > 0 ? `${fmtDate(history[0].trade_date)} 起` : "尚无历史"}
        />
      </div>
      )}

      <div className="grid-main">
        <div className="col">
          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">评分拆解</h2>
                <div className="card-sub">
                  每个因子的得分、权重与依据（同一口径复算可验证） · 权重空缺合计{" "}
                  <b className="tnum">{hasWeight ? `${(missingWeight * 100).toFixed(0)}%` : "—（后端未提供权重）"}</b>
                  {excluded.length > 0 ? ` · ${excluded.length} 个因子未计入总分` : ""}
                </div>
              </div>
            </div>
            <div className="card-body">
              <AsyncBlock
                isLoading={query.isLoading}
                isError={query.isError}
                error={query.error}
                isEmpty={!latest}
                empty="尚未生成市场温度。运行 afc score 生成后再看。"
                skeletonRows={5}
                onRetry={() => void query.refetch()}
              >
                {latest && (
                  <DataTable
                    rows={latest.factors}
                    columns={columns}
                    rowKey={(row) => row.name}
                    rowClassName={(row) => (row.excluded ? "row-muted" : undefined)}
                  />
                )}
              </AsyncBlock>
            </div>
          </section>

          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">温度趋势 · 近 60 个交易日</h2>
                <div className="card-sub">
                  均衡区间 {defend}–{attack} · 进攻 &gt;{attack} · 防守 &lt;{defend}
                </div>
              </div>
            </div>
            <div className="card-body">
              <AsyncBlock isLoading={query.isLoading} isError={query.isError} error={query.error} isEmpty={history.length === 0} skeletonHeight={200}>
                <TrendChart
                  thresholds={{ attack, defend }}
                  points={history.slice(-60).map((item) => ({
                    trade_date: item.trade_date,
                    total_score: item.total_score,
                    trend_score: item.trend_score ?? null,
                    volume_score: item.volume_score ?? null,
                    valuation_score: item.valuation_score ?? null,
                    capital_score: item.capital_score ?? null,
                    sentiment_score: item.sentiment_score ?? null,
                    position_advice: item.position_advice ?? null,
                  }))}
                />
              </AsyncBlock>
            </div>
          </section>
        </div>

        <div className="col">
          {latest && (latest.warnings.length > 0 || latest.detail) && (
            <section className="card">
              <div className="card-head">
                <h2 className="card-title">数据提示</h2>
                {latest.warnings.length > 0 && <Badge tone="amber">{latest.warnings.length} 条</Badge>}
              </div>
              <div className="card-body stack" style={{ gap: 8 }}>
                {latest.warnings.length === 0 ? (
                  <div className="hint-line">本次评分没有触发数据警告。</div>
                ) : (
                  <ul className="hint-line" style={{ margin: 0, paddingLeft: 16 }}>
                    {latest.warnings.map((warning) => (
                      <li key={warning}>{plainText(warning)}</li>
                    ))}
                  </ul>
                )}
                {latest.detail && Object.keys(latest.detail).length > 0 && (
                  <details>
                    <summary style={{ fontSize: 12, color: "var(--text-tertiary)", cursor: "pointer" }}>
                      查看评分明细（原始 JSON）
                    </summary>
                    <pre
                      className="mono"
                      style={{ fontSize: 11, maxHeight: 260, overflow: "auto", marginTop: 8, whiteSpace: "pre-wrap" }}
                    >
                      {JSON.stringify(latest.detail, null, 2)}
                    </pre>
                  </details>
                )}
              </div>
            </section>
          )}

          <section className="card">
            <div className="card-head">
              <h2 className="card-title">评分怎么读</h2>
            </div>
            <div className="card-body stack" style={{ gap: 8, fontSize: 13 }}>
              <div className="row-between">
                <span className="text-3">进攻区</span>
                <span className="tnum">&gt; {attack}</span>
              </div>
              <div className="row-between">
                <span className="text-3">均衡区</span>
                <span className="tnum">{defend} – {attack}</span>
              </div>
              <div className="row-between">
                <span className="text-3">防守区</span>
                <span className="tnum">&lt; {defend}</span>
              </div>
              <div className="divider" />
              <div className="hint-line">
                温度只回答「仓位该多重」，不预测涨跌；它也不是选股依据。买卖的具体参数在「交易计划」。
                量价配合、点位分位等是<b>代理指标</b>，不是交易所原始数据；缺数据的因子按中性 50 计入，
                「中性」表示没数据，不表示判断为中性。
              </div>
            </div>
          </section>
        </div>
      </div>
    </>
  );
}
