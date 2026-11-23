import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
import type { SignalRow } from "../types/pages";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { DataTable, type Column } from "../components/DataTable";
import { AsyncBlock } from "../components/AsyncBlock";
import { Badge } from "../components/Badge";
import { fmtDate, fmtNum } from "../lib/format";

const SIGNAL_TONE: Record<string, "red" | "green" | "gray" | "blue"> = {
  buy: "red",
  add: "red",
  strong_buy: "red",
  sell: "green",
  reduce: "green",
  hold: "gray",
  watch: "gray",
  neutral: "gray",
  // 组合层再平衡：不是买卖方向，用蓝色与个股信号区分
  rebalance: "blue",
};

const SIGNAL_TEXT: Record<string, string> = {
  buy: "买入",
  add: "加仓",
  strong_buy: "买入",
  sell: "卖出",
  reduce: "减仓",
  hold: "持有",
  watch: "观察",
  neutral: "中性",
  rebalance: "再平衡",
};

/** 策略内部标识 → 中文（未知值原样显示，不猜）。 */
const STRATEGY_TEXT: Record<string, string> = {
  "dual-ma": "双均线",
  rebalance: "组合再平衡",
  "market-temperature": "市场温度",
  "trend-guard": "慢趋势",
  "inv-vol": "逆波动率",
  "dual-momentum": "双动量",
};

const DAYS = [5, 10, 30, 60, 90];

export function Signals() {
  const freshness = useFreshness();
  const [days, setDays] = useState(30);
  const query = useQuery({ queryKey: ["signals", days], queryFn: () => api.signals(days), staleTime: 60_000 });
  const rows = (query.data?.items ?? []) as SignalRow[];

  const columns: Column<SignalRow>[] = [
    { key: "trade_date", header: "日期", width: 100, cell: (row) => <span className="mono">{fmtDate(row.trade_date)}</span> },
    { key: "code", header: "代码", width: 90, cell: (row) => <span className="mono">{row.code}</span> },
    {
      key: "name",
      header: "名称",
      cell: (row) => (
        <span className="name-cell">{row.name ? String(row.name) : <span className="text-3" title="名称未登记">—</span>}</span>
      ),
    },
    {
      key: "signal_type",
      header: "信号",
      width: 90,
      cell: (row) => (
        <Badge tone={SIGNAL_TONE[String(row.signal_type)] ?? "gray"}>
          {SIGNAL_TEXT[String(row.signal_type)] ?? String(row.signal_type)}
        </Badge>
      ),
    },
    {
      key: "score",
      header: "评分",
      numeric: true,
      width: 80,
      sortable: true,
      sortValue: (row) => Number(row.score ?? NaN),
      cell: (row) => <span className="tnum">{fmtNum(Number(row.score ?? NaN), 2)}</span>,
    },
    { key: "reason", header: "依据", wrap: true, cell: (row) => <span title={String(row.reason ?? "")}>{String(row.reason ?? "—")}</span> },
    { key: "strategy", header: "策略", width: 100, cell: (row) => <span className="text-3">{STRATEGY_TEXT[String(row.strategy)] ?? String(row.strategy ?? "—")}</span> },
    {
      key: "ops",
      header: "操作",
      width: 100,
      cell: (row) => (
        <Link className="link-sm" to={`/plan?code=${encodeURIComponent(row.code)}`}>
          查看计划
        </Link>
      ),
    },
  ];

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">信号</h1>
          <p className="page-desc">每日买卖 / 调仓建议 · 每条都给出触发依据，不给出收益承诺</p>
        </div>
        <div className="page-actions">
          <div className="tabs" role="tablist" aria-label="回溯天数">
            {DAYS.map((option) => (
              <button
                key={option}
                type="button"
                role="tab"
                aria-selected={days === option}
                onClick={() => setDays(option)}
              >
                近 {option} 天
              </button>
            ))}
          </div>
          <button type="button" className="btn secondary" onClick={() => void query.refetch()} disabled={query.isFetching}>
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void query.refetch()} refreshing={query.isFetching} />

      <section className="card">
        <div className="card-head">
          <div>
            <h2 className="card-title">信号明细</h2>
            <div className="card-sub">
              {query.data ? `共 ${rows.length} 条 · 回溯 ${days} 天` : "读取中"}
            </div>
            <div className="card-sub" style={{ marginTop: 4 }}>
              基金信号自 2026-11-17 起改用累计净值；此前基金历史信号为旧口径，跨 11-17 比较时请留意。
            </div>
          </div>
        </div>
        <div className="card-body">
          <AsyncBlock
            isLoading={query.isLoading}
            isError={query.isError}
            error={query.error}
            isEmpty={rows.length === 0}
            empty="这段时间没有生成信号。信号由 afc signals 生成，先确认数据已同步。"
            skeletonRows={6}
            onRetry={() => void query.refetch()}
          >
            <DataTable
              rows={rows}
              columns={columns}
              rowKey={(row) => `${row.trade_date}-${row.code}-${String(row.strategy ?? "")}-${String(row.signal_type)}`}
            />
          </AsyncBlock>
        </div>
      </section>

      <div className="hint-line" style={{ marginTop: 10 }}>
        信号是策略规则的输出，不是预测。同一标的在不同策略下会给出不同信号，请对照「策略」列看口径。
        「查看计划」只是跳转到交易计划页查看条件单，<b>不会下单</b>；实际成交需自行在券商 App 执行后回来标记。
      </div>
    </>
  );
}
