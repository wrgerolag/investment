import type { ScorePoint } from "../lib/api";
import { fmtNum } from "../lib/format";

const W = 720;
const H = 200;
const PAD = { left: 36, right: 52, top: 12, bottom: 24 };

interface Props {
  points: ScorePoint[];
  /** 后端 /api/score/detail 下发的阈值；缺数据时才回落 70/40。 */
  thresholds?: { attack: number; defend: number };
}

/**
 * 市场温度趋势（0–100 定域 + 均衡区间 + 阈值线）。
 *
 * 019：全图改走 tokens.css 变量（此前整篇硬编码 hex 与 Inter），
 * 并补 `<title>/<desc>` 与可展开的数据表——图表不能只靠颜色/图形
 * 传达信息，读屏与低视力用户需要文字等价物（设计规范 8.3）。
 *
 * 均衡区间与两条阈值线**由后端阈值驱动**：写死 40/70 时，
 * 用户改了配置就会出现「图与文案说的是旧阈值」这种不报错的说谎。
 */
export function TrendChart({ points, thresholds }: Props) {
  const attack = thresholds?.attack ?? 70;
  const defend = thresholds?.defend ?? 40;
  const values = points
    .map((point) => ({
      date: point.trade_date,
      value: point.total_score,
      advice: point.position_advice,
    }))
    .filter((point): point is { date: string; value: number; advice: string | null } =>
      point.value != null && Number.isFinite(point.value),
    );

  if (values.length < 2) {
    return (
      <div className="empty" style={{ padding: "24px 0" }}>
        <div className="empty-title">暂无温度历史</div>
        <div className="empty-desc">
          先运行 <code>afc score</code> 生成评分，趋势图才有数据。
        </div>
      </div>
    );
  }

  const innerW = W - PAD.left - PAD.right;
  const innerH = H - PAD.top - PAD.bottom;
  const x = (index: number) => PAD.left + (index / (values.length - 1)) * innerW;
  const y = (value: number) => PAD.top + (1 - value / 100) * innerH;

  const linePath = values
    .map((point, index) => `${index === 0 ? "M" : "L"}${x(index).toFixed(1)},${y(point.value).toFixed(1)}`)
    .join(" ");
  const areaPath = `${linePath} L${x(values.length - 1).toFixed(1)},${y(0).toFixed(1)} L${x(0).toFixed(1)},${y(0).toFixed(1)} Z`;
  const first = values[0];
  const mid = values[Math.floor(values.length / 2)];
  const last = values[values.length - 1];
  const lastX = x(values.length - 1);
  const lastY = y(last.value);
  const titleId = "trend-title";
  const descId = "trend-desc";

  return (
    <div>
      <svg
        className="trend-svg"
        viewBox={`0 0 ${W} ${H}`}
        role="img"
        aria-labelledby={`${titleId} ${descId}`}
      >
        <title id={titleId}>市场温度趋势</title>
        <desc id={descId}>
          {`从 ${first.date} 的 ${fmtNum(first.value, 1)} 分变化到 ${last.date} 的 ${fmtNum(last.value, 1)} 分，共 ${values.length} 个交易日；${defend}–${attack} 分为均衡区间。`}
        </desc>
        <rect x={PAD.left} y={y(attack)} width={innerW} height={y(defend) - y(attack)} fill="var(--warning-bg)" />
        {[0, 25, 50, 75, 100].map((tick) => (
          <line
            key={tick}
            x1={PAD.left}
            x2={W - PAD.right}
            y1={y(tick)}
            y2={y(tick)}
            stroke="var(--chart-grid)"
            strokeWidth="1"
          />
        ))}
        <line x1={PAD.left} x2={W - PAD.right} y1={y(attack)} y2={y(attack)} stroke="var(--warning-border)" strokeWidth="1" strokeDasharray="4 4" />
        <line x1={PAD.left} x2={W - PAD.right} y1={y(defend)} y2={y(defend)} stroke="var(--warning-border)" strokeWidth="1" strokeDasharray="4 4" />
        <path d={areaPath} fill="var(--brand-600)" fillOpacity="0.06" />
        <path d={linePath} fill="none" stroke="var(--brand-600)" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
        <circle cx={lastX} cy={lastY} r="3.5" fill="var(--brand-600)" />
        <text className="chart-tick" x={Math.min(lastX + 7, W - 44)} y={lastY - 8} fill="var(--brand-600)" fontSize="11" fontWeight="600">
          {last.value.toFixed(1)}
        </text>
        <text className="chart-tick" x={PAD.left - 6} y={y(100) + 4} textAnchor="end">100</text>
        <text className="chart-tick" x={PAD.left - 6} y={y(50) + 4} textAnchor="end">50</text>
        <text className="chart-tick" x={PAD.left - 6} y={y(0) + 4} textAnchor="end">0</text>
        <text className="chart-tick" x={PAD.left} y={H - 6}>{first.date.slice(5)}</text>
        <text className="chart-tick" x={W / 2} y={H - 6} textAnchor="middle">{mid.date.slice(5)}</text>
        <text className="chart-tick" x={W - PAD.right} y={H - 6} textAnchor="end">{last.date.slice(5)}</text>
      </svg>
      <div className="trend-legend" style={{ marginTop: 8 }}>
        <span>
          <i className="legend-dot" style={{ background: "var(--brand-600)" }} />
          温度总分
        </span>
        <span>
          <i className="legend-dot" style={{ background: "var(--warning-bg)", border: "1px solid var(--warning-border)" }} />
          均衡区间 {defend}–{attack}
        </span>
        <span>
          <i className="legend-dot" style={{ background: "var(--warning-border)" }} />
          {defend} / {attack} 阈值
        </span>
        <span style={{ marginLeft: "auto" }}>共 {values.length} 个交易日</span>
      </div>
      <details style={{ marginTop: 8 }}>
        <summary className="link-sm" style={{ cursor: "pointer", fontSize: 12 }}>
          查看数据表（最近 10 个交易日）
        </summary>
        <div className="table-wrap" style={{ marginTop: 8 }}>
          <table className="data-table">
            <caption className="sr-only">市场温度历史明细</caption>
            <thead>
              <tr><th scope="col">交易日</th><th scope="col" className="num">温度总分</th><th scope="col">仓位建议</th></tr>
            </thead>
            <tbody>
              {values.slice(-10).reverse().map((point) => (
                <tr key={point.date}>
                  <td>{point.date}</td>
                  <td className="num tnum">{fmtNum(point.value, 1)}</td>
                  <td>{point.advice ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  );
}
