import { DataTable, type Column } from "./DataTable";

/** 表格里不适合塞的字段（长文本 / 嵌套） */
const SKIP = new Set(["summary", "content_md", "detail", "evidence_json", "config_json", "result_json", "notes"]);

const LABELS: Record<string, string> = {
  code: "代码",
  name: "名称",
  trade_date: "日期",
  nav_date: "净值日期",
  fund_type: "类型",
  company: "公司",
  manager: "经理",
  scale_cny: "规模",
  inception_date: "成立日",
  purchase_status: "申购状态",
  redeem_status: "赎回状态",
  daily_limit_cny: "日限额",
  min_purchase_cny: "起购",
  lock_days: "持有期",
  fee_rate: "费率",
  source: "来源",
  fetched_at: "抓取时间",
  return_1y: "近 1 年",
  return_3y: "近 3 年",
  sharpe: "夏普",
  max_drawdown: "最大回撤",
  volatility: "波动率",
  score: "评分",
  rank: "排名",
  // 4433 筛选（Funds 页显式指定列时用得到）
  rank_scope: "排名范围",
  rank_as_of: "排名截至",
  rank_1y: "近 1 年排名",
  rank_total_1y: "近 1 年同类总数",
  pass_4433: "通过 4433",
  passed_quality: "质量门槛",
  reasons: "依据",
  reject_reasons: "拒绝原因",
  signal_type: "信号",
  reason: "依据",
  strategy: "策略",
  total_return: "总收益",
  annual_return: "年化",
  turnover: "换手",
  fees: "费用",
  weight: "权重",
  amount: "金额",
  status: "状态",
  // 回测 / 选股 / 设置页透传字段
  side: "方向",
  price: "价格",
  shares: "股数",
  fee: "费用",
  equity: "权益",
  close: "收盘",
  position: "仓位",
  date: "日期",
  category: "分类",
  asset_type: "资产类型",
  target_weight: "目标权重",
  shares_held: "持有份额",
  cost_price: "成本价",
  buy_date: "买入日",
  data_type: "数据类型",
  adjust: "复权",
  last_date: "已同步至",
  last_success_at: "最近成功",
  retry_count: "重试",
  last_error: "最近错误",
  total: "总数",
  codes: "标的数",
  latest_trade_date: "最新交易日",
  bad_nav: "异常净值",
  latest_nav_date: "最新净值日",
  prev_date: "前一交易日",
  missing_days: "缺失交易日",
  n: "样本",
  days: "天数",
  end_date: "结束日",
  start_date: "起始日",
  // 019：模拟仓 / 成交流水 / 组合建议透传字段，缺标签时页面会直接显示英文原键，
  // 与「全中文界面 + 诚实标注」冲突。这里按后端真实键名补齐。
  // 注意 `shares` 已在上面定义为「股数」，不要重复（TS1117）。
  cash: "现金",
  pnl: "浮动盈亏",
  market_value: "市值",
  cost: "成本",
  total_fee: "累计费用",
  commission: "佣金",
  stamp_tax: "印花税",
  transfer_fee: "过户费",
  fee_ratio: "费用率",
  initial_cash: "初始资金",
  final_equity: "期末权益",
  final_cash: "期末现金",
  position_count: "持仓数",
  trade_count: "成交笔数",
  closed_trades: "平仓笔数",
  calmar: "卡玛比率",
  win_rate: "胜率",
  win_days_rate: "盈利天数占比",
  profit_factor: "盈亏因子",
  plan_id: "关联计划",
  suggested_price: "建议价",
  slippage_pct: "滑点",
  exec_source: "成交来源",
  urgency: "紧急度",
  action: "建议动作",
  weight_gap: "权重缺口",
  shares_hint: "参考份额",
  current_weight: "当前权重",
  enabled: "启用",
};

const SIDE_LABEL: Record<string, string> = { buy: "买入", sell: "卖出" };
/** 精确金额键：比 key.includes("fee") 之类安全，不会把 fee_rate 当钱。 */
const MONEY_KEYS = new Set([
  "cash", "equity", "amount", "price", "fee", "total_fee", "initial_cash",
  "final_equity", "final_cash", "market_value", "cost", "suggested_price",
  "fill_price", "stop_price", "take_profit",
]);
/** 小数比率键：这些后端给的是 0.111，展示要 11.10%。 */
const RATIO_KEYS = new Set(["volatility", "slippage_pct", "weight_gap", "fee_ratio"]);
/** 单价键：基金净值 1.2146 若按整数显示成 ¥1 会严重失真，保留 4 位小数。 */
const PRICE_KEYS = new Set(["price", "fill_price", "stop_price", "take_profit", "cost_price", "suggested_price"]);
/** 费用键：佣金 / 印花税常不足 1 元，取整会把 0.5 显示成 ¥1，保留 2 位。 */
const FEE_KEYS = new Set(["fee", "total_fee", "commission", "stamp_tax", "transfer_fee"]);

function isNumeric(value: unknown): boolean {
  return typeof value === "number" && Number.isFinite(value);
}

function renderValue(key: string, value: unknown): string {
  if (value == null) return "—";
  if (typeof value === "number") {
    if (key.endsWith("_cny") || MONEY_KEYS.has(key)) {
      const digits = PRICE_KEYS.has(key) ? 4 : FEE_KEYS.has(key) ? 2 : 0;
      return `¥${value.toLocaleString("zh-CN", { maximumFractionDigits: digits })}`;
    }
    if (
      RATIO_KEYS.has(key) ||
      key.includes("rate") ||
      key.includes("weight") ||
      key.includes("return") ||
      key.includes("drawdown")
    ) {
      return `${(value * 100).toFixed(2)}%`;
    }
    return value.toLocaleString("zh-CN", { maximumFractionDigits: 4 });
  }
  if (key === "side") return SIDE_LABEL[String(value)] ?? String(value);
  return String(value);
}

/**
 * 后端「原样透传」的行字典 → 表格。
 *
 * 用来渲染字段面还没完全定型的只读接口（基金池 / 筛选 / 回测对照 / 覆盖率明细），
 * 宁可多列一点也不要留白——但长文本与嵌套字段会跳过。
 */
export function ObjectTable({
  rows,
  columns,
  empty = "暂无数据",
  maxColumns = 10,
}: {
  rows: Array<Record<string, unknown>>;
  columns?: string[];
  empty?: string;
  maxColumns?: number;
}) {
  const sample = rows[0] ?? {};
  const keys = (columns ?? Object.keys(sample).filter((key) => !SKIP.has(key))).slice(0, maxColumns);
  if (rows.length === 0 || keys.length === 0) {
    return <div className="hint-line">{empty}</div>;
  }

  const tableColumns: Column<Record<string, unknown>>[] = keys.map((key) => ({
    key,
    header: LABELS[key] ?? key,
    numeric: isNumeric(sample[key]),
    cell: (row) => <span className={isNumeric(row[key]) ? "tnum" : ""}>{renderValue(key, row[key])}</span>,
  }));

  return (
    <DataTable
      rows={rows}
      columns={tableColumns}
      // 覆盖率明细这类行没有 code/date 可作 key，用下标兜底，避免 React 重复 key
      rowKey={(row, index) => `${String(row.code ?? "")}-${String(row.trade_date ?? "")}-${String(row.name ?? "")}-${index}`}
    />
  );
}
