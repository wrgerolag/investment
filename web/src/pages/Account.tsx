import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { request } from "../lib/api";
import { dateToday, fmtMoney } from "../lib/format";
import { linePath } from "../lib/chart";
import { PlanEstimate, type EtfReport } from "../components/DailyReadiness";
import { AccountReview } from "../components/AccountReview";
import { InvestmentBook, SplitBrokerImport, type AssetBook, useInvestmentBook } from "../components/InvestmentBook";

import { WorkspaceIcon } from "../components/WorkspaceIcon";

const ledgerSections = { summary: "账户概况", build: "建仓计划", entries: "资金与流水", reconcile: "对账与快照" } as const;
type LedgerSection = keyof typeof ledgerSections;

type Position = { code: string; asset_type: string; shares: number; estimated_sellable: number };
type Event = { id: number; kind: string; event_date: string; cash_delta: number; note: string | null;
  trade_id: number | null; reversed: boolean; external_id: string | null };
type Point = { date: string; nav: number | null; benchmark: number | null };
type Summary = {
  opened_on: string | null; cash: number | null; positions: Position[]; events: Event[];
  trial?: { start: string; end: string; trading_days: number; reconciled_days: number };
  last_day: { trade_date: string; reconciled: boolean; differences: { broker_available_cash?: string | null } } | null;
  attribution?: { exposure: number; timing: number; selection: number; behavior: number; days: number };
  performance: { twr: number | null; xirr: number | null; benchmark_return: number | null; points: Point[] };
};

type ImportResult = { preview: boolean; inserted: number; duplicates: number; cash_before: number; cash_after: number };
type ReconcileResult = { day: string; reconciled: boolean; preview?: boolean; cash_difference: string;
  positions: { code: string; asset_type: string; local: string; broker: string }[]; missing_prices: string[]; detail?: string[] };
type OperationResult = string | ImportResult | ReconcileResult;

function LedgerResult({ result }: { result: OperationResult }) {
  if (typeof result === "string") return <p className="banner info" role="status">{result}</p>;
  if ("inserted" in result) {
    return (
      <section className="card ledger-result" role="status">
        <div className="card-head"><h2 className="card-title">{result.preview ? "导入预览" : "导入完成"}</h2></div>
        <dl className="readiness-grid">
          <div><dt>新增流水</dt><dd>{result.inserted} 笔</dd></div>
          <div><dt>重复流水</dt><dd>{result.duplicates} 笔</dd></div>
          <div><dt>导入前现金</dt><dd>{fmtMoney(result.cash_before)}</dd></div>
          <div><dt>导入后现金</dt><dd>{fmtMoney(result.cash_after)}</dd></div>
        </dl>
      </section>
    );
  }
  return (
    <section className="card ledger-result" role="status">
      <div className="card-head"><h2 className="card-title">{result.day} {result.preview ? "对账预检" : result.reconciled ? "对账相符" : "对账待核对"}</h2></div>
      <div className="card-body stack">
        <div>账本与券商现金差额 {fmtMoney(Number(result.cash_difference))}</div>
        {result.detail?.map((line) => <div key={line}>{line}</div>)}
        {result.positions.map((position) => (
          <div key={`${position.code}/${position.asset_type}`}>
            {position.code} · 账本 {position.local} 份 · 券商 {position.broker} 份
          </div>
        ))}
        {result.missing_prices.length > 0 && <div>缺少收盘行情：{result.missing_prices.join("、")}</div>}
      </div>
    </section>
  );
}

const TEMPLATE = "event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id\n";
const NAMED_TEMPLATE = TEMPLATE.trimEnd() + ",broker_time,broker_sequence\n";
const LABELS: Record<string, string> = {
  opening: "期初", withdraw: "出金", interest: "利息", adjust: "持仓调整", deposit: "入金", withdrawal: "出金", dividend: "分红", fee: "费用",
  buy: "买入", sell: "卖出", reversal: "冲销", opening_position: "期初持仓",
};
const POST = async <T,>(path: string, payload: unknown): Promise<T> =>
  (await request<T>(path, { method: "POST", body: JSON.stringify(payload) })).data;
const pct = (n: number | null | undefined) => n == null ? "—" : `${(n * 100).toFixed(2)}%`;

function AccountCurve({ points }: { points: Point[] }) {
  const values = points.flatMap(({ nav, benchmark }) => [nav, benchmark])
    .filter((value): value is number => value != null);
  const min = Math.min(1, ...values);
  const span = Math.max(0.001, Math.max(1, ...values) - min);
  const x = (i: number) => 16 + 580 * i / (points.length - 1);
  const y = (value: number) => 148 - 132 * (value - min) / span;
  return (
    <figure>
      <svg className="trend-svg" viewBox="0 0 612 164" role="img" aria-label="真实单位净值和价格基准">
        <path fill="none" stroke="var(--brand-600)" strokeWidth="2"
          d={linePath(points.map((p) => p.nav), x, y)} />
        <path fill="none" stroke="var(--chart-grid)" strokeWidth="2" strokeDasharray="4 3"
          d={linePath(points.map((p) => p.benchmark), x, y)} />
      </svg>
      <figcaption>实线为实际单位净值，虚线为 510300 价格基准</figcaption>
    </figure>
  );
}

export function Account() {
  const [params, setParams] = useSearchParams();
  const catalog = useQuery({
    queryKey: ["ledger-aliases"],
    queryFn: async () => (await request<{ aliases: string[]; default_alias: string }>("/api/account/aliases")).data,
  });
  const requested = params.get("asset");
  const oldAlias = params.get("alias");
  const asset: AssetBook | null = requested === "etf" || requested === "stock" ? requested
    : oldAlias === "investment-etf" ? "etf" : oldAlias === "investment-stock" ? "stock" : null;
  const scoped = useInvestmentBook(asset);
  const { hash } = useLocation();
  const planId = params.get("plan_id");
  const requestedSection = params.get("section");
  const section: LedgerSection = requestedSection === "build" || requestedSection === "entries" || requestedSection === "reconcile"
    ? requestedSection : hash === "#broker-review" || hash === "#quote-review" || hash === "#ledger-reconcile"
      ? "reconcile" : planId || hash === "#ledger-import" ? "entries" : "summary";
  const scopedHref = (next: LedgerSection) => {
    const query = new URLSearchParams({ asset: asset! });
    if (next !== "summary") query.set("section", next);
    if (next === "entries" && planId) query.set("plan_id", planId);
    return `/account?${query}`;
  };
  const links = <nav className="segment-nav" aria-label="资产账本">
    <Link to="/account?asset=etf" aria-current={asset === "etf" ? "page" : undefined}><WorkspaceIcon name="etf" size={16} />ETF 账本</Link>
    <Link to="/account?asset=stock" aria-current={asset === "stock" ? "page" : undefined}><WorkspaceIcon name="market" size={16} />股票账本</Link>
    <Link to="/account" aria-current={asset == null ? "page" : undefined}>既有账本</Link>
  </nav>;
  if (asset) return <div className="ledger-workspace" data-asset={asset}>
    <header className="page-head">
      <h1 className="page-title">{asset === "etf" ? "ETF 独立账本" : "股票独立账本"}</h1>
      {links}
    </header>
    {scoped.data?.book && <nav className="card ledger-section-nav" aria-label="账本操作">
      {(Object.entries(ledgerSections) as [LedgerSection, string][]).map(([key, label]) =>
        <Link key={key} to={scopedHref(key)} aria-current={section === key ? "page" : undefined}>{label}</Link>)}
      <Link className="ledger-report-link" to={`/reports?asset=${asset}`}>查看日报 <WorkspaceIcon name="arrow" size={15} /></Link>
    </nav>}
    <div className="ledger-panel" hidden={Boolean(scoped.data?.book && section !== "build")}>
      <InvestmentBook key={`setup-${asset}`} asset={asset} onBookOpened={() => setParams({ asset, section: "build" })} />
    </div>
    <div className="ledger-panel" hidden={Boolean(scoped.data?.book && section !== "entries")}>
      <SplitBrokerImport key={`split-${asset}`} />
    </div>
    {scoped.data?.book && <AccountDetail key={`detail-${asset}`} alias={scoped.data.book.account_alias}
      planId={planId} asset={asset} section={section} />}
  </div>;
  const legacyAliases = (catalog.data?.aliases ?? []).filter((value) =>
    value !== "investment-etf" && value !== "investment-stock");
  const defaultAlias = catalog.data?.default_alias ?? "";
  const alias = params.get("alias") ?? (legacyAliases.includes(defaultAlias) ? defaultAlias : "");
  const choices = [...new Set(["", ...legacyAliases, alias])];
  return <>
    <header className="page-head">
      <h1 className="page-title">真实账本</h1>
      {links}
    </header>
    {catalog.isPending ? <div className="skeleton" aria-label="读取账户" />
      : catalog.isError ? <p className="banner stale" role="alert">{catalog.error.message}</p> : <>
        {choices.length > 1 && <div className="card ledger-toolbar">
          <label>账本账户 <select className="select" value={alias} onChange={(e) => setParams({ alias: e.target.value })}>
            {choices.map((name) => <option key={name} value={name}>{name || "工作台持仓账本"}</option>)}
          </select></label>
          {alias ? <a className="btn secondary" href="#ledger-import">导入成交</a>
            : <Link className="btn secondary" to="/positions">持仓与成交</Link>}
        </div>}
        <AccountDetail key={alias} alias={alias} planId={planId} />
      </>}
  </>;
}

function AccountDetail({ alias, planId, asset, section }: {
  alias: string; planId: string | null; asset?: AssetBook; section?: LedgerSection;
}) {
  const { hash } = useLocation();
  const endpoint = (path: string) => alias ? `${path}?alias=${encodeURIComponent(alias)}` : path;
  const cache = useQueryClient();
  const summary = useQuery({
    queryKey: ["account", alias],
    queryFn: async () => (await request<Summary>(endpoint("/api/account"))).data,
  });
  const [day, setDay] = useState(dateToday);
  const [kind, setKind] = useState("deposit");
  const [amount, setAmount] = useState("");
  const [note, setNote] = useState("");
  const [csv, setCsv] = useState("");
  const [previewed, setPreviewed] = useState("");
  const [brokerCash, setBrokerCash] = useState("");
  const [brokerAvailable, setBrokerAvailable] = useState("");
  const [positions, setPositions] = useState("");
  const [result, setResult] = useState<OperationResult | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [report, setReport] = useState<EtfReport | null>(null);
  const [revision, setRevision] = useState("");
  const [reopenReason, setReopenReason] = useState("");
  const [reopen, setReopen] = useState(false);
  function invalidatePlan() {
    setReport(null);
    setRevision("");
  }
  const [reverseId, setReverseId] = useState<number | null>(null);
  const data = summary.data;
  const opened = Boolean(data?.opened_on);
  const show = (key: LedgerSection) => !section || section === key;

  useEffect(() => {
    if (!opened || !hash) return;
    const frame = requestAnimationFrame(() => document.getElementById(hash.slice(1))?.scrollIntoView({ block: "start" }));
    return () => cancelAnimationFrame(frame);
  }, [opened, hash, section]);

  async function run(fn: () => Promise<OperationResult | void>) {
    setBusy(true);
    setError("");
    setResult(null);
    invalidatePlan();
    try {
      const value = await fn();
      if (value != null) setResult(value);
      for (const key of ["account", "ledger-aliases", "daily-readiness", "positions", "plans", "trades", "plan-execution", "forward-review", "investment-book", "closing-report"]) {
        void cache.invalidateQueries({ queryKey: [key] });
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  function brokerRows() {
    return positions.trim() ? positions.trim().split(/\r?\n/).map((line) => {
      const [code, asset_type, shares, sellable, ...extra] = line.split(",").map((v) => v.trim());
      if (!code || !asset_type || !shares || extra.length) throw new Error("每行填写 代码,类型,数量,可卖数量");
      return { code, asset_type, shares, sellable: sellable || null };
    }) : [];
  }

  const currentShanghai = new Date().toLocaleString("sv-SE", { timeZone: "Asia/Shanghai" });
  const visibleReport = report?.execution_day && currentShanghai < `${report.execution_day} 15:00:00`
    && report.as_of === data?.last_day?.trade_date && data.last_day.reconciled ? report : null;

  return (
    <>
      {summary.isLoading && section !== "build" && <div className="skeleton" style={{ height: 180 }} aria-label="读取账本" />}
      {summary.isError && <p className="banner stale" role="alert">{summary.error.message}</p>}
      {error && <p className="banner stale" role="alert">{error}</p>}
      {result && <LedgerResult result={result} />}
      {data && <>
        <div className="ledger-summary" hidden={!show("summary")}>
          <section className="card ledger-balance">
            <div>账本现金</div>
            <strong>{fmtMoney(data.cash)}</strong>
            <div>
              {data.last_day ? `最近对账 ${data.last_day.trade_date}${data.last_day.reconciled ? "（相符）" : "（待核对）"}`
                : "暂无日终对账"}
            </div>
            <div>券商可用资金 {data.last_day?.reconciled && data.last_day.differences.broker_available_cash != null
              ? fmtMoney(Number(data.last_day.differences.broker_available_cash)) : "待核对"}</div>
          </section>
          <section className="card ledger-performance">
            <div className="card-head"><h2 className="card-title">账户绩效</h2></div>
            <dl className="readiness-grid">
              <div><dt>区间 TWR</dt><dd>{pct(data.performance.twr)}</dd></div>
              <div><dt>XIRR</dt><dd>{pct(data.performance.xirr)}</dd></div>
              <div><dt>510300 价格基准</dt><dd>{pct(data.performance.benchmark_return)}</dd></div>
            </dl>
            {data.performance.points.length > 1 && <AccountCurve points={data.performance.points} />}
            {data.trial && <div className="readiness-note">试运行 {data.trial.start} 至 {data.trial.end} · 已对账 {data.trial.reconciled_days}/{data.trial.trading_days} 个交易日</div>}
          </section>
        </div>
        {asset && <section className="card ledger-tool" hidden={!show("summary")}>
          <h2>账本持仓</h2>
          {data.positions.length ? <div className="overflow-table"><table className="data-table">
            <thead><tr><th>代码</th><th>持有数量</th><th>估计可卖</th></tr></thead>
            <tbody>{data.positions.map((position) => <tr key={`${position.code}/${position.asset_type}`}>
              <td>{position.code}</td><td>{position.shares}</td><td>{position.estimated_sellable}</td>
            </tr>)}</tbody>
          </table></div> : <p>暂无持仓</p>}
        </section>}
        <div className={data.opened_on ? "ledger-tools" : "ledger-open"}
          data-section={section} hidden={!show("entries") && !show("reconcile")}>
        <section className="card ledger-tool" hidden={!show("entries")}>
          <h2>{data.opened_on ? "录入现金流水" : "启用真实账本"}</h2>
          {!data.opened_on && <p>{alias ? `录入 ${alias} 的期初现金，有期初持仓时请用交割记录补齐持仓和成本。` : "先核对现有持仓，再录入启用时的券商现金，历史持仓作为期初余额。"}</p>}
          <form onSubmit={(event) => {
            event.preventDefault();
            void run(async () => {
              await POST(endpoint("/api/account/cash"), { kind: data.opened_on ? kind : "opening", day, amount, note });
              setAmount(""); setNote("");
              return "已录入现金流水";
            });
          }}>
            <label>日期 <input type="date" value={day} onChange={(e) => setDay(e.target.value)} required /></label>
            {data.opened_on && <label>类型 <select value={kind} onChange={(e) => setKind(e.target.value)}>
              {["deposit", "withdrawal", "dividend", ...(alias ? ["interest"] : []), "fee"].map((key) => <option key={key} value={key}>{LABELS[key]}</option>)}
            </select></label>}
            <label>金额 <input inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} required /></label>
            <label>备注 <input value={note} onChange={(e) => setNote(e.target.value)} /></label>
            <button className="btn primary" disabled={busy}>保存</button>
          </form>
        </section>
        {data.opened_on && <>
          <section id="ledger-import" className="card ledger-tool" hidden={!show("entries")}>
            <h2>导入券商交割单</h2>
            <p>按模板整理一家券商的成交与资金流水，保留原流水编号，日期由早到晚。</p>
            {planId && <p>关联本笔成交时，在 CSV 的 plan_id 列填 {planId}。</p>}
            <a className="btn secondary" download="broker-ledger.csv" href={`data:text/csv;charset=utf-8,${encodeURIComponent(alias ? NAMED_TEMPLATE : TEMPLATE)}`}>下载 CSV 模板</a>
            <label>选择 CSV <input type="file" accept=".csv,text/csv" onChange={(e) => {
              const file = e.target.files?.[0];
              if (file) void run(async () => {
                if (file.size > 512_000) throw new Error("CSV 文件最大 512 KB");
                const bytes = await file.arrayBuffer();
                let value: string;
                try {
                  value = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
                } catch {
                  value = new TextDecoder("gb18030", { fatal: true }).decode(bytes);
                }
                setCsv(value);
                setPreviewed("");
              });
            }} /></label>
            <textarea aria-label="券商流水 CSV" placeholder={alias ? NAMED_TEMPLATE : TEMPLATE} rows={5} value={csv}
              onChange={(e) => { setCsv(e.target.value); setPreviewed(""); }} />
            <div className="page-actions">
              <button className="btn secondary" disabled={busy || !csv.trim()} onClick={() => void run(async () => {
                const value = await POST<ImportResult>(endpoint("/api/account/import"), { csv, preview: true });
                setPreviewed(csv);
                return value;
              })}>预览差异</button>
              <button className="btn primary" disabled={busy || !previewed || previewed !== csv} onClick={() => void run(async () => {
                const value = await POST<ImportResult>(endpoint("/api/account/import"), { csv, preview: false });
                setPreviewed("");
                return value;
              })}>确认导入</button>
            </div>
          </section>
          <section id="ledger-reconcile" className="card ledger-tool" hidden={!show("reconcile")}>
            <h2>{asset ? "本账本日终对账" : "日终对账与 ETF 计划"}</h2>
            <form onSubmit={(event) => {
              event.preventDefault();
              void run(() => POST<ReconcileResult>(endpoint("/api/account/reconcile"), { day, broker_cash: brokerCash, broker_available_cash: brokerAvailable || null,
                positions: brokerRows() }));
            }}>
              <label>对账日 <input type="date" value={day} onChange={(e) => { setDay(e.target.value); setReport(null); }} required /></label>
              <label>{asset ? "分配给本账本的现金" : "券商现金"} <input inputMode="decimal" value={brokerCash} onChange={(e) => setBrokerCash(e.target.value)} required /></label>
              <label>券商可用资金（生成真实计划时必填） <input inputMode="decimal" value={brokerAvailable}
                onChange={(e) => setBrokerAvailable(e.target.value)} /></label>
              <label>券商持仓 <textarea placeholder="每行：代码,类型,持有数量,可卖数量（可选）"
                rows={4} value={positions} onChange={(e) => setPositions(e.target.value)} /></label>
              <button type="button" className="btn secondary" disabled={busy}
                onClick={() => void run(() => POST<ReconcileResult>(endpoint("/api/account/reconcile"), {
                  day, broker_cash: brokerCash, broker_available_cash: brokerAvailable || null,
                  positions: brokerRows(), confirm: false,
                }))}>预检差异</button>
              <button className="btn primary" disabled={busy}>确认日终对账</button>
            </form>
            {asset ? <Link className="btn secondary" to={`/reports?asset=${asset}`}>本账本日报与建仓票据</Link> :
              <button className="btn secondary" disabled={busy || day !== data.last_day?.trade_date || !data.last_day.reconciled}
              onClick={() => void run(async () => {
                const value = await POST<{ report: EtfReport; revision: string }>(endpoint("/api/account/etf-plan"), { day });
                setReport(value.report);
                setRevision(value.revision);
              })}>预览 ETF 计划</button>}
            {visibleReport && <>
              <PlanEstimate report={visibleReport} />
              <button className="btn primary" disabled={busy || visibleReport.as_of !== day} onClick={() => void run(async () => {
                const value = await POST<{ report: EtfReport; revision: string }>(endpoint("/api/account/etf-plan"), { day, publish: true, revision });
                setReport(value.report);
                return "已归档真实账户 ETF 计划";
              })}>归档计划</button>{" "}<Link to={`/plan?kind=etf_real&alias=${encodeURIComponent(alias)}`}>查看交易计划</Link>
            </>}
            {alias && data.last_day?.reconciled && (
              <div className="stack">
                <button type="button" className="btn secondary" onClick={() => setReopen(!reopen)}>重开日终对账</button>
                {reopen && <>
                  <p>从所选日期起重开对账，旧快照和原因留档。请核对券商侧的未成交委托。</p>
                  <label>重开原因 <input value={reopenReason} onChange={(e) => setReopenReason(e.target.value)} /></label>
                  <button disabled={busy || !reopenReason.trim()} className="btn secondary" onClick={() => void run(async () => {
                    await POST(endpoint("/api/account/reopen"), { day, reason: reopenReason });
                    setReopen(false);
                    return "已留档，待重新对账";
                  })}>重开所选日期</button>
                </>}
              </div>
            )}
          </section>
        </>}
        </div>
        {data.opened_on && <>
          {alias && <div className="ledger-panel" hidden={!show("reconcile")}>
            <AccountReview alias={alias} />
          </div>}
          <section className="card ledger-tool" hidden={!show("entries")}>
            {data.attribution && data.attribution.days > 0 && <>
            <h2>收益归因</h2>
            <dl className="readiness-grid">{([
              ["仓位", data.attribution.exposure], ["择时", data.attribution.timing],
              ["选股", data.attribution.selection], ["行为", data.attribution.behavior],
            ] as const).map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{pct(value)}</dd></div>)}</dl>
          </>}
          <h2>最近流水</h2>
            {data.positions.length > 0 && <div className="ledger-position-list">{data.positions.map((p) => (
              <div key={`${p.code}/${p.asset_type}`}>{p.code} · 持有 {p.shares} · 保守估计可卖 {p.estimated_sellable}</div>
            ))}</div>}

            <div style={{ overflowX: "auto" }}><table className="data-table">
              <thead><tr><th>日期</th><th>类型</th><th>现金变动</th><th>备注</th><th>操作</th></tr></thead>
              <tbody>{data.events.length === 0 && <tr><td colSpan={5}>暂无流水</td></tr>}{data.events.map((e) => <tr key={e.id}><td>{e.event_date}</td><td>{LABELS[e.kind]}</td>
                <td>{fmtMoney(e.cash_delta)}</td><td>{e.note || e.external_id || "—"}</td>
                <td>{e.reversed ? "已冲销" : e.kind !== "opening" && e.kind !== "reversal" &&
                  <button className="btn secondary" onClick={() => { setReverseId(e.id); setNote(""); }}>冲销</button>}</td>
              </tr>)}</tbody>
            </table></div>
            {reverseId != null && <form onSubmit={(event) => {
              event.preventDefault();
              void run(async () => {
                await POST(endpoint(`/api/account/entries/${reverseId}/reverse`), { day, note });
                setReverseId(null); setNote("");
                return "已记录冲销";
              });
            }}>
              <label>冲销原因 <input value={note} onChange={(e) => setNote(e.target.value)} required /></label>
              <button className="btn primary" disabled={busy}>确认冲销 #{reverseId}</button>
              <button type="button" className="btn secondary" onClick={() => setReverseId(null)}>返回</button>
            </form>}
          </section>
        </>}
      </>}
    </>
  );
}
