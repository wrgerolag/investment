import { Link } from "react-router-dom";
import type { Gate, GateReason } from "../../types/evidence";

const PREREQ: GateReason["key"][] = ["sample_days", "labeled_count"];
const VETO: GateReason["key"][] = ["ic", "p", "precision"];

const NAME: Record<GateReason["key"], string> = {
  sample_days: "样本天数",
  labeled_count: "人工标注",
  ic: "因子 |IC|",
  p: "显著性 p",
  precision: "事件精确率",
};

function fmtValue(reason: GateReason): string {
  if (reason.current == null) return "—";
  if (reason.unit === "days") return `${reason.current} 天`;
  if (reason.unit === "count") return `${reason.current} 条`;
  if (reason.key === "precision") return reason.current.toFixed(2);
  return reason.current.toFixed(3);
}

function fmtThreshold(reason: GateReason): string {
  if (reason.unit === "days") return `≥ ${reason.threshold} 天`;
  if (reason.unit === "count") return `≥ ${reason.threshold} 条`;
  if (reason.key === "p") return `< ${reason.threshold.toFixed(2)}`;
  if (reason.key === "precision") return `≥ ${reason.threshold.toFixed(2)}`;
  return `≥ ${reason.threshold.toFixed(2)}`;
}

function ConditionRow({ reason }: { reason: GateReason }) {
  const cls =
    reason.status === "pass" ? "is-pass" : reason.status === "fail" ? "is-fail" : "is-undetermined";
  const mark = reason.status === "pass" ? "✓" : reason.status === "fail" ? "✕" : "○";
  const srText =
    reason.status === "insufficient"
      ? `${NAME[reason.key]}：前置条件未满足，本项未判定`
      : `${NAME[reason.key]}：当前 ${fmtValue(reason)}，阈值 ${fmtThreshold(reason)}，${
          reason.status === "pass" ? "已达成" : "未达成"
        }`;

  return (
    <div className={`cond ${cls}`}>
      <span className="cond__name">
        {NAME[reason.key]}
        <span className="sr-only">，{srText}</span>
      </span>
      <span className="cond__threshold">{fmtThreshold(reason)}</span>
      <span className="cond__current">{fmtValue(reason)}</span>
      <span className="cond__mark" aria-hidden="true">
        {mark}
      </span>
    </div>
  );
}

function countText(reasons: GateReason[]): { text: string; warn: boolean } {
  const prereq = reasons.filter((reason) => PREREQ.includes(reason.key));
  const prereqFailed = prereq.filter((reason) => reason.status !== "pass").length;
  if (prereqFailed > 0) {
    return {
      text: `前置 ${prereqFailed} 项未满足 · 判定 ${VETO.length} 项未判定`,
      warn: true,
    };
  }
  const pass = reasons.filter((reason) => reason.status === "pass").length;
  const fail = reasons.filter((reason) => reason.status === "fail").length;
  const unknown = reasons.length - pass - fail;
  return { text: `${pass} 通过 · ${fail} 未达 · ${unknown} 未定`, warn: fail > 0 };
}

/**
 * D 账户闸门卡。
 * 永远显示账户，未装配时解释原因 —— 宁可用一张卡说明，也不能悄悄少一个账户。
 */
export function GateCard({ gate, onEnable }: { gate: Gate; onEnable?: () => void }) {
  const reasons = gate.reasons ?? [];
  const prereq = reasons.filter((reason) => PREREQ.includes(reason.key));
  const veto = reasons.filter((reason) => VETO.includes(reason.key));
  const counter = countText(reasons);

  const stateClass =
    gate.state === "running"
      ? "gate-card--running"
      : gate.state === "stopped"
        ? "gate-card--stopped"
        : gate.state === "unconfigured"
          ? "gate-card--unconfigured"
          : "gate-card--blocked";

  const badge =
    gate.state === "running" ? (
      <span className="badge green xs">运行中</span>
    ) : gate.state === "stopped" ? (
      <span className="badge gray xs">已停用</span>
    ) : gate.state === "unconfigured" ? (
      <span className="badge dashed xs">尚无登记</span>
    ) : (
      <span className="badge amber xs">门槛未过</span>
    );

  const desc =
    gate.state === "running"
      ? "事件因子已通过预登记否决线，D 账户与 A / B / C 同口径记账（仍为模拟盘）。"
      : gate.state === "stopped"
        ? "门槛已通过，但你在配置里关闭了该账户，系统不会自动重新启用。"
        : gate.state === "unconfigured"
          ? "还没有登记过 subject=news_event 的试验，因此没有可核对的否决线，D 账户不装配。"
          : "事件因子尚未通过预登记否决线，账户不被装配，也不产生任何模拟成交；A / B / C 不受影响。";

  return (
    <section className={`gate-card ${stateClass}`} aria-live="polite">
      <div className="gate-head">
        <span className="gate-icon" aria-hidden="true">
          {gate.state === "running" ? "✓" : gate.state === "stopped" ? "–" : "!"}
        </span>
        <span className="gate-title">D-news-event · 事件驱动</span>
        {badge}
      </div>
      <p className="gate-desc">{desc}</p>

      {reasons.length > 0 && (
        <>
          <div className="gate-group">前置条件（2 项）</div>
          <div className="gate-conds">
            {prereq.map((reason) => (
              <ConditionRow key={reason.key} reason={reason} />
            ))}
          </div>
          <div className="gate-group">否决线（3 项）—— 前置不足时不判定</div>
          <div className="gate-conds">
            {veto.map((reason) => (
              <ConditionRow key={reason.key} reason={reason} />
            ))}
          </div>
          <div className={`gate-count${counter.warn ? " warn" : ""}`}>{counter.text}</div>
        </>
      )}

      <div className="gate-foot">
        <Link className="btn ghost sm" to="/settings#research">
          查看研究台账
        </Link>
        {gate.state === "stopped" && onEnable && (
          <button type="button" className="btn secondary sm" onClick={onEnable}>
            启用账户
          </button>
        )}
        {gate.state === "running" && gate.trial_id != null && (
          <span className="text-3" style={{ fontSize: 12 }}>
            证据：试验 #{gate.trial_id}
          </span>
        )}
      </div>
    </section>
  );
}

/** 行内横幅：用在账户总览顶部，一行说清「为什么没有 D 账户」 */
export function GateBanner({ gate }: { gate: Gate }) {
  if (gate.state === "running") return null;
  const reason =
    gate.state === "unconfigured"
      ? "尚未登记事件因子试验"
      : gate.state === "stopped"
        ? "门槛已过，但你手动关闭了该账户"
        : (() => {
            const failed = (gate.reasons ?? []).find((item) => item.status === "fail");
            return failed
              ? `${NAME[failed.key]} ${fmtValue(failed)} 未达 ${fmtThreshold(failed)}`
              : "事件因子未过预登记门槛";
          })();
  return (
    <div className="gate-banner" role="status">
      <span aria-hidden="true">!</span>
      <span style={{ flex: 1 }}>
        D-news-event 未启动：{reason}
      </span>
      <Link className="btn ghost sm" to="/settings#research">
        查看门槛
      </Link>
    </div>
  );
}
