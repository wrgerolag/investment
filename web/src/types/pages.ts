/** 页面级数据类型。字段与后端只读端点一一对应（后端原样透传，这里不改名）。 */

export interface MarketInstrument {
  code: string;
  type: string;
  name: string;
}

export interface MarketKlines {
  code: string;
  name: string;
  type: string;
  mode: "bar" | "nav";
  adjust?: string;
  dates: string[];
  closes: Array<number | null>;
  candles: Array<Array<number | null>>;
  volume: Array<number | null>;
  ma: Record<string, Array<number | null>>;
  acc?: Array<number | null>;
}

export interface SignalRow {
  trade_date: string;
  code: string;
  name?: string;
  signal_type: string;
  score?: number | null;
  reason?: string | null;
  strategy?: string;
  price?: number | null;
  close?: number | null;
  [key: string]: unknown;
}

export interface ScoreFactor {
  name: string;
  score: number | null;
  weight: number | null;
  note: string | null;
  /** True = 样本不足，未参与加权（整行置灰 + 「未计入」徽章） */
  excluded?: boolean;
}

export interface ScoreDetail {
  latest: {
    trade_date: string;
    total_score: number | null;
    position_advice: string | null;
    factors: ScoreFactor[];
    detail: Record<string, unknown> | null;
    warnings: string[];
    advice_fn?: string | null;
  } | null;
  history: Array<{
    trade_date: string;
    total_score: number | null;
    trend_score?: number | null;
    volume_score?: number | null;
    valuation_score?: number | null;
    capital_score?: number | null;
    sentiment_score?: number | null;
    position_advice?: string | null;
  }>;
  thresholds: { attack?: number; defend?: number };
}

export interface FundSummaryRow {
  code?: string;
  name?: string;
  [key: string]: unknown;
}

export interface StockSummaryRow {
  code?: string;
  name?: string;
  category?: string;
  last_price?: number | null;
  price_date?: string | null;
  days?: number;
  ret_1y?: number | null;
  annual_return?: number | null;
  max_drawdown?: number | null;
  sharpe?: number | null;
  volatility?: number | null;
  [key: string]: unknown;
}

export interface StockScreeningRow {
  code?: string;
  name?: string;
  score?: number | null;
  ret_1y?: number | null;
  annual_return?: number | null;
  sharpe?: number | null;
  max_drawdown?: number | null;
  passed?: boolean;
  reasons?: string[];
  [key: string]: unknown;
}

export interface BacktestPayload {
  options: string[];
  selected: string;
  /** 019：strategy 在顶层，不在 params 里；params 只有 fast/slow/cash */
  strategy?: string;
  params: { fast: number; slow: number; cash: number };
  /** 指标是平铺在 result 上的（total_return / sharpe / max_drawdown…），不是 result.metrics */
  result: {
    code?: string;
    strategy?: string;
    trades?: unknown[];
    equity_curve?: Array<Record<string, unknown>>;
    [key: string]: unknown;
  } | null;
  comparison: unknown[];
}

export interface PickPayload {
  universe: Record<string, unknown>;
  market: Record<string, unknown> | null;
  plans: Array<Record<string, unknown>>;
  coverage: Record<string, unknown>;
  /** ETF 收益覆盖不足时后端给出的独立告警（覆盖率 <20%） */
  coverage_warning?: string;
  /** 方案 score 与粗筛 score 不同源，不可直接比较 */
  "方案口径"?: string;
  /**
   * 筛选候选（含「智能选基金」的粗筛/精算结果）。后端实际给的键：
   * - 「层级计数」：池子总数 / 池子行数 / 收益字段缺失未入SQL / 非正常状态剔除 /
   *   历史日线不足剔除 / 进入窗口筛选 / 窗口过滤剔除 / 通过粗筛 / 反追高剔除 /
   *   评分通过（截断前）/ 截断后候选 / 完成精算（逐层真实计数，019 H-3）
   * - 「参数」：15 项筛选与精算阈值（风险指标窗口（年）/ 最少同类样本 /
   *   股票最少历史天数 / 排除非正常状态 / 最短历史日线 …），后端按配置下发
   * - 「4433口径」：本次候选排名口径说明；「说明」：含 IC 实证告警与数据缺口告警
   * - 「候选」：每只标的带 rank_scope / rank_as_of / pass_4433 / rank_note
   */
  screen?: Record<string, unknown> | null;
}

/** 一键计划生成任务状态（镜像后端 PlanGenStatus）。 */
export interface PlanGenStatus {
  running: boolean;
  started_at?: string | null;
  finished_at?: string | null;
  message?: string;
  error?: string | null;
  action_message?: string;
  action_ok?: boolean;
  /** 最近一次心跳；配合 900s 看门狗判断任务是否卡死 */
  last_progress_at?: string | null;
  /** 看门狗判定超时（后端会停止轮询并给出原因） */
  timed_out?: boolean;
  summary?: {
    trade_plan?: number;
    action_plan?: number;
    mode?: string;
    by_kind?: Record<string, number>;
    seconds?: number;
    /** 硬闸锚定哪一层；目前恒为 execution（执行层），排名层只披露 */
    gate?: string;
    /** 被硬闸拦下时的原因分类与完整口径 */
    blocked_by?: string;
    level?: string;
    detail?: string;
    /** 排名层（全市场快照）是否落后：生成照常，但入选顺序基于旧快照 */
    ranking_stale?: boolean;
    ranking_note?: string;
    [key: string]: unknown;
  } | null;
}

/** 持仓持续跟踪的单条建议（镜像后端 holding_advisor）。 */
export interface TrackingItem {
  source: "plan" | "holding";
  /** 来自「标记已执行的条件单」时带回计划 id，用于在条件单与跟踪之间下钻。 */
  plan_id?: number | null;
  code: string;
  name: string | null;
  asset_type: string;
  action: string;
  action_label: string;
  tone: string;
  urgency: string;
  reason: string;
  price: number | null;
  atr: number | null;
  fill_price: number | null;
  pnl_since_fill: number | null;
  entry_trigger: number | null;
  entry_limit: number | null;
  stop_price: number | null;
  take_profit: number[];
  plan_date: string | null;
  fill_date: string | null;
  current_weight: number | null;
  target_weight: number | null;
}

export interface TrackingPayload {
  items: TrackingItem[];
  market_score: number | null;
  generated_at: string;
  counts: Record<string, number>;
  sources: { plan_executed: number; holding: number };
}

export interface SimAccount {
  account_id: string;
  id?: string;
  name?: string;
  strategy?: string;
  enabled?: boolean;
  initial_cash?: number;
  cash?: number;
  equity?: number;
  metrics?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface SimAccountsPayload {
  accounts: SimAccount[];
  event_account_blocked: boolean;
  gate: import("./evidence").Gate;
  benchmark: string | null;
}

/** 池成员：股票/ETF 来自日线（带流动性统计），场外基金来自净值序列。 */
export interface SimPoolMember {
  code: string;
  name?: string | null;
  asset_type?: string | null;
  category?: string | null;
  amount_avg?: number | null;
  bars?: number | null;
  first_date?: string | null;
  last_date?: string | null;
  source?: "bars" | "nav" | string | null;
}

/**
 * 账户的标的池。
 *
 * `dynamic` = 配置了 pool 的账户，members 来自**冻结快照**（建仓日的选池结果），
 * 不是现算的——详情页看到的池子必须就是它实际交易的池子。
 * `fixed` / `advice` = 老账户手写 universe，没有排序口径。
 */
export interface SimAccountUniverse {
  kind: "dynamic" | "fixed" | "advice";
  as_of?: string | null;
  spec?: Record<string, unknown> | null;
  stats?: Record<string, unknown> | null;
  /** 冻结池的完整成员数（members 可能被截断，全市场池有几千只） */
  member_count?: number;
  members_truncated?: boolean;
  members: SimPoolMember[];
}

export interface SimAccountTradeRow {
  trade_date: string;
  code: string;
  name?: string | null;
  side: "buy" | "sell" | string;
  price?: number | null;
  shares?: number | null;
  amount?: number | null;
  total_fee?: number | null;
  commission?: number | null;
  stamp_tax?: number | null;
  transfer_fee?: number | null;
  pnl?: number | null;
  reason?: string | null;
  regime?: string | null;
}

export interface SimAccountDecisionRow {
  trade_date: string;
  regime?: string | null;
  regime_label?: string | null;
  equity?: number | null;
  drawdown?: number | null;
  position_count?: number | null;
  targets?: Record<string, number> | null;
  skipped?: unknown[] | null;
  notes?: string | null;
}

export interface SimAccountPositionRow {
  code: string;
  name?: string | null;
  asset_type?: string | null;
  shares: number;
  sellable?: number | null;
  cost_price: number;
  highest_price?: number | null;
  last_price?: number | null;
  price_date?: string | null;
  /** market = 有行情；cost_fallback = 缺行情时市值退化为成本价（不可当真实市值看） */
  price_source?: "market" | "cost_fallback" | string;
  market_value?: number | null;
  unrealized?: number | null;
  unrealized_pct?: number | null;
}

export interface SimAccountEquityPoint {
  trade_date: string;
  cash?: number | null;
  market_value?: number | null;
  equity: number;
  drawdown?: number | null;
  position_count?: number | null;
}

export interface SimAccountStrategy {
  name?: string;
  label?: string;
  description?: string;
  params?: Record<string, unknown>;
  /** 默认值 + 账户覆写合并后的生效参数（后端从 params_json 还原）。 */
  params_effective?: Record<string, unknown>;
  /** 相对策略默认值被账户改过的参数名。 */
  overrides?: string[];
  source_note?: string;
}

/** 账户下拉/台账共用：只有 id + 展示名 + 策略，不再暴露一堆内部字段。 */
export interface SimAccountOption {
  id: string;
  name?: string | null;
  strategy?: string | null;
}

/** GET /api/sim/account：单账户详情页的唯一数据出口。 */
export interface SimAccountDetail {
  account: SimAccount;
  strategy: SimAccountStrategy | null;
  metrics: Record<string, unknown> | null;
  universe: SimAccountUniverse | null;
  positions: SimAccountPositionRow[];
  trades: SimAccountTradeRow[];
  decisions: SimAccountDecisionRow[];
  equity_series: SimAccountEquityPoint[];
  equity_points: number;
  window_days: number;
  accounts: SimAccountOption[];
}

/** GET /api/sim/lab/experiments 的单条摘要（臂进度已由后端聚合）。 */
export interface LabExperimentSummary {
  experiment_id: string;
  name: string;
  hypothesis: string;
  kpi: string;
  decision_rule: string;
  pool: string;
  window_start: string | null;
  window_end: string | null;
  initial_cash: number | null;
  status: string;
  sample_out: boolean;
  created_at: string | null;
  arms: number;
  arms_done: number;
  arms_failed: number;
}

export interface LabExperimentsPayload {
  items: LabExperimentSummary[];
  total: number;
  limit: number;
}

/** POST /api/sim/lab/experiments/{id}/run 返回的本轮回放结果。 */
export interface LabRunResult {
  experiment_id: string;
  status: string;
  n_ran: number;
  n_skipped: number;
  n_failed: number;
  stopped_by: string | null;
  elapsed_seconds: number;
  notes: string[];
}

/** GET /api/sim/lab/run/status：后台运行器状态（前端轮询它）。 */
export interface LabRunStatus {
  running: boolean;
  experiment_id: string | null;
  started_at: string | null;
  finished_at: string | null;
  result: LabRunResult | null;
  error: string | null;
}

export interface LabEvaluateArm {
  account_id: string;
  status: string;
  verdict: string;
  verdict_label: string;
  total_return: number | null;
  excess_return: number | null;
  sharpe: number | null;
  dsr: number | null;
  reasons: string[];
}

export interface LabEvaluateSummary {
  experiment_id: string;
  n_arms: number;
  n_done: number;
  n_evaluated: number;
  mean_total_return: number | null;
  mean_excess_return: number | null;
  mean_dsr: number | null;
  dsr_threshold: number;
  best_arm: Record<string, unknown> | null;
  verdicts: Record<string, number>;
}

/** POST /api/sim/lab/experiments/{id}/evaluate：三态判定 + DSR，不跑回测。 */
export interface LabEvaluatePayload {
  experiment_id: string;
  arms: LabEvaluateArm[];
  summary: LabEvaluateSummary;
}

/** 短板判定的性质：结构性事实小样本也成立；统计结论需已平仓 >= 30 条才由后端输出。 */
export interface AdviceWeakness {
  code: string;
  label: string;
  detail: string;
  kind: "structural" | "statistical" | "insufficient" | string;
}

export interface AdviceOpenPosition {
  code: string;
  name?: string;
  shares?: number;
  cost_price?: number;
  /** 拿不到最新价时为 null——此时浮盈必须显示「—」，不能当 0 */
  price?: number | null;
  unrealized_pct?: number | null;
}

export interface AdviceDiagnostics {
  adopted: number;
  pending: number;
  open: number;
  closed: number;
  /** 过期未触发：没成交就没有仓位，**不计入胜率分母** */
  expired_not_filled: number;
  cancelled: number;
  fill_rate: number | null;
  outcomes: Record<string, number>;
  win_rate: number | null;
  profit_factor: number | null;
  /** 期望**收益率**（小数），不是金额 */
  expectancy: number | null;
  avg_win: number | null;
  avg_loss: number | null;
  realized_amount: number;
  gross_realized: number;
  fees_paid: number;
  turnover: number;
  fee_drag: number | null;
  rejects: { total: number; by_class: Record<string, number>; labels: Record<string, string> };
  open_positions: {
    count: number;
    unrealized_amount: number;
    unrealized_pct: number | null;
    positions: AdviceOpenPosition[];
  };
  sample_warning: string | null;
  weaknesses: AdviceWeakness[];
  weakness_kinds: Record<string, string>;
  notes: string[];
}

export interface AdviceOrderRow {
  plan_id: number;
  plan_date: string;
  code: string;
  name?: string;
  kind?: string;
  status: string;
  outcome?: string | null;
  entry_trigger?: number | null;
  stop_price?: number | null;
  expires_on?: string | null;
  fill_date?: string | null;
  fill_price?: number | null;
  filled_shares?: number | null;
  cost_basis?: number | null;
  realized_pct?: number | null;
  realized_amount?: number | null;
  tier?: number;
  reject_count?: number;
  last_reject_reason?: string | null;
  reject_class_label?: string | null;
  notes?: string | null;
  [key: string]: unknown;
}

export interface AdviceFollowPayload {
  account: {
    id: string;
    name?: string;
    configured?: boolean;
    initial_cash?: number | null;
    cash?: number | null;
    equity?: number | null;
    last_settle_date?: string | null;
    total_return?: number | null;
  };
  config: {
    enabled: boolean;
    auto_adopt: boolean;
    initial_cash: number;
    max_positions: number;
    per_position_cap: number;
    max_invested: number;
  };
  diagnostics: AdviceDiagnostics;
  orders: AdviceOrderRow[];
  /** 中文标签由后端给，前端不再自维护一套译名 */
  labels: {
    status: Record<string, string>;
    outcome: Record<string, string>;
    reject: Record<string, string>;
  };
}

export interface JournalDay {
  trade_date: string;
  account_id?: string;
  regime?: string | null;
  /** 市场状态中文名（后端 REGIME_LABELS）；缺失时前端退回 regime 原值 */
  regime_label?: string | null;
  equity?: number | null;
  cash?: number | null;
  trades?: unknown[];
  skipped?: unknown[];
  [key: string]: unknown;
}

export interface JournalPayload {
  account: string;
  /** 账户列表带名字与策略：只给 id 时下拉里全是 A-trend-guard 这种机器码。 */
  accounts: SimAccountOption[];
  days: JournalDay[];
  stats: Record<string, unknown>;
}

export interface ReportItem {
  trade_date: string;
  created_at?: string;
  size?: number;
  /** 这份日报有没有「今日要点」叙述（数字守卫通过后才会写入） */
  has_narrative?: boolean;
  [key: string]: unknown;
}

export interface SettingsPosition {
  id?: number;
  code: string;
  name?: string | null;
  asset_type?: string | null;
  shares?: number | null;
  cost_price?: number | null;
  buy_date?: string | null;
  target_weight?: number | null;
  notes?: string | null;
  [key: string]: unknown;
}

/** 一条调仓建议（只建议，不下单；镜像 app/schemas.py::TradeSuggestion）。 */
export interface TradeSuggestion {
  code: string;
  name?: string;
  asset_type?: string;
  action?: "buy" | "sell" | "hold" | "add" | "reduce";
  current_weight?: number;
  target_weight?: number;
  weight_gap?: number;
  amount?: number;
  shares_hint?: number;
  price?: number | null;
  reason?: string;
}

/** 基金筛选结果的一行（镜像 app/schemas.py::FundScreeningRow）。 */
export interface FundScreeningRow {
  code: string;
  name?: string;
  start_date?: string | null;
  end_date?: string | null;
  /** 样本天数：「样本是否够」的唯一依据，<60 天必须显式标注 */
  days?: number;
  total_return?: number;
  annual_return?: number;
  max_drawdown?: number;
  volatility?: number;
  sharpe?: number | null;
  return_1y?: number | null;
  return_2y?: number | null;
  return_3y?: number | null;
  return_5y?: number | null;
  rank_1y?: number | null;
  rank_2y?: number | null;
  rank_3y?: number | null;
  rank_total_1y?: number | null;
  rank_total_2y?: number | null;
  rank_total_3y?: number | null;
  rank_scope?: "peer_market" | "pool" | "unknown" | "expired";
  rank_as_of?: string | null;
  pass_4433?: boolean;
  reasons?: string[];
  /** U2：4433 逐窗口判定明细（仅 peer_market 口径填充），供「过了哪几关」展示 */
  rank_windows?: RankWindow[];
  score?: number;
  passed_quality?: boolean;
  reject_reasons?: string[];
  score_detail?: Record<string, number>;
  /** 后端可能追加字段，页面按原样透传 */
  [key: string]: unknown;
}

/** 4433 单窗口判定明细（镜像后端 FundScreeningRow.rank_windows / annotate.windows）。 */
export interface RankWindow {
  label: string;
  months: number;
  threshold: number;
  rank: number | null;
  total: number | null;
  percentile: number | null;
  /** null = 未判定（缺失/样本不足）；true/false = 达标与否 */
  ok: boolean | null;
  status: "pass" | "fail" | "missing" | "small_sample";
}

/** 历史情景压力测试的单个情景（数据不覆盖时 available=false）。 */
export interface TailRiskScenario {
  name: string;
  window: string;
  actual_window?: string;
  available: boolean;
  reason?: string;
  return: number | null;
  covered_weight?: number;
}

/** 尾部风险画像（/api/portfolio-advice 的 tail_risk；历史模拟 + 自举蒙特卡洛）。 */
export interface TailRiskPayload {
  as_of: string | null;
  window_days: number;
  observations: number;
  coverage: number;
  var_95_daily: number | null;
  cvar_95_daily: number | null;
  var_99_daily: number | null;
  cvar_99_daily: number | null;
  distribution: { skew: number | null; excess_kurtosis: number | null };
  monte_carlo: {
    method: string;
    paths: number;
    horizon_days: number;
    seed: number;
    percentiles: Record<string, number>;
    prob_loss_gt_15pct: number;
    prob_loss_gt_30pct: number;
  } | null;
  stress: TailRiskScenario[];
  stress_correlation: {
    normal_avg: number;
    stress_avg: number;
    delta: number;
    stress_days: number;
    window_days: number;
    tail_quantile: number;
  } | null;
  notes: string[];
}

/** 组合调整建议（镜像后端 /api/portfolio-advice；F-TB2 新增组合层风控字段）。 */
export interface PortfolioAdvice {
  trade_date: string;
  total_score: number;
  advice: string;
  target_stock_weight: number;
  target_fund_weight: number;
  current_stock_weight: number;
  current_fund_weight: number;
  total_value: number;
  rebalance_triggered: boolean;
  trigger_reason: string;
  /** F-TB2：组合年化波动率，无数据时为 null */
  portfolio_vol_annualized: number | null;
  /** F-TB2：组合回撤（按当前权重回溯的复制组合），无数据时为 null */
  portfolio_drawdown: number | null;
  /** 波动估计方法：covariance_shrinkage / sum_weighted_vol / single_series / unavailable */
  portfolio_vol_method: string | null;
  /** 回撤估计方法：replica_current_weights / unavailable */
  portfolio_drawdown_method: string | null;
  /** 尾部风险画像（VaR/CVaR/蒙特卡洛/情景压力），数据不足为 null */
  tail_risk: TailRiskPayload | null;
  /** F-TB2：回撤硬止损已触发 → 组合进入防守（权益降到 defend_stock_cap） */
  drawdown_protect: boolean;
  suggestions: TradeSuggestion[];
  risks: string[];
  notes: string[];
}

/** 参数一致性闸门（/api/param-consistency）。 */
export interface ParamConsistencyPayload {
  checked_at: string;
  available: boolean;
  severity: "ok" | "expected" | "unknown" | "blocking";
  admission_verdict: string | null;
  admission_label: string | null;
  admission_generated_at: string | null;
  selected_generated_at: string | null;
  n_mismatches: number;
  mismatches: Array<{
    account: string;
    param: string;
    selected: unknown;
    config: unknown;
    in_config: boolean;
    in_effect: boolean | null;
    note?: string;
  }>;
  missing_params: Array<Record<string, unknown>>;
  ineffective_params: Array<Record<string, unknown>>;
  pool_warnings: Array<{
    account: string;
    strategy: string;
    universe_size: number;
    min_required: number;
    adequate: boolean;
    message: string;
  }>;
  /** 前向纸面晋级闸门：纸面未满天数时，训练段参数不得回接生产。 */
  promotion: {
    required_days: number;
    covered_days: number | null;
    paper_start: string | null;
    lag_trading_days: number | null;
    available: boolean;
    ready: boolean;
    message: string;
  };
  notes: string[];
  config_path: string;
  all_in_effect: boolean;
}

export interface SettingsPayload {
  config_path?: string;
  watchlist?: { stocks: string[]; etfs: string[]; indices: string[]; funds: string[] };
  positions?: SettingsPosition[];
  /** 再平衡规则摘要（rebalance_summary） */
  targets?: Record<string, unknown> | null;
  scoring?: Record<string, unknown> | null;
  data_sources?: Record<string, unknown> | null;
  strategy?: Record<string, unknown> | null;
  /** 只含脱敏连接串 safe_dsn()，**不含口令** */
  database?: { dsn?: string } | null;
  /** 定时任务列表：[{任务, 时间, 说明}] */
  schedule?: Array<Record<string, unknown>> | null;
  // 注意：quality / deepen 已从本接口拆出（两者各要扫一遍大表，约 2 秒）。
  // 分别走 `api.quality()`（/api/quality）与 `api.deepenStatus()`（/api/deepen/status），
  // 由设置页按 Tab 懒加载。
  calendar?: { source?: string; count?: number; min?: string; max?: string };
  sync_states?: Array<Record<string, unknown>>;
}

/** 样本外滚动检验逐 fold 表现（镜像 /api/validation walk_forward.folds）。 */
export interface ValidationFold {
  account: string;
  strategy: string;
  test_year: number;
  test_window: [string, string] | null;
  total_return: number | null;
  annual_return: number | null;
  /** 回撤沿用产物原值：负数表示回撤（sim/metrics 口径） */
  max_drawdown: number | null;
  sharpe: number | null;
  trades: number | null;
  win_rate: number | null;
  profit_factor: number | null;
  t_stat: number | null;
  p_value: number | null;
  significant_at_5pct: boolean | null;
}

/** 训练/验证/全区间分段评估（镜像 /api/validation holdout.valid / full）。 */
export interface ValidationSegment {
  account: string;
  strategy: string;
  segment: string;
  start: string | null;
  end: string | null;
  days: number | null;
  total_return: number | null;
  annual_return: number | null;
  max_drawdown: number | null;
  sharpe: number | null;
  trades: number | null;
  win_rate: number | null;
  profit_factor: number | null;
  t_stat: number | null;
  p_value: number | null;
  significant_at_5pct: boolean | null;
}

export interface ValidationWarning {
  type: string;
  diagnosis?: string;
  account?: string;
  param?: string;
  values?: unknown[];
  note?: string;
}

/** 样本外检验结论（镜像后端 /api/validation；只读，不重算）。 */
export interface ValidationPayload {
  /** 至少拿到 walk_forward 才为 true；false 时绝不假装已检验 */
  available: boolean;
  generated_at: string | null;
  walk_forward: {
    window: [string, string] | null;
    train_years: number | null;
    fold_count: number;
    rule: string | null;
    t_stat: number | null;
    p_value: number | null;
    significant_at_5pct: boolean | null;
    oos_mean_return: number | null;
    verdict: string | null;
    folds: ValidationFold[];
    warnings: ValidationWarning[];
  } | null;
  holdout: {
    train_window: [string, string] | null;
    valid_window: [string, string] | null;
    selection: Record<string, unknown> | null;
    oos_eval_count: number | null;
    valid: ValidationSegment[];
    full: ValidationSegment[];
  } | null;
  notes: string[];
}
