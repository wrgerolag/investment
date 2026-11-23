import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { api, ApiError } from "../lib/api";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { UniverseGate } from "../components/UniverseGate";
import { AsyncBlock } from "../components/AsyncBlock";
import { KpiCard } from "../components/KpiCard";
import { DataTable, type Column } from "../components/DataTable";
import { Badge, type BadgeTone } from "../components/Badge";
import { useToast } from "../components/Toast";
import { Delta, Money } from "../components/Delta";
import { fmtNum, fmtDate, rankScopeLabel } from "../lib/format";

/**
 * 选股 / 选基工作台。
 *
 * 两条业务线的口径本来就不同，硬塞在一页会互相稀释：
 *   - 选股：全市场 A 股（约 5000 只），看评分与反追涨，不关心净值精算；
 *   - 选 ETF：全市场 ETF，看价格序列精算与覆盖度（2026-11-23 ETF-only
 *     之后场外基金已撤出，本页不再有 4433 / NAV 口径）。
 * 所以拆成两个入口，共用同一套实现，只按 `mode` 换资产类型与文案。
 *
 * 关键：`assetTypes` 会同时传给后端过滤 universe / screen / plans，
 * 「池子多大」和候选、方案必须来自同一个池子，否则 KPI 会拿全市场当分母。
 */
export type PickMode = "stock" | "fund";

interface PickCopy {
  title: string;
  desc: string;
  assetTypes: string[];
  /** 第二档筛选（NAV 精算）的按钮文案 */
  navTab: string;
  navHint: string;
  subCoarse: string;
  subNav: string;
  assetLabel: string;
  poolTitle: string;
  poolSub: string;
  planTitle: string;
  planEmpty: string;
  screenEmpty: string;
}

const COPY: Record<PickMode, PickCopy> = {
  stock: {
    title: "选股",
    desc: "全市场 A 股筛选 · 反追涨评分 · 池子多大、排第几、样本够不够，三个数必须同时给",
    assetTypes: ["stock"],
    navTab: "风险指标精算（慢）",
    navHint: "逐只读价格序列，补算年化 / 夏普 / 最大回撤——慢，但回撤和夏普才是判断值不值得买的关键",
    subCoarse: "粗筛 + 反追涨评分（快）；年化 / 夏普 / 回撤需要切到「风险指标精算」",
    subNav: "含年化 / 夏普 / 最大回撤精算（逐只读价格序列，较慢）",
    assetLabel: "股票",
    poolTitle: "股票池构成",
    poolSub: "全市场 A 股，按类别统计",
    planTitle: "当前可执行股票方案",
    planEmpty: "近 7 天窗口内确实没有可执行的股票方案：样本不足或质量门槛未达标时，宁可空着也不凑数。可重新读取确认，或稍后再生成计划。",
    screenEmpty: "还没有股票候选。运行 afc pick 生成后再看，或点「重新读取」。",
  },
  fund: {
    // 2026-11-23 ETF-only：场外基金撤出主链路，本页只剩 ETF（路径 /pick/funds 保留）。
    title: "选 ETF",
    desc: "全市场 ETF 筛选 · 价格序列精算 · 覆盖度与可执行性分开说",
    assetTypes: ["etf"],
    navTab: "风险指标精算（逐只读价格序列）",
    navHint: "逐只读价格序列后精算年化 / 夏普 / 最大回撤——慢，但能剔除只靠一段行情撑起来的标的",
    subCoarse: "粗筛（不联网）；年化 / 夏普 / 回撤需要切到「风险指标精算」",
    subNav: "含价格序列精算：年化 / 夏普 / 最大回撤已算（逐只读库、较慢）",
    assetLabel: "ETF",
    poolTitle: "ETF 池构成",
    poolSub: "全市场 ETF，按类别统计",
    planTitle: "当前可执行 ETF 方案",
    planEmpty: "近 7 天窗口内确实没有可执行的 ETF 方案：样本不足或质量门槛未达标时，宁可空着也不凑数。可重新读取确认，或稍后再生成计划。",
    screenEmpty: "还没有 ETF 候选。运行 afc pick 生成后再看，或点「重新读取」。",
  },
};

const ASSET_LABEL: Record<string, string> = { fund: "场外基金", etf: "ETF", stock: "股票" };

/** 风险文案命中这些关键词 = 需要醒目提示（剔除 / 顶部 / 数据不足等）。 */
const RISK_KEYWORDS = ["剔除", "顶部", "方向不一致", "数据不足", "未做"];

/** 「说明」里属于口径 / 数据缺口的关键告警：必须置顶并醒目，不能平铺成普通 hint-line。 */
const ALERT_KEYWORDS = ["IC", "未进入筛选", "旧快照", "4433"];
const isAlertNote = (note: string): boolean => ALERT_KEYWORDS.some((keyword) => note.includes(keyword));

/** 布尔类参数：True / False 都要显示，不能把 False 当成缺失的「—」。 */
function paramBool(value: unknown): string {
  if (typeof value === "boolean") return value ? "是" : "否";
  return "—";
}

/** 心跳只取 HH:mm:ss；后端可能给带时区的 ISO，也可能给 naive 字符串。 */
function hhmmss(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (!Number.isNaN(parsed.getTime())) return parsed.toLocaleTimeString("zh-CN", { hour12: false });
  const match = value.match(/\d{2}:\d{2}:\d{2}/);
  return match ? match[0] : "—";
}

/** 排名截至日期：后端给 ISO 字符串，只显示 YYYY-MM-DD；缺失显示「—」。 */
function dateText(value: unknown): string {
  return typeof value === "string" && value ? fmtDate(value) : "—";
}

/**
 * 4433 判定结论：只有 true / false 才是真结论；null 或口径 unknown / expired
 * 都表示「没做判定」，绝不能显示成「未通过」——那是把数据缺口说成结论。
 */
function pass4433(scope: unknown, pass: unknown): { text: string; tone: BadgeTone } {
  const scopeText = typeof scope === "string" ? scope : "";
  if (pass == null || scopeText === "unknown" || scopeText === "expired") {
    return { text: "未做判定", tone: "amber" };
  }
  return pass === true ? { text: "通过", tone: "green" } : { text: "未通过", tone: "gray" };
}

/**
 * 选股页（asset_types=stock）后端**不注入** 4433 字段，四个键全为 undefined：
 * 此时显示「— 不适用」，而不是「未做判定」——后者只用于 fund/etf 链路里
 * 真的尝试过判定但拿不到结论（如 rank_scope='unknown'、pass_4433=null）的情形。
 */
const has4433 = (row: Record<string, unknown>): boolean =>
  row.rank_scope !== undefined ||
  row.pass_4433 !== undefined ||
  row.rank_note !== undefined ||
  row.rank_as_of !== undefined;

/** 同类排名：rank_1y / rank_total_1y 必须成对，缺任一显示「—」。 */
function rankText(row: Record<string, unknown>): string {
  const rank = row.rank_1y;
  const total = row.rank_total_1y;
  if (typeof rank !== "number" || typeof total !== "number") return "—";
  return `第 ${fmtNum(rank, 0)} / 共 ${fmtNum(total, 0)}`;
}

/**
 * 样本天数：优先 4433 的 days，回退精算的 nav_days（>0 才算有效样本）。
 * 都拿不到 = 「没算」，不是「样本不足」，返回 null 让调用方显示「—」。
 */
function sampleDays(row: Record<string, unknown>): number | null {
  if (typeof row.days === "number" && row.days > 0) return row.days;
  if (typeof row.nav_days === "number" && row.nav_days > 0) return row.nav_days;
  return null;
}

const MIN_SAMPLE_DAYS = 60;
const insufficientSample = (row: Record<string, unknown>): boolean => {
  const days = sampleDays(row);
  return days != null && days < MIN_SAMPLE_DAYS;
};

/**
 * 评分口径参数里的百分比：后端可能给 0.3 或 30，统一渲染成 "30%"。
 * 缺失（参数没下发 / 不是有限数）一律显示「—」，不回退到旧硬编码值。
 */
function paramPct(value: unknown): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return `${fmtNum(Math.abs(value) <= 1 ? value * 100 : value, 0)}%`;
}

function paramText(value: unknown, suffix = ""): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return `${fmtNum(value, 0)}${suffix}`;
}

/** 反追高动作：按后端取值显示「直接剔除」或「扣分」，缺失显示「—」。 */
function paramAntiChaseAction(value: unknown): string {
  if (value == null || value === "") return "—";
  const text = String(value);
  return text.includes("剔除") || /reject|exclude|remove|drop/i.test(text) ? "直接剔除" : "扣分";
}

/** 波动率区间 [下限, 上限]，缺失 / 非数组显示「—」。 */
function paramVolRange(value: unknown): string {
  if (!Array.isArray(value) || value.length < 2) return "—";
  return `${paramPct(value[0])} ~ ${paramPct(value[1])}`;
}

function CandidateTable({ candidates }: { candidates: Array<Record<string, unknown>> }) {
  const navigate = useNavigate();
  const columns: Column<Record<string, unknown>>[] = [
    { key: "code", header: "代码", width: 84, cell: (r) => <span className="mono">{String(r.code)}</span> },
    { key: "name", header: "名称", cell: (r) => <span className="name-cell">{String(r.name ?? "")}</span> },
    {
      key: "score",
      header: (
        <span title="综合评分：多窗口一致性 + 中期动量 + 指数基金加分 + 短中期不背离 + 周期位置（−10 ～ +4 分），再扣近 3 年累计为负（−5 分）、近 1 月暴涨、反追涨与短期过热">
          综合评分
        </span>
      ),
      numeric: true,
      width: 92,
      cell: (r) => (r.score != null ? <span className="tnum">{fmtNum(Number(r.score), 1)}</span> : "—"),
    },
    {
      key: "ret_1y",
      header: "近1年",
      numeric: true,
      width: 84,
      // 涨跌一律走 Delta：▲▼ 双编码 + 红涨绿跌 + tabular-nums，颜色不单独承担含义。
      cell: (r) => <Delta value={r.ret_1y != null ? Number(r.ret_1y) : null} digits={1} />,
    },
    {
      key: "annual_return",
      header: "年化",
      numeric: true,
      width: 76,
      cell: (r) =>
        r.annual_return != null ? <span className="tnum">{fmtNum(Number(r.annual_return) * 100, 1)}%</span> : "—",
    },
    {
      key: "sharpe",
      header: "夏普",
      numeric: true,
      width: 66,
      cell: (r) => (r.sharpe != null ? <span className="tnum">{fmtNum(Number(r.sharpe), 2)}</span> : "—"),
    },
    {
      key: "max_drawdown",
      header: "回撤",
      numeric: true,
      width: 76,
      // 回撤是负比率，Delta 会给出 ▼ + 绿色；此前只有 "-" 没有 ▼，违反双编码硬约束。
      cell: (r) => <Delta value={r.max_drawdown != null ? Number(r.max_drawdown) : null} digits={1} />,
    },
    {
      key: "rank_1y",
      header: (
        <span title="4433 同类排名：第几名 / 共几只，两者缺一不可；只给名次不给分母没有意义">
          同类排名
        </span>
      ),
      numeric: true,
      width: 108,
      cell: (r) => <span className="tnum">{rankText(r)}</span>,
    },
    {
      key: "days",
      header: <span title="4433 / 精算的样本天数，少于 60 天标「样本不足」">样本天数</span>,
      numeric: true,
      width: 96,
      cell: (r) => {
        const days = sampleDays(r);
        if (days == null) return <span className="text-3">—</span>;
        if (days < MIN_SAMPLE_DAYS) return <Badge tone="amber">样本不足 {fmtNum(days, 0)} 天</Badge>;
        return <span className="tnum">{fmtNum(days, 0)} 天 · 够</span>;
      },
    },
    {
      key: "rank_scope",
      header: (
        <span title="排名口径：peer_market=全市场同类 / pool=池内近似 / unknown=无可用排名 / expired=缓存已过期">
          排名口径
        </span>
      ),
      width: 100,
      cell: (r) => {
        // 选股页后端不注入 4433 字段：显示「— 不适用」，不报错、也不误标「未做判定」。
        if (!has4433(r)) return <span className="text-3">— 不适用</span>;
        const note = typeof r.rank_note === "string" ? r.rank_note : "";
        return (
          <span className="text-3" title={note || undefined}>
            {rankScopeLabel(typeof r.rank_scope === "string" ? r.rank_scope : null)}
          </span>
        );
      },
    },
    {
      key: "rank_as_of",
      header: <span title="同类排名的取数日期，仅全市场同类口径有值">排名截至</span>,
      width: 92,
      cell: (r) => <span className="tnum text-3">{has4433(r) ? dateText(r.rank_as_of) : "— 不适用"}</span>,
    },
    {
      key: "pass_4433",
      header: (
        <span title="true=通过 / false=未通过；null 或口径 unknown / expired 一律「未做判定」，不是「未通过」">
          4433 判定
        </span>
      ),
      width: 92,
      cell: (r) => {
        // 选股页无 4433 字段 → 「— 不适用」；fund/etf 链路里 rank_scope='unknown'、
        // pass_4433=null 这种「尝试过但没结论」才走 pass4433 显示「未做判定」。
        if (!has4433(r)) return <span className="text-3">— 不适用</span>;
        const result = pass4433(r.rank_scope, r.pass_4433);
        const note = typeof r.rank_note === "string" ? r.rank_note : "";
        return (
          <Badge tone={result.tone} title={note || undefined}>
            {result.text}
          </Badge>
        );
      },
    },
    {
      key: "reasons",
      header: "理由",
      cell: (r) => {
        const reasons = (r.reasons as string[]) ?? [];
        if (reasons.length === 0) return <span className="text-3">—</span>;
        return (
          <span className="text-3" title={reasons.join("；")}>
            {reasons[0]}
            {reasons.length > 1 ? ` 等 ${reasons.length} 条` : ""}
          </span>
        );
      },
    },
    {
      key: "risks",
      header: "风险 / 数据不足",
      cell: (r) => {
        const risks = (r.risks as string[]) ?? [];
        if (risks.length === 0) return <span className="text-3">—</span>;
        const full = risks.join("；");
        const flagged = RISK_KEYWORDS.some((keyword) => full.includes(keyword));
        const text = risks[0] + (risks.length > 1 ? ` 等 ${risks.length} 条` : "");
        return flagged ? (
          <Badge tone="amber" title={full}>
            {text}
          </Badge>
        ) : (
          <span className="text-3" title={full}>
            {text}
          </span>
        );
      },
    },
    {
      key: "ops",
      header: "操作",
      width: 142,
      cell: (r) => (
        <div style={{ display: "flex", gap: 6 }}>
          <button
            type="button"
            className="btn ghost sm"
            onClick={() => navigate(`/market?code=${encodeURIComponent(String(r.code))}`)}
          >
            看行情
          </button>
          <button type="button" className="btn ghost sm" onClick={() => navigate("/plan")}>
            看方案
          </button>
        </div>
      ),
    },
  ];
  return (
    <DataTable
      rows={candidates.slice(0, 15)}
      columns={columns}
      rowKey={(r) => String(r.code) + ":" + String(r.asset_type ?? "")}
      // 样本不足 ≠ 废案：is-inconclusive 只给首列琥珀竖条，不整行置灰（设计规范 §样本不足）。
      rowClassName={(r) => (insufficientSample(r) ? "is-inconclusive" : undefined)}
    />
  );
}

export function PickScreen({ mode }: { mode: PickMode }) {
  const copy = COPY[mode];
  const freshness = useFreshness();
  // P0-G + 方案 A：硬闸锚定**执行层**（持仓 / 在途条件单 / 模拟仓 / 候选的最新行情）。
  // lag=1 也算未达到要求日：触发价与止损价必须建立在最新行情上，因此只有 ok 才放行。
  // 排名层（全市场快照）落后仍只披露、不禁用按钮。
  const freshnessLevel = freshness.data?.level;
  const execution = freshness.data?.execution;
  const executionLevel = execution?.level;
  const dataTooOld = executionLevel !== "ok";
  const executionLag = Number(execution?.lag_trading_days ?? 0);
  const rankingStale = freshnessLevel === "stale" || freshnessLevel === "unknown";
  const stockLag = Number(freshness.data?.sources?.["行情"]?.lag ?? 0);
  const toast = useToast();
  const queryClient = useQueryClient();
  const [withNav, setWithNav] = useState(false);
  const query = useQuery({
    queryKey: ["pick", mode, withNav],
    queryFn: () => api.pick({ withNav, assetTypes: copy.assetTypes }),
    staleTime: 5 * 60_000,
  });
  const data = query.data;
  // 全量池未就绪：后端返回 409 universe_not_ready。此时不显示普通错误，
  // 改渲染闸门面板（自动补齐 / 缺口 / 进度 / 对比）。
  const gateError =
    query.error instanceof ApiError && query.error.code === "universe_not_ready"
      ? query.error
      : null;
  const universe = (data?.universe ?? {}) as Record<string, unknown>;
  const details = (universe["明细"] as Array<Record<string, unknown>>) ?? [];
  const plans = (data?.plans ?? []) as Array<Record<string, unknown>>;
  const coverage = (data?.coverage ?? {}) as Record<string, unknown>;
  const coverageDetails = Array.isArray(coverage["明细"]) ? (coverage["明细"] as Array<Record<string, unknown>>) : [];
  const total = typeof universe["总数"] === "number" ? (universe["总数"] as number) : null;

  const screen = (data?.screen ?? {}) as Record<string, unknown>;
  const screenCandidates = (screen["候选"] as Record<string, Array<Record<string, unknown>>>) ?? {};
  const categoryNames = Object.keys(screenCandidates).filter((k) => (screenCandidates[k]?.length ?? 0) > 0);
  const picked = categoryNames.reduce((sum, key) => sum + screenCandidates[key].length, 0);
  const screenNum = (key: string): number | null =>
    typeof screen[key] === "number" ? (screen[key] as number) : null;
  const scanned = screenNum("扫描标的数");
  const passed = screenNum("通过粗筛");
  const priced = screenNum("完成精算");
  const rejectedTop = Object.entries((screen["剔除统计"] as Record<string, number>) ?? {})
    .filter(([, count]) => Number(count) > 0)
    .sort((a, b) => Number(b[1]) - Number(a[1]))
    .slice(0, 5);
  const notes = Array.isArray(screen["说明"]) ? (screen["说明"] as string[]) : [];
  // 关键告警（IC 实证 / 旧快照 / 未进入筛选 / 4433 口径）置顶醒目，普通说明仍平铺。
  const alertNotes = notes.filter(isAlertNote);
  const plainNotes = notes.filter((note) => !isAlertNote(note));
  const rankCaliber = typeof screen["4433口径"] === "string" ? (screen["4433口径"] as string) : "";
  // 逐层真实计数：后端把「中间去哪了」记在 screen["层级计数"]，
  // 缺失的键一律显示「—」，绝不拿 0 冒充「没剔除」。
  const layerCounts = (screen["层级计数"] ?? {}) as Record<string, unknown>;
  const layerNum = (key: string): number | null =>
    typeof layerCounts[key] === "number" ? (layerCounts[key] as number) : null;
  // 「层级计数」真实 12 键；「完成精算」是 screen 顶层键（原 5 项 KV 已按 priced 展示），不在此列。
  const funnelKeys = [
    "池子总数", "池子行数", "收益字段缺失未入SQL", "非正常状态剔除",
    "历史日线不足剔除", "进入窗口筛选", "窗口过滤剔除", "通过粗筛",
    "粗筛入选", "反追高剔除", "评分通过（截断前）", "截断后候选",
  ];
  const hasLayerCounts = funnelKeys.some((key) => layerNum(key) != null);
  const params = (screen["参数"] ?? {}) as Record<string, unknown>;
  const p = (key: string): unknown => params[key];

  const coverageTotal = typeof coverage["总数"] === "number" ? (coverage["总数"] as number) : null;
  const coverageWith = typeof coverage["有收益数据的"] === "number" ? (coverage["有收益数据的"] as number) : null;
  const coverageWarning = data?.coverage_warning ?? "";
  const planCaliber = data?.["方案口径"] ?? "";
  // 全量池快照截至日：选股看 stock，选基看 fund / etf；缺失显示「—」。
  const asOfMap = (universe["收益快照截至"] ?? {}) as Record<string, string | null>;
  const snapshotAsOf =
    mode === "stock"
      ? asOfMap.stock ?? ""
      : [asOfMap.fund, asOfMap.etf].filter(Boolean).join(" / ");

  // ---- 一键生成计划（afc plan 按钮版） ----
  const genPlans = useMutation({
    mutationFn: () => api.generatePlans(mode),
    onSuccess: () => {
      toast.push({ tone: "info", message: "已启动计划生成（含 NAV 精算，可能要几分钟）" });
      void genStatus.refetch();
    },
    onError: (error: Error) => toast.push({ tone: "error", message: error.message }),
  });
  const genStatus = useQuery({
    queryKey: ["plan-gen-status"],
    queryFn: api.planGenerateStatus,
    refetchInterval: (query) => (genPlans.isPending || query.state.data?.running ? 2000 : false),
  });
  // 生成完成后自动刷新页面上的方案（两页共用同一批计划，按前缀一起失效）
  const [lastFinished, setLastFinished] = useState<string | null | undefined>(null);
  useEffect(() => {
    const finished = genStatus.data?.finished_at;
    if (finished && finished !== lastFinished) {
      setLastFinished(finished);
      void queryClient.invalidateQueries({ queryKey: ["pick"] });
      void queryClient.invalidateQueries({ queryKey: ["plans"] });
      void queryClient.invalidateQueries({ queryKey: ["action-plans"] });
      // 「任务跑完了」不等于「产出了方案」：闸门全拦、候选为空时
      // finished_at 照样有值，早先无条件报成功，用户刷新后看到空列表。
      const summary = genStatus.data?.summary ?? null;
      const produced = Number(summary?.trade_plan ?? 0) + Number(summary?.action_plan ?? 0);
      const blocked = summary?.blocked_by === "stale_data";
      if (genStatus.data?.error) {
        // 闸门拦下不是「失败」：后端那句已写明该补什么，再套一层"失败"会误导
        toast.push({
          tone: "error",
          duration: blocked ? 8000 : undefined,
          message: blocked ? genStatus.data.error : `计划生成失败：${genStatus.data.error}`,
        });
      } else if (produced > 0 && summary?.ranking_stale) {
        // P0-G：排名层落后不冻结生成，但「生成成功」不等于「结论用的是新快照」
        toast.push({
          tone: "warn",
          duration: 8000,
          message: `计划已生成 ${produced} 条，页面已刷新；但排名层快照落后，入选顺序基于旧快照（条件单参数用的是执行层最新行情，详见顶部横幅）`,
        });
      } else if (produced > 0) {
        toast.push({ tone: "success", message: `计划已生成 ${produced} 条，页面已刷新` });
      } else {
        toast.push({ tone: "info", message: "计划生成已结束，但本次没有产出方案（详见下方空态说明）" });
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [genStatus.data?.finished_at, genStatus.data?.error, lastFinished, queryClient]);

  // 方案空态分三类：生成任务在跑 / 本资产类型没分到方案 / 近 7 天窗口确实没有方案。
  // 生成器按资产类型分别产出，「跑过且全局有产出、但本类型为空」要单独说明，
  // 不再一律引导用户去点「生成计划」。
  const planEmptyText = (() => {
    if (genPlans.isPending || genStatus.data?.running) {
      return "计划生成中，请稍候…（后台按资产类型分别产出，完成后自动刷新）";
    }
    if (genStatus.data?.timed_out) {
      return "最近一次计划生成已超时（看门狗停止了轮询），本次可能没有产出完整方案；可重新生成或稍后再看。";
    }
    const summary = (genStatus.data?.summary ?? null) as Record<string, unknown> | null;
    const byKind = (summary?.by_kind ?? null) as Record<string, unknown> | null;
    const totalProduced = Number(summary?.trade_plan ?? 0) + Number(summary?.action_plan ?? 0);
    const kindProduced = byKind?.[mode] != null ? Number(byKind[mode]) : null;
    if (genStatus.data?.finished_at && (kindProduced === 0 || (kindProduced == null && totalProduced > 0))) {
      return `最近一次生成已产出方案，但${copy.assetLabel}这一类没有分到（生成器按资产类型分别产出）。可切换另一入口查看，或重新生成计划。`;
    }
    return copy.planEmpty;
  })();

  const planColumns: Column<Record<string, unknown>>[] = [
    { key: "code", header: "代码", width: 84, cell: (r) => <span className="mono">{String(r.code)}</span> },
    { key: "name", header: "名称", cell: (r) => <span className="name-cell">{String(r.name ?? "")}</span> },
    {
      key: "action",
      header: "动作",
      width: 80,
      cell: (r) => {
        // BadgeTone 只有 red/green/amber/blue/gray/outline；原先的 "orange" 会产出
        // 未定义样式（badge orange 无 CSS），且 as never 会把非法值偷偷塞进来。
        const tone: BadgeTone =
          String(r.action) === "open"
            ? "green"
            : String(r.action) === "take_profit" || String(r.action) === "reduce"
              ? "amber"
              : String(r.action) === "watch"
                ? "gray"
                : "blue";
        return <Badge tone={tone}>{String(r.action)}</Badge>;
      },
    },
    {
      key: "amount",
      header: "金额",
      numeric: true,
      width: 108,
      // 金额一律带 ¥ + tabular-nums，不再用裸 fmtNum。
      cell: (r) => (r.amount != null ? <Money value={Number(r.amount)} digits={0} /> : "—"),
    },
    {
      key: "suggested_weight",
      header: "建议权重",
      numeric: true,
      width: 96,
      cell: (r) =>
        r.suggested_weight != null ? <span className="tnum">{fmtNum(Number(r.suggested_weight) * 100, 1)}%</span> : "—",
    },
    {
      key: "trigger_value",
      header: "触发",
      numeric: true,
      width: 76,
      cell: (r) =>
        r.trigger_value != null ? <span className="tnum">{fmtNum(Number(r.trigger_value) * 100, 1)}%</span> : "—",
    },
    {
      key: "stop_loss",
      header: "止损",
      numeric: true,
      width: 76,
      cell: (r) =>
        r.stop_loss != null ? <span className="tnum">-{fmtNum(Math.abs(Number(r.stop_loss)) * 100, 1)}%</span> : "—",
    },
    {
      key: "score",
      header: "评分",
      numeric: true,
      width: 68,
      cell: (r) => (r.score != null ? <span className="tnum">{fmtNum(Number(r.score), 1)}</span> : "—"),
    },
    {
      key: "status",
      header: "状态",
      width: 80,
      cell: (r) => <Badge tone={String(r.status) === "done" ? "green" : "gray"}>{String(r.status)}</Badge>,
    },
  ];

  const poolColumns: Column<Record<string, unknown>>[] = [
    mode === "fund"
      ? {
          key: "asset_type",
          header: "类型",
          width: 80,
          cell: (r: Record<string, unknown>) => (
            <span className="text-3">{ASSET_LABEL[String(r.asset_type)] ?? String(r.asset_type)}</span>
          ),
        }
      : null,
    { key: "category", header: "类别", cell: (r: Record<string, unknown>) => <span>{String(r.category ?? "未分类")}</span> },
    {
      key: "n",
      header: "只数",
      numeric: true,
      width: 70,
      cell: (r: Record<string, unknown>) => <span className="tnum">{fmtNum(Number(r.n), 0)}</span>,
    },
  ].filter(Boolean) as Column<Record<string, unknown>>[];

  const marketScore =
    data?.market && typeof data.market.total_score === "number" ? fmtNum(data.market.total_score as number, 1) : "—";

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">{copy.title}</h1>
          <p className="page-desc">{copy.desc}</p>
        </div>
        <div className="page-actions">
          <div className="tabs" role="tablist" aria-label="筛选方式">
            <button
              type="button"
              role="tab"
              aria-selected={!withNav}
              className={!withNav ? "active" : ""}
              onClick={() => setWithNav(false)}
            >
              粗筛（快）
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={withNav}
              className={withNav ? "active" : ""}
              onClick={() => {
                if (!withNav) setWithNav(true);
                else void query.refetch();
              }}
              title={copy.navHint}
            >
              {copy.navTab}
            </button>
          </div>
          <button
            type="button"
            className="btn primary"
            disabled={genPlans.isPending || genStatus.data?.running || dataTooOld || Boolean(gateError)}
            onClick={() => void genPlans.mutate()}
            title={
              gateError
                ? "全量池未就绪：先等补齐完成，不会用旧池生成计划。"
                : dataTooOld
                  ? "执行层行情落后/未知：旧价格算出的触发价与止损价不安全，后端会拒绝生成。先同步行情。"
                  : "后台每日 16:20 自动生成计划；此按钮立即重算并覆盖今晚的自动生成结果"
            }
          >
            {genStatus.data?.running ? "生成中…" : "生成计划（立即重算）"}
          </button>
          <button type="button" className="btn secondary" onClick={() => void query.refetch()} disabled={query.isFetching}>
            {query.isFetching ? <span className="spinner" aria-hidden="true" /> : null}
            重新读取
          </button>
        </div>
      </div>

      {genStatus.data?.timed_out ? (
        // 超时单独给醒目告警，不能只当成普通 error 混在 hint-line 里。
        <div className="banner warn" role="alert" style={{ marginTop: 10 }}>
          <span className="banner-icon" aria-hidden="true">!</span>
          <span className="banner-text">
            计划生成已超时（看门狗停止了轮询）：本次可能没有产出完整方案，结论可能不完整。
            {genStatus.data.last_progress_at ? ` 最近心跳 ${hhmmss(genStatus.data.last_progress_at)}。` : ""}
            {genStatus.data.message ? ` ${genStatus.data.message}` : ""}
            可稍后「重新读取」，或点「生成计划（立即重算）」重跑。
          </span>
        </div>
      ) : genStatus.data?.message && (genPlans.isPending || genStatus.data?.running || genStatus.data?.finished_at) ? (
        <div
          className="hint-line"
          style={{ marginTop: 10, color: genStatus.data?.error ? "var(--danger)" : undefined }}
        >
          {genStatus.data.message}
          {genStatus.data?.running && genStatus.data?.summary ? "（后台计算中…）" : ""}
          {genStatus.data?.running && genStatus.data?.last_progress_at
            ? ` · 最近心跳 ${hhmmss(genStatus.data.last_progress_at)}`
            : ""}
          {genStatus.data?.summary?.mode ? ` · 生成模式：${genStatus.data.summary.mode}` : ""}
        </div>
      ) : dataTooOld ? (
        <div className="hint-line" style={{ marginTop: 10, color: "var(--danger)" }}>
          {executionLevel == null || executionLevel === "unknown"
            ? "执行层行情新鲜度未知，「生成计划」已禁用：无法确认持仓 / 在途条件单 / 候选标的的价格是不是最新的。"
            : `执行层行情落后 ${executionLag} 个交易日，「生成计划」已禁用：条件单的触发价与止损价必须由这些标的的最新价推导。`}
          请先在顶部横幅同步行情（只同步执行层持仓 / 在途 / 候选），补齐后按钮会自动恢复。
        </div>
      ) : (
        <div className="hint-line" style={{ marginTop: 10 }}>
          后台每日 16:20 自动生成计划；此按钮立即重算并覆盖今晚的自动生成结果。
          {rankingStale ? (
            <span style={{ color: "var(--warning-text)" }}>
              {" "}
              排名层快照落后（行情 {stockLag} 个交易日）：可以生成，但入选顺序基于旧快照；
              条件单参数用的是执行层最新行情。
            </span>
          ) : null}
        </div>
      )}

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void query.refetch()} refreshing={query.isFetching} />

      {gateError ? (
        <UniverseGate
          assetTypes={copy.assetTypes}
          initialError={gateError}
          onReady={() => void query.refetch()}
        />
      ) : null}

      <div className="kpi-row">
        <KpiCard
          label="候选池规模"
          value={total != null ? `${total.toLocaleString("zh-CN")} 只` : "—"}
          sub={
            (mode === "fund"
              ? "场外基金 + ETF，能参与排序的标的"
              : "全市场 A 股，能参与排序的标的") + ` · 收益快照截至 ${snapshotAsOf || "—"}`
          }
        />
        {mode === "fund" ? (
          <KpiCard
            label="ETF 收益覆盖"
            value={
              coverageTotal != null && coverageWith != null
                ? `${fmtNum(coverageWith, 0)} / ${fmtNum(coverageTotal, 0)}`
                : "—"
            }
            sub="有近 1 年收益数据的 ETF / 总数"
          />
        ) : (
          <KpiCard
            label="粗筛通过"
            value={passed != null ? `${fmtNum(passed, 0)} 只` : "—"}
            sub={scanned != null ? `从 ${fmtNum(scanned, 0)} 只里筛出来` : "尚未筛选"}
          />
        )}
        <KpiCard
          label="入选候选"
          value={`${fmtNum(picked, 0)} 只`}
          sub={categoryNames.length > 0 ? `分布在 ${categoryNames.length} 个类别` : "本次没有候选"}
        />
        <KpiCard label="市场温度" value={marketScore} sub="结论建立在这个温度口径上" />
      </div>

      <div className="grid-main">
        <div className="col">
          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">筛选候选（{copy.assetLabel}）</h2>
                <div className="card-sub">{withNav ? copy.subNav : copy.subCoarse}</div>
              </div>
            </div>
            <div className="card-body">
              {rankCaliber && (
                <div className="hint-line" style={{ marginBottom: 10 }}>
                  <Badge tone="blue">4433 口径</Badge> {rankCaliber}
                </div>
              )}
              <AsyncBlock
                isLoading={query.isLoading}
                isError={query.isError && !gateError}
                error={query.error}
                isEmpty={categoryNames.length === 0}
                empty={gateError ? "等待全量池补齐后再筛选……" : copy.screenEmpty}
                skeletonRows={5}
                onRetry={() => void query.refetch()}
              >
                <div className="stack" style={{ gap: 16 }}>
                  {categoryNames.map((category) => {
                    const rows = screenCandidates[category];
                    return (
                      <div key={category}>
                        <div className="card-sub" style={{ marginBottom: 6 }}>
                          {category}（{rows.length} 只{rows.length > 15 ? "，显示前 15" : ""}）
                        </div>
                        <CandidateTable candidates={rows} />
                      </div>
                    );
                  })}
                </div>
              </AsyncBlock>
            </div>
          </section>

          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">{copy.planTitle}</h2>
                <div className="card-sub">建仓 / 定投 / 止盈 / 减仓方案；程序只给方案，不自动下单</div>
                {planCaliber && <div className="card-sub" style={{ marginTop: 2 }}>{planCaliber}</div>}
              </div>
            </div>
            <div className="card-body">
              <AsyncBlock
                isLoading={query.isLoading}
                isError={query.isError && !gateError}
                error={query.error}
                isEmpty={plans.length === 0}
                empty={gateError ? "等待全量池补齐后再生成 / 读取方案……" : planEmptyText}
                skeletonRows={5}
                onRetry={() => void query.refetch()}
              >
                <DataTable rows={plans} columns={planColumns} rowKey={(r) => String(r.code) + String(r.action)} />
              </AsyncBlock>
            </div>
          </section>
        </div>

        <div className="col">
          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">筛选漏斗</h2>
                <div className="card-sub">每个数字都是同一批标的：池子 → 逐层过滤 → 入选</div>
              </div>
            </div>
            <div className="card-body">
              <AsyncBlock
                isLoading={query.isLoading}
                isError={query.isError && !gateError}
                error={query.error}
                isEmpty={scanned == null && total == null}
                skeletonHeight={120}
                empty="还没有筛选结果。"
              >
                <div className="stack" style={{ gap: 12 }}>
                  <dl className="kv-list">
                    <div style={{ display: "contents" }}>
                      <dt>候选池规模</dt>
                      <dd className="tnum">{total != null ? `${fmtNum(total, 0)} 只` : "—"}</dd>
                    </div>
                    <div style={{ display: "contents" }}>
                      <dt>扫描标的数</dt>
                      <dd className="tnum">{scanned != null ? `${fmtNum(scanned, 0)} 只` : "—"}</dd>
                    </div>
                    <div style={{ display: "contents" }}>
                      <dt>通过粗筛</dt>
                      <dd className="tnum">{passed != null ? `${fmtNum(passed, 0)} 只` : "—"}</dd>
                    </div>
                    <div style={{ display: "contents" }}>
                      <dt>完成精算</dt>
                      <dd className="tnum">
                        {withNav ? (priced != null ? `${fmtNum(priced, 0)} 只` : "—") : "未开启"}
                      </dd>
                    </div>
                    <div style={{ display: "contents" }}>
                      <dt>入选候选</dt>
                      <dd className="tnum">{`${fmtNum(picked, 0)} 只`}</dd>
                    </div>
                  </dl>

                  {hasLayerCounts && (
                    <div>
                      <div className="card-sub" style={{ marginBottom: 6 }}>
                        逐层计数（后端真实计数；缺失显示「—」，不拿 0 冒充「没剔除」）
                      </div>
                      <dl className="kv-list">
                        {funnelKeys.map((key) => {
                          const value = layerNum(key);
                          return (
                            <div key={key} style={{ display: "contents" }}>
                              <dt>{key}</dt>
                              <dd className="tnum">{value != null ? `${fmtNum(value, 0)} 只` : "—"}</dd>
                            </div>
                          );
                        })}
                      </dl>
                    </div>
                  )}

                  {!withNav && (
                    <div className="hint-line">本次未做精算：年化 / 夏普 / 回撤为空是「没算」，不是「表现差」。</div>
                  )}

                  {rejectedTop.length > 0 && (
                    <div>
                      <div className="card-sub" style={{ marginBottom: 6 }}>
                        主要剔除原因
                      </div>
                      <dl className="kv-list">
                        {rejectedTop.map(([reason, count]) => (
                          <div key={reason} style={{ display: "contents" }}>
                            <dt>{reason}</dt>
                            <dd className="tnum">{fmtNum(Number(count), 0)} 只</dd>
                          </div>
                        ))}
                      </dl>
                    </div>
                  )}

                  {alertNotes.length > 0 && (
                    <div className="stack" style={{ gap: 6 }}>
                      {alertNotes.map((note, index) => (
                        <div
                          key={`alert-${index}`}
                          className="hint-line"
                          style={{ display: "flex", gap: 8, alignItems: "flex-start" }}
                        >
                          <Badge tone="amber">关键提示</Badge>
                          <span>{note}</span>
                        </div>
                      ))}
                    </div>
                  )}

                  {plainNotes.length > 0 && (
                    <div className="hint-line">
                      {plainNotes.map((note, index) => (
                        <div key={`plain-${index}`}>{note}</div>
                      ))}
                    </div>
                  )}
                </div>
              </AsyncBlock>
            </div>
          </section>

          {mode === "fund" && (
            <section className="card">
              <div className="card-head">
                <div>
                  <h2 className="card-title">{copy.poolTitle}</h2>
                  <div className="card-sub">{copy.poolSub}</div>
                </div>
              </div>
              <div className="card-body">
                <AsyncBlock
                  isLoading={query.isLoading}
                  isError={query.isError && !gateError}
                  error={query.error}
                  isEmpty={details.length === 0}
                  empty="还没有标的池统计。运行 afc universe 生成后再看。"
                  skeletonRows={5}
                  onRetry={() => void query.refetch()}
                >
                  <DataTable
                    rows={details}
                    columns={poolColumns}
                    rowKey={(r) => `${String(r.asset_type)}-${String(r.category)}`}
                  />
                </AsyncBlock>
              </div>
            </section>
          )}

          {mode === "fund" && (
            <section className="card">
              <div className="card-head">
                <h2 className="card-title">ETF 收益覆盖度</h2>
                <div className="card-sub">没有收益数据的 ETF 进不了排名——不是 0 分，是「不算」</div>
              </div>
              <div className="card-body">
                {coverageWarning && (
                  <div className="banner warn" role="alert" style={{ marginBottom: 12 }}>
                    <span className="banner-icon" aria-hidden="true">!</span>
                    <span className="banner-text">{coverageWarning}</span>
                  </div>
                )}
                <AsyncBlock
                  isLoading={query.isLoading}
                  isError={query.isError && !gateError}
                  error={query.error}
                  isEmpty={Object.keys(coverage).length === 0}
                  skeletonHeight={120}
                  empty="还没有覆盖率统计。"
                >
                  <div className="stack" style={{ gap: 12 }}>
                    <dl className="kv-list">
                      <div style={{ display: "contents" }}>
                        <dt>ETF 总数</dt>
                        <dd className="tnum">{coverageTotal != null ? fmtNum(coverageTotal, 0) : "—"}</dd>
                      </div>
                      <div style={{ display: "contents" }}>
                        <dt>有收益数据的</dt>
                        <dd className="tnum">{coverageWith != null ? fmtNum(coverageWith, 0) : "—"}</dd>
                      </div>
                    </dl>
                    {coverageDetails.length > 0 && (
                      <DataTable
                        rows={coverageDetails}
                        columns={[
                          { key: "category", header: "类别", cell: (r) => <span>{String(r.category ?? "—")}</span> },
                          {
                            key: "总数",
                            header: "总数",
                            numeric: true,
                            cell: (r) => <span className="tnum">{fmtNum(Number(r["总数"]), 0)}</span>,
                          },
                          {
                            key: "有近1年",
                            header: "有近1年",
                            numeric: true,
                            cell: (r) => <span className="tnum">{fmtNum(Number(r["有近1年"]), 0)}</span>,
                          },
                          {
                            key: "有近6月",
                            header: "有近6月",
                            numeric: true,
                            cell: (r) => <span className="tnum">{fmtNum(Number(r["有近6月"]), 0)}</span>,
                          },
                        ]}
                        rowKey={(r) => String(r.category)}
                      />
                    )}
                  </div>
                </AsyncBlock>
              </div>
            </section>
          )}

          <section className="card">
            <div className="card-head">
              <div>
                <h2 className="card-title">评分口径</h2>
                <div className="card-sub">分数只说明「在同一口径下排在哪里」，不是推荐</div>
              </div>
            </div>
            <div className="card-body">
              <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12, lineHeight: 1.9, color: "var(--text-secondary)" }}>
                <li>多窗口一致为正（近3月 / 6月 / 1年）＋12</li>
                <li>中期动量（3月、6月年化取保守值）最高 ＋15</li>
                <li>指数基金加分 ＋8（费率低、透明）</li>
                <li>短中期不背离 ＋6</li>
                <li>周期位置：按所处位置给 −10 ～ +4 分</li>
                <li>近 3 年累计收益为负 −5 分</li>
                <li>近 1 月暴涨扣分</li>
                <li>
                  反追涨：近 1 年涨幅 &gt; {paramPct(p("反追涨阈值"))} 且处于同类前{" "}
                  {paramPct(p("反追高分位"))} → {paramAntiChaseAction(p("反追高动作"))}
                </li>
              </ul>
              <div className="card-sub" style={{ marginTop: 10, marginBottom: 4 }}>
                当前参数（由筛选结果下发，缺失显示「—」）
              </div>
              <dl className="kv-list">
                <div style={{ display: "contents" }}>
                  <dt>反追涨阈值</dt>
                  <dd className="tnum">{paramPct(p("反追涨阈值"))}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>反追高分位</dt>
                  <dd className="tnum">{paramPct(p("反追高分位"))}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>反追高动作</dt>
                  <dd className="tnum">{paramAntiChaseAction(p("反追高动作"))}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>最少净值天数</dt>
                  <dd className="tnum">{paramText(p("最少净值天数"), " 个交易日")}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>回撤上限</dt>
                  <dd className="tnum">{paramPct(p("回撤上限"))}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  {/* 后端真实键是「风险指标窗口（年）」，旧键「风险窗口年数」恒读不到 → 恒显「—」。 */}
                  <dt>风险指标窗口（年）</dt>
                  <dd className="tnum">{paramText(p("风险指标窗口（年）"), " 年")}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>最少同类样本</dt>
                  <dd className="tnum">{paramText(p("最少同类样本"), " 只")}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>股票最少历史天数</dt>
                  <dd className="tnum">{paramText(p("股票最少历史天数"), " 个交易日")}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>排除非正常状态</dt>
                  <dd className="tnum">{paramBool(p("排除非正常状态"))}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>最短历史日线</dt>
                  <dd className="tnum">{paramText(p("最短历史日线"), " 根")}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>每类候选数</dt>
                  <dd className="tnum">{paramText(p("每类候选数"))}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>每类最终数</dt>
                  <dd className="tnum">{paramText(p("每类最终数"))}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>波动率区间</dt>
                  <dd className="tnum">{paramVolRange(p("波动率区间"))}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>股票回撤上限</dt>
                  <dd className="tnum">{paramPct(p("股票回撤上限"))}</dd>
                </div>
                <div style={{ display: "contents" }}>
                  <dt>股票波动上限</dt>
                  <dd className="tnum">{paramPct(p("股票波动上限"))}</dd>
                </div>
              </dl>
              <div className="hint-line" style={{ marginTop: 8 }}>
                精算另设闸门：最大回撤超过 {paramPct(p("回撤上限"))}、净值历史不足{" "}
                {paramText(p("最少净值天数"), " 个交易日")} 的不进候选。
              </div>
            </div>
          </section>
        </div>
      </div>
    </>
  );
}
