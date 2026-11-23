import { Link } from "react-router-dom";
import type { ValidationFold, ValidationPayload, ValidationSegment } from "../../types/pages";
import { Badge } from "../Badge";
import { Delta } from "../Delta";
import { AsyncBlock } from "../AsyncBlock";
import { fmtDate, fmtNum } from "../../lib/format";
import { METRIC_METHOD_NOTE } from "../../lib/metricMethod";

/**
 * 样本外检验结论（只读 data/walk_forward.json + validation.json，不重算）。
 *
 * 口径要点（与 scripts/validate_strategies.py 一致，别标错单位）：
 * - t_stat / p_value：对**合并后的逐日收益**做单尾 t 检验，H₁ 为「日收益均值 > 0」。
 * - oos_mean_return：各滚动折**总收益**的均值（小数比率），不是日均收益。
 * - max_drawdown：沿用 sim/metrics 口径，**负数**表示回撤（与回测页正数口径不同）。
 * 产物缺失时诚实降级（available=false + 补跑命令），绝不假装「已检验显著」。
 */

const WARNING_LABEL: Record<string, string> = {
  ineffective_param: "参数敏感性 · 无效参数",
  overfit: "过拟合迹象",
  small_sample: "样本不足",
};

/** 把滚动折与分段评估归一成同一张表的行，避免两套渲染口径。 */
type PerfRow = {
  key: string;
  account: string;
  strategy: string;
  label: string;
  window: [string, string] | null;
  total_return: number | null;
  max_drawdown: number | null;
  sharpe: number | null;
  trades: number | null;
  win_rate: number | null;
  profit_factor: number | null;
  p_value: number | null;
  significant: boolean | null;
};

function foldRows(folds: ValidationFold[]): PerfRow[] {
  return folds.map((f, i) => ({
    key: `${f.account}-${f.test_year}-${i}`,
    account: f.account,
    strategy: f.strategy,
    label: `WF-${f.test_year}`,
    window: f.test_window,
    total_return: f.total_return,
    max_drawdown: f.max_drawdown,
    sharpe: f.sharpe,
    trades: f.trades,
    win_rate: f.win_rate,
    profit_factor: f.profit_factor,
    p_value: f.p_value,
    significant: f.significant_at_5pct,
  }));
}

function segRows(segs: ValidationSegment[]): PerfRow[] {
  return segs.map((s, i) => ({
    key: `${s.account}-${s.segment}-${i}`,
    account: s.account,
    strategy: s.strategy,
    label: s.segment,
    window: s.start && s.end ? [s.start, s.end] : null,
    total_return: s.total_return,
    max_drawdown: s.max_drawdown,
    sharpe: s.sharpe,
    trades: s.trades,
    win_rate: s.win_rate,
    profit_factor: s.profit_factor,
    p_value: s.p_value,
    significant: s.significant_at_5pct,
  }));
}

function windowText(window: [string, string] | null): string {
  return window ? `${fmtDate(window[0])} ~ ${fmtDate(window[1])}` : "—";
}

function SigBadge({ significant }: { significant: boolean | null }) {
  if (significant == null) return <Badge tone="gray">未判定</Badge>;
  return significant ? <Badge tone="green">5% 显著</Badge> : <Badge tone="amber">未显著</Badge>;
}

function PerfTable({ rows, caption }: { rows: PerfRow[]; caption: string }) {
  if (rows.length === 0) return <div className="hint-line">本段没有可展示的记录。</div>;
  return (
    <div className="table-wrap">
      <table className="data-table">
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr>
            <th scope="col">账户 / 策略</th>
            <th scope="col">段</th>
            <th scope="col">区间</th>
            <th scope="col" className="num">总收益</th>
            <th scope="col" className="num">最大回撤</th>
            <th scope="col" className="num">夏普</th>
            <th scope="col" className="num">成交</th>
            <th scope="col" className="num">胜率(按平仓)</th>
            <th scope="col" className="num">盈亏因子</th>
            <th scope="col" className="num">p 值</th>
            <th scope="col">显著性</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key}>
              <td>
                <span className="name-cell">{r.account}</span>
                <div className="text-3" style={{ fontSize: 11 }}>{r.strategy}</div>
              </td>
              <td className="mono">{r.label}</td>
              <td className="mono" style={{ fontSize: 12 }}>{windowText(r.window)}</td>
              <td className="num"><Delta value={r.total_return} /></td>
              <td className="num"><Delta value={r.max_drawdown} /></td>
              <td className="num"><span className="tnum">{fmtNum(r.sharpe, 2)}</span></td>
              <td className="num"><span className="tnum">{fmtNum(r.trades, 0)}</span></td>
              <td className="num"><span className="tnum">{r.win_rate != null ? `${fmtNum(r.win_rate * 100, 1)}%` : "—"}</span></td>
              <td className="num"><span className="tnum">{fmtNum(r.profit_factor, 3)}</span></td>
              <td className="num"><span className="tnum">{fmtNum(r.p_value, 4)}</span></td>
              <td><SigBadge significant={r.significant} /></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** 总览页完整卡：结论横幅 + 关键统计 + 可折叠的逐折 / 分段明细 + 告警。 */
export function ValidationCard({
  data,
  isLoading,
  isError,
  error,
  onRetry,
}: {
  data: ValidationPayload | undefined;
  isLoading: boolean;
  isError?: boolean;
  error?: unknown;
  onRetry?: () => void;
}) {
  const walk = data?.walk_forward ?? null;
  const holdout = data?.holdout ?? null;
  const significant = walk?.significant_at_5pct ?? null;

  return (
    <section className="card" id="validation" style={{ marginTop: 14 }}>
      <div className="card-head">
        <div>
          <h2 className="card-title">样本外检验 · 滚动训练 / 验证</h2>
          <div className="card-sub">
            系统级策略族（A / B / C）的样本外结论 · 只读产物，不重算 · 生成日 {fmtDate(data?.generated_at ?? null)}
          </div>
        </div>
        {data?.available ? <SigBadge significant={significant} /> : <Badge tone="gray">尚无结论</Badge>}
      </div>
      <div className="card-body stack" style={{ gap: 12 }}>
        <AsyncBlock
          isLoading={isLoading}
          isError={isError}
          error={error}
          isEmpty={false}
          skeletonHeight={140}
          onRetry={onRetry}
        >
          {!data?.available || !walk ? (
            <div className="stack" style={{ gap: 6 }}>
              <div className="hint-line">
                尚未产出样本外检验结论：没有可核对的 p 值 / verdict，本页绝不假装「策略已检验显著」。
              </div>
              {(data?.notes ?? []).map((note) => (
                <div key={note} className="hint-line">{note}</div>
              ))}
            </div>
          ) : (
            <>
              <div className={`banner ${significant ? "ok" : "stale"}`} role="status">
                <span className="banner-text">{walk.verdict ?? "—"}</span>
              </div>

              <div className="mini-stats">
                <div className="mini-stat">
                  <div className="k">日收益单尾 t 检验 p 值</div>
                  <div className="v tnum">{fmtNum(walk.p_value, 4)}</div>
                </div>
                <div className="mini-stat">
                  <div className="k">t 统计量（H₁: 均值&gt;0）</div>
                  <div className="v tnum">{fmtNum(walk.t_stat, 3)}</div>
                </div>
                <div className="mini-stat">
                  <div className="k">OOS 各折总收益均值</div>
                  <div className="v"><Delta value={walk.oos_mean_return} /></div>
                </div>
                <div className="mini-stat">
                  <div className="k">滚动折数 / 训练年数</div>
                  <div className="v tnum">{walk.fold_count} 折 · {fmtNum(walk.train_years, 0)} 年</div>
                </div>
                <div className="mini-stat">
                  <div className="k">检验区间</div>
                  <div className="v tnum" style={{ fontSize: 13 }}>{windowText(walk.window)}</div>
                </div>
                <div className="mini-stat">
                  <div className="k">选参规则</div>
                  <div className="v" style={{ fontSize: 13 }}>{walk.rule ?? "—"}</div>
                </div>
              </div>

              <div className="hint-line">
                p 值针对合并后的逐日收益（单尾，H₁ 为均值&gt;0）；「各折总收益均值」是每折整段收益的平均，两者口径不同。
                未显著 ≠ 策略一定无效，而是「现有样本不足以证明正收益」；显著也不能排除是这段行情的特例。
              </div>
              <div className="hint-line">{METRIC_METHOD_NOTE}</div>

              {walk.warnings.length > 0 && (
                <div className="stack" style={{ gap: 4 }}>
                  {walk.warnings.map((w, i) => (
                    <div key={`${w.type}-${w.account}-${w.param}-${i}`} className="hint-line">
                      <Badge tone="amber">{WARNING_LABEL[w.type] ?? w.type}</Badge>{" "}
                      {w.account ? `${w.account}` : ""}{w.param ? ` · ${w.param}` : ""}
                      {w.note || w.diagnosis ? `：${w.note ?? w.diagnosis}` : ""}
                    </div>
                  ))}
                </div>
              )}

              <details className="chart-data">
                <summary>逐折样本外表现（{walk.fold_count} 折）</summary>
                <div style={{ marginTop: 8 }}>
                  <PerfTable rows={foldRows(walk.folds)} caption="滚动样本外逐折表现" />
                </div>
              </details>

              {holdout && (
                <details className="chart-data">
                  <summary>
                    训练 / 验证 / 全区间分段（训练 {windowText(holdout.train_window)} · 验证 {windowText(holdout.valid_window)} · 样本外评估 {fmtNum(holdout.oos_eval_count, 0)} 次）
                  </summary>
                  <div className="stack" style={{ marginTop: 8, gap: 10 }}>
                    <div>
                      <div className="card-sub" style={{ fontWeight: 600, marginBottom: 6 }}>验证段（样本外）</div>
                      <PerfTable rows={segRows(holdout.valid)} caption="训练/验证切分的验证段表现" />
                    </div>
                    <div>
                      <div className="card-sub" style={{ fontWeight: 600, marginBottom: 6 }}>全区间（含训练，仅供对照）</div>
                      <PerfTable rows={segRows(holdout.full)} caption="全区间表现（含训练段）" />
                    </div>
                  </div>
                </details>
              )}
            </>
          )}
        </AsyncBlock>
      </div>
    </section>
  );
}

/**
 * 回测 / 模拟仓页脚的紧凑结论：替换「后端未提供 p 值」的失实声明，
 * 如实给出系统级策略族的样本外 verdict + p 值，并明确它**不是**当前这组参数 / 账户的显著性证明。
 */
export function OosVerdictNote({ data }: { data: ValidationPayload | undefined }) {
  const walk = data?.walk_forward ?? null;
  if (!data) {
    return (
      <div className="hint-line" style={{ marginTop: 6 }}>
        系统级策略族的样本外检验结论正在读取；本页不对「策略显著有效」下判断。
      </div>
    );
  }
  if (!data.available || !walk) {
    return (
      <div className="hint-line" style={{ marginTop: 6 }}>
        系统级策略族尚未产出样本外检验结论（data/walk_forward.json 缺失），没有可核对的 p 值；本页不做「策略显著有效」的判断。
      </div>
    );
  }
  return (
    <div className="hint-line" style={{ marginTop: 6 }}>
      系统级策略族样本外滚动检验（{walk.fold_count} 折 · {windowText(walk.window)}）：{walk.verdict ?? "—"}{" "}
      日收益单尾 t 检验 p={fmtNum(walk.p_value, 4)}（{walk.significant_at_5pct ? "5% 显著" : "未显著"}）。
      这是 A / B / C 策略族的结论，<b>不等于当前这组参数 / 账户已通过显著性检验</b>。{" "}
      <Link to="/#validation">详见总览「样本外检验」</Link>
    </div>
  );
}