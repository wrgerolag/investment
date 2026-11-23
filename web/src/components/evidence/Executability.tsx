import type { Executability, PurchaseStatus } from "../../types/evidence";
import {
  RULE_LABEL,
  SILENT_LABEL,
  isSilent,
  resolveBadgeTone,
  resolveExec,
  ruleLabel,
  silentRules,
  statusLabel,
  visibleRules,
} from "../../lib/executability";
import { fmtMoney, fmtNum } from "../../lib/format";

const TONE_CLASS: Record<string, string> = {
  "danger-solid": "badge red",
  "warn-solid": "badge amber",
  muted: "badge gray",
  "muted-dashed": "badge dashed",
};

const TONE_ICON: Record<string, string> = {
  "danger-solid": "✕",
  "warn-solid": "🔒",
  muted: "ℹ",
  "muted-dashed": "ℹ",
};

/**
 * 列表里的可执行性单元格：一个状态徽章 + 最多一个原因徽章。
 * 非基金不渲染；基金无资料（exec=null）显示虚线「未核查」——
 * 这是全站「未核查」的唯一出处：「没有资料 ≠ 开放申购」，不能渲染成空白。
 */
export function ExecutabilityCell({
  exec,
  assetType,
  onClick,
}: {
  exec: Executability | null | undefined;
  assetType: string;
  onClick?: () => void;
}) {
  // 基金但没有资料记录：显式「未核查」。放在 resolveExec 之前——
  // resolveExec 对 null 一律 render=false（那是对「非基金」的语义），不能吞掉这条诚实标注。
  if (!exec && assetType === "fund") {
    const cell = (
      <div>
        <span className="badge dashed xs">未核查</span>
        <div className="exec-note">没有资料 ≠ 开放申购</div>
      </div>
    );
    return onClick ? (
      <button
        type="button"
        onClick={onClick}
        style={{ background: "none", border: 0, padding: 0, textAlign: "left", cursor: "pointer", display: "block" }}
      >
        {cell}
      </button>
    ) : (
      cell
    );
  }

  const resolved = resolveExec(exec, assetType);

  // 非基金：resolveExec 不渲染。`!exec` 同时做类型收窄（fund+null 已在上面提前返回）。
  if (!resolved.render || !exec) {
    return null;
  }

  const tone = resolveBadgeTone(exec.purchase_status as PurchaseStatus, resolved.effectiveBlocked);
  const label = statusLabel(exec.purchase_status as PurchaseStatus, resolved.hasStale);
  const visible = visibleRules(exec.rules);
  const first = visible[0];
  const firstLabel = first ? ruleLabel(first) : null;
  const fallback = resolved.effectiveBlocked && !firstLabel;

  const content = (
    <div className="exec">
      <span className={TONE_CLASS[tone]} title={label}>
        <span aria-hidden="true" style={{ marginRight: 3 }}>
          {TONE_ICON[tone]}
        </span>
        {label}
      </span>

      {first && firstLabel && (
        <span className={first.level === "blocked" ? "badge red xs" : "badge amber xs"} title={first.reason}>
          {firstLabel}
        </span>
      )}
      {fallback && (
        <span className="badge dashed xs" title="原因未归类，请核对资料">
          不可执行
        </span>
      )}
      {visible.length > 1 && (
        <span className="text-3" style={{ fontSize: 11 }}>
          +{visible.length - 1} 条
        </span>
      )}
    </div>
  );

  const note = first?.reason
    ? first.reason
    : exec.purchase_status === "limited" && exec.daily_limit_cny != null
      ? `日限 ${fmtMoney(exec.daily_limit_cny, 0)}`
      : exec.lock_days
        ? `持有期 ${exec.lock_days} 天`
        : "";

  return onClick ? (
    <button
      type="button"
      onClick={onClick}
      style={{ background: "none", border: 0, padding: 0, textAlign: "left", cursor: "pointer", display: "block" }}
    >
      {content}
      {note && <div className={`exec-note${resolved.effectiveBlocked ? " exec-note--hard" : ""}`}>{note}</div>}
    </button>
  ) : (
    <div>
      {content}
      {note && <div className={`exec-note${resolved.effectiveBlocked ? " exec-note--hard" : ""}`}>{note}</div>}
    </div>
  );
}

/**
 * 详情块：facts + 全部规则（含静默项）+ 硬拦/软提醒说明。
 * 调用方约定：只在 asset_type=fund 且已区分「从未核查 / 读取失败 / 核查中」后传入；
 * exec=null 或非基金时本组件不渲染（missing 提示由调用方负责，Plan 页详情弹窗已实现）。
 */
export function FundProfileBlock({ exec, assetType }: { exec: Executability | null; assetType: string }) {
  const resolved = resolveExec(exec, assetType);
  // `!exec` 同时做类型收窄；「从未核查」提示不在组件里重复渲染，见上方调用方约定。
  if (!resolved.render || !exec) return null;

  const visible = visibleRules(exec.rules);
  const silent = silentRules(exec.rules);
  const hard = visible.filter((rule) => rule.level === "blocked" && !(resolved.hasStale && (rule.rule === "suspended" || rule.rule === "daily_limit_exceeded")));

  return (
    <div>
      <dl className="fund-facts">
        <div>
          <dt>申购状态</dt>
          <dd>{statusLabel(exec.purchase_status as PurchaseStatus, resolved.hasStale)}</dd>
        </div>
        <div>
          <dt>日限额 / 起购</dt>
          <dd>
            {exec.daily_limit_cny != null ? fmtMoney(exec.daily_limit_cny, 0) : "不限"} /{" "}
            {exec.min_purchase_cny != null ? fmtMoney(exec.min_purchase_cny, 0) : "—"}
          </dd>
        </div>
        <div>
          <dt>最短持有期</dt>
          <dd>{exec.lock_days ? `${exec.lock_days} 天` : "无"}</dd>
        </div>
        <div>
          <dt>费率</dt>
          <dd>{exec.fee_rate != null ? `${fmtNum(exec.fee_rate * 100, 2)}%` : "—"}</dd>
        </div>
        <div>
          <dt>资料来源</dt>
          <dd>{exec.source === "akshare" ? "akshare 每日刷新" : exec.source}</dd>
        </div>
        <div>
          <dt>抓取时间</dt>
          <dd>{exec.fetched_at ? exec.fetched_at.slice(0, 10) : "—"}</dd>
        </div>
      </dl>

      {hard.length > 0 && (
        <div className="hardblock">
          {hard.map((rule) => (
            <div key={`${rule.rule}-${rule.reason}`}>
              {ruleLabel(rule) ?? RULE_LABEL.suspended}：{rule.reason}
            </div>
          ))}
          <div style={{ marginTop: 4 }}>
            目标权重保留，等恢复申购后自动重排。<b>「复制参数」不受影响</b>，可先去平台核对。
          </div>
        </div>
      )}

      {resolved.needsConfirm && (
        <div className="softwarn">
          资料已过期（{exec.fetched_at?.slice(0, 10) ?? "时间未知"}）。当时显示的状态可能已变化，
          下单前请核对；主操作会要求二次确认。
        </div>
      )}

      {silent.length > 0 && (
        <div className="exec-note" style={{ marginTop: 8 }}>
          未标注为异常但值得知道：
          {silent.map((rule) => `${SILENT_LABEL[rule.rule as keyof typeof SILENT_LABEL] ?? rule.reason}`).join("；")}
        </div>
      )}

      {visible.length === 0 && silent.length === 0 && (
        <div className="exec-note" style={{ marginTop: 8 }}>
          资料未发现执行障碍。<b>未标注 ≠ 推荐</b>，可执行性不参与排序打分。
        </div>
      )}
    </div>
  );
}

/** 是否静默项（页面判断用） */
export { isSilent };
