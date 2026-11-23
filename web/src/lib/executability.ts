/**
 * 可执行性唯一决策面（设计规范 §14.6.4 冻结 8–20）。
 *
 * 组件层只做映射，**页面层不得再判一次「能不能买」**。
 * 三个纯函数：
 *   resolveExec        —— 是否渲染、是否阻断、是否需二次确认
 *   resolveBadgeTone   —— 徽章强度（只由 effectiveBlocked 派生）
 *   statusLabel        —— 状态文字（事实来自 purchase_status）
 *
 * 关键约束：
 *   * 过期资料只降级「会随申购状态失效」的阻断（suspended / daily_limit_exceeded）；
 *     未知阻断规则一律 fail-closed。
 *   * `blocks.length > 0` 是必须的：`[].every()` 恒真会把脏数据静默放行。
 *   * 7 天阈值不在这里 —— stale 的判定权归后端（stale_profile 规则存在即过期）。
 */

import type {
  ExecRule,
  ExecRuleId,
  Executability,
  PurchaseStatus,
  SilentExecRule,
  VisibleExecRule,
} from "../types/evidence";

const STALE_SENSITIVE = new Set<string>(["suspended", "daily_limit_exceeded"]);

/** 静默项：不出徽章，只进详情 facts */
const SILENT_RULES = new Set<string>(["limited_within", "small_scale", "young_fund"]);

export interface ResolvedExec {
  /** 非基金不进入可执行性体系，整块不渲染 */
  render: boolean;
  /** 当前是否真的被拦（已考虑过期资料降级） */
  effectiveBlocked: boolean;
  /** 资料过期 → 主 CTA 必须二次确认（独立于 blocked） */
  needsConfirm: boolean;
  hasStale: boolean;
}

export function resolveExec(exec: Executability | null | undefined, assetType: string): ResolvedExec {
  const idle: ResolvedExec = {
    render: false,
    effectiveBlocked: false,
    needsConfirm: false,
    hasStale: false,
  };
  if (!exec || assetType !== "fund") return idle;

  const rules = exec.rules ?? [];
  const hasStale = rules.some((rule) => rule.rule === "stale_profile");
  const blocks = rules.filter((rule) => rule.level === "blocked");

  // ① 必须存在阻断原因；② 且全部属于「会变」的一类，才允许因过期而降级
  const downgradable = blocks.length > 0 && blocks.every((rule) => STALE_SENSITIVE.has(rule.rule));
  const effectiveBlocked = Boolean(exec.blocked) && !(hasStale && downgradable);

  return { render: true, effectiveBlocked, needsConfirm: hasStale, hasStale };
}

export type ExecBadgeTone = "danger-solid" | "warn-solid" | "muted" | "muted-dashed";

/** 徽章强度只由 effectiveBlocked 派生：红实心 + 可点 CTA 是全站禁止的组合 */
export function resolveBadgeTone(status: PurchaseStatus, effectiveBlocked: boolean): ExecBadgeTone {
  switch (status) {
    case "suspended":
      return effectiveBlocked ? "danger-solid" : "warn-solid";
    case "limited":
      return "warn-solid";
    case "unknown":
      return "muted-dashed";
    case "open":
    default:
      return "muted";
  }
}

const STATUS_BASE: Record<PurchaseStatus, string> = {
  open: "开放申购",
  limited: "限额申购",
  suspended: "暂停申购",
  unknown: "状态未知",
};

/**
 * 状态文字。同一个 flag 必须同一措辞：
 *   open / limited → 「· 资料过期」
 *   suspended      → 「（资料过期）」——唯一例外，因为「暂停」这个结论本身可能已过期
 *   unknown        → 不加后缀（「状态未知」已含不可信，再叠是同义反复）
 */
export function statusLabel(status: PurchaseStatus, hasStale: boolean): string {
  const base = STATUS_BASE[status] ?? "状态未知";
  if (!hasStale) return base;
  if (status === "suspended") return "暂停申购（资料过期）";
  if (status === "unknown") return base;
  return `${base} · 资料过期`;
}

/** 可见徽章（按后端顺序，最多展示前若干条） */
export function visibleRules(rules: ExecRule[]): ExecRule[] {
  return (rules ?? []).filter((rule) => !SILENT_RULES.has(rule.rule));
}

export function silentRules(rules: ExecRule[]): ExecRule[] {
  return (rules ?? []).filter((rule) => SILENT_RULES.has(rule.rule));
}

export const RULE_LABEL: Record<VisibleExecRule, string> = {
  suspended: "暂停申购",
  daily_limit_exceeded: "超出日限额",
  below_min: "低于起购",
  lock_period: "锁定期内",
  unknown_status: "待人工确认",
  stale_profile: "资料过期",
};

/** 取规则的展示文字：未知规则返回 null（走 fail-closed 兜底徽章） */
export function ruleLabel(rule: ExecRule): string | null {
  const known = RULE_LABEL[rule.rule as VisibleExecRule];
  if (known) return known;
  return null;
}

/** 静默规则的中文说明（详情页 facts 用） */
export const SILENT_LABEL: Record<SilentExecRule, string> = {
  limited_within: "限大额（当前金额在额度内）",
  small_scale: "规模偏小（清盘风险）",
  young_fund: "成立不足 1 年",
};

export function isSilent(rule: ExecRuleId | string): boolean {
  return SILENT_RULES.has(rule);
}
