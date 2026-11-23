import type { ReactNode } from "react";

export type BadgeTone = "red" | "green" | "amber" | "blue" | "gray" | "outline";

export function Badge({
  tone = "gray",
  children,
  title,
}: {
  tone?: BadgeTone;
  children: ReactNode;
  title?: string;
}) {
  return (
    <span className={`badge ${tone}`} title={title}>
      {children}
    </span>
  );
}

/** 信号 / 成交方向：买入红、卖出绿（中国证券惯例）。 */
export function SideBadge({ side }: { side: "buy" | "sell" | string }) {
  return side === "buy" ? <Badge tone="red">买入</Badge> : <Badge tone="green">卖出</Badge>;
}

const ASSET_TONE: Record<string, BadgeTone> = {
  stock: "gray",
  etf: "blue",
  fund: "outline",
  index: "outline",
};
const ASSET_TEXT: Record<string, string> = {
  stock: "股票",
  etf: "ETF",
  fund: "场外基金",
  index: "指数",
};

export function AssetBadge({ type }: { type: string }) {
  return <Badge tone={ASSET_TONE[type] ?? "gray"}>{ASSET_TEXT[type] ?? type}</Badge>;
}
