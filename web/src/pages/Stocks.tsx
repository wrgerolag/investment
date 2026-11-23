import type { ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../lib/api";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock } from "../components/AsyncBlock";
import { DataTable, type Column } from "../components/DataTable";
import { Delta } from "../components/Delta";
import { fmtNum } from "../lib/format";
import type { StockScreeningRow, StockSummaryRow } from "../types/pages";

const MIN_SAMPLE_DAYS = 60;

/** 样本天数：少于 60 天算不出年化 / 夏普，用琥珀徽章显式写出依据，不只靠颜色。 */
function sampleDaysNode(days: number | null | undefined): ReactNode {
  if (typeof days !== "number") return <span className="text-3">—</span>;
  if (days < MIN_SAMPLE_DAYS) return <span className="badge amber xs">样本不足 {fmtNum(days, 0)} 天</span>;
  return <span className="tnum">{fmtNum(days, 0)} 天</span>;
}

export function Stocks() {
  const freshness = useFreshness();
  const query = useQuery({ queryKey: ["stocks"], queryFn: api.stocksList, staleTime: 5 * 60_000 });
  const summaries: StockSummaryRow[] = query.data?.summaries ?? [];
  const screening: StockScreeningRow[] = query.data?.screening ?? [];

  // 评分概览行不带 days，按 code 回连股票池行，把「样本是否够」的依据显式列出来。
  const summaryByCode = new Map<string, StockSummaryRow>(
    summaries.map((row) => [String(row.code ?? ""), row]),
  );

  const columns: Column<StockSummaryRow>[] = [
    { key: "code", header: "代码", width: 90, cell: (row) => <span className="mono">{String(row.code ?? "—")}</span> },
    { key: "name", header: "名称", cell: (row) => <span className="name-cell">{String(row.name ?? "—")}</span> },
    { key: "category", header: "类别", width: 120, cell: (row) => <span className="text-3">{String(row.category ?? "—")}</span> },
    { key: "last_price", header: "最新价", numeric: true, width: 100, cell: (row) => (typeof row.last_price === "number" ? <span className="tnum">{row.last_price.toFixed(2)}</span> : "—") },
    {
      key: "days",
      header: <span title="日线样本天数：少于 60 天算不出年化 / 夏普，指标显示「数据不足」">样本天数</span>,
      numeric: true,
      width: 104,
      cell: (row) => sampleDaysNode(row.days),
    },
    {
      key: "ret_1y",
      header: "近1年",
      numeric: true,
      width: 100,
      // 涨跌一律走 Delta：▲▼ 双编码 + 红涨绿跌 + tabular-nums，颜色不单独承担含义。
      cell: (row) => (row.ret_1y == null ? <span className="text-3">数据不足</span> : <Delta value={row.ret_1y} digits={1} />),
    },
    {
      key: "annual_return",
      header: "年化%",
      numeric: true,
      width: 100,
      cell: (row) => (row.annual_return == null ? <span className="text-3">数据不足</span> : <Delta value={row.annual_return} digits={1} />),
    },
    {
      key: "sharpe",
      header: "夏普",
      numeric: true,
      width: 80,
      cell: (row) => (row.sharpe == null ? <span className="text-3">数据不足</span> : <span className="tnum">{fmtNum(row.sharpe, 2)}</span>),
    },
    {
      key: "max_drawdown",
      header: "最大回撤",
      numeric: true,
      width: 110,
      // fund_metrics 的 max_drawdown 是正数；转负再交给 Delta，得到 ▼ + 绿色（双编码），
      // 此前是 "-" + 绿色、却没有 ▼，违反「涨跌必带 ▲▼」硬约束。
      cell: (row) =>
        row.max_drawdown == null ? <span className="text-3">数据不足</span> : <Delta value={-Math.abs(row.max_drawdown)} digits={1} />,
    },
    {
      key: "actions",
      header: "查看",
      width: 90,
      cell: (row) => (
        // 全局 CSS 已补 .link；react-router 的 Link 是原生 <a>，键盘可达。
        <Link className="link" to={`/market?code=${encodeURIComponent(String(row.code ?? ""))}`}>
          看行情
        </Link>
      ),
    },
  ];

  const screenColumns: Column<StockScreeningRow>[] = [
    { key: "code", header: "代码", width: 90, cell: (row) => <span className="mono">{String(row.code ?? "—")}</span> },
    { key: "name", header: "名称", cell: (row) => <span className="name-cell">{String(row.name ?? "—")}</span> },
    {
      key: "score",
      header: "评分",
      numeric: true,
      width: 90,
      cell: (row) => (row.score == null ? <span className="text-3">—</span> : <span className="tnum">{fmtNum(row.score, 1)}</span>),
    },
    {
      key: "passed",
      header: "是否入选",
      width: 110,
      cell: (row) =>
        row.passed ? (
          <span className="badge green xs">已入选</span>
        ) : (
          <span className="badge outline xs">未入选</span>
        ),
    },
    {
      key: "ret_1y",
      header: "近1年",
      numeric: true,
      width: 100,
      // 评分概览行也返回 ret_1y，涨跌用 Delta（▲▼ 双编码）。
      cell: (row) => (row.ret_1y == null ? <span className="text-3">—</span> : <Delta value={row.ret_1y} digits={1} />),
    },
    {
      key: "annual_return",
      header: "年化",
      numeric: true,
      width: 92,
      cell: (row) => (row.annual_return == null ? <span className="text-3">—</span> : <Delta value={row.annual_return} digits={1} />),
    },
    {
      key: "sharpe",
      header: "夏普",
      numeric: true,
      width: 80,
      cell: (row) => (row.sharpe == null ? <span className="text-3">—</span> : <span className="tnum">{fmtNum(row.sharpe, 2)}</span>),
    },
    {
      key: "max_drawdown",
      header: "最大回撤",
      numeric: true,
      width: 104,
      // 评分概览的 max_drawdown 是负数（选股筛选器口径），统一转负再交给 Delta。
      cell: (row) =>
        row.max_drawdown == null ? <span className="text-3">—</span> : <Delta value={-Math.abs(row.max_drawdown)} digits={1} />,
    },
    {
      key: "days",
      header: <span title="日线样本天数（回连股票池行）：少于 60 天标「样本不足」">样本天数</span>,
      numeric: true,
      width: 104,
      cell: (row) => sampleDaysNode(summaryByCode.get(String(row.code ?? ""))?.days),
    },
    {
      key: "reasons",
      header: "依据 / 未入选原因",
      cell: (row) => {
        // 完整列出 reasons：非候选行明确写「未进入候选（不满足趋势一致性或样本不足）」，
        // 把样本不足的判断依据显式写出来，不靠颜色暗示。
        const reasons = (row.reasons ?? []).map((reason) => String(reason));
        if (reasons.length === 0) return <span className="text-3">—</span>;
        const full = reasons.join("；");
        return <span className="text-3" title={full}>{full}</span>;
      },
    },
  ];

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">股票池</h1>
          <p className="page-desc">自选股票池与评分概览 · 评分复用「选股」页的筛选器（只筛股票、不联网精算）</p>
        </div>
        <div className="page-actions">
          <button type="button" className="btn secondary" onClick={() => void query.refetch()} disabled={query.isFetching}>
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void query.refetch()} refreshing={query.isFetching} />

      <section className="card">
        <div className="card-head">
          <div>
            <h2 className="card-title">股票池</h2>
            <div className="card-sub">
              共 {summaries.length} 只 · 指标用日线收盘价（已按资产类型复权）计算；「样本天数」给出依据，少于 60 天标「样本不足」，指标为空显示「数据不足」
            </div>
          </div>
        </div>
        <div className="card-body">
          <AsyncBlock
            isLoading={query.isLoading}
            isError={query.isError}
            error={query.error}
            isEmpty={summaries.length === 0}
            empty="自选池里还没有股票。用命令行 afc add-stock 代码1 代码2 加入（写入 config.yaml 并登记），再 afc sync 抓行情、afc universe 刷新收益快照即可看到。"
            skeletonRows={6}
            onRetry={() => void query.refetch()}
          >
            <DataTable
              rows={summaries}
              columns={columns}
              rowKey={(row) => String(row.code ?? row.name ?? "")}
              hint="「样本天数」列给出日线样本依据：少于 60 天标「样本不足」，年化 / 夏普 / 回撤为空是「没算」而不是 0 或表现差；近1年涨跌幅带 ▲▼，颜色仅作辅助"
            />
          </AsyncBlock>
        </div>
      </section>

      <section className="card">
        <div className="card-head">
          <div>
            <h2 className="card-title">评分概览</h2>
            <div className="card-sub">
              与「选股」页同一套筛选逻辑；未进入候选的股票会显式标「未入选」并写明原因，而不是假装通过
            </div>
          </div>
        </div>
        <div className="card-body">
          <AsyncBlock
            isLoading={query.isLoading}
            isError={query.isError}
            error={query.error}
            isEmpty={screening.length === 0}
            empty="自选池里还没有股票，或都未进入候选。"
            skeletonRows={5}
            onRetry={() => void query.refetch()}
          >
            <DataTable
              rows={screening}
              columns={screenColumns}
              rowKey={(row, index) => `${String(row.code ?? row.name ?? "")}-${index}`}
              hint="样本依据见「样本天数」列；未入选 / 样本不足的原因完整写在「依据」列，不只靠颜色。筛选结论不是推荐；评分只说明「在同一口径下排在哪里」"
            />
          </AsyncBlock>
        </div>
      </section>

      <div className="hint-line" style={{ marginTop: 10 }}>
        完整筛选与评分在「选股」页（含风险指标精算、反追涨、再平衡预算）。本页只展示你自选池里股票的最新指标与入选状态。
      </div>
    </>
  );
}
