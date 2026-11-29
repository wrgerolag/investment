/**
 * API 契约层：只认两种形状
 *   成功 { data, meta }   —— 新 JSON API（app/web/api.py）
 *   失败 { error: { code, message, details } }
 *
 * 旧接口（/api/positions、/api/score 等）返回裸 JSON，单独包一层，
 * 页面不接触 fetch 细节。
 */

import type {
  ActionPlan,
  AuditFinding,
  FactorEval,
  FactorSeries,
  NewsEventPage,
  NewsItem,
  ResearchTrial,
} from "../types/evidence";
import type {
  AdviceFollowPayload,
  BacktestPayload,
  JournalPayload,
  LabEvaluatePayload,
  LabExperimentsPayload,
  LabRunStatus,
  MarketInstrument,
  MarketKlines,
  PickPayload,
  PlanGenStatus,
  ParamConsistencyPayload,
  PortfolioAdvice,
  ReportItem,
  ScoreDetail,
  SettingsPayload,
  SignalRow,
  SimAccountDetail,
  SimAccountsPayload,
  StockScreeningRow,
  StockSummaryRow,
  TrackingPayload,
  ValidationPayload,
} from "../types/pages";

export type AssetType = "stock" | "etf" | "fund" | "index";
export type Side = "buy" | "sell";

export interface Position {
  id: number | null;
  code: string;
  name: string;
  asset_type: AssetType;
  shares: number;
  cost_price: number;
  buy_date: string | null;
  target_weight: number | null;
  min_holding_days: number;
  notes: string | null;
  price: number | null;
  price_date: string | null;
  market_value: number;
  profit: number;
  profit_pct: number;
  weight: number;
  drift: number;
  price_source: string;
}

export interface PositionsPayload {
  total_value: number;
  positions: Position[];
}

export interface Trade {
  id: number;
  code: string;
  name: string | null;
  trade_date: string;
  side: Side;
  price: number;
  shares: number;
  fee: number;
  amount: number;
  notes: string | null;
  /** F03：关联的交易计划 id；null = 无法归因 */
  plan_id?: number | null;
  /** 建议价（来自计划 entry_limit） */
  suggested_price?: number | null;
  /** (price - suggested_price)/suggested_price；买入正=买贵，卖出正=卖得有利 */
  slippage_pct?: number | null;
  exec_source?: "manual" | "plan" | "adjust";
}

export interface TradeListMeta {
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

export interface FreshnessSource {
  date: string | null;
  lag: number;
  level: "ok" | "warn" | "stale" | "unknown";
}

/** 一层新鲜度快照的形状（排名层与执行层共用，后端 DataFreshness.to_dict()）。 */
export interface FreshnessLayer {
  latest_trade_date: string | null;
  expected_trade_date: string | null;
  lag_trading_days: number;
  level: "ok" | "warn" | "stale" | "unknown";
  message: string;
  is_stale: boolean;
  /** 分源快照：行情 / 收益快照 / 基金净值 / 同类排名 */
  sources?: Record<string, FreshnessSource>;
}

export interface Freshness extends FreshnessLayer {
  as_of: string;
  /**
   * 执行层（持仓 / 在途条件单 / 模拟仓持仓 / 候选）快照。
   * P0-G：「生成计划」按钮的禁用判据用它；外层 level 是排名层，只用于披露。
   * 旧后端不返回该键 —— 缺失时按 unknown 处理（fail-closed），不放行。
   */
  execution?: FreshnessLayer;
}

/** 一键同步任务状态（横幅「立即刷新数据」按钮的后端任务）。 */
export interface SyncJobStatus {
  running: boolean;
  started_at?: string | null;
  finished_at?: string | null;
  last_progress_at?: string | null;
  message?: string;
  error?: string | null;
  action_message?: string;
  action_ok?: boolean;
  /** 逐只心跳进度 */
  done?: number;
  total?: number;
  current_code?: string;
  /** 跑完后的摘要 */
  summary?: {
    target_date?: string | null;
    total?: number;
    updated?: number;
    up_to_date?: number;
    failed?: number;
    written?: number;
    stopped?: boolean;
    seconds?: number;
    /** 消息面抓取结果（有就有，没有说明这次没跑或没数据） */
    news?: {
      trade_date?: string;
      fetched?: number;
      stored?: number;
      written?: number;
      sources_ok?: number;
      sources_failed?: number;
      error?: string;
    };
    /** 股票池统计刷新结果 */
    universe?: { refreshed?: boolean; error?: string };
  } | null;
}

/** 标的池刷新任务状态（设置页「刷新基金/ETF 池」按钮的后端任务）。 */
export interface RefreshAllStep {
  key: string;
  label: string;
  affects?: string;
  status: "pending" | "running" | "ok" | "failed" | "cancelled";
  message?: string;
  seconds?: number;
  processed?: number;
  total?: number;
}

export interface RefreshAllJobStatus {
  running: boolean;
  cancelled?: boolean;
  cancelling?: boolean;
  trigger?: string;
  started_at?: string | null;
  finished_at?: string | null;
  elapsed_seconds?: number | null;
  progress?: number;
  current_step?: string;
  current_step_index?: number;
  total_steps?: number;
  message?: string;
  error?: string | null;
  action_message?: string;
  action_ok?: boolean;
  steps?: RefreshAllStep[];
  summary?: Record<string, unknown> | null;
}

/** 全量池缺口：哪类资产、缺什么、截至哪天、落后几个交易日。 */
export interface UniverseGap {
  asset_type: string;
  kind:
    | "bars"
    | "returns"
    | "empty"
    | "calendar"
    | "database"
    | "coverage"
    | "unconfirmed";
  count?: number;
  total?: number;
  as_of?: string;
  lag?: number;
  allowed_lag?: number;
  /** 逐标的状态分布（仅 unconfirmed 缺口带）。 */
  status?: Record<string, number>;
  /** 未确认样本（代码 + 名称），只给样本，全量看 status 计数。 */
  samples?: { code: string; name?: string | null; asset_type: string }[];
  message: string;
}

export interface UniverseCoverage {
  total: number;
  with_returns: number;
  ratio: number;
  status?: Record<string, number>;
  /** 复权口径分布：qfq / 仅不复权 / 无日线。ok 不等于「已统一前复权」。 */
  adjust?: { qfq: number; none_only: number; no_bars: number };
}

export interface UniverseReadiness {
  ready: boolean;
  level: string;
  message: string;
  expected_trade_date?: string | null;
  counts: Record<string, number>;
  returns_as_of: Record<string, string | null>;
  coverage?: Record<string, UniverseCoverage>;
  /** 逐标的确定性状态：{asset_type: {ok: n, insufficient: n, ...}}。 */
  status?: Record<string, Record<string, number>>;
  unconfirmed?: { code: string; name?: string | null; asset_type: string }[];
  gaps: UniverseGap[];
  refresh_steps: string[];
  manual_steps?: string[];
  estimates: Record<string, string>;
  checked_at?: string;
}

export interface ExternalSyncActivity {
  active: boolean;
  last_activity_at?: string | null;
  age_seconds?: number | null;
}

export interface UniverseReadinessPayload {
  readiness: UniverseReadiness;
  refresh?: RefreshAllJobStatus | null;
  external_sync: ExternalSyncActivity;
  checked_at: string;
}

export interface UniverseEnsureResult {
  status: "ready" | "started" | "blocked";
  message: string;
  readiness: UniverseReadiness;
  refresh?: RefreshAllJobStatus | null;
}

export interface UniverseJobStatus {
  running: boolean;
  started_at?: string | null;
  finished_at?: string | null;
  message?: string;
  error?: string | null;
  action_message?: string;
  action_ok?: boolean;
  summary?: {
    fetched?: Record<string, number>;
    by_asset?: Record<string, number>;
    by_category?: Record<string, number>;
    rejected_returns?: number;
    seconds?: number;
  } | null;
}

/**
 * 消息面抓取任务状态（消息面页「更新消息面」按钮的后端任务）。
 * `written=0` 且 `stored>0` = 幂等生效（已在库），不是失败；
 * `stored=0` 才是真的没抓到（源全挂或返回空）——后端在 message 里分开说。
 */
export interface NewsJobStatus {
  running: boolean;
  started_at?: string | null;
  finished_at?: string | null;
  message?: string;
  error?: string | null;
  action_message?: string;
  action_ok?: boolean;
  summary?: {
    trade_date?: string;
    fetched?: number;
    stored?: number;
    written?: number;
    sources_ok?: string[];
    sources_failed?: Record<string, string>;
    seconds?: number;
    factor_days?: number;
    factor_error?: string;
  } | null;
}

export interface ScorePoint {
  trade_date: string;
  total_score: number | null;
  trend_score: number | null;
  volume_score: number | null;
  valuation_score: number | null;
  capital_score: number | null;
  sentiment_score: number | null;
  position_advice: string | null;
}

export interface Plan {
  id: number;
  plan_date: string;
  kind: "stock" | "fund" | "etf" | "etf_real";
  ledger_alias?: string;
  code: string;
  name: string;
  asset_type: string;
  action: string;
  last_price: number | null;
  entry_trigger: number | null;
  entry_limit: number | null;
  stop_price: number | null;
  stop_basis: string | null;
  trailing_note: string | null;
  entry_style: string | null;
  holding_mode: string | null;
  take_profit: Array<{ price?: number; pct?: number; portion?: number; note?: string }>;
  shares: number | null;
  amount: number | null;
  weight: number | null;
  risk_amount: number | null;
  atr: number | null;
  atr_pct: number | null;
  risk_reward: number | null;
  score: number | null;
  market_score: number | null;
  market_advice: string | null;
  reasons: string[];
  risks: string[];
  blocked: string | null;
  expires_on: string | null;
  status: string;
  filled: boolean;
  fill_date: string | null;
  fill_price: number | null;
  outcome: string | null;
  realized_pct: number | null;
  checked_at: string | null;
  /** F01：固定阶梯（生成日即可挂的固定价） */
  exit_rules?: Array<{
    tier: number;
    label: string;
    price: number;
    sell_fraction: number;
    stop_after: number;
  }>;
  /** F01：吊灯（需每日改单的浮动价） */
  trailing?: { distance: number; atr_multiple: number; enabled: boolean } | null;
  /** D1：replay 行情回放 / actual 用户真实成交 */
  outcome_source?: "replay" | "actual";
  actual_fill_price?: number | null;
  slippage_pct?: number | null;
}

export interface CalendarToday {
  today: string;
  is_trading_day: boolean;
  latest_trading_day: string;
  source: string;
}

export interface RecordTradePayload {
  code: string;
  side: Side;
  shares: number;
  price: number;
  fee?: number;
  trade_date?: string;
  asset_type?: AssetType;
  notes?: string;
  /** F03：关联计划；选中后后端会算滑点并要求标的与计划一致 */
  plan_id?: number;
  suggested_price?: number;
}

export interface RecordTradeResult {
  trade_id: number | null;
  amount: number;
  shares_after: number;
  cost_price_after: number;
}

export interface AdjustPositionPayload {
  code: string;
  /** 与 shares 二选一 */
  market_value?: number;
  shares?: number;
  /** 留空 = 保持原成本价 */
  cost_amount?: number;
  /** 留空 = 用最新收盘价/净值折算，取不到再退回原成本价 */
  price?: number;
  asset_type?: AssetType;
  note?: string;
}

export interface AdjustPositionResult {
  code: string;
  asset_type: AssetType;
  price: number;
  price_source: string;
  before: { shares: number; cost_price: number; market_value: number };
  after: { shares: number; cost_price: number; market_value: number };
  warnings: string[];
  note: string;
  position_removed: boolean;
}

export interface DeleteTradeResult {
  trade: Trade;
  position: Record<string, unknown> | null;
  position_removed: boolean;
  cost_estimated: boolean;
  note: string;
}

export class ApiError extends Error {
  status: number;
  code: string;
  details?: unknown;

  constructor(status: number, code: string, message: string, details?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

const JSON_HEADERS = { Accept: "application/json" };

export async function request<T>(
  path: string,
  init?: RequestInit,
): Promise<{ data: T; meta: Record<string, unknown> }> {
  let response: Response;
  try {
    response = await fetch(path, {
      ...init,
      headers: {
        ...JSON_HEADERS,
        ...(init?.body ? { "Content-Type": "application/json" } : {}),
        ...(init?.headers ?? {}),
      },
    });
  } catch {
    throw new ApiError(0, "network_error", "本地服务未响应，请确认后端已启动（127.0.0.1:8000）");
  }

  const raw = await response.text();
  let parsed: unknown = null;
  try {
    parsed = raw ? JSON.parse(raw) : null;
  } catch {
    throw new ApiError(response.status, "bad_response", "服务端返回了非 JSON 内容");
  }

  const body = parsed as
    | { data?: T; meta?: Record<string, unknown>; error?: { code?: string; message?: string; details?: unknown } }
    | null;

  if (!response.ok || body?.error) {
    const err = body?.error ?? {};
    throw new ApiError(
      response.status,
      err.code ?? "http_error",
      err.message ?? `请求失败（HTTP ${response.status}）`,
      err.details,
    );
  }
  return { data: body?.data as T, meta: body?.meta ?? {} };
}

/** 旧接口是裸 JSON（没有信封），这里统一成同样的返回形状。 */
async function legacyGet<T>(path: string): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, { headers: JSON_HEADERS });
  } catch {
    throw new ApiError(0, "network_error", "本地服务未响应，请确认后端已启动（127.0.0.1:8000）");
  }
  if (!response.ok) {
    throw new ApiError(response.status, "http_error", `请求失败（HTTP ${response.status}）`);
  }
  return (await response.json()) as T;
}

export const api = {
  // ---- 新 JSON API（信封在 api 层解掉，页面只拿业务数据） ----
  freshness: async (): Promise<Freshness> => (await request<Freshness>("/api/freshness")).data,

  /** 旧版看板健康检查（裸 JSON，不走 {data,meta} 信封） */
  health: async (): Promise<{ ok?: boolean; status?: string; [key: string]: unknown }> =>
    legacyGet<{ ok?: boolean; status?: string; [key: string]: unknown }>("/api/health"),

  /** 一键同步（afc sync + afc news fetch 的按钮版）：启动后台任务，进度走 syncStatus 轮询 */
  startSync: async (
    scope: "market" | "fund" | "watchlist" = "market",
  ): Promise<{ running: boolean; message: string }> =>
    (
      await request<{ running: boolean; message: string }>("/api/sync", {
        method: "POST",
        body: JSON.stringify({ scope }),
      })
    ).data,

  syncStatus: async (): Promise<SyncJobStatus> => (await request<SyncJobStatus>("/api/sync/status")).data,

  /** 一键刷新全部四类数据源（行情 → 股票快照 → 基金/ETF 快照 → 同类排名）。 */
  startRefreshAll: async (): Promise<{ running: boolean; message: string }> =>
    (await request<{ running: boolean; message: string }>("/api/refresh-all", { method: "POST" })).data,

  refreshAllStatus: async (): Promise<RefreshAllJobStatus> =>
    (await request<RefreshAllJobStatus>("/api/refresh-all/status")).data,

  /** 全量池新鲜度体检：选股 / 选基页在取池前调用。 */
  universeReadiness: async (assetTypes?: string[]): Promise<UniverseReadinessPayload> => {
    const search = new URLSearchParams();
    if (assetTypes?.length) search.set("asset_types", assetTypes.join(","));
    return (await request<UniverseReadinessPayload>(`/api/universe/readiness?${search.toString()}`)).data;
  },

  /**
   * 按需补齐全量池。`mode="auto"` 用于进入页面时自动触发一次；
   * `mode="manual"` 用于自动补完仍有缺口时用户手动点补齐。
   * 单并发与外部同步拦截在后端，409 会带缺口与当前状态。
   */
  ensureUniverse: async (params: { assetTypes?: string[]; mode?: "auto" | "manual" } = {}): Promise<UniverseEnsureResult> =>
    (
      await request<UniverseEnsureResult>("/api/universe/ensure", {
        method: "POST",
        body: JSON.stringify({
          asset_types: params.assetTypes,
          mode: params.mode ?? "auto",
        }),
      })
    ).data,

  /** 停止全源补齐（行情逐只检查；基金/ETF 快照步骤在本步骤结束后停止）。 */
  cancelRefreshAll: async (): Promise<{ cancelling: boolean; message: string }> =>
    (
      await request<{ cancelling: boolean; message: string }>("/api/refresh-all/cancel", {
        method: "POST",
      })
    ).data,


  stopSync: async (): Promise<{ stopping: boolean; message: string }> =>
    (await request<{ stopping: boolean; message: string }>("/api/sync/stop", { method: "POST" })).data,

  /**
   * 一键刷新全市场标的池（afc pick refresh 的按钮版）：基金/ETF/指数成分股的
   * 名录与收益，选股粗筛层的数据源。分钟级网络任务，**无停止**（底层抓取没有
   * 逐批回调，停止按钮会是假的——详见 app/web/universe_job.py）。
   */
  startUniverseRefresh: async (): Promise<{ running: boolean; message: string }> =>
    (await request<{ running: boolean; message: string }>("/api/universe/refresh", { method: "POST" })).data,

  universeRefreshStatus: async (): Promise<UniverseJobStatus> =>
    (await request<UniverseJobStatus>("/api/universe/refresh/status")).data,

  /**
   * 一键更新消息面（`afc news fetch` 的按钮版）：**只抓新闻**，不动行情。
   * 与横幅「立即刷新数据」的分工：那个是分钟级的全量同步，这个是几十秒的新闻抓取。
   * 同样**无停止**（逐源降级抓取没有逐源回调，详见 app/web/news_job.py）。
   */
  startNewsRefresh: async (): Promise<{ running: boolean; message: string }> =>
    (await request<{ running: boolean; message: string }>("/api/news/refresh", { method: "POST" })).data,

  newsRefreshStatus: async (): Promise<NewsJobStatus> =>
    (await request<NewsJobStatus>("/api/news/refresh/status")).data,

  /** 停止本地服务（仅回环地址 + 自定义确认头；非 afc web 启动的进程会返回 503）。 */
  shutdown: async (): Promise<{ stopping: boolean }> =>
    (
      await request<{ stopping: boolean }>("/api/shutdown", {
        method: "POST",
        headers: { "X-AFC-Exit": "1" },
      })
    ).data,

  trades: async (
    params: { limit?: number; offset?: number; code?: string; side?: Side } = {},
  ): Promise<{ items: Trade[]; meta: TradeListMeta }> => {
    const search = new URLSearchParams();
    if (params.limit != null) search.set("limit", String(params.limit));
    if (params.offset != null) search.set("offset", String(params.offset));
    if (params.code) search.set("code", params.code);
    if (params.side) search.set("side", params.side);
    const result = await request<Trade[]>(`/api/trades?${search.toString()}`);
    return { items: result.data, meta: result.meta as unknown as TradeListMeta };
  },

  recordTrade: async (payload: RecordTradePayload): Promise<RecordTradeResult> =>
    (
      await request<RecordTradeResult>("/api/positions/trade", {
        method: "POST",
        body: JSON.stringify(payload),
      })
    ).data,

  /** 人工校准持仓金额：不写成交流水，撤销需用返回的 before 状态反向校准。 */
  adjustPosition: async (payload: AdjustPositionPayload): Promise<AdjustPositionResult> =>
    (await request<AdjustPositionResult>("/api/positions/adjust", {
      method: "POST",
      body: JSON.stringify(payload),
    })).data,

  deleteTrade: async (tradeId: number): Promise<DeleteTradeResult> =>
    (await request<DeleteTradeResult>(`/api/trades/${tradeId}`, { method: "DELETE" })).data,

  plans: async (params: { kind?: Plan["kind"]; days?: number; alias?: string } = {}): Promise<Plan[]> => {
    const search = new URLSearchParams();
    if (params.kind) search.set("kind", params.kind);
    if (params.alias != null) search.set("alias", params.alias);
    // 后端拒绝 days>365（HTTP 400）；前端主动夹到合法区间，避免误触发
    if (params.days != null) {
      const days = Math.min(Math.max(Math.trunc(params.days), 0), 365);
      search.set("days", String(days));
    }
    return (await request<Plan[]>(`/api/plans?${search.toString()}`)).data;
  },

  trackPlan: async (
    planId: number,
    payload: { fill_price?: number; fill_date?: string },
  ): Promise<{ plan: Plan; tracked_at: string }> =>
    (
      await request<{ plan: Plan; tracked_at: string }>(`/api/plans/${planId}/track`, {
        method: "POST",
        body: JSON.stringify(payload),
      })
    ).data,

  // ---- 旧接口（裸 JSON，只读） ----
  positions: () => legacyGet<PositionsPayload>("/api/positions"),
  scoreHistory: (days = 250) => legacyGet<ScorePoint[]>(`/api/score?days=${days}`),
  calendarToday: () => legacyGet<CalendarToday>("/api/calendar/today"),

  // ---- 证据层（设计与后端冻结契约见 design-spec §14.6） ----
  newsEvents: async (
    params: { limit?: number; cursor?: string; date_from?: string; category?: string; q?: string } = {},
  ): Promise<NewsEventPage> => {
    const search = new URLSearchParams();
    if (params.limit != null) search.set("limit", String(params.limit));
    if (params.cursor) search.set("cursor", params.cursor);
    if (params.date_from) search.set("date_from", params.date_from);
    if (params.category) search.set("category", params.category);
    if (params.q) search.set("q", params.q);
    return (await request<NewsEventPage>(`/api/news/events?${search.toString()}`)).data;
  },

  newsDetail: async (id: number): Promise<{ news: NewsItem; event: NewsItem["event"]; entities: unknown[] }> =>
    (await request<{ news: NewsItem; event: NewsItem["event"]; entities: unknown[] }>(`/api/news/events/${id}`)).data,

  factor: async (days = 30): Promise<FactorSeries> =>
    (await request<FactorSeries>(`/api/news/factor?days=${days}`)).data,

  factorEval: async (): Promise<FactorEval> => (await request<FactorEval>("/api/news/factor/eval")).data,

  trials: async (params: { subject?: string; limit?: number } = {}): Promise<ResearchTrial[]> => {
    const search = new URLSearchParams();
    if (params.subject) search.set("subject", params.subject);
    if (params.limit != null) search.set("limit", String(params.limit));
    return (await request<{ items: ResearchTrial[] }>(`/api/research/trials?${search.toString()}`)).data.items;
  },

  createTrial: async (payload: {
    hypothesis: string;
    subject: string;
    config_json?: Record<string, unknown>;
    result_json?: Record<string, unknown>;
    verdict?: string;
    notes?: string;
  }): Promise<ResearchTrial> =>
    (await request<ResearchTrial>("/api/research/trials", { method: "POST", body: JSON.stringify(payload) })).data,

  audit: async (days = 30): Promise<{ findings: AuditFinding[]; checked: number; excluded: { rejected: number } }> =>
    (await request<{ findings: AuditFinding[]; checked: number; excluded: { rejected: number } }>(`/api/sim/audit?days=${days}`)).data,

  actionPlans: async (
    params: { plan_date?: string; status?: string } = {},
  ): Promise<{ items: ActionPlan[]; plan_date: string | null }> => {
    const search = new URLSearchParams();
    if (params.plan_date) search.set("plan_date", params.plan_date);
    if (params.status) search.set("status", params.status);
    return (await request<{ items: ActionPlan[]; plan_date: string | null }>(`/api/action-plans?${search.toString()}`))
      .data;
  },

  /**
   * 把一条可执行方案标记为「完成 / 取消」（design-spec §14.6 冻结契约：
   * pending → done|cancelled 幂等）。只改方案状态，**不产生成交**——
   * 真实持仓仍由「录成交」维护。
   */
  updateActionPlanStatus: async (
    planId: number,
    status: "done" | "cancelled" | "skipped",
  ): Promise<ActionPlan> =>
    (
      await request<{ plan: ActionPlan }>(`/api/action-plans/${planId}/status`, {
        method: "POST",
        body: JSON.stringify({ status }),
      })
    ).data.plan,

  // ---- 页面只读数据（app/web/api_pages.py + api_evidence.py） ----
  marketInstruments: async (): Promise<{ options: MarketInstrument[]; default_code: string }> =>
    (await request<{ options: MarketInstrument[]; default_code: string }>("/api/market/instruments")).data,

  klines: async (code: string, days = 250): Promise<MarketKlines> =>
    (await request<MarketKlines>(`/api/market/klines?code=${encodeURIComponent(code)}&days=${days}`)).data,

  signals: async (days = 30): Promise<{ items: SignalRow[]; days: number; trade_date: string | null }> =>
    (await request<{ items: SignalRow[]; days: number; trade_date: string | null }>(`/api/signals?days=${days}`)).data,

  scoreDetail: async (): Promise<ScoreDetail> => (await request<ScoreDetail>("/api/score/detail")).data,

  stocksList: async (): Promise<{ codes: string[]; summaries: StockSummaryRow[]; screening: StockScreeningRow[] }> =>
    (await request<{ codes: string[]; summaries: StockSummaryRow[]; screening: StockScreeningRow[] }>("/api/stocks")).data,

  backtest: async (params: {
    code?: string;
    strategy?: string;
    fast?: number;
    slow?: number;
    cash?: number;
  }): Promise<BacktestPayload> => {
    const search = new URLSearchParams();
    if (params.code) search.set("code", params.code);
    if (params.strategy) search.set("strategy", params.strategy);
    if (params.fast != null) search.set("fast", String(params.fast));
    if (params.slow != null) search.set("slow", String(params.slow));
    if (params.cash != null) search.set("cash", String(params.cash));
    return (await request<BacktestPayload>(`/api/backtest?${search.toString()}`)).data;
  },

  pick: async (params: { withNav?: boolean; assetTypes?: string[] } = {}): Promise<PickPayload> => {
    const search = new URLSearchParams();
    if (params.withNav) search.set("with_nav", "1");
    // asset_types 让 universe / screen / plans 落在同一个池子里：
    // 选股页传 ["stock"]，选基页传 ["fund", "etf"]，不传 = 全市场。
    if (params.assetTypes?.length) search.set("asset_types", params.assetTypes.join(","));
    return (await request<PickPayload>(`/api/pick?${search.toString()}`)).data;
  },

  /**
   * 一键生成计划（条件单 trade_plan + 可执行方案 action_plan），后台运行。
   * `mode` 省略 = 两条业务线都算（交易计划页用）；选股/选基页各自只传自己的线。
   */
  generatePlans: async (mode?: "stock" | "fund"): Promise<{ running: boolean; message: string }> =>
    (
      await request<{ running: boolean; message: string }>("/api/plans/generate", {
        method: "POST",
        body: JSON.stringify(mode ? { mode } : {}),
      })
    ).data,

  /** 计划生成任务状态（轮询）。 */
  planGenerateStatus: async (): Promise<PlanGenStatus> =>
    (await request<PlanGenStatus>("/api/plans/generate/status")).data,

  /** 持仓持续跟踪：标记已执行 + 实际持仓的卖出/加仓/减仓建议。 */
  tracking: async (): Promise<TrackingPayload> => (await request<TrackingPayload>("/api/tracking")).data,

  /**
   * 组合调整建议（F-TB2 新增 SPA 出口）。只读、不写库。
   * 除调仓建议外额外返回组合层风控字段：portfolio_vol_annualized /
   * portfolio_drawdown（按当前权重回溯的复制组合）/ drawdown_protect，
   * 以及方法披露与尾部风险画像 tail_risk。
   */
  portfolioAdvice: async (): Promise<PortfolioAdvice | null> =>
    (await request<PortfolioAdvice | null>("/api/portfolio-advice")).data,

  /**
   * 参数一致性闸门（只读）：准入结论 vs 生产配置 vs 标的池充足度。
   * 解决「验证的是一套、跑的是另一套」的静默脱节；不自动改配置。
   */
  paramConsistency: async (): Promise<ParamConsistencyPayload> =>
    (await request<ParamConsistencyPayload>("/api/param-consistency")).data,

  /**
   * 策略样本外检验结论（只读，不连库）。把 scripts/validate_strategies.py
   * 早已产出的 walk_forward.json / validation.json 的 p 值与 verdict 摆到台面上——
   * 胜率高 ≠ 期望收益显著为正。产物缺失时 available=false，绝不假装已检验。
   */
  validation: async (): Promise<ValidationPayload> =>
    (await request<ValidationPayload>("/api/validation")).data,

  simAccounts: async (): Promise<SimAccountsPayload> => (await request<SimAccountsPayload>("/api/sim/accounts")).data,

  /**
   * 单账户详情：状态 + 冻结池 + 持仓 + 最近成交/决策 + 权益曲线。
   * 池成员来自建仓日冻结快照，保证「为什么买了这只」事后仍可解释。
   */
  simAccount: async (account: string, days = 40): Promise<SimAccountDetail> => {
    const search = new URLSearchParams({ account });
    if (days != null) search.set("days", String(days));
    return (await request<SimAccountDetail>(`/api/sim/account?${search.toString()}`)).data;
  },

  /** 纸面台账：最后快照、落后交易日、缺口；补记不等于当日实时冻结。 */
  paperStatus: async (): Promise<PaperStatus> => (await request<PaperStatus>("/api/paper/status")).data,

  /** 一键补齐：按交易日重放模拟仓结算并补快照（幂等）。 */
  paperCatchUp: async (): Promise<PaperCatchUpResult> =>
    (await request<PaperCatchUpResult>("/api/paper/catch-up", { method: "POST" })).data,

  /** E 账户条件单跟单：冻结参数的真实撮合台账 + 短板诊断（与绩效对比口径不同）。 */
  simAdvice: async (account?: string): Promise<AdviceFollowPayload> => {
    const search = new URLSearchParams();
    if (account) search.set("account", account);
    const query = search.toString();
    return (await request<AdviceFollowPayload>(`/api/sim/advice${query ? `?${query}` : ""}`)).data;
  },

  simJournal: async (params: { account?: string; code?: string; days?: number } = {}): Promise<JournalPayload> => {
    const search = new URLSearchParams();
    if (params.account) search.set("account", params.account);
    if (params.code) search.set("code", params.code);
    if (params.days != null) search.set("days", String(params.days));
    return (await request<JournalPayload>(`/api/sim/journal?${search.toString()}`)).data;
  },

  simPosition: async (
    code: string,
    account?: string,
  ): Promise<{ account: string; code: string; detail: Record<string, unknown> | null }> => {
    const search = new URLSearchParams({ code });
    if (account) search.set("account", account);
    return (
      await request<{ account: string; code: string; detail: Record<string, unknown> | null }>(
        `/api/sim/position?${search.toString()}`,
      )
    ).data;
  },

  /** 模拟仓实验列表（R8）：只读聚合，臂进度已算好。 */
  labExperiments: async (limit = 20): Promise<LabExperimentsPayload> =>
    (await request<LabExperimentsPayload>(`/api/sim/lab/experiments?limit=${limit}`)).data,

  /** 后台实验运行器状态（前端只在 running 时轮询）。 */
  labRunStatus: async (): Promise<LabRunStatus> => (await request<LabRunStatus>("/api/sim/lab/run/status")).data,

  /** 启动一个实验的后台回放；已 done 的臂会跳过（幂等）。 */
  startLabRun: async (experimentId: string): Promise<LabRunStatus> =>
    (
      await request<LabRunStatus>(
        `/api/sim/lab/experiments/${encodeURIComponent(experimentId)}/run`,
        { method: "POST" },
      )
    ).data,

  /** 按已写入指标做三态判定与 DSR（同步，不跑回测）。 */
  evaluateLabExperiment: async (experimentId: string): Promise<LabEvaluatePayload> =>
    (
      await request<LabEvaluatePayload>(
        `/api/sim/lab/experiments/${encodeURIComponent(experimentId)}/evaluate`,
        { method: "POST" },
      )
    ).data,

  reports: async (
    limit = 120,
  ): Promise<{ items: ReportItem[]; latest: { trade_date: string; content_md?: string } | null }> =>
    (
      await request<{ items: ReportItem[]; latest: { trade_date: string; content_md?: string } | null }>(
        `/api/reports?limit=${limit}`,
      )
    ).data,

  settings: async (): Promise<SettingsPayload> => (await request<SettingsPayload>("/api/settings")).data,

  /**
   * 数据质量（最近 90 天窗口，旧接口裸 JSON）。
   *
   * 从 `/api/settings` 拆出来按 Tab 懒加载：这个查询要扫 daily_bars
   * （90 天窗口约 2 秒），塞进设置页首屏会让每次进设置都白等。
   */
  quality: (days = 90) => legacyGet<Record<string, unknown>>(`/api/quality?days=${days}`),

  /** 补深任务进度（旧接口裸 JSON）。同样从 /api/settings 拆出，按 Tab 懒加载。 */
  deepenStatus: () => legacyGet<Record<string, unknown>>("/api/deepen/status"),

  /** 单份日报正文（旧接口，裸 JSON） */
  reportByDate: (tradeDate: string) => legacyGet<Record<string, unknown>>(`/api/reports/${tradeDate}`),

  /**
   * 给某天的日报生成「今日要点」（L3 叙述层）。
   * 未启用大模型 → 409 llm_disabled；数字守卫拒收 → 422（正文不会写入）。
   */
  narrateReport: async (
    tradeDate: string,
    force = false,
  ): Promise<{ status: string; trade_date: string; narrative_md: string; record: Record<string, unknown> }> =>
    (
      await request<{
        status: string;
        trade_date: string;
        narrative_md: string;
        record: Record<string, unknown>;
      }>(`/api/reports/${encodeURIComponent(tradeDate)}/narrate`, {
        method: "POST",
        body: JSON.stringify({ force }),
      })
    ).data,
};

export type PaperStatus = {
  paper_start: string;
  last_snapshot: string | null;
  latest_data_day: string | null;
  lag_trading_days: number;
  pending_trading_days: number;
  fillable_days: string[];
  gaps: string[];
  settle_horizon: string | null;
  blocked_laggards: string;
  settle_source: string | null;
  covered_days: number;
  note: string;
};

export type PaperCatchUpResult = {
  lag_before: number;
  lag_after: number;
  filled_days: string[];
  written: number;
  gaps: string[];
  sim: Array<{ accounts: number; advanced_days: number; notes: string[] }>;
  after: PaperStatus;
  note: string;
};

// ---------------------------------------------------------------------------
// 运维中心（/api/ops）
// ---------------------------------------------------------------------------

/** 一个可点击的运维操作：说明、影响面、耗时、前置条件、是否危险/可停。 */
export interface OperationSpec {
  id: string;
  title: string;
  action_label: string;
  summary: string;
  affects: string;
  eta: string;
  prerequisites: string;
  danger: boolean;
  can_stop: boolean;
  running: boolean;
  last_run: OpsHistoryEntry | null;
}

export interface OpsHistoryEntry {
  op_id: string | null;
  title: string;
  status: "ok" | "failed" | "stopped" | "unknown";
  started_at: string | null;
  finished_at: string | null;
  seconds: number;
  summary: string;
  error: string | null;
}

export interface OpsCurrent {
  op_id: string;
  title: string;
  started_at: string;
  message: string;
  delegate: string | null;
  can_stop: boolean;
  done: number | null;
  total: number | null;
  elapsed_seconds: number;
  progress: number | null;
}

export interface SchedulerJobRow {
  id: string;
  name: string;
  next_run: string | null;
}

export interface SchedulerRun {
  job_id: string;
  scheduled_at: string | null;
  started_at: string | null;
  status: "ok" | "failed" | "missed";
  late_seconds: number | null;
  result: string;
  error: string | null;
}

export interface SchedulerStatus {
  running: boolean;
  configured_enabled: boolean;
  source: string;
  started_at: string | null;
  jobs: SchedulerJobRow[];
  recent: SchedulerRun[];
  schedule: Array<{ time?: string; label?: string; [key: string]: unknown }>;
  last_run: SchedulerRun | null;
  note: string;
}

export interface OpsStatus {
  running: boolean;
  current: OpsCurrent | null;
  history: OpsHistoryEntry[];
  other: {
    source: string;
    label: string;
    message: string;
    elapsed_seconds: number;
  } | null;
  scheduler: SchedulerStatus;
  server_time: string;
}

export interface OpsDataRow {
  key: string;
  label: string;
  table: string;
  latest: string | null;
  lag: number;
  level: "ok" | "warn" | "stale";
  detail: string;
}

export interface OpsDataStatus {
  expected_trade_date: string | null;
  rows: OpsDataRow[];
  as_of: string;
}

export const opsApi = {
  catalog: async (): Promise<{ operations: OperationSpec[]; scheduler: SchedulerStatus }> =>
    (await request<{ operations: OperationSpec[]; scheduler: SchedulerStatus }>("/api/ops/catalog")).data,

  status: async (): Promise<OpsStatus> => (await request<OpsStatus>("/api/ops/status")).data,

  dataStatus: async (): Promise<OpsDataStatus> =>
    (await request<OpsDataStatus>("/api/ops/data-status")).data,

  run: async (opId: string, confirm = false): Promise<{ message: string; state: OpsStatus }> =>
    (
      await request<{ message: string; state: OpsStatus }>(`/api/ops/${opId}/run`, {
        method: "POST",
        body: JSON.stringify({ confirm }),
      })
    ).data,

  stop: async (): Promise<{ message: string }> =>
    (await request<{ message: string }>("/api/ops/stop", { method: "POST" })).data,

  scheduler: async (): Promise<SchedulerStatus> =>
    (await request<SchedulerStatus>("/api/ops/scheduler")).data,

  startScheduler: async (): Promise<{ message: string; state: SchedulerStatus }> =>
    (
      await request<{ message: string; state: SchedulerStatus }>("/api/ops/scheduler/start", {
        method: "POST",
      })
    ).data,

  stopScheduler: async (): Promise<{ message: string; state: SchedulerStatus }> =>
    (
      await request<{ message: string; state: SchedulerStatus }>("/api/ops/scheduler/stop", {
        method: "POST",
      })
    ).data,
};
