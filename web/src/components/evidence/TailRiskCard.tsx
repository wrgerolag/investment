import type { TailRiskPayload } from "../../types/pages";
import { Badge } from "../Badge";
import { Delta } from "../Delta";
import { fmtNum } from "../../lib/format";

/**
 * 尾部风险画像（只读 /api/portfolio-advice 的 tail_risk）。
 *
 * 口径要点（与 app/analysis/tail_risk.py 一致）：
 * - VaR / CVaR 为**历史模拟**日频，负值表示亏损；不做正态假设。
 * - 蒙特卡洛为 i.i.d. 自举（保留偏度/峰度），不建模波动聚集。
 * - 情景压力只覆盖有数据的区间；2015 年行情起点晚于数据起点 → 明确不可用。
 * - 压力期相关性 = 组合最差 10% 交易日的平均两两相关；高于正常期说明分散化失效。
 */

const METHOD_LABEL: Record<string, string> = {
  covariance_shrinkage: "收缩协方差",
  sum_weighted_vol: "Σwσ 保守近似",
  single_series: "单标的波动",
  replica_current_weights: "按当前权重回溯",
  unavailable: "不可估计",
};

function pct(value: number | null | undefined, digits = 2): string {
  if (value == null || Number.isNaN(value)) return "—";
  return `${fmtNum(value * 100, digits)}%`;
}

export function riskMethodLabel(method: string | null | undefined): string {
  if (!method) return "—";
  return METHOD_LABEL[method] ?? method;
}

export function TailRiskCard({ data }: { data: TailRiskPayload | null }) {
  if (!data) {
    return (
      <section className="card" style={{ marginTop: 14 }}>
        <div className="card-head">
          <div>
            <h2 className="card-title">尾部风险画像</h2>
            <div className="card-sub">历史模拟 VaR/CVaR + 自举蒙特卡洛 + 情景压力</div>
          </div>
          <Badge tone="gray">暂不估计</Badge>
        </div>
        <div className="card-body">
          <div className="hint-line">
            持仓价格序列不足（或覆盖低于 80%），暂不估计尾部风险——宁可显示「—」，
            也不给失真的风险数字。
          </div>
        </div>
      </section>
    );
  }

  const mc = data.monte_carlo;
  const worst5 = mc?.percentiles?.p5 ?? null;
  const worst1 = mc?.percentiles?.p1 ?? null;
  const corr = data.stress_correlation;

  return (
    <section className="card" style={{ marginTop: 14 }}>
      <div className="card-head">
        <div>
          <h2 className="card-title">尾部风险画像</h2>
          <div className="card-sub">
            历史模拟 VaR/CVaR + 自举蒙特卡洛 + 情景压力 · 截至 {data.as_of ?? "—"} ·{" "}
            {data.observations} 个交易日 · 覆盖持仓 {pct(data.coverage, 0)}
          </div>
        </div>
        <Badge tone={data.observations >= 120 ? "blue" : "amber"}>
          {data.observations >= 120 ? "样本充足" : "样本偏少"}
        </Badge>
      </div>
      <div className="card-body stack" style={{ gap: 12 }}>
        <div className="mini-stats">
          <div className="mini-stat">
            <div className="k">日 VaR · 95%</div>
            <div className="v tnum">{pct(data.var_95_daily)}</div>
          </div>
          <div className="mini-stat">
            <div className="k">日 CVaR · 95%（超过 VaR 的平均亏损）</div>
            <div className="v tnum">{pct(data.cvar_95_daily)}</div>
          </div>
          <div className="mini-stat">
            <div className="k">日 VaR · 99%</div>
            <div className="v tnum">{pct(data.var_99_daily)}</div>
          </div>
          <div className="mini-stat">
            <div className="k">日 CVaR · 99%</div>
            <div className="v tnum">{pct(data.cvar_99_daily)}</div>
          </div>
        </div>

        <div className="mini-stats">
          <div className="mini-stat">
            <div className="k">1 年最坏 5% 情景（自举 p5）</div>
            <div className="v tnum">{pct(worst5)}</div>
          </div>
          <div className="mini-stat">
            <div className="k">1 年最坏 1% 情景（自举 p1）</div>
            <div className="v tnum">{pct(worst1)}</div>
          </div>
          <div className="mini-stat">
            <div className="k">1 年亏损 &gt; 15% 概率</div>
            <div className="v tnum">{mc ? pct(mc.prob_loss_gt_15pct, 1) : "—"}</div>
          </div>
          <div className="mini-stat">
            <div className="k">超额峰度（正态 = 0）</div>
            <div className="v tnum">{fmtNum(data.distribution.excess_kurtosis, 2)}</div>
          </div>
        </div>

        <div>
          <div className="card-sub" style={{ marginBottom: 6 }}>
            历史情景压力测试 · 复制组合收益（只覆盖有数据的窗口）
          </div>
          <table>
            <thead>
              <tr>
                <th scope="col">情景</th>
                <th scope="col">名义区间</th>
                <th scope="col">实际区间</th>
                <th scope="col" className="num">复制组合收益</th>
                <th scope="col">状态</th>
              </tr>
            </thead>
            <tbody>
              {data.stress.map((row) => (
                <tr key={row.name}>
                  <td>{row.name}</td>
                  <td className="mono" style={{ fontSize: 12 }}>{row.window}</td>
                  <td className="mono" style={{ fontSize: 12 }}>{row.actual_window ?? "—"}</td>
                  <td className="num">
                    {row.available ? <Delta value={row.return} /> : <span className="text-3">—</span>}
                  </td>
                  <td>
                    {row.available ? (
                      <span className="text-3">可用</span>
                    ) : (
                      <span className="text-3" title={row.reason ?? ""}>
                        不可用
                      </span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        {corr ? (
          <div className="hint-line">
            压力期相关性：正常期 {fmtNum(corr.normal_avg, 2)} → 最差 10% 交易日{" "}
            {fmtNum(corr.stress_avg, 2)}（差 {fmtNum(corr.delta, 2)}，{corr.stress_days} 天）。
            {corr.delta > 0.1
              ? " 危机时相关性上升，分散化效果会打折——不要把「多买几只」当成风险已对冲。"
              : " 本样本未观察到显著的相关性跃升，但极端行情下仍可能失效。"}
          </div>
        ) : (
          <div className="hint-line">压力期相关性样本不足，暂不估计。</div>
        )}

        {data.notes.length > 0 ? (
          <div className="text-3" style={{ fontSize: 12 }}>
            {data.notes.map((note) => (
              <div key={note}>· {note}</div>
            ))}
          </div>
        ) : null}
      </div>
    </section>
  );
}
