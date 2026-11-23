import { useQuery } from "@tanstack/react-query";
import { api } from "../../lib/api";
import type { AdviceFollowPayload, AdviceOrderRow } from "../../types/pages";
import { AsyncBlock } from "../AsyncBlock";
import { DataTable, type Column } from "../DataTable";
import { Badge, type BadgeTone } from "../Badge";
import { Delta, Money } from "../Delta";
import { KpiCard } from "../KpiCard";
import { fmtDate, fmtNum } from "../../lib/format";

const STATUS_TONE: Record<string, BadgeTone> = {
  pending: "blue",
  filled: "green",
  closed: "gray",
  expired: "amber",
  cancelled: "outline",
};

const KIND_TONE: Record<string, BadgeTone> = {
  structural: "amber",
  statistical: "red",
  insufficient: "gray",
};

/** 缺失一律「—」：null 表示「算不出来」，显示 0 会被读成「胜率为零」。 */
function pct(value: number | null | undefined, digits = 2): string {
  return value == null ? "—" : `${fmtNum(value * 100, digits)}%`;
}

function ratio(value: number | null | undefined, digits = 2): string {
  return value == null ? "—" : fmtNum(value, digits);
}

function price(value: number | null | undefined): string {
  return value == null ? "—" : fmtNum(value, 4);
}

function orderColumns(labels: AdviceFollowPayload["labels"]): Column<AdviceOrderRow>[] {
  return [
    { key: "plan_date", header: "推荐日", width: 96, cell: (row) => <span className="tnum">{fmtDate(row.plan_date)}</span> },
    {
      key: "code",
      header: "标的",
      width: 190,
      cell: (row) => (
        <span>
          <span className="name-cell">{row.name || row.code}</span>
          <div className="text-3 mono" style={{ fontSize: 11 }}>
            {row.code} · {row.kind === "fund" ? "场外基金" : "股票/ETF"}
          </div>
        </span>
      ),
    },
    {
      key: "status",
      header: "状态",
      width: 130,
      cell: (row) => (
        <Badge tone={STATUS_TONE[row.status] ?? "gray"} title={row.status}>
          {labels.status[row.status] ?? row.status}
        </Badge>
      ),
    },
    {
      key: "outcome",
      header: "结局",
      width: 120,
      cell: (row) => (
        <span className="text-3">{row.outcome ? (labels.outcome[row.outcome] ?? row.outcome) : "—"}</span>
      ),
    },
    { key: "entry_trigger", header: "触发价", numeric: true, width: 90, cell: (row) => <span className="tnum">{price(row.entry_trigger)}</span> },
    { key: "stop_price", header: "止损价", numeric: true, width: 90, cell: (row) => <span className="tnum">{price(row.stop_price)}</span> },
    {
      key: "fill_date",
      header: "成交",
      width: 150,
      cell: (row) =>
        row.fill_date ? (
          <span>
            <span className="tnum">{fmtDate(row.fill_date)}</span>
            <div className="text-3 tnum" style={{ fontSize: 11 }}>
              @{price(row.fill_price)} · {fmtNum(row.filled_shares ?? 0, 2)} 份
            </div>
          </span>
        ) : (
          <span className="text-3">未成交</span>
        ),
    },
    {
      key: "realized_pct",
      header: "已实现",
      numeric: true,
      width: 100,
      cell: (row) => <Delta value={row.realized_pct ?? null} />,
    },
    {
      key: "reject_count",
      header: "拒单",
      numeric: true,
      width: 80,
      cell: (row) =>
        row.reject_count ? (
          <Badge tone="amber" title={row.last_reject_reason ?? ""}>
            {row.reject_count} 次
          </Badge>
        ) : (
          <span className="text-3">0</span>
        ),
    },
    { key: "expires_on", header: "有效期", width: 96, cell: (row) => <span className="tnum text-3">{fmtDate(row.expires_on ?? null)}</span> },
  ];
}

/**
 * E 账户「条件单跟单」：T-1 把推荐冻结成条件单，T 日按真实约束自动撮合。
 *
 * 与「账户绩效对比」口径不同——这里回答的是**推荐本身能不能用**：
 * 过期未触发单独成类（没成交就没有仓位，不是亏损），拒单是「执行不了」
 * 而不是「没执行」，短板由后端显式规则判定（结构性事实 vs 统计结论）。
 */
export function AdviceFollowCard() {
  const query = useQuery({
    queryKey: ["sim", "advice"],
    queryFn: () => api.simAdvice(),
    staleTime: 30_000,
  });

  const data = query.data;
  const diag = data?.diagnostics;
  const orders = data?.orders ?? [];
  const labels = data?.labels ?? { status: {}, outcome: {}, reject: {} };
  const enabled = data?.config?.enabled ?? false;
  const weaknesses = diag?.weaknesses ?? [];
  const positions = diag?.open_positions?.positions ?? [];
  const rejectEntries = Object.entries(diag?.rejects?.by_class ?? {}).sort((a, b) => b[1] - a[1]);

  return (
    <section className="card" style={{ marginTop: 12 }}>
      <div className="card-head">
        <div>
          <h2 className="card-title">条件单跟单 · E 账户</h2>
          <div className="card-sub">
            推荐生成当日把触发价 / 止损 / 止盈阶梯<b>冻结</b>成条件单，次一交易日起按 T+1、整手、涨跌停、现金等真实约束自动撮合。
            参数冻结后不再随推荐修订变化，因此「跳过几天再开」与「每天连续跑」结果一致。
          </div>
        </div>
        {data && (
          <Badge tone={enabled ? "green" : "gray"} title="simulation.advice_follow.enabled">
            {enabled ? (data.config.auto_adopt ? "自动采纳已开" : "自动采纳已关") : "未启用"}
          </Badge>
        )}
      </div>
      <div className="card-body">
        <AsyncBlock
          isLoading={query.isLoading}
          isError={query.isError}
          error={query.error}
          isEmpty={!!data && orders.length === 0}
          empty={
            enabled
              ? "还没有条件单被采纳。需要先生成交易计划推荐（trade_plan），再运行 afc sim run —— 采纳发生在每个交易日推进之前。"
              : "E 账户未启用（simulation.advice_follow.enabled=false），不装配、不采纳、不撮合。"
          }
          skeletonRows={4}
          onRetry={() => void query.refetch()}
        >
          {data && diag && (
            <>
              <div className="kpi-row">
                <KpiCard
                  label="采纳单据"
                  value={<span className="tnum">{diag.adopted}</span>}
                  sub={`在挂 ${diag.pending} · 持仓中 ${diag.open} · 已平仓 ${diag.closed} · 过期 ${diag.expired_not_filled}`}
                />
                <KpiCard
                  label="触发率"
                  value={<span className="tnum">{pct(diag.fill_rate, 1)}</span>}
                  sub="已成交 ÷（已成交 + 过期未触发）"
                />
                <KpiCard
                  label="胜率（已平仓）"
                  value={<span className="tnum">{pct(diag.win_rate, 1)}</span>}
                  sub={diag.closed === 0 ? "还没有已平仓样本" : `${diag.closed} 条已平仓`}
                  subTone={diag.closed === 0 ? "warn" : "neutral"}
                />
                <KpiCard
                  label="期望收益率"
                  value={<Delta value={diag.expectancy} />}
                  sub={`盈亏因子 ${ratio(diag.profit_factor)}`}
                />
                <KpiCard
                  label="已实现盈亏"
                  value={<Money value={diag.realized_amount} signed />}
                  sub={`毛盈亏 ${fmtNum(diag.gross_realized, 2)} − 费用 ${fmtNum(diag.fees_paid, 2)}`}
                  subTone={diag.gross_realized > 0 && diag.realized_amount < 0 ? "warn" : "neutral"}
                />
                <KpiCard
                  label="费用占比"
                  value={<span className="tnum">{pct(diag.fee_drag)}</span>}
                  sub={`换手 ${fmtNum(diag.turnover, 0)} 元`}
                />
              </div>

              {diag.sample_warning && (
                <div className="banner warn" style={{ marginTop: 10 }}>
                  <div className="banner-text">{diag.sample_warning}</div>
                </div>
              )}

              {weaknesses.length > 0 && (
                <>
                  <div className="card-sub" style={{ fontWeight: 600, marginTop: 14, marginBottom: 6 }}>
                    策略短板（{weaknesses.length} 条，后端按显式规则判定）
                  </div>
                  <div className="find-list">
                    {weaknesses.map((item) => (
                      <div
                        key={item.code}
                        className={`find-row ${item.kind === "statistical" ? "find-row--high" : "find-row--mid"}`}
                      >
                        <div className="find-head">
                          <Badge tone={KIND_TONE[item.kind] ?? "gray"}>
                            {diag.weakness_kinds[item.kind] ?? item.kind}
                          </Badge>
                          <span className="find-type">{item.label}</span>
                          <span className="badge gray xs" title="后端规则代码，便于对照日志">
                            {item.code}
                          </span>
                        </div>
                        <div className="find-body">{item.detail}</div>
                      </div>
                    ))}
                  </div>
                  <div className="hint-line" style={{ marginTop: 6 }}>
                    结构性事实是小样本也成立的机制问题；统计结论只在已平仓 ≥ 30 条时才输出，避免拿几笔样本宣称策略有效或无效。
                  </div>
                </>
              )}

              {rejectEntries.length > 0 && (
                <div className="hint-line" style={{ marginTop: 10 }}>
                  拒单 {diag.rejects.total} 次（<b>执行不了，不是没执行</b>）：
                  {rejectEntries
                    .map(([key, count]) => `${diag.rejects.labels[key] ?? key} ${count} 次`)
                    .join(" · ")}
                </div>
              )}

              {positions.length > 0 && (
                <>
                  <div className="card-sub" style={{ fontWeight: 600, marginTop: 14, marginBottom: 6 }}>
                    持仓中浮盈（{positions.length} 个标的，不与已平仓收益混算）
                  </div>
                  <dl className="kv-list">
                    {positions.map((pos) => (
                      <div key={pos.code} style={{ display: "contents" }}>
                        <dt>
                          {pos.name || pos.code} <span className="mono text-3">{pos.code}</span>
                        </dt>
                        <dd>
                          成本 {price(pos.cost_price)} · 最新 {price(pos.price)} ·{" "}
                          {pos.unrealized_pct == null ? (
                            <span className="text-3">浮盈 —（拿不到最新价）</span>
                          ) : (
                            <Delta value={pos.unrealized_pct} />
                          )}
                        </dd>
                      </div>
                    ))}
                  </dl>
                </>
              )}

              <div style={{ marginTop: 14 }}>
                <DataTable rows={orders} columns={orderColumns(labels)} rowKey={(row) => `${row.plan_id}-${row.code}`} />
              </div>

              <details className="chart-data" style={{ marginTop: 10 }}>
                <summary>逐单说明（触发 / 过期 / 拒单原因，参数在推荐当日冻结）</summary>
                <div className="stack" style={{ marginTop: 8 }}>
                  {orders.map((row) => (
                    <div key={`${row.plan_id}-${row.code}`} className="card" style={{ padding: "10px 12px" }}>
                      <div className="card-sub" style={{ fontWeight: 600, marginBottom: 6 }}>
                        {row.name || row.code} · <span className="mono">{row.code}</span> ·{" "}
                        {labels.status[row.status] ?? row.status}
                      </div>
                      <div className="hint-line">{row.notes || "（无）"}</div>
                      {row.last_reject_reason && (
                        <div className="hint-line" style={{ marginTop: 4 }}>
                          最近拒单（{row.reject_class_label || "未分类"}）：{row.last_reject_reason}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </details>

              <div className="hint-line" style={{ marginTop: 10 }}>
                {diag.notes.map((note) => `· ${note}`).join("　")}
              </div>
              <div className="hint-line" style={{ marginTop: 4 }}>
                账户 {data.account.name || data.account.id} · 水位 {fmtDate(data.account.last_settle_date ?? null)} ·
                权益 <Money value={data.account.equity ?? null} digits={0} /> · 总收益 <Delta value={data.account.total_return ?? null} />
                。本地模拟撮合，不向券商下单；历史模拟不代表未来收益。
              </div>
            </>
          )}
        </AsyncBlock>
      </div>
    </section>
  );
}