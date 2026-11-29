import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { request } from "../lib/api";
import { dateToday, fmtMoney, fmtNum } from "../lib/format";
import { SNAPSHOT_MODE } from "../lib/snapshot";
import { InlineError } from "./AsyncBlock";
import { EmptyState } from "./States";
import { WorkspaceIcon } from "./WorkspaceIcon";

type Asset = "etf" | "stock";
type Change = { operation: string; cancel_ids: string[]; old_trigger: number | null; old_limit: number | null };
type Ticket = Change & {
  key: string; code: string; name?: string; asset_type: Asset; role: string; side: "buy" | "sell";
  horizon?: string | null; shares: number; operator: string; trigger: number | null; limit: number | null; valid_on: string;
  reason: string; blocked?: string; reference_only?: boolean; stop_loss?: number; take_profit?: number;
  estimated_risk?: number; gap_loss_at_limit_down?: number; stress_risk?: number;
  oco_group?: string; campaign_ticket_id?: string; execution_ticket_id?: string; sellable_observed_at?: string;
};
type Report = {
  day: string; execution_day: string | null; next_session?: string | null; account: string | null; status: string;
  messages: string[]; tickets: Ticket[]; generated_at: string; revision: string; asset_scope?: Asset;
  protection_gaps?: { code: string; shares: number; value: number; reason: string }[];
  campaign?: { budget: number; effective_start: string | null; state: string; spent?: number; reserved?: number; remaining?: number };
};
type TicketReview = Change & {
  may_submit: boolean; issues: string[]; valid_until?: string | null;
  oco?: { group: string; may_submit_group: boolean };
  quote?: { source?: string; quoted_at?: string; bid?: number; ask?: number; spread?: number; iopv?: number; iopv_at?: string };
  broker?: { source?: string | null; observed_at?: string | null; available_cash?: number | null; sellable?: number | null };
  trace?: { planned: number; broker_filled: number; ledger_filled: number; unlinked_filled: number; pending: number; remaining: number | null };
};
type Delivery = { report: Report | null; execution: Report | null; execution_waiting?: Report | null;
  execution_phase?: "live" | "settlement" | "historical" | "upcoming";
  live_issue: string | null; delivery_time: string;
  web_delivery_running: boolean;
  live: Record<string, TicketReview> };
const states: Record<string, string> = { actions: "有操作建议", none: "无新增操作", market: "待行情",
  account: "待对账", failed: "生成失败", closed: "休市", missed: "历史补记" };
const actions: Record<string, string> = { new: "新挂", replace: "先撤再改", review_previous: "核对旧单后改价",
  keep: "维持", cancel: "核对撤单", cancel_duplicate: "撤销重复委托", reference: "观察复核",
  review_protection: "核对已有保护" };
const roles: Record<string, string> = { entry: "入场", rebalance: "调仓", protection_stop: "止损保护",
  take_profit: "止盈", exit: "退出", cancel_only: "旧单到期" };
const horizons: Record<string, string> = { short: "短线", medium: "中线", long: "长线" };
const campaignStates: Record<string, string> = { open: "待开始", building: "建仓中", waiting: "暂缓建仓",
  completed: "日常管理", cancelled: "已取消" };
const labels = { etf: "ETF", stock: "股票" };
const marketHour = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Shanghai", hour: "numeric", hourCycle: "h23" });

function isSettlement(data: Delivery | undefined, today: boolean) {
  return today && (data?.execution_phase === "settlement" || Number(marketHour.format(new Date())) >= 15);
}
const evidenceTime = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "numeric",
  day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });

function formatTime(value?: string | null) {
  const time = Date.parse(value ?? "");
  return Number.isFinite(time) ? evidenceTime.format(time) : "—";
}

function useEvidenceClock(enabled: boolean) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!enabled) return;
    const tick = () => setNow(Date.now());
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [enabled]);
  return enabled ? Math.max(now, Date.now()) : now;
}

function releaseCount(live: Delivery["live"], now: number) {
  const orders = new Set<string>();
  for (const [key, check] of Object.entries(live)) {
    if (!(Date.parse(check.valid_until ?? "") > now)) continue;
    if (check.oco?.may_submit_group) orders.add(check.oco.group);
    else if (check.may_submit) orders.add(key);
  }
  return orders.size;
}

function endpoint(asset: Asset, day: string) {
  return `/api/closing-report?day=${encodeURIComponent(day)}&asset=${asset}`;
}

function useDelivery(asset: Asset, day: string) {
  return useQuery({
    queryKey: ["closing-report", day, asset],
    queryFn: async () => (await request<Delivery>(endpoint(asset, day))).data,
    refetchInterval: day === dateToday() ? 30_000 : false,
  });
}

function statusTone(status?: string) {
  if (status === "actions") return "positive";
  if (status === "failed") return "danger";
  if (status === "market" || status === "account" || status === "missed") return "caution";
  return "neutral";
}

function DailyCard({ asset }: { asset: Asset }) {
  const query = useDelivery(asset, dateToday());
  const delivery = query.data;
  const report = delivery?.report;
  const execution = delivery?.execution;
  const waiting = delivery?.execution_waiting;
  const settlement = isSettlement(delivery, true);
  const live = delivery?.live ?? {};
  const now = useEvidenceClock(Object.values(live).some((item) => Boolean(item.valid_until)));
  const released = releaseCount(live, now);
  const state = report?.status;
  const summary = query.isError ? "日报读取失败" : query.isPending ? "正在读取" : state ? states[state] ?? state : "等待收盘日报";
  const link = `/reports?asset=${asset}`;
  return <article className="daily-card" data-asset={asset}>
    <header>
      <span className="asset-icon"><WorkspaceIcon name={asset === "etf" ? "etf" : "market"} size={20} /></span>
      <h3>{labels[asset]} 日报</h3>
      <span className="signal-label" data-tone={query.isError ? "danger" : statusTone(state)}>{summary}</span>
    </header>
    <div className="daily-card-summary">
      {settlement && (execution || waiting) ? <><strong>已收盘</strong><span>核对成交及日终余额</span></>
        : released > 0 ? <><strong>{released} 项</strong><span>可在券商复核提交</span></>
        : execution?.tickets.length ? <><strong>{execution.tickets.length} 项</strong><span>当日票据 · 查看复核状态</span></>
          : waiting ? <><strong>{states[waiting.status] ?? waiting.status}</strong><span>执行依据 · 决策日 {waiting.day}</span></>
          : report?.next_session || report?.execution_day ? <><strong>{report.execution_day ?? report.next_session}</strong><span>适用交易日</span></>
            : <><strong>{delivery?.delivery_time ?? "—"}</strong><span>日报交付时间 · 北京时间</span></>}
    </div>
    <footer>
      <Link to={link} className="feature-link">查看{labels[asset]}日报 <WorkspaceIcon name="arrow" size={15} /></Link>
      <Link to={`/account?asset=${asset}`} className="feature-link secondary-link">{labels[asset]} 账本</Link>
    </footer>
  </article>;
}

export function DailyCards() {
  if (SNAPSHOT_MODE) return null;
  return <section className="daily-overview" aria-labelledby="daily-overview-title">
    <div className="section-heading"><h2 id="daily-overview-title">每日操作</h2><span>{dateToday()} · 北京时间</span></div>
    <div className="daily-card-grid"><DailyCard asset="etf" /><DailyCard asset="stock" /></div>
  </section>;
}

export function ClosingReport() {
  const [params] = useSearchParams();
  const asset = params.get("asset") === "stock" ? "stock" : "etf";
  const [selectedDay, setSelectedDay] = useState("");
  const today = dateToday();
  const day = selectedDay || today;
  const cache = useQueryClient();
  const query = useDelivery(asset, day);
  const refresh = useMutation({
    mutationFn: ({ day, asset }: { day: string; asset: Asset }) => request(endpoint(asset, day), { method: "POST" }),
    onSuccess: () => {
      for (const key of ["closing-report", "daily-readiness", "investment-book"]) {
        void cache.invalidateQueries({ queryKey: [key] });
      }
    },
  });
  const data = query.data;
  const execution = data?.execution;
  const waiting = data?.execution_waiting;
  const report = data?.report;
  const settlement = isSettlement(data, day === today);
  return <section className="closing-workspace" data-asset={asset} aria-label="收盘操作日报">
    <div className="card closing-controls">
      <div className="closing-controls-top">
        <nav className="segment-nav" aria-label="资产日报">
          <Link to="?asset=etf" aria-current={asset === "etf" ? "page" : undefined}><WorkspaceIcon name="etf" size={16} />ETF 日报</Link>
          <Link to="?asset=stock" aria-current={asset === "stock" ? "page" : undefined}><WorkspaceIcon name="market" size={16} />股票日报</Link>
        </nav>
        <div className="closing-date-controls">
          <label>报告日期 <input className="input" type="date" value={day} max={today} onChange={(e) => setSelectedDay(e.target.value === today ? "" : e.target.value)} /></label>
          {day !== today && <button type="button" className="btn ghost sm" onClick={() => setSelectedDay("")}>回到今天</button>}
        </div>
      </div>
      <div className="closing-controls-foot">
        <span><WorkspaceIcon name="clock" size={15} />{data ? `每日 ${data.delivery_time} · 北京时间` : "收盘后交付"}</span>
        {data && !data.web_delivery_running && !SNAPSHOT_MODE && <Link to="/ops">内置调度未运行 · 查看运维</Link>}
        {!SNAPSHOT_MODE && <button type="button" className="btn secondary sm" disabled={refresh.isPending}
          onClick={() => refresh.mutate({ day, asset })}>
          {refresh.isPending ? "正在生成…" : day === today ? "重新生成日报" : "补记所选日报"}
        </button>}
      </div>
    </div>
    {query.isError && <InlineError error={query.error} onRetry={() => void query.refetch()} />}
    {refresh.isError && <InlineError error={refresh.error} />}
    {query.isPending && <div className="skeleton" style={{ height: 180 }} role="status" aria-label="正在读取日报" />}
    {data?.live_issue && <p className="banner warn" role="status">{data.live_issue}</p>}
    {waiting && <section className="card closing-report waiting-report" aria-label="执行待处理">
      <header className="closing-report-header">
        <div><span className="signal-label" data-tone="caution">{states[waiting.status] ?? waiting.status}</span>
          <h2>{settlement ? "今日执行已结束" : day === today ? "今日执行待处理" : "当日执行待处理"}</h2>
          <p>决策日 {waiting.day} · 适用交易日 {waiting.execution_day ?? day}</p></div>
        {!SNAPSHOT_MODE && <div className="closing-report-actions">
          {waiting.status === "account" && <Link className="btn primary"
            to={`/account?asset=${asset}${waiting.account ? "&section=reconcile" : ""}`}>{waiting.account ? "打开账本对账" : "启用账本"}</Link>}
          {day === today && !settlement && <button type="button" className="btn secondary" disabled={refresh.isPending}
            onClick={() => refresh.mutate({ day: waiting.day, asset })}>按决策日重新核对</button>}
        </div>}
      </header>
      <ul className="closing-messages">{waiting.messages.map((message, i) => <li key={i}>{message}</li>)}</ul>
    </section>}
    {execution && <ReportView report={execution} live={data.live} executionView
      liveToday={day === today && !settlement} settlement={settlement}
      onRefresh={day === today && !settlement && !SNAPSHOT_MODE ? () => refresh.mutate({ day: execution.day, asset }) : undefined}
      refreshing={refresh.isPending} />}
    {report ? <ReportView report={report} /> : data && <div className="card">
      <EmptyState title="所选日期尚无日报"
        desc={day === today ? `每日 ${data.delivery_time}（北京时间）交付。已有执行票据会单独显示。` : "可切换报告日期，或补记这一天的交付状态。"} />
    </div>}
  </section>;
}

function ReportView({ report, live = {}, executionView = false, liveToday = false, settlement = false, onRefresh, refreshing }: {
  report: Report; live?: Delivery["live"]; executionView?: boolean; liveToday?: boolean;
  settlement?: boolean; onRefresh?: () => void; refreshing?: boolean;
}) {
  const status = states[report.status] ?? report.status;
  const accountUrl = report.asset_scope ? `/account?asset=${report.asset_scope}&section=reconcile#broker-review`
    : `/account?alias=${encodeURIComponent(report.account ?? "")}#broker-review`;
  const campaign = report.campaign;
  const now = useEvidenceClock(liveToday && Object.values(live).some((item) => Boolean(item.valid_until)));
  const released = releaseCount(live, now);
  const awaitingReview = executionView && liveToday && report.tickets.length > 0 && released === 0;
  return <section className="card closing-report">
    <header className="closing-report-header">
      <div>
        <span className="signal-label" data-tone={settlement ? "neutral" : awaitingReview ? "caution" : statusTone(report.status)}>
          {settlement ? "执行已结束" : awaitingReview ? "待券商复核" : status}
        </span>
        <h2>{executionView ? (settlement ? "今日执行已结束" : liveToday ? "今日执行票据" : "当日执行票据") : `${report.day} 收盘日报`}</h2>
        <p>决策日 {report.day} <span aria-hidden="true">·</span> {report.execution_day
          ? `适用交易日 ${report.execution_day}` : `下一交易日 ${report.next_session ?? "待确认"}`}</p>
      </div>
      {executionView && <div className="closing-report-actions">
        {liveToday && report.account && !SNAPSHOT_MODE && <Link className="btn primary" to={accountUrl}>上传券商快照</Link>}
        {liveToday && report.account && !SNAPSHOT_MODE && <Link className="btn secondary" to={accountUrl.replace("#broker-review", "#quote-review")}>上传盘中报价</Link>}
        {settlement && report.account && !SNAPSHOT_MODE && <>
          <Link className="btn primary" to={report.asset_scope ? `/account?asset=${report.asset_scope}&section=entries#ledger-import`
            : `/account?alias=${encodeURIComponent(report.account)}#ledger-import`}>导入成交</Link>
          <Link className="btn secondary" to={accountUrl.replace("#broker-review", "#ledger-reconcile")}>日终对账</Link>
        </>}
        {onRefresh && <button type="button" className="btn secondary" disabled={refreshing} onClick={onRefresh}>按决策日重新核对</button>}
      </div>}
    </header>
    {campaign && <div className="closing-facts">
      <dl>
        <div><dt>建仓状态</dt><dd>{campaignStates[campaign.state] ?? campaign.state}</dd><small>{campaign.effective_start ?? "起点待确认"}</small></div>
        <div><dt>计划预算</dt><dd>{fmtMoney(campaign.budget)}</dd></div>
        <div><dt>已成交含费</dt><dd>{fmtMoney(campaign.spent)}</dd></div>
        <div><dt>在途占用</dt><dd>{fmtMoney(campaign.reserved)}</dd></div>
        <div><dt>剩余额度</dt><dd>{fmtMoney(campaign.remaining)}</dd></div>
      </dl>
    </div>}
    {report.messages.length > 0 && <ul className="closing-messages">{report.messages.map((message, i) => <li key={i}>{message}</li>)}</ul>}
    {!!report.protection_gaps?.length && <section className="protection-gaps">
      <h3>持仓保护缺口</h3><ul>{report.protection_gaps.map((gap) => <li key={gap.code}>
        {gap.code} · {gap.shares} {report.asset_scope === "stock" ? "股" : "份"} · {fmtMoney(gap.value)} · {gap.reason}
      </li>)}</ul>
    </section>}
    {report.tickets.length > 0 && <>
      <div className="closing-ticket-heading">
        <h3>{report.tickets.length} 项{executionView ? "票据" : "收盘建议"}</h3>
        <span>{settlement ? "核对券商实际成交与未终结委托" : executionView && liveToday ? `可在券商复核提交 ${released} 项` : "以适用交易日的复核结果为准"}</span>
      </div>
      <ul className="closing-tickets">
        {report.tickets.map((ticket) => <TicketCard key={ticket.key} ticket={ticket} check={live[ticket.key]} liveToday={liveToday} now={now} />)}
      </ul>
      <p className="closing-order-note">保护单和止盈单组成互斥委托前，请确认券商支持。触发后仍可能因跳空、跌停或可卖不足而未成交。</p>
    </>}
    <footer className="closing-report-meta">
      {report.account && <span>账本 {report.account}</span>}<span>版本 {report.revision.slice(0, 10)}</span>
    </footer>
  </section>;
}

function TicketCard({ ticket, check, liveToday, now }: { ticket: Ticket; check?: TicketReview; liveToday: boolean; now: number }) {
  const current = check ?? ticket;
  const digits = ticket.asset_type === "etf" ? 3 : 2;
  const unit = ticket.asset_type === "etf" ? "份" : "股";
  const direction = ticket.side === "buy" ? "买入" : "卖出";
  const operator = ticket.operator === ">=" ? "≥" : ticket.operator === "<=" ? "≤" : ticket.operator;
  const concerns = [...new Set([ticket.blocked, ...(check?.issues ?? [])].filter(Boolean))];
  const available = Boolean(check?.valid_until && Date.parse(check.valid_until) > now);
  const wasEligible = check?.may_submit || check?.oco?.may_submit_group;
  const release = available && wasEligible;
  const label = release ? check?.oco?.may_submit_group ? "仅可整组复核提交" : "可复核提交"
    : wasEligible ? "复核证据已过期" : concerns.length || !check ? "待复核" : "请按上方操作核对";
  const { quote, broker, trace } = check ?? {};
  return <li className="closing-ticket">
    <div className="ticket-identity">
      <span className="ticket-side" data-side={ticket.side}>{direction}</span>
      <div><strong>{ticket.name || ticket.code}</strong>
        <small>{ticket.name ? `${ticket.code} · ` : ""}{horizons[ticket.horizon ?? ""] ?? labels[ticket.asset_type]} · {roles[ticket.role] ?? ticket.role}</small>
      </div>
    </div>
    <dl className="ticket-prices">
      <div><dt>触发价</dt><dd>{ticket.trigger != null && `${operator} `}{fmtNum(ticket.trigger, digits)}</dd></div>
      <div><dt>委托限价</dt><dd>{fmtNum(ticket.limit, digits)}</dd></div>
      <div><dt>数量</dt><dd>{ticket.shares} <small>{unit}</small></dd></div>
      <div><dt>止损 / 止盈</dt><dd>{fmtNum(ticket.stop_loss, digits)} / {fmtNum(ticket.take_profit, digits)}</dd></div>
    </dl>
    <div className="ticket-operation">
      <strong>{actions[current.operation] ?? current.operation}</strong>
      {liveToday && <span className="signal-label" data-tone={release ? "positive" : concerns.length || wasEligible ? "caution" : "neutral"}>{label}</span>}
    </div>
    <details className="ticket-evidence">
      <summary>{concerns[0] ?? "依据与复核信息"}{concerns.length > 1 && <span> · 另 {concerns.length - 1} 项</span>}</summary>
      <ul>
        <li>{ticket.reason}</li>
        {concerns.slice(1).map((issue) => <li key={issue}>{issue}</li>)}
        {current.old_trigger != null && <li>旧触发 {fmtNum(current.old_trigger, digits)} · 旧限价 {fmtNum(current.old_limit, digits)}</li>}
        {current.cancel_ids.length > 0 && <li>核对先撤 {current.cancel_ids.join("、")}</li>}
        {ticket.estimated_risk != null && <li>按止损价成交估算风险 {fmtMoney(ticket.estimated_risk)}</li>}
        {ticket.gap_loss_at_limit_down != null && <li>跌停仍持有估算损失 {fmtMoney(ticket.gap_loss_at_limit_down)}</li>}
        {ticket.stress_risk != null && <li>组合计入的压力损失 {fmtMoney(ticket.stress_risk)}</li>}
        {ticket.campaign_ticket_id && <li>建仓票据 <code>{ticket.campaign_ticket_id}</code></li>}
        {ticket.execution_ticket_id && <li>日报票据 <code>{ticket.execution_ticket_id}</code></li>}
        {ticket.sellable_observed_at && <li>按执行日券商可卖数量更新 · {formatTime(ticket.sellable_observed_at)}</li>}
        {ticket.oco_group && <li>同组须在券商设置互斥 · {ticket.oco_group}</li>}
      </ul>
      {check && <dl className="ticket-audit">
        <div><dt>券商快照</dt><dd>{broker?.source ?? "待上传"} · {formatTime(broker?.observed_at)}
          {ticket.side === "sell" ? ` · 可卖 ${broker?.sellable ?? "待确认"}` : ` · 可用资金 ${fmtMoney(broker?.available_cash)}`}</dd></div>
        <div><dt>盘中报价</dt><dd>{quote?.source ?? "待上传"} · {formatTime(quote?.quoted_at)} · 买 {fmtNum(quote?.bid, digits)} / 卖 {fmtNum(quote?.ask, digits)}
          {quote?.spread != null && ` · 价差 ${fmtNum(quote.spread * 100, 2)}%`}</dd></div>
        {quote?.iopv != null && <div><dt>ETF 参考净值</dt><dd>{fmtNum(quote.iopv, digits)} · {formatTime(quote.iopv_at)}
          {quote.ask != null && quote.bid != null && ` · 报价${ticket.side === "buy" ? "溢价" : "折价"} ${fmtNum((ticket.side === "buy" ? quote.ask / quote.iopv - 1 : 1 - quote.bid / quote.iopv) * 100, 2)}%`}</dd></div>}
        {trace && <div><dt>数量核对</dt><dd>计划 {trace.planned} · 券商成交 {trace.broker_filled} · 已入账 {trace.ledger_filled}
          {` · 待关联成交 ${trace.unlinked_filled} · 在途 ${trace.pending} · 未成交 ${trace.remaining ?? "待核对"}`}</dd></div>}
        <div><dt>证据有效至（北京时间）</dt><dd>{formatTime(check.valid_until)}</dd></div>
      </dl>}
    </details>
  </li>;
}
