import type { ReactNode } from "react";

interface KpiCardProps {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  /** sub 的颜色语义：涨 / 跌 / 提示 */
  subTone?: "up" | "down" | "warn" | "neutral";
}

export function KpiCard({ label, value, sub, subTone = "neutral" }: KpiCardProps) {
  const subClass =
    subTone === "up" ? "kpi-sub up" : subTone === "down" ? "kpi-sub down" : subTone === "warn" ? "kpi-sub warn" : "kpi-sub";
  return (
    <div className="kpi-card">
      <div className="kpi-label">{label}</div>
      <div className="kpi-value">{value}</div>
      {sub != null && <div className={subClass}>{sub}</div>}
    </div>
  );
}
