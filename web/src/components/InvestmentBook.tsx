import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { request } from "../lib/api";
import { dateToday, fmtMoney } from "../lib/format";
import { InlineError } from "./AsyncBlock";

export type AssetBook = "etf" | "stock";
export const assets: Record<AssetBook, string> = { etf: "ETF", stock: "股票" };
export type BookInfo = {
  book: { account_alias: string; start_date: string; initial_cash: number } | null;
  campaign: { id: number; state: string; requested_day: string; budget: number;
    parameters: { tranches: number; reserve_cash: string } } | null;
  effective_start?: string;
  next_start?: { session: string; decision_day: string; reconciled: boolean };
  progress: { spent: number; reserved: number; remaining: number; filled: Record<string, number>; pending: Record<string, number>;
    targets?: Record<string, number>;
    differences: string[]; unpriced: string[]; observed_at: string | null;
    unresolved_fills: Record<string, string[]>;
    retired_targets: Record<string, string>;
    horizons: Record<string, { budget: number; spent: number; reserved: number; remaining: number }> } | null;
};
const horizons = { short: "短线", medium: "中线", long: "长线" };
type Horizon = keyof typeof horizons;
type OpeningHolding = { code: string; shares: number; total_cost: string; opened_on: string };

export function useInvestmentBook(asset: AssetBook | null) {
  return useQuery({
    queryKey: ["investment-book", asset],
    queryFn: async () => (await request<BookInfo>(`/api/investment/${asset}`)).data,
    enabled: asset != null,
    refetchInterval: 30_000,
  });
}

export function InvestmentBook({ asset, onBookOpened }: { asset: AssetBook; onBookOpened?: () => void }) {
  const selected = useInvestmentBook(asset);
  const cache = useQueryClient();
  const [start, setStart] = useState(dateToday);
  const [budget, setBudget] = useState("");
  const [reserve, setReserve] = useState("0");
  const [weight, setWeight] = useState("100");
  const [index, setIndex] = useState("100");
  const [tranches, setTranches] = useState("1");
  const [codes, setCodes] = useState("");
  const [cycles, setCycles] = useState<Record<string, string>>({ short: "", medium: asset === "stock" ? "100" : "", long: "" });
  const [reason, setReason] = useState("");
  const [mergeCount, setMergeCount] = useState("");
  const [mergeReason, setMergeReason] = useState("");
  const [reviewCode, setReviewCode] = useState("");
  const [reviewReason, setReviewReason] = useState("");
  const action = useMutation({
    mutationFn: async ({ path, body }: { path: string; body: unknown }) =>
      request(`/api/investment/${asset}/${path}`, { method: "POST", body: JSON.stringify(body) }),
    onSuccess: () => {
      for (const key of ["investment-book", "ledger-aliases", "account", "closing-report", "daily-readiness"]) {
        void cache.invalidateQueries({ queryKey: [key] });
      }
    },
  });
  const info = selected.data;
  const campaign = info?.campaign;
  const progress = info?.progress;
  const batchCount = campaign?.parameters.tranches ?? 1;
  const proposedCount = mergeCount ? Number(mergeCount) : batchCount - 1;
  const openTargets = Object.entries(progress?.targets ?? {})
    .filter(([code, shares]) => (progress?.filled[code] ?? 0) < shares);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    action.mutate({ path: "campaign", body: {
      requested_day: start, budget, reserve_cash: reserve, max_weight: Number(weight) / 100,
      max_index_weight: Number(index) / 100, tranches: Number(tranches),
      stock_codes: codes.split(/[\s,，]+/).filter(Boolean),
      stock_weights: Object.fromEntries(Object.entries(cycles).filter(([, p]) => Number(p) > 0).map(([k, p]) => [k, Number(p) / 100])),
    } });
  };
  return <section className="card investment-book" aria-label={`${assets[asset]}建仓`}>
    <div className="card-head"><h2 className="card-title">{info?.book ? `${assets[asset]}建仓` : `启用${assets[asset]}账本`}</h2>
      <Link className="btn secondary" to={`/reports?asset=${asset}`}>查看{assets[asset]}日报</Link>
    </div>
    {selected.isError && <InlineError error={selected.error} onRetry={() => void selected.refetch()} />}
    {action.isError && <InlineError error={action.error} />}
    {info && !info.book && <OpeningPositions key={`${asset}-new`} asset={asset} onBookOpened={onBookOpened} />}
    {info?.book && <details><summary>补录期初持仓</summary>
      <OpeningPositions key={`${asset}-existing`} asset={asset} book={info.book} />
    </details>}
    {info?.next_start && campaign?.state !== "completed" && <p>最近候选执行日 {info.next_start.session} · 决策日 {info.next_start.decision_day}
      {" · "}{info.next_start.reconciled ? "已对账，等待策略与券商复核" : "待完成该决策日的日终对账"}</p>}
    {campaign && progress && <>
      <p>最早建仓日 {campaign.requested_day} · 有效建仓日 {info?.effective_start ?? "待日历确认"} · {
        campaign.state === "open" ? !info?.effective_start || info.effective_start > dateToday() ? "待开始"
          : Object.values(progress.filled).some((qty) => qty > 0) ? "建仓中" : "等待条件与成交"
          : campaign.state === "completed" ? "日常管理" : "已取消"}</p>
      <dl className="readiness-grid">
        <div><dt>建仓预算</dt><dd>{fmtMoney(campaign.budget)}</dd></div>
        <div><dt>已成交及费用</dt><dd>{fmtMoney(progress.spent)}</dd></div>
        <div><dt>在途占用</dt><dd>{fmtMoney(progress.reserved)}</dd></div>
        <div><dt>剩余建仓额度</dt><dd>{fmtMoney(progress.remaining)}</dd></div>
      </dl>
      {Object.entries(progress.targets ?? {}).map(([code, qty]) => <p key={code}>{code} · 目标 {qty}
        {" · "}累计成交 {progress.filled[code] ?? 0} · 待完成 {Math.max(0, qty - (progress.filled[code] ?? 0))}</p>)}
      {Object.entries(progress.pending).map(([code, qty]) => <p key={code}>{code} · 在途 {qty}</p>)}
      {Object.entries(progress.retired_targets).map(([code, why]) => <p key={code}>{code} · 原目标已复评 · {why}</p>)}
      {Object.entries(progress.unresolved_fills).map(([code, ids]) => <p key={code}>{code} · 待关联券商成交 {ids.join("、")}</p>)}
      {Object.entries(progress.horizons).map(([horizon, values]) => <p key={horizon}>
        {horizons[horizon as Horizon]} · 预算 {fmtMoney(values.budget)} · 已成交 {fmtMoney(values.spent)}
        {" · "}在途 {fmtMoney(values.reserved)} · 剩余 {fmtMoney(values.remaining)}</p>)}
      {(!progress.observed_at || progress.unpriced.length > 0 || progress.differences.length > 0) && <p>在途委托及成交需通过本账本的券商快照核实。</p>}
      {campaign.state === "open" && batchCount > 1 && <details><summary>合并建仓批次</summary>
        <p>当前 {batchCount} 批 · 首批额度 {fmtMoney((Number(campaign.budget) - Number(campaign.parameters.reserve_cash)) / batchCount)}。
          日报提示首批不足最低申报数量时，可以减少批次，总预算和已归档票据继续有效。</p>
        <label>合并后批次数 <input type="number" min="1" max={batchCount - 1} value={mergeCount || proposedCount}
          onChange={(e) => setMergeCount(e.target.value)} /></label>
        <label>合并原因 <input value={mergeReason} onChange={(e) => setMergeReason(e.target.value)} maxLength={500} /></label>
        <button type="button" className="btn secondary"
          disabled={!mergeReason.trim() || !Number.isInteger(proposedCount) || proposedCount < 1 || proposedCount >= batchCount || action.isPending}
          onClick={() => action.mutate({ path: "campaign/merge-tranches", body: {
            campaign_id: campaign.id, expected_tranches: batchCount, tranches: proposedCount, reason: mergeReason,
          } })}>确认合并批次</button>
      </details>}
      {campaign.state === "open" && openTargets.length > 0 && <details><summary>复评未成交目标</summary>
        <p>原标的持续失去入场资格时，可保留已成交持仓并重新评估未成交部分。已有委托须先在券商确认终止和成交数量。</p>
        <label>原标的 <select value={reviewCode} onChange={(e) => setReviewCode(e.target.value)}>
          <option value="">选择未完成目标</option>
          {openTargets.map(([code]) => <option key={code} value={code}>{code}</option>)}
        </select></label>
        <label>复评原因 <input value={reviewReason} onChange={(e) => setReviewReason(e.target.value)} maxLength={500} /></label>
        <button type="button" className="btn secondary"
          disabled={!openTargets.some(([code]) => code === reviewCode) || !reviewReason.trim() || action.isPending}
          onClick={() => action.mutate({ path: "campaign/review-target", body: {
            campaign_id: campaign.id, code: reviewCode, reason: reviewReason,
          } })}>确认复评</button>
      </details>}
      {campaign.state === "open" && <details><summary>结束建仓</summary>
        <label>结束原因 <input value={reason} onChange={(e) => setReason(e.target.value)} maxLength={500} /></label>
        {(["completed", "cancelled"] as const).map((outcome) => (
          <button key={outcome} type="button" className="btn secondary" disabled={!reason.trim() || action.isPending}
            onClick={() => action.mutate({ path: "campaign/finish", body: { campaign_id: campaign.id, outcome, reason } })}>
            {outcome === "completed" ? "转入日常管理" : "取消建仓"}</button>
        ))}
      </details>}
    </>}
    {info?.book && campaign?.state !== "open" && <form className="investment-fields" onSubmit={submit}>
      <label>最早建仓日 <input type="date" min={dateToday()} value={start} onChange={(e) => setStart(e.target.value)} required /></label>
      <label>建仓预算 <input type="number" min=".01" step=".01" value={budget} onChange={(e) => setBudget(e.target.value)} required /></label>
      <label>保留现金 <input type="number" min="0" step=".01" value={reserve} onChange={(e) => setReserve(e.target.value)} required /></label>
      <label>单只上限（%） <input type="number" min=".01" max="100" step=".01" value={weight} onChange={(e) => setWeight(e.target.value)} required /></label>
      {asset === "etf" && <label>同指数上限（%） <input type="number" min=".01" max="100" step=".01" value={index} onChange={(e) => setIndex(e.target.value)} required /></label>}
      <label>分批数 <input type="number" min="1" max="12" value={tranches} onChange={(e) => setTranches(e.target.value)} required /></label>
      {asset === "stock" && <>
        <label className="form-wide">候选股 <input value={codes} onChange={(e) => setCodes(e.target.value)} placeholder="留空使用自选股" /></label>
        {Object.entries(horizons).map(([key, label]) => <label key={key}>{label}预算比例（%）
          <input type="number" min="0" max="100" step=".01" value={cycles[key]} onChange={(e) => setCycles({ ...cycles, [key]: e.target.value })} /></label>)}
      </>}
      <button className="btn primary" disabled={action.isPending}>保存{assets[asset]}建仓计划</button>
    </form>}
  </section>;
}

function OpeningPositions({ asset, book, onBookOpened }: { asset: AssetBook; book?: NonNullable<BookInfo["book"]>; onBookOpened?: () => void }) {
  const cache = useQueryClient();
  const [day, setDay] = useState(book?.start_date ?? dateToday());
  const [cash, setCash] = useState(book ? String(book.initial_cash) : "");
  const [draft, setDraft] = useState("");
  const formKey = JSON.stringify([day, cash, draft]);
  const needsPreview = Boolean(draft.trim()) || Boolean(book);
  const save = useMutation({
    mutationFn: async (preview: boolean) => {
      const holdings = draft.trim().split(/\r?\n/).filter((line) => line.trim()).map((line, index) => {
        const [code, shares, total_cost, opened_on, ...extra] = line.split(/[,，]/).map((value) => value.trim());
        if (!/^\d{6}$/.test(code) || !/^\d+$/.test(shares ?? "") || !total_cost || !opened_on || extra.length) {
          throw Error(`第 ${index + 1} 行请填写代码、数量、总成本及原建仓日`);
        }
        return { code, shares: Number(shares), total_cost, opened_on };
      });
      const path = book ? "opening-holdings" : "book";
      const result = await request<{ holdings?: OpeningHolding[] }>(`/api/investment/${asset}/${path}`, {
        method: "POST", body: JSON.stringify(book ? { holdings, preview } : { day, cash, holdings, preview }),
      });
      return { holdings: result.data.holdings ?? holdings, preview, formKey };
    },
    onSuccess: ({ preview }) => {
      if (preview) return;
      setDraft("");
      for (const key of ["investment-book", "ledger-aliases", "account", "closing-report", "daily-readiness"]) {
        void cache.invalidateQueries({ queryKey: [key] });
      }
      if (!book) onBookOpened?.();
    },
  });
  const preview = save.data?.preview && save.data.formKey === formKey ? save.data.holdings : undefined;
  return <form className="investment-fields" onSubmit={(event) => {
    event.preventDefault();
    save.mutate(needsPreview && !preview);
  }}>
    {!book && <>
      <label>账本启用日 <input type="date" max={dateToday()} value={day} onChange={(e) => setDay(e.target.value)} required /></label>
      <label>期初现金 <input type="number" min="0" step=".01" value={cash} onChange={(e) => setCash(e.target.value)} required /></label>
    </>}
    <label className="form-wide">{book ? "待补录持仓" : "已有持仓（可选）"}
      <small>每行填写代码、数量、总成本和原建仓日。持仓总成本用于计算盈亏，期初现金按实际余额填写。</small>
      <textarea rows={3} value={draft} onChange={(e) => setDraft(e.target.value)}
        placeholder="代码,数量,总成本,YYYY-MM-DD" required={Boolean(book)} />
    </label>
    {preview && <ul className="form-wide opening-preview" aria-label="期初持仓预览">
      {preview.map((row) => <li key={row.code}>{row.code} · {row.shares} · 总成本 {fmtMoney(Number(row.total_cost))} · 建仓日 {row.opened_on}</li>)}
    </ul>}
    <button className="btn primary" disabled={save.isPending}>
      {needsPreview && !preview ? "预览期初持仓" : book ? "确认补录期初持仓" : `启用${assets[asset]}账本`}
    </button>
    {save.isError && <div className="form-wide"><InlineError error={save.error} /></div>}
    {book && save.data && !save.data.preview && <p role="status" className="form-wide">期初持仓已保存</p>}
  </form>;
}

export function SplitBrokerImport() {
  const cache = useQueryClient();
  const [source, setSource] = useState("");
  const [cash, setCash] = useState("");
  const [allocationReason, setAllocationReason] = useState("");
  const [confirmation, setConfirmation] = useState<string | null>(null);
  const key = JSON.stringify([source, cash, allocationReason.trim()]);
  const importer = useMutation({
    mutationFn: async (preview: boolean) => {
      const allocations = Object.fromEntries(cash.trim().split(/\r?\n/).filter((s) => s.trim()).map((line) => {
        const [id, etf, stock, ...extra] = line.split(",").map((v) => v.trim());
        if (!id || (!etf && !stock) || extra.length) throw Error("现金分配每行填写 流水号,ETF金额,股票金额");
        return [id, { etf: etf || "0", stock: stock || "0" }];
      }));
      const result = await request<Record<string, { new: number; inserted: number; changed: number; duplicate: number; cash_before: number; cash_after: number }>>(
        "/api/investment/split-import", { method: "POST", body: JSON.stringify({
          csv: source, allocations, preview, reason: allocationReason.trim() || null,
        }) });
      return { result: result.data, preview, key };
    },
    onSuccess: ({ preview, key }) => {
      setConfirmation(preview ? key : null);
      if (!preview) for (const k of ["account", "investment-book", "closing-report"]) void cache.invalidateQueries({ queryKey: [k] });
    },
  });
  return <details className="card split-broker"><summary>拆分混合交割单</summary>
    <p>按成交的资产类型分账。现金流水每行填流水号、ETF 金额、股票金额。两边的金额合计须等于原现金流水。</p>
    <label>交割单 CSV <input type="file" accept=".csv,text/csv" onChange={(e) => {
      const file = e.target.files?.[0]; if (file) void file.text().then(setSource);
    }} /></label>
    <label>交割单内容 <textarea aria-label="交割单内容" rows={4} value={source} onChange={(e) => setSource(e.target.value)} /></label>
    <label>现金分配 <textarea aria-label="现金分配" rows={3} value={cash} onChange={(e) => setCash(e.target.value)}
      placeholder="流水号,ETF金额,股票金额" /></label>
    <label>重新分配原因 <input value={allocationReason} onChange={(e) => setAllocationReason(e.target.value)}
      maxLength={500} placeholder="首次分账可留空" /></label>
    <button type="button" className="btn secondary" disabled={!source.trim() || importer.isPending} onClick={() => importer.mutate(true)}>预览分账</button>
    <button type="button" className="btn primary" disabled={confirmation !== key || importer.isPending} onClick={() => importer.mutate(false)}>确认分账</button>
    {importer.isError && <InlineError error={importer.error} />}
    {importer.data && Object.entries(importer.data.result).map(([kind, row]) =>
      <p key={kind}>{assets[kind as AssetBook]} · {importer.data.preview ? "预计新增 " + row.new : "已新增 " + row.inserted}
        {" · "}重新分配 {row.changed} · 重复 {row.duplicate} · 现金 {fmtMoney(row.cash_before)} → {fmtMoney(row.cash_after)}</p>)}
  </details>;
}
