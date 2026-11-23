import { useEffect, useMemo, useRef, useState } from "react";
import type { FactorPoint, FactorSeries } from "../../types/evidence";
import { EmptyState } from "../States";

/** 图高与留白（§14.6.2 冻结） */
const H = 220;
const PAD = { t: 14, r: 40, b: 28, l: 40 };
/** 零轴必须由公式派生，禁止字面量 99 —— 改 H 时不能错位 */
const ZERO_Y = PAD.t + (H - PAD.t - PAD.b) / 2;
const PLOT_H = (H - PAD.t - PAD.b) / 2;

function yOf(value: number): number {
  return ZERO_Y - value * PLOT_H;
}

function useContainerWidth() {
  const ref = useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(720);
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    let last = 0;
    const observer = new ResizeObserver((entries) => {
      const next = Math.round(entries[0]?.contentRect.width ?? 0);
      // 宽度差 <1px 直接返回：否则改 viewBox 会触发自身重排，形成连续 loop
      if (next < 40 || Math.abs(next - last) < 1) return;
      last = next;
      setWidth(next);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  return { ref, width };
}

function trailingMean(points: FactorPoint[], window = 10): Array<number | null> {
  return points.map((_, index) => {
    const slice = points.slice(Math.max(0, index - window + 1), index + 1);
    if (slice.length === 0) return null;
    return slice.reduce((sum, item) => sum + item.factor, 0) / slice.length;
  });
}

export function FactorSeriesChart({
  series,
  height,
}: {
  series: FactorSeries;
  height?: number;
}) {
  const { ref, width } = useContainerWidth();
  const points = series.items ?? [];
  const threshold = series.meta.threshold_days;
  const weak = series.status === "insufficient_sample" || series.meta.sample_days < threshold;

  const geometry = useMemo(() => {
    const inner = Math.max(120, width - PAD.l - PAD.r);
    const slot = points.length > 0 ? inner / points.length : inner;
    const barW = Math.max(2, Math.min(18, slot * 0.68));
    return { inner, slot, barW };
  }, [points.length, width]);

  const mean = useMemo(() => trailingMean(points), [points]);
  const meanPath = useMemo(() => {
    const parts: string[] = [];
    mean.forEach((value, index) => {
      if (value == null) return;
      const x = PAD.l + geometry.slot * (index + 0.5);
      parts.push(`${parts.length === 0 ? "M" : "L"}${x.toFixed(1)},${yOf(value).toFixed(1)}`);
    });
    return parts.join(" ");
  }, [geometry.slot, mean]);

  const labelEvery = Math.max(1, Math.ceil(points.length / 6));
  const latest = points.length > 0 ? points[points.length - 1] : null;
  const latestText =
    latest == null
      ? "暂无因子序列"
      : `最新 ${latest.factor > 0 ? "+" : ""}${latest.factor.toFixed(2)}（${latest.factor > 0 ? "偏多" : latest.factor < 0 ? "偏空" : "中性"}），当日 ${latest.n_events} 条事件`;

  const desc = `${series.status === "insufficient_sample" ? "样本不足，结论不可用。" : ""}近 ${
    points.length
  } 个可用因子日（当天事件 ≥ ${series.meta.min_events_per_day} 条），${latestText}，样本 ${
    series.meta.sample_days
  } / ${threshold} 天。`;

  if (points.length === 0) {
    const day = series.meta.target_date ?? "当天";
    return (
      <div className="chart-panel">
        <EmptyState
          title="暂无因子序列"
          desc={
            series.status === "not_fetched"
              ? `${day} 一条新闻都没入库。点「立即刷新数据」或运行 afc news fetch 后再看。`
              : series.status === "not_extracted"
                ? `${day} 已入库 ${series.meta.news_count} 条新闻，但事件抽取没跑（按条计费，默认不自动跑）。运行 afc llm news-extract --date ${day}。`
                : series.status === "few_events"
                  ? `${day} 只抽出 ${series.meta.event_count} 条事件，少于 ${series.meta.min_events_per_day} 条不成因子。`
                  : `当前提示词 ${series.meta.prompt_version} 下，库里没有任何「当天 ≥ ${series.meta.min_events_per_day} 条事件」的交易日。`
          }
        />
      </div>
    );
  }

  return (
    <div className="chart-panel">
      <div className="chart-wrap" ref={ref}>
        <svg
          viewBox={`0 0 ${width} ${height ?? H}`}
          role="img"
          aria-labelledby="factor-chart-title factor-chart-desc"
          preserveAspectRatio="none"
        >
          <title id="factor-chart-title">事件因子时间序列</title>
          <desc id="factor-chart-desc">{desc}</desc>

          {/* 横向网格：±0.5 / ±1，不画竖网格 */}
          {[1, 0.5, -0.5, -1].map((tick) => (
            <line
              key={tick}
              x1={PAD.l}
              x2={width - PAD.r}
              y1={yOf(tick)}
              y2={yOf(tick)}
              className="grid-line"
              aria-hidden="true"
            />
          ))}
          {/* 零轴居中 */}
          <line x1={PAD.l} x2={width - PAD.r} y1={ZERO_Y} y2={ZERO_Y} className="zero-line" aria-hidden="true" />

          <text x={2} y={yOf(1) + 3} className="chart-tick" aria-hidden="true">
            +1.0
          </text>
          <text x={2} y={yOf(0.5) + 3} className="chart-tick" aria-hidden="true">
            +0.5
          </text>
          <text x={2} y={ZERO_Y + 3} className="chart-tick" aria-hidden="true">
            0
          </text>
          <text x={2} y={yOf(-0.5) + 3} className="chart-tick" aria-hidden="true">
            −0.5
          </text>
          <text x={2} y={yOf(-1) + 3} className="chart-tick" aria-hidden="true">
            −1.0
          </text>

          {points.map((point, index) => {
            const x = PAD.l + geometry.slot * index + (geometry.slot - geometry.barW) / 2;
            const label = `${point.trade_date} · 因子 ${point.factor > 0 ? "+" : ""}${point.factor.toFixed(2)}`;
            const y = yOf(point.factor);
            const heightPx = Math.max(1.5, Math.abs(ZERO_Y - y));
            const positive = point.factor >= 0;
            return (
              <rect
                key={point.trade_date}
                className={positive ? "bar-pos" : "bar-neg"}
                x={x}
                y={positive ? ZERO_Y - heightPx : ZERO_Y}
                width={geometry.barW}
                height={heightPx}
                rx={1.5}
                aria-hidden="true"
              >
                <title>{`${label} · ${point.n_events} 条事件`}</title>
              </rect>
            );
          })}

          {meanPath && <path d={meanPath} className="ma-line" aria-hidden="true" />}

          {points.map((point, index) =>
            index % labelEvery === 0 ? (
              <text
                key={`x-${point.trade_date}`}
                x={PAD.l + geometry.slot * (index + 0.5)}
                y={H - 8}
                className="chart-tick"
                textAnchor="middle"
                aria-hidden="true"
              >
                {point.trade_date.slice(5)}
              </text>
            ) : null,
          )}

          {/* 右侧文字冗余：不依赖颜色也能读出上偏多 / 下偏空 */}
          <text x={width - PAD.r + 6} y={yOf(0.8)} className="axis-note" fill="var(--evt-pos-600)">
            偏多
          </text>
          <text x={width - PAD.r + 6} y={yOf(-0.8)} className="axis-note" fill="var(--evt-neg-600)">
            偏空
          </text>
        </svg>
        {weak && (
          <div className="chart-pill">
            样本 {series.meta.sample_days} / {threshold} 天 · 结论不可用
          </div>
        )}
      </div>

      <div className="chart-legend" style={{ marginTop: 8 }}>
        <span className="lg-pos">
          <i />因子 &gt; 0（偏多）
        </span>
        <span className="lg-neg">
          <i />因子 &lt; 0（偏空）
        </span>
        <span className="lg-zero">
          <i />柱子之间的缺口 = 当天没有可用因子（≠ 中性）
        </span>
        <span className="lg-ma">
          <i />10 日均值
        </span>
      </div>

      <details className="chart-data">
        <summary>最近 5 个交易日数据（读屏与核对用）</summary>
        <table className="data-table" style={{ marginTop: 6 }}>
          <thead>
            <tr>
              <th scope="col">日期</th>
              <th scope="col" className="num">因子</th>
              <th scope="col" className="num">事件数</th>
            </tr>
          </thead>
          <tbody>
            {points.slice(-5).map((point) => (
              <tr key={point.trade_date}>
                <td>{point.trade_date}</td>
                <td className="num">{point.factor.toFixed(2)}</td>
                <td className="num">{point.n_events}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  );
}
