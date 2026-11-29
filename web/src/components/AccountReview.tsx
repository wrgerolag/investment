import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { request } from "../lib/api";
import { dateToday, fmtMoney } from "../lib/format";
import { InlineError } from "./AsyncBlock";

type Day = {
  day: string; benchmark_ready: boolean; lock_status: string | null; valuation_status: string | null;
  reconciled: boolean; archive: string; fills: string; issues: string[]; reopens: number; late_records: number;
  cash_diff: number | null; closed: boolean; complete: boolean;
  notes: { state: string; note: string; created_at: string }[];
  historical_review_ready?: boolean;
  historical_review?: { reason: string; reviewed_at: string } | null;
};

type Review = {
  window: { start_date: string; end_date: string; strategy_version: string } | null;
  days: Day[];
};

export function AccountReview({ alias, showForward = true }: { alias: string; showForward?: boolean }) {
  const cache = useQueryClient();
  const [start, setStart] = useState(dateToday);
  const [selected, setSelected] = useState("");
  const [note, setNote] = useState("");
  const [historicalReason, setHistoricalReason] = useState("");
  const [state, setState] = useState<"open" | "resolved">("open");
  const [snapshot, setSnapshot] = useState("");
  const [quotes, setQuotes] = useState("");
  const endpoint = (path: string) => `/api/account/${path}?alias=${encodeURIComponent(alias)}`;
  const review = useQuery({
    queryKey: ["forward-review", alias],
    queryFn: async () => (await request<Review>(endpoint("forward-review"))).data,
    enabled: showForward,
  });
  const write = useMutation({
    mutationFn: async ({ path, body, message }: { path: string; body: unknown; message: string }) => {
      if (path === "quote-snapshot" && typeof body === "string") {
        let parsed;
        try { parsed = JSON.parse(body); } catch { throw Error("盘中报价需要有效的 JSON 文件"); }
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw Error("请按证券代码提供盘中报价");
        body = Object.prototype.hasOwnProperty.call(parsed, "quotes") ? parsed : { quotes: parsed };
      }
      await request(endpoint(path), { method: "POST", body: JSON.stringify(body) });
      return message;
    },
    onSuccess: (_, { path }) => {
      if (path === "broker-snapshot") setSnapshot("");
      if (path === "quote-snapshot") setQuotes("");
      if (path.endsWith("/note")) setNote("");
      if (path.endsWith("/history")) setHistoricalReason("");
      void cache.invalidateQueries({ queryKey: ["forward-review", alias] });
      void cache.invalidateQueries({ queryKey: ["plan-execution"] });
      void cache.invalidateQueries({ queryKey: ["investment-book"] });
      void cache.invalidateQueries({ queryKey: ["closing-report"] });
    },
  });
  const current = review.data?.window;
  const days = review.data?.days ?? [];
  const selectedDay = days.find((day) => day.day === selected);
  return <>
    <section className="card ledger-tool" id="broker-review">
      <h2>券商盘中与日终快照</h2>
      <p>上传带时区的资金、可卖份额及委托 JSON。可用资金和可卖份额取券商扣除委托占用后的数值。日终验收需要全量快照。</p>
      <details><summary>票据编号与日终确认字段</summary>
        <p>从日报复制票据编号。建仓委托填 <code>campaign_ticket_id</code>，普通买卖填 <code>execution_ticket_id</code>。交割流水使用 <code>plan_id</code>，并保留原券商委托号。</p>
        <p>日终可用 <code>skipped_tickets</code> 填写未挂单票据编号及原因。确认券商账户支持互斥委托时才填 <code>oco_supported: true</code>。</p>
        <p>用 <code>snapshot_kind</code> 区分 <code>full</code> 和 <code>incremental</code>。在途委托需补报撤销、失效或成交等最终状态。关联归档票据的委托须提供实际的 <code>role</code>、<code>operator</code>、<code>trigger</code>、<code>limit</code> 和数量。成组委托两腿填相同的券商互斥组。</p>
        <p>独立且未成交的手工委托补填 <code>independent_reason</code>。已核实为独立手工买入的成交可填写 <code>unrelated_campaign_reason</code>。</p>
      </details>
      <form onSubmit={(event) => {
        event.preventDefault();
        let body: unknown;
        try { body = JSON.parse(snapshot); } catch { body = snapshot; }
        write.mutate({ path: "broker-snapshot", body, message: "券商快照已保存" });
      }}>
        <label>券商快照文件 <input type="file" accept=".json,application/json"
          onChange={(event) => { const file = event.target.files?.[0]; if (file) void file.text().then(setSnapshot); }} /></label>
        <label>快照内容 <textarea rows={3} value={snapshot} onChange={(event) => setSnapshot(event.target.value)}
          placeholder='{"observed_at":"带时区的时间","source":"券商","available_cash":0,"sellable":{},"orders":[]}' /></label>
        <button className="btn primary" disabled={!snapshot.trim() || write.isPending}>保存券商快照</button>
      </form>
      {write.isError && write.variables?.path === "broker-snapshot" && <InlineError error={write.error} />}
      {write.data && write.variables?.path === "broker-snapshot" && <p role="status">{write.data}</p>}
    </section>
    <section className="card ledger-tool" id="quote-review">
      <h2>盘中报价</h2>
      <p>使用当前交易日的盘口。ETF 买入和止盈、调仓卖出还需提供盘中参考净值及申购赎回状态。所有时间须含时区。</p>
      <form onSubmit={(event) => {
        event.preventDefault();
        write.mutate({ path: "quote-snapshot", body: quotes, message: "盘中报价已保存" });
      }}>
        <label>盘中报价文件 <input type="file" accept=".json,application/json"
          onChange={(event) => { const file = event.target.files?.[0]; if (file) void file.text().then(setQuotes); }} /></label>
        <label>盘中报价内容 <textarea rows={3} value={quotes} onChange={(event) => setQuotes(event.target.value)}
          placeholder='{"510300":{"source":"行情商","quoted_at":"带时区的时间","bid":3.5,"ask":3.501,"halted":false}}' /></label>
        <button className="btn primary" disabled={!quotes.trim() || write.isPending}>保存盘中报价</button>
      </form>
      {write.isError && write.variables?.path === "quote-snapshot" && <InlineError error={write.error} />}
      {write.data && write.variables?.path === "quote-snapshot" && <p role="status">{write.data}</p>}
    </section>
    {showForward && <section className="card ledger-tool">
      <h2>四周并行对账</h2>
      {review.isError && <InlineError error={review.error} onRetry={() => void review.refetch()} />}
      {current && <>
        <p>{current.start_date} 至 {current.end_date} · 已验收 {days.filter((d) => d.complete).length}/{days.filter((d) => d.closed).length} 个已收盘交易日 · 冻结版本 {current.strategy_version.slice(0, 12)}</p>
        <div className="overflow-table">
          <table className="data-table">
            <thead><tr><th>交易日</th><th>决策行情</th><th>日终对账</th><th>计划归档</th><th>成交核对</th><th>差异</th></tr></thead>
            <tbody>{days.map((day) => <tr key={day.day}>
              <td>{day.day}</td><td>{day.benchmark_ready ? "到位" : "待到位"}</td>
              <td>{day.reconciled ? "已核对" : day.lock_status === "mismatch" ? "有差异" : "待核对"}
                {day.cash_diff != null && <div>现金差 {fmtMoney(day.cash_diff)}</div>}</td>
              <td>{({ frozen: "已归档", version_changed: "版本变更", missing: "待归档", reopened: "待历史复核", rechecked: "历史已复核" })[day.archive]}</td>
              <td>{({ verified: "已核对", no_orders: "无委托", review: "有差异", missing: "等待券商证据", pending: "待收盘" })[day.fills]}</td>
              <td><button type="button" className="btn secondary sm" onClick={() => {
                setSelected(day.day);
                setNote("");
                setHistoricalReason("");
              }}>
                {day.complete ? "已验收" : "查看"}{day.reopens > 0 ? ` · 重开 ${day.reopens}` : ""}
              </button></td>
            </tr>)}</tbody>
          </table>
        </div>
        {selectedDay && <div className="stack">
          <h3>{selectedDay.day} 核对记录</h3>
          {selectedDay.late_records > 0 && <p>重开后新增流水 {selectedDay.late_records} 笔。</p>}
          {selectedDay.issues.map((issue) => <p key={issue}>{issue}</p>)}
          {selectedDay.notes.map((entry, i) => <p key={i}>{entry.state === "resolved" ? "已处理" : "待处理"} · {entry.note}</p>)}
          {selectedDay.historical_review && <p>历史复核依据 · {selectedDay.historical_review.reason}</p>}
          {selectedDay.historical_review_ready && <form onSubmit={(event) => {
            event.preventDefault();
            write.mutate({ path: "forward-review/history", body: { start: current.start_date, day: selectedDay.day,
              reason: historicalReason }, message: "历史复核已保存" });
          }}>
            <label>历史复核依据 <input value={historicalReason} onChange={(event) => setHistoricalReason(event.target.value)} maxLength={500} /></label>
            <button className="btn primary" disabled={!historicalReason.trim() || write.isPending}>确认历史复核</button>
          </form>}
          {selectedDay.day <= dateToday() && <form onSubmit={(event) => {
            event.preventDefault();
            write.mutate({ path: "forward-review/note", body: { start: current.start_date, day: selected, state, note }, message: "核对记录已保存" });
          }}>
            <label>状态 <select value={state} onChange={(event) => setState(event.target.value as "open" | "resolved")}>
              <option value="open">待处理</option><option value="resolved">已处理</option>
            </select></label>
            <label>处理依据 <input value={note} onChange={(event) => setNote(event.target.value)} maxLength={500} /></label>
            <button className="btn primary" disabled={!note.trim() || write.isPending}>保存核对记录</button>
          </form>}
        </div>}
      </>}
      {(!current || current.end_date < dateToday()) && <form onSubmit={(event) => {
        event.preventDefault();
        write.mutate({ path: "forward-review", body: { start }, message: "试运行窗口已开启" });
      }}>
        <label>开始日 <input type="date" value={start} onChange={(event) => setStart(event.target.value)} required /></label>
        <button className="btn primary" disabled={write.isPending}>冻结当前策略并开启四周核对</button>
      </form>}
      {write.isError && write.variables?.path.startsWith("forward-review") && <InlineError error={write.error} />}
      {write.data && write.variables?.path.startsWith("forward-review") && <p role="status">{write.data}</p>}
    </section>}
  </>;
}
