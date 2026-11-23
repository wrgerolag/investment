import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../lib/api";
import type { JournalDay } from "../types/pages";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock } from "../components/AsyncBlock";
import { DataTable, type Column } from "../components/DataTable";
import { ObjectTable } from "../components/ObjectTable";
import { Badge } from "../components/Badge";
import { Delta, Money } from "../components/Delta";
import { AuditFindings, auditSummary } from "../components/evidence/AuditFindings";
import { fmtDate } from "../lib/format";

/**
 * 操作台账：逐日权益 / 回撤 / 成交。
 *
 * 这里**不放**收益率口径切换（ADR-5 的切换器只在「模拟仓」页）：
 * 本页展示的是 `sim_equity` 原始逐日权益，只有含分红口径一套；
 * 放一个切不动的控件等于假控件。单位净值口径需要「权益 − 累计分红」的
 * 重算序列，属于账户级指标，去 /sim 看。
 */
type View = "audit" | "flow" | "rejected";

/** JournalDay 的字段面未定型，取数一律做类型守卫，null 显示「—」而不是 0。 */
function dayNumber(row: JournalDay, key: string): number | null {
  const value = row[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function SimJournal() {
  const freshness = useFreshness();
  // 从账户详情页跳进来时带 ?account=...：直接选中该仓，而不是让人再找一遍。
  const [search, setSearch] = useSearchParams();
  const account = search.get("account") ?? "";
  const setAccount = (value: string) => {
    const next = new URLSearchParams(search);
    if (value) next.set("account", value);
    else next.delete("account");
    setSearch(next, { replace: true });
  };
  const journal = useQuery({ queryKey: ["sim", "journal", account], queryFn: () => api.simJournal({ account, days: 60 }), staleTime: 60_000 });
  const audit = useQuery({ queryKey: ["sim", "audit", 30], queryFn: () => api.audit(30), staleTime: 5 * 60_000 });

  const days = (journal.data?.days ?? []) as JournalDay[];
  const accountOptions = journal.data?.accounts ?? [];
  const selectedAccount = account || accountOptions[0]?.id || "";
  const selectedMeta = accountOptions.find((item) => item.id === selectedAccount) ?? null;
  const findings = audit.data?.findings ?? [];
  const high = findings.filter((item) => item.severity === "high");
  const [view, setView] = useState<View | null>(null);
  const activeView: View = view ?? (high.length > 0 ? "audit" : "flow");
  // 「明细」下钻：选中某天后在表下方展开当天成交 / 被拒流水（旧版是个跳回本页的死链）。
  const [detailDay, setDetailDay] = useState<string | null>(null);
  const detailRow = days.find((day) => String(day.trade_date) === detailDay) ?? null;

  const rejectedRows = useMemo(() => {
    const rows: Array<Record<string, unknown>> = [];
    for (const day of days) {
      for (const item of (day.skipped ?? []) as Array<Record<string, unknown>>) {
        rows.push({ trade_date: day.trade_date, ...item });
      }
    }
    return rows;
  }, [days]);

  const columns: Column<JournalDay>[] = [
    { key: "trade_date", header: "日期", width: 110, cell: (row) => <span className="mono">{fmtDate(row.trade_date)}</span> },
    { key: "regime", header: "市场状态", width: 110, cell: (row) => <span className="text-3">{String(row.regime_label ?? row.regime ?? "—")}</span> },
    // 金额统一走 Money（带 ¥），不再手写 ¥ + toLocaleString。
    { key: "equity", header: "权益", numeric: true, width: 110, cell: (row) => (
      <Money value={dayNumber(row, "equity")} digits={0} />
    ) },
    { key: "cash", header: "现金", numeric: true, width: 100, cell: (row) => (
      <Money value={dayNumber(row, "cash")} digits={0} />
    ) },
    // 后端 sim_equity.drawdown = equity/peak - 1（小数，通常 ≤ 0）；
    // Delta 默认 percent=false 自行 *100，负值是 ▼，带 ▲▼ 双编码。
    { key: "drawdown", header: "回撤(相对峰值)", numeric: true, width: 110, cell: (row) => (
      <Delta value={dayNumber(row, "drawdown")} />
    ) },
    { key: "trades", header: "成交", numeric: true, width: 70, cell: (row) => <span className="tnum">{(row.trades ?? []).length}</span> },
    { key: "skipped", header: "未成交", numeric: true, width: 80, cell: (row) => <span className="tnum">{(row.skipped ?? []).length}</span> },
    {
      key: "ops",
      header: "操作",
      width: 90,
      cell: (row) => {
        const count = (row.trades ?? []).length + (row.skipped ?? []).length;
        if (count === 0) return <span className="text-3">—</span>;
        const key = String(row.trade_date);
        const open = detailDay === key;
        return (
          <button
            type="button"
            className="btn ghost sm"
            aria-expanded={open}
            onClick={() => setDetailDay(open ? null : key)}
          >
            {open ? "收起" : "明细"}
          </button>
        );
      },
    },
  ];

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">操作台账</h1>
          <p className="page-desc">
            {selectedMeta ? `${selectedMeta.name ?? selectedMeta.id}（${selectedMeta.id}）· 策略 ${selectedMeta.strategy ?? "—"} · ` : ""}
            逐日核对：当天成交了什么、为什么没成交、意图与成交是否一致
          </p>
        </div>
        <div className="page-actions">
          <select
            className="select"
            value={selectedAccount}
            onChange={(event) => setAccount(event.target.value)}
            aria-label="选择账户"
          >
            {accountOptions.length === 0 && <option value="">默认账户</option>}
            {accountOptions.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name ?? item.id}
              </option>
            ))}
          </select>
          {selectedAccount && (
            <Link className="btn ghost" to={`/sim/account/${encodeURIComponent(selectedAccount)}`}>
              账户详情
            </Link>
          )}
          <button type="button" className="btn secondary" onClick={() => void journal.refetch()} disabled={journal.isFetching}>
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void journal.refetch()} refreshing={journal.isFetching} />

      <div className="hint-line" style={{ marginTop: 10 }}>
        本页权益 / 回撤为<b>含分红口径</b>（现金 + 持仓市值，场外基金分红已入账）；
        单位净值（剔除分红）口径是账户级指标，请在
        <Link to="/sim" className="link-sm">模拟仓</Link> 页头切换。
      </div>

      <div className="card">
        <div className="card-head">
          <div className="tabs" role="tablist" aria-label="台账视图">
            <button type="button" role="tab" aria-selected={activeView === "audit"} onClick={() => setView("audit")}>
              审计发现{findings.length > 0 ? `（${findings.length}）` : ""}
            </button>
            <button type="button" role="tab" aria-selected={activeView === "flow"} onClick={() => setView("flow")}>
              按日流水
            </button>
            <button type="button" role="tab" aria-selected={activeView === "rejected"} onClick={() => setView("rejected")}>
              按拒绝原因
            </button>
          </div>
        </div>
        <div className="card-body">
          {activeView === "audit" && (
            <AsyncBlock isLoading={audit.isLoading} isError={audit.isError} error={audit.error} isEmpty={false} skeletonRows={3}>
              <AuditFindings findings={findings} checked={audit.data?.checked} />
            </AsyncBlock>
          )}

          {activeView === "flow" && (
            <>
              {findings.length > 0 && high.length === 0 && (
                <div className="hint-line" style={{ marginBottom: 8 }}>
                  {auditSummary(findings)} · 被拒原因不计入矛盾。
                </div>
              )}
              <AsyncBlock
                isLoading={journal.isLoading}
                isError={journal.isError}
                error={journal.error}
                isEmpty={days.length === 0}
                empty="这个区间没有台账记录。运行 afc sim run 后才有逐日流水。"
                skeletonRows={6}
                onRetry={() => void journal.refetch()}
              >
                <DataTable rows={days} columns={columns} rowKey={(row) => String(row.trade_date)} />
              </AsyncBlock>
              {detailRow && (
                <div className="card" style={{ marginTop: 10, padding: "10px 12px" }}>
                  <div className="card-sub" style={{ fontWeight: 600, marginBottom: 6 }}>
                    {fmtDate(detailRow.trade_date)} · 成交 {(detailRow.trades ?? []).length} 笔 · 未成交 {(detailRow.skipped ?? []).length} 笔
                  </div>
                  {(detailRow.trades ?? []).length > 0 && (
                    <>
                      <div className="card-sub" style={{ margin: "6px 0" }}>成交明细</div>
                      <ObjectTable
                        rows={(detailRow.trades ?? []) as Array<Record<string, unknown>>}
                        columns={["trade_date", "code", "name", "side", "price", "shares", "amount", "total_fee", "reason"]}
                      />
                    </>
                  )}
                  {(detailRow.skipped ?? []).length > 0 && (
                    <>
                      <div className="card-sub" style={{ margin: "6px 0" }}>未成交（被拒原因，不计入审计矛盾）</div>
                      <ObjectTable
                        rows={(detailRow.skipped ?? []) as Array<Record<string, unknown>>}
                        columns={["code", "side", "reason", "shares", "amount"]}
                      />
                    </>
                  )}
                </div>
              )}
            </>
          )}

          {activeView === "rejected" && (
            <AsyncBlock
              isLoading={journal.isLoading}
              isError={journal.isError}
              error={journal.error}
              isEmpty={rejectedRows.length === 0}
              empty={
                days.length === 0
                  ? "这个区间没有模拟仓台账，也就没有被拒记录——先跑一次模拟仓推进。"
                  : "这个区间没有被拒绝的订单——台账里的每一笔计划都成交了。"
              }
              skeletonRows={4}
              onRetry={() => void journal.refetch()}
            >
              <ObjectTable
                rows={rejectedRows}
                columns={["trade_date", "code", "side", "reason", "shares", "amount"]}
              />
            </AsyncBlock>
          )}
        </div>
      </div>

      <div className="hint-line" style={{ marginTop: 10 }}>
        被拒原因（T+1 不可卖、不足一手、涨跌停、现金不足）<b>不计入审计矛盾</b>——那是执行不了，不是没执行。
        {audit.data?.excluded?.rejected ? ` 本区间已排除 ${audit.data.excluded.rejected} 条被拒记录。` : ""}
        {high.length > 0 && (
          <>
            {" "}
            <Badge tone="red">高危 {high.length}</Badge>
          </>
        )}
        <br />
        本页逐日权益 / 回撤只有「权益法 · 含分红入账」一套（total_return，分红已现金入账）；
        单位净值（剔除分红）是<b>账户级</b>指标，后端 metrics 已提供（有逐日分红记录时），请在
        <Link to="/sim" className="link-sm">模拟仓</Link> 页头切换——本逐日台账不重算、不伪造数值。
      </div>
    </>
  );
}
