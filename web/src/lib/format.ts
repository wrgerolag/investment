/** 数值 / 日期格式化：全站唯一实现，避免各页面各写一套精度。 */

export function fmtNum(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return value.toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function fmtMoney(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `¥${fmtNum(value, digits)}`;
}

export function fmtSignedMoney(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  const sign = value > 0 ? "+" : value < 0 ? "-" : "";
  return `${sign}¥${fmtNum(Math.abs(value), digits)}`;
}

export function fmtPct(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  const sign = value > 0 ? "+" : value < 0 ? "-" : "";
  return `${sign}${Math.abs(value).toFixed(digits)}%`;
}

/** 涨跌必须带符号：▲ +1.23% / ▼ -0.45% / — 0.00% */
export function fmtDelta(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  if (value > 0) return `▲ ${fmtPct(value, digits)}`;
  if (value < 0) return `▼ ${fmtPct(value, digits)}`;
  return `— ${Math.abs(value).toFixed(digits)}%`;
}

export function dirClass(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value) || Math.abs(value) < 1e-9) return "text-flat";
  return value > 0 ? "text-up" : "text-down";
}

export function fmtDate(value: string | null | undefined): string {
  return value ? value.slice(0, 10) : "—";
}

/**
 * 报价精度按资产类型（与后端 M-2 同一口径）：股票 2 位 / ETF 3 位 / 场外基金 4 位。
 *
 * 为什么不能全站写死 2 位或 3 位：ETF 价格常在 1~5 元，0.005 的差异就是 0.1%；
 * 场外基金净值 4 位是披露惯例，少一位会让"区间低/高"看起来与实际不符
 * （实测 510300 最新 4.107、区间低显示 4.11 —— 低点比最新还高）。
 */
export function priceDigits(type: string | null | undefined): number {
  if (type === "fund") return 4;
  if (type === "etf") return 3;
  return 2;
}

/**
 * 日期 + 时间。后端两种格式都要认：
 * 带时区的 ISO（`2026-10-20T01:29:24+00:00`，补深任务存的是 UTC）
 * 按本地时区显示；naive 字符串（`2026-10-20T23:19:36`，台账登记时间）按本地时间直接显示。
 */
export function fmtDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return fmtDate(value);
  return parsed.toLocaleString("zh-CN", { hour12: false, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

export const SIDE_LABEL: Record<string, string> = { buy: "买入", sell: "卖出" };
export const ASSET_LABEL: Record<string, string> = {
  stock: "股票",
  etf: "ETF",
  fund: "场外基金",
  index: "指数",
};

/** 金额涨跌也必须 ▲▼ 双编码：▲ +¥1,234.00 / ▼ -¥98.50 / — ¥0.00 */
export function fmtDeltaMoney(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return "—";
  const body = fmtSignedMoney(value, digits);
  if (value > 0) return `▲ ${body}`;
  if (value < 0) return `▼ ${body}`;
  return `— ${body}`;
}

/** 4433 排名口径：后端英文值必须翻成中文，且不能把 unknown 说成「池内」。 */
export const RANK_SCOPE_LABEL: Record<string, string> = {
  peer_market: "全市场同类",
  pool: "池内近似",
  unknown: "无可用排名",
  expired: "缓存已过期",
};

export function rankScopeLabel(value: string | null | undefined): string {
  if (!value) return "未标注";
  return RANK_SCOPE_LABEL[value] ?? value;
}

/** 刷新任务分步状态 */
export const STEP_STATUS_LABEL: Record<string, string> = {
  pending: "待执行",
  running: "进行中",
  ok: "完成",
  failed: "失败",
};
export const dateToday = () => new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" }).format(new Date());
