/**
 * 模拟仓收益率双口径（ADR-5）的前端唯一口径来源。
 *
 * 后端 `metrics` 的结构（`app/sim/metrics.py::PerformanceMetrics.to_dict()`）：
 *
 * ```
 * {
 *   total_return / annual_return / max_drawdown / sharpe / ...   // 含分红口径（权益法）
 *   dividend_total: 1234.56,                                     // 累计现金分红
 *   unit_nav: { total_return, annual_return, max_drawdown, ... } | null,
 *   basis_note: "…" | "为什么没有单位净值口径"
 * }
 * ```
 *
 * `unit_nav === null` 表示**没有逐日分红记录**（迁移 020 前的历史行），
 * 这时不能切到第二档——但也不能拿 0 顶替（那会让两个口径看起来一样）。
 */

export type ReturnBasis = "equity" | "unit_nav";

export const BASIS_LABEL: Record<ReturnBasis, string> = {
  equity: "含分红 · 权益法",
  unit_nav: "单位净值 · 价格口径",
};

/** 随口径变化的收益类字段（成本 / 换手 / 胜率不随口径变化，只有一套）。 */
const RETURN_KEYS = new Set([
  "total_return",
  "annual_return",
  "max_drawdown",
  "volatility",
  "sharpe",
  "calmar",
  "win_days_rate",
  "nav_end",
]);

export function unitNavAvailable(metrics: Record<string, unknown> | null | undefined): boolean {
  return Boolean(metrics && typeof metrics.unit_nav === "object" && metrics.unit_nav !== null);
}

export function basisNote(metrics: Record<string, unknown> | null | undefined): string {
  const note = metrics?.basis_note;
  return typeof note === "string" ? note : "";
}

/**
 * 按口径取一个 metrics 字段。
 *
 * - 收益类字段：unit_nav 口径读 `metrics.unit_nav[key]`，缺失返回 null（不回落，
 *   回落会让"单位净值口径"显示含分红的数字，等于假切换）；
 * - 其它字段（换手 / 费用 / 胜率…）：两个口径共用。
 */
export function metricForBasis(
  metrics: Record<string, unknown> | null | undefined,
  basis: ReturnBasis,
  key: string,
): number | null {
  if (!metrics) return null;
  const source =
    basis === "unit_nav" && RETURN_KEYS.has(key)
      ? (metrics.unit_nav as Record<string, unknown> | null | undefined)
      : metrics;
  const value = source?.[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function dividendTotal(metrics: Record<string, unknown> | null | undefined): number | null {
  const value = metrics?.dividend_total;
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}
