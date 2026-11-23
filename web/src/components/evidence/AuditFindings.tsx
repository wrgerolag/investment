import type { AuditFinding } from "../../types/evidence";
import { AUDIT_KIND_TEXT } from "../../types/evidence";
import { fmtNum } from "../../lib/format";

export function AuditFindings({ findings, checked }: { findings: AuditFinding[]; checked?: number }) {
  if (findings.length === 0) {
    // checked === 0：窗口内一条台账都没有，「无矛盾」是因为没东西可审，
    // 不是因为一致。undefined = 调用方没提供计数，沿用中性文案。
    const nothingToAudit = checked === 0;
    return (
      <div className="empty" style={{ border: "1px dashed var(--border-strong)", borderRadius: "var(--r-card)" }}>
        <div className="empty-title">
          {nothingToAudit ? "本区间没有可审的台账" : "本期审计未发现矛盾"}
        </div>
        <div className="empty-desc">
          {nothingToAudit
            ? "模拟仓在这个区间没有决策记录，无法判断目标与成交是否一致。先跑一次模拟仓推进，再回来看审计。"
            : "目标与成交一致。被拒原因（T+1、不足一手、涨跌停）不计入矛盾——它们不是「没执行」，是「执行不了」。"}
        </div>
      </div>
    );
  }

  return (
    <div className="find-list">
      {findings.map((finding, index) => {
        const high = finding.severity === "high";
        return (
          <div
            key={`${finding.account_id}-${finding.code}-${finding.kind}-${finding.trade_date}-${index}`}
            className={`find-row ${high ? "find-row--high" : "find-row--mid"}`}
          >
            <div className="find-head">
              <span className={high ? "badge red xs" : "badge amber xs"}>{high ? "高" : "中"}</span>
              <span className="find-type">{finding.label || AUDIT_KIND_TEXT[finding.kind]}</span>
              <span className="badge gray xs" title="后端给的枚举代码，便于对照日志">
                {finding.kind}
              </span>
              <span className="find-code">{finding.code}</span>
            </div>
            <div className="find-body">{finding.detail}</div>
            <div className="find-foot">
              {finding.trade_date} · {finding.account_id} · 目标快照 vs 成交流水
            </div>
          </div>
        );
      })}
    </div>
  );
}

/** 摘要卡用的一行统计 */
export function auditSummary(findings: AuditFinding[]): string {
  if (findings.length === 0) return "近 30 天未发现意图与成交的矛盾";
  const high = findings.filter((item) => item.severity === "high").length;
  const medium = findings.length - high;
  return `近 30 天 ${findings.length} 条意图-成交矛盾（高 ${high} / 中 ${medium}）`;
}

export function weightText(value: number | null): string {
  if (value == null) return "—";
  return `${fmtNum(value * 100, 0)}%`;
}
