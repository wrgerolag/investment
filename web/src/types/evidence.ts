/**
 * 证据层类型（设计规范 v1.1 §14.6 冻结契约）。
 *
 * 三条不可动摇的约定：
 *  1. 观点方向与行情无关：direction 用 ＋ / − / ·，不用 ▲▼（见 EVENT_DIRECTION）。
 *  2. 「拿不到数」不是 0：TodayFactor 为 null、GateReason.current 为 null、
 *     FactorStatus 区分五种「没有」。
 *  3. 可执行性只有一个真相源（后端 rule + level + blocked），前端只做呈现映射。
 */

// ---------------------------------------------------------------------------
// 新闻事件与因子
// ---------------------------------------------------------------------------

export type NewsCategory = "宏观" | "市场" | "政策" | "行业" | "公司" | "海外";

export type Certainty = "confirmed" | "rumor" | "analyst" | "unknown";

/** 对 A 股整体的方向判断，不是价格涨跌 */
export type EventDirection = -1 | 0 | 1;

export interface NewsEventExtract {
  event_type: string;
  direction: EventDirection;
  /** 1–3，用点数表达，不用颜色深浅 */
  magnitude: 1 | 2 | 3;
  certainty: Certainty;
  horizon_days: number | null;
  evidence_span: string | null;
}

export interface NewsItem {
  id: number;
  news_date: string;
  source: string;
  category: NewsCategory | string;
  title: string;
  url: string | null;
  summary: string | null;
  /** 0–100 关键词打分，**不是**模型置信度 */
  importance: number;
  keywords: string[];
  /** 未抽取时为 null —— 不等于「中性」 */
  event: NewsEventExtract | null;
}

export interface NewsEventPage {
  items: NewsItem[];
  next_cursor: string | null;
  /** 过滤后的总条数（不含游标），用于「已加载 X / 共 N 条」 */
  total: number;
  latest_news_date: string | null;
}

/** 因子「取不到」的六种原因，各自有不同颜色与下一步 */
export type FactorStatus =
  | "ok"
  | "no_events"
  | "not_fetched"
  | "not_extracted"
  | "few_events"
  | "insufficient_sample";

export interface FactorToday {
  trade_date: string;
  /** -1 ~ 1 */
  factor: number;
  n_events: number;
  source_version: string | null;
}

export interface FactorPoint {
  trade_date: string;
  factor: number;
  n_events: number;
}

export interface FactorMeta {
  /** 有事件的天数：**唯一口径**（当前提示词版本 + 当天事件数达标） */
  sample_days: number;
  /** 样本阈值（30 天），来自服务端，前端不写死 */
  threshold_days: number;
  /** 一天至少要几条事件才成因子 */
  min_events_per_day: number;
  /** 当前提示词版本：跨版本混算是假样本 */
  prompt_version: string;
  /** 本页「今日」对应的那一天 */
  target_date: string | null;
  /** 那天入库的新闻条数（抓取水位的可见证据） */
  news_count: number;
  /** 那天抽出的事件条数（当前版本） */
  event_count: number;
  latest_news_date: string | null;
  /** 那天最新一条新闻的发布时间 */
  latest_published_at: string | null;
  /** 最近一次因子物化时间 */
  factor_at: string | null;
  factor_mean: number | null;
  last_success_at: string | null;
  pipeline: { fetched: boolean; extracted: boolean };
}

export interface FactorSeries {
  status: FactorStatus;
  /** 当日无可用因子时必须是 null，绝不显示 0 */
  today: FactorToday | null;
  items: FactorPoint[];
  meta: FactorMeta;
}

export interface FactorThresholds {
  ic_min: number;
  p_max: number;
  precision_min: number;
  min_sample_days: number;
  min_labeled: number;
}

export type FactorVerdict = "pending" | "pass" | "fail" | "inconclusive";

export interface FactorEval {
  verdict: FactorVerdict;
  sample_days: number;
  /** 一天至少几条事件才算样本天（与 news_factor 同一口径） */
  min_events_per_day?: number;
  labeled_count: number;
  ic: number | null;
  t: number | null;
  p: number | null;
  precision: number | null;
  thresholds: FactorThresholds;
  reasons: string[];
}

// ---------------------------------------------------------------------------
// D 账户闸门：2 项前置 + 3 条否决线
// ---------------------------------------------------------------------------

export type GateState = "unconfigured" | "not_passed" | "stopped" | "running";

export type GateConditionKey = "sample_days" | "labeled_count" | "ic" | "p" | "precision";

export type GateConditionStatus = "pass" | "fail" | "insufficient";

export interface GateReason {
  key: GateConditionKey;
  /** 阈值：天数 / 条数 / 比率 */
  threshold: number;
  /** 前置不足时为 null —— 界面显示「—」，不是 ✗ */
  current: number | null;
  status: GateConditionStatus;
  unit: "ratio" | "days" | "count";
}

export interface Gate {
  state: GateState;
  reasons: GateReason[];
  trial_id: number | null;
}

// ---------------------------------------------------------------------------
// 研究台账
// ---------------------------------------------------------------------------

export interface ResearchTrial {
  id: number;
  hypothesis: string;
  /** 提示词迭代类记录的 subject 可以是 null */
  subject: string | null;
  verdict: FactorVerdict;
  /** 后端原样透传：键是中文（样本天数 / IC（时序） / 方向命中率 / 判定 / 说明…） */
  result_json: Record<string, unknown> | null;
  config_json: Record<string, unknown> | null;
  notes: string | null;
  created_at: string;
}

// ---------------------------------------------------------------------------
// 基金可执行性（9 值 rule）
// ---------------------------------------------------------------------------

export type PurchaseStatus = "open" | "limited" | "suspended" | "unknown";

/** 出徽章的 6 项 */
export type VisibleExecRule =
  | "suspended"
  | "daily_limit_exceeded"
  | "below_min"
  | "lock_period"
  | "unknown_status"
  | "stale_profile";

/** 静默的 3 项：只进详情 facts，不出徽章（否则徽章通胀） */
export type SilentExecRule = "limited_within" | "small_scale" | "young_fund";

export type ExecRuleId = VisibleExecRule | SilentExecRule;

export type ExecLevel = "blocked" | "warn";

export interface ExecRule {
  code: string;
  /** 保留字面量补全，同时容忍后端新增值（走 fail-closed 兜底） */
  rule: ExecRuleId | (string & {});
  level: ExecLevel;
  reason: string;
}

export interface Executability {
  /** 后端权威（新鲜资料口径）；前端经 resolveExec 做 stale 安全阀 */
  blocked: boolean;
  /** 已按优先级排序，且**不过滤静默项** */
  rules: ExecRule[];
  purchase_status: PurchaseStatus;
  redeem_status: string | null;
  daily_limit_cny: number | null;
  min_purchase_cny: number | null;
  lock_days: number | null;
  fee_rate: number | null;
  source: "akshare" | "manual" | string;
  fetched_at: string | null;
}

// ---------------------------------------------------------------------------
// 基金资料（/api/funds/profiles）
// ---------------------------------------------------------------------------

/**
 * 资料行可能不带 rules（后端只给状态字段）——页面用 `toExecutability()` 补齐，
 * 不要自己猜 blocked。
 */
export interface FundProfile {
  code: string;
  name: string | null;
  fund_type: string | null;
  company: string | null;
  manager: string | null;
  scale_cny: number | null;
  inception_date: string | null;
  purchase_status: PurchaseStatus;
  redeem_status: string | null;
  daily_limit_cny: number | null;
  min_purchase_cny: number | null;
  lock_days: number | null;
  fee_rate: number | null;
  source: string;
  fetched_at: string | null;
  blocked?: boolean;
  rules?: ExecRule[];
}

// ---------------------------------------------------------------------------
// 决策审计
// ---------------------------------------------------------------------------
export type AuditKind = "target_up_but_sold" | "exit_but_bought" | "target_up_no_action";

export type AuditSeverity = "high" | "medium";

export interface AuditFinding {
  account_id: string;
  trade_date: string;
  code: string;
  kind: AuditKind;
  label: string;
  detail: string;
  previous_weight: number | null;
  target_weight: number | null;
  net_shares: number | null;
  severity: AuditSeverity;
}

// ---------------------------------------------------------------------------
// 可执行方案
// ---------------------------------------------------------------------------

export type ActionKind = "open" | "dca" | "take_profit" | "reduce" | "hold" | "watch";

export type ActionStatus = "pending" | "done" | "expired" | "cancelled";

export interface ActionPlan {
  id: number;
  plan_date: string;
  action: ActionKind | string;
  code: string;
  name: string;
  asset_type: string;
  category: string | null;
  amount: number | null;
  suggested_weight: number | null;
  current_weight: number | null;
  dca_period: string | null;
  dca_amount: number | null;
  dca_times: number | null;
  trigger_type: string | null;
  trigger_value: number | null;
  stop_loss: number | null;
  take_profit: number | null;
  score: number | null;
  reason: string | null;
  risk: string | null;
  evidence_json: Record<string, unknown> | null;
  priority: number | null;
  status: ActionStatus | string;
  executability: Executability | null;
}

// ---------------------------------------------------------------------------
// 文案与语义映射（全站唯一实现）
// ---------------------------------------------------------------------------

/** 观点方向：符号必须先于颜色，颜色不单独承担含义 */
export const EVENT_DIRECTION: Record<
  EventDirection,
  { sign: string; text: string; tone: "evtpos" | "evtneg" | "evtneu" }
> = {
  1: { sign: "＋", text: "偏多", tone: "evtpos" },
  0: { sign: "·", text: "中性", tone: "evtneu" },
  [-1]: { sign: "−", text: "偏空", tone: "evtneg" },
};

export const CERTAINTY_LABEL: Record<Certainty, string> = {
  confirmed: "已确认",
  rumor: "传闻",
  analyst: "分析师",
  unknown: "未标注",
};

export const VERDICT_TEXT: Record<FactorVerdict, string> = {
  pending: "pending",
  pass: "pass",
  fail: "fail",
  inconclusive: "inconclusive",
};

export const FACTOR_STATUS_TEXT: Record<
  FactorStatus,
  { title: string; desc: string; tone: "ok" | "neutral" | "warn" | "info" | "muted" }
> = {
  ok: { title: "今日事件因子", desc: "", tone: "ok" },
  no_events: {
    title: "事件已抽取，因子未物化",
    desc: "当天抽出 ≥ 2 条事件但没有因子行，跑 afc llm factor build 补上。",
    tone: "warn",
  },
  few_events: {
    title: "当天事件太少",
    desc: "只抽出 1 条事件。单条事件的因子恒等于 ±1.0，那是样本残缺，不是「今天中性」。",
    tone: "muted",
  },
  not_fetched: {
    title: "新闻源未更新",
    desc: "当天一条新闻都没入库。点上方「立即刷新数据」或运行 afc news fetch。",
    tone: "warn",
  },
  not_extracted: {
    title: "已抓取，尚未抽取",
    desc: "新闻已入库，但事件抽取没跑过（抽取要调用大模型、按天成本计费，默认不自动跑）。",
    tone: "info",
  },
  insufficient_sample: {
    title: "样本不足",
    desc: "有事件的天数未满阈值，任何结论都不可当真。",
    tone: "warn",
  },
};

export const AUDIT_KIND_TEXT: Record<AuditKind, string> = {
  target_up_no_action: "目标上调却无动作",
  exit_but_bought: "目标清零却净买入",
  target_up_but_sold: "目标上调却净卖出",
};

export const ACTION_TEXT: Record<string, { text: string; tone: "red" | "green" | "gray" | "blue" }> = {
  open: { text: "建仓", tone: "red" },
  buy: { text: "买入", tone: "red" },
  add: { text: "加仓", tone: "red" },
  dca: { text: "定投", tone: "blue" },
  take_profit: { text: "止盈", tone: "green" },
  reduce: { text: "减仓", tone: "green" },
  exit: { text: "清仓", tone: "green" },
  sell: { text: "卖出", tone: "green" },
  hold: { text: "持有", tone: "gray" },
  watch: { text: "观察", tone: "gray" },
};

export const PLAN_STATUS_TEXT: Record<string, { text: string; tone: "amber" | "green" | "gray" | "red" }> = {
  pending: { text: "待执行", tone: "amber" },
  done: { text: "已完成", tone: "green" },
  filled: { text: "已执行", tone: "green" },
  executed: { text: "已执行", tone: "green" },
  expired: { text: "已过期", tone: "gray" },
  cancelled: { text: "已撤销", tone: "gray" },
  // F03-6：skipped 是「主动跳过」（看到了但决定不做），与「撤销」区分开
  skipped: { text: "已跳过", tone: "gray" },
  blocked: { text: "已拦截", tone: "red" },
};
