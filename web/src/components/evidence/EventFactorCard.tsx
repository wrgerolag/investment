import type { FactorPoint, FactorSeries } from "../../types/evidence";
import { FACTOR_STATUS_TEXT } from "../../types/evidence";
import { fmtDateTime } from "../../lib/format";

/** 迷你双向柱：零轴居中，单边最大 18px，纵轴固定 ±1（跨日可比，不随窗口自适应） */
function MiniBars({ points, weak }: { points: FactorPoint[]; weak: boolean }) {
  const slots = points.slice(-30);
  const half = 18;
  if (slots.length === 0) {
    return (
      <div
        style={{
          height: 44,
          borderTop: "1px dashed var(--border-strong)",
          borderBottom: "1px dashed var(--border-strong)",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          fontSize: 11,
          color: "var(--text-disabled)",
        }}
      >
        暂无序列
      </div>
    );
  }
  return (
    <div
      style={{ height: 44, opacity: weak ? 0.38 : 1, display: "flex", alignItems: "center" }}
      aria-hidden="true"
    >
      <div style={{ position: "relative", width: "100%", height: 44 }}>
        <div
          style={{
            position: "absolute",
            left: 0,
            right: 0,
            top: 22,
            height: 1,
            background: "var(--chart-baseline)",
          }}
        />
        <div style={{ position: "absolute", inset: 0, display: "flex", gap: 2, alignItems: "center" }}>
          {slots.map((point) => {
            const magnitude = Math.min(1, Math.abs(point.factor)) * half;
            const positive = point.factor >= 0;
            if (Math.abs(point.factor) < 0.001) {
              return (
                <div key={point.trade_date} style={{ flex: 1, position: "relative", height: 44 }}>
                  <div
                    style={{
                      position: "absolute",
                      top: 21.5,
                      left: 0,
                      right: 0,
                      height: 1,
                      background: "var(--border-strong)",
                    }}
                  />
                </div>
              );
            }
            return (
              <div key={point.trade_date} style={{ flex: 1, position: "relative", height: 44 }}>
                <div
                  style={{
                    position: "absolute",
                    left: 0,
                    right: 0,
                    height: Math.max(1.5, magnitude),
                    top: positive ? 22 - Math.max(1.5, magnitude) : 22,
                    background: positive ? "var(--evt-pos-bar)" : "var(--evt-neg-bar)",
                    borderRadius: 1,
                  }}
                />
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}

export function EventFactorCard({
  series,
  compact = false,
}: {
  series: FactorSeries;
  compact?: boolean;
}) {
  const { status, today, meta } = series;
  const sampleDays = meta.sample_days;
  const threshold = meta.threshold_days;
  const weak = status === "insufficient_sample" || sampleDays < threshold;
  const unavailable =
    status === "not_fetched" || status === "not_extracted" || status === "no_events" || status === "few_events";
  const info = FACTOR_STATUS_TEXT[status];

  const factor = today?.factor ?? null;
  const tone =
    factor == null || weak ? "muted" : factor >= 0.05 ? "pos" : factor <= -0.05 ? "neg" : "neu";
  const directionText =
    factor == null ? "" : factor >= 0.05 ? "偏多" : factor <= -0.05 ? "偏空" : "中性";

  const badgeText: Record<string, string> = {
    not_extracted: "尚未抽取",
    not_fetched: "未抓取",
    few_events: `仅 ${meta.event_count} 条事件`,
    no_events: "因子未物化",
  };
  const cardClass = `factor-card${unavailable ? " factor-card--na" : ""}`;

  return (
    <div className={cardClass}>
      <div className="factor-card__head">
        <span className="factor-card__label">{info.title}</span>
        <span className="factor-card__date">{today?.trade_date ?? meta.target_date ?? meta.last_success_at?.slice(0, 10) ?? "—"}</span>
      </div>

      {today ? (
        <div className="factor-val">
          <span className={`factor-num ${tone}`}>
            {factor != null ? `${factor > 0 ? "+" : ""}${factor.toFixed(2)}` : "—"}
          </span>
          <span className={`evt-badge ${tone === "pos" ? "evt-pos" : tone === "neg" ? "evt-neg" : "evt-neu"}`}>
            <span className="sign">{tone === "pos" ? "＋" : tone === "neg" ? "−" : "·"}</span>
            {directionText || "中性"}
          </span>
          {weak && <span className="badge amber xs">样本不足</span>}
        </div>
      ) : (
        <div className="factor-val">
          <span className="factor-num muted" style={{ color: "var(--text-disabled)" }}>
            —
          </span>
          <span className="badge dashed xs">{badgeText[status] ?? "待计算"}</span>
        </div>
      )}

      <div className="factor-meta">
        {today
          ? `${today.n_events} 条事件 · 关键词打分 · 非模型判断 · 样本 ${sampleDays} / ${threshold} 天`
          : info.desc}
        {meta.factor_at ? ` · 物化于 ${fmtDateTime(meta.factor_at)}` : ""}
      </div>

      {!compact && (
        <>
          <div className="factor-chart">
            <MiniBars points={series.items} weak={weak} />
          </div>
          <div className="factor-axis">
            <span>{series.items[0]?.trade_date.slice(5) ?? "—"}</span>
            <span>
              {status === "no_events" || status === "few_events"
                ? "灰色短线 = 当天没有可用因子（≠ 中性）"
                : "零轴以上 = 偏多，以下 = 偏空"}
            </span>
            <span>{series.items[series.items.length - 1]?.trade_date.slice(5) ?? "—"}</span>
          </div>
        </>
      )}

      {weak && today && (
        <div className="weak-note">
          <span aria-hidden="true">!</span>
          <span>
            样本 {sampleDays} / {threshold} 天，结论不可用，不建议进入任何决策。
          </span>
        </div>
      )}
    </div>
  );
}
