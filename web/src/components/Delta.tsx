import { dirClass, fmtDelta, fmtDeltaMoney, fmtMoney } from "../lib/format";

/**
 * 涨跌数值单元（设计规范 3.2 硬约束）。
 *
 * 颜色**不能单独承担含义**：每个值都带 ▲ / ▼ / — 符号，并统一
 * tabular-nums + 红涨绿跌。页面里不要再手写 `dirClass + fmtPct`，
 * 那套组合会漏掉符号。
 *
 * `percent=false`（默认）时输入是小数比率：0.0123 → ▲ +1.23%；
 * `percent=true` 时输入已是百分数：1.23 → ▲ +1.23%。
 */
export function Delta({
  value,
  kind = "pct",
  percent = false,
  digits = 2,
  className = "",
}: {
  value: number | null | undefined;
  kind?: "pct" | "money";
  percent?: boolean;
  digits?: number;
  className?: string;
}) {
  const scaled = kind === "pct" && !percent && value != null ? value * 100 : value;
  const text = kind === "money" ? fmtDeltaMoney(value, digits) : fmtDelta(scaled, digits);
  return <span className={`tnum ${dirClass(value)} ${className}`.trim()}>{text}</span>;
}

/** 金额单元：一律带 ¥、tabular-nums；不要再用裸 fmtNum 渲染金额。 */
export function Money({
  value,
  digits = 2,
  signed = false,
}: {
  value: number | null | undefined;
  digits?: number;
  signed?: boolean;
}) {
  if (signed) return <Delta value={value} kind="money" digits={digits} />;
  return <span className="tnum">{fmtMoney(value, digits)}</span>;
}
