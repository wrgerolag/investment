import { useState, useEffect, useMemo, useRef, type CSSProperties } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api, request, type Plan } from "../lib/api";
import type { ActionPlan, Executability, FundProfile } from "../types/evidence";
import type { TrackingItem } from "../types/pages";
import { ACTION_TEXT, PLAN_STATUS_TEXT } from "../types/evidence";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { DataTable, type Column } from "../components/DataTable";
import { AsyncBlock, InlineError } from "../components/AsyncBlock";
import { Badge, type BadgeTone } from "../components/Badge";
import { Delta } from "../components/Delta";
import { Modal } from "../components/Modal";
import { useToast } from "../components/Toast";
import { WorkspaceIcon } from "../components/WorkspaceIcon";
import { ExecutabilityCell, FundProfileBlock } from "../components/evidence/Executability";
import { fmtDate, fmtDateTime, fmtMoney, fmtNum, priceDigits } from "../lib/format";

/**
 * /api/action-plans 只返回表列（action_plan 表没有 executability 字段），
 * 可执行性须由 /api/funds/profiles 的基金资料在页面内补齐。
 * 后端是 blocked / rules 的权威来源（含 stale_profile 资料过期规则），
 * 前端只做字段映射，**绝不自己编 7 天阈值或阻断结论**。
 */
function toExecutability(profile: FundProfile): Executability {
  const rules = profile.rules ?? [];
  const ruleBlocked = rules.some((rule) => rule.level === "blocked");
  return {
    blocked:
      Boolean(profile.blocked) ||
      profile.purchase_status === "suspended" ||
      ruleBlocked,
    rules,
    purchase_status: profile.purchase_status,
    redeem_status: profile.redeem_status,
    daily_limit_cny: profile.daily_limit_cny,
    min_purchase_cny: profile.min_purchase_cny,
    lock_days: profile.lock_days,
    fee_rate: profile.fee_rate,
    source: profile.source,
    fetched_at: profile.fetched_at,
  };
}

/** 可执行性单元格的四种状态：非基金 / 资料查询中 / 查询失败 / 已核查（含「从未核查」）。 */
type ExecState =
  | { kind: "na" }
  | { kind: "loading" }
  | { kind: "error" }
  | { kind: "checked"; exec: Executability | null };

/**
 * 可执行性列单元格。加载中 / 读取失败 / 非基金三态由页面先处理；
 * 基金无资料的「未核查」由 `ExecutabilityCell` 自渲染（组件层唯一出处，支持点开详情）。
 */
function ExecCell({
  assetType,
  state,
  onOpen,
}: {
  assetType: string;
  state: ExecState;
  onOpen: () => void;
}) {
  // 非基金不进入可执行性体系（与 resolveExec 的 assetType !== "fund" 判断一致）。
  if (state.kind === "na") return <span className="text-3">—</span>;
  // 资料查询中：不能把「加载中」伪装成「从未核查」。
  if (state.kind === "loading") return <span className="text-3">核查中…</span>;
  // 资料查询失败：卡片底部有 InlineError；单元格不把「失败」说成「未核查」。
  if (state.kind === "error") return <span className="text-3" title="基金资料读取失败">—</span>;
  return <ExecutabilityCell exec={state.exec} assetType={assetType} onClick={onOpen} />;
}

/**
 * 计划 / 方案的「年龄」徽章。
 *
 * 条件单是按**某一天**的行情算出来的：触发价、止损价、份额都会随行情失效。
 * 页面只显示「计划日 2026-10-16」时，用户很难意识到那是三周前——
 * 一个月前的计划看起来和今天生成的完全一样，这才是最危险的地方。
 *
 * 阈值口径：≤1 天不标（今天/昨天都算正常节奏，基金本来就是每周）；
 * 2~4 天 amber「可能已过期」；≥5 天 red「已过期」。
 */
function PlanAgeBadge({ date }: { date: string | null | undefined }) {
  if (!date) return null;
  const parsed = new Date(`${date.slice(0, 10)}T00:00:00`);
  if (Number.isNaN(parsed.getTime())) return null;
  const days = Math.floor((Date.now() - parsed.getTime()) / 86_400_000);
  if (!Number.isFinite(days) || days <= 1) return null;
  return (
    <Badge
      tone={days >= 5 ? "red" : "amber"}
      title="条件单的价格参数会随行情失效：超过一个交易日就应重新生成"
    >
      {days} 天前
    </Badge>
  );
}

export function Plan() {
  const freshness = useFreshness();
  const toast = useToast();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const tabFromUrl = searchParams.get("tab");
  const codeFocus = searchParams.get("code");
  const initialTab: "plan" | "action" | "track" =
    tabFromUrl === "plan" || tabFromUrl === "action" || tabFromUrl === "track" ? tabFromUrl : "plan";
  const [tab, setTab] = useState<"plan" | "action" | "track">(initialTab);

  // 深链：从总览「持仓跟踪」卡片或导航角标跳过来时，直达对应 tab / 聚焦标的。
  useEffect(() => {
    if (codeFocus) {
      setTab("track");
      return;
    }
    if (tabFromUrl === "plan" || tabFromUrl === "action" || tabFromUrl === "track") {
      setTab(tabFromUrl);
    }
  }, [tabFromUrl, codeFocus]);
  const [detail, setDetail] = useState<ActionPlan | null>(null);
  const [actionFilter, setActionFilter] = useState<
    "" | "pending" | "done" | "cancelled" | "skipped" | "expired"
  >("");
  // F03：标记已执行必须填真实成交价（不再用计划价冒充成交价）
  const [tracking, setTracking] = useState<Plan | null>(null);
  const [fillPrice, setFillPrice] = useState("");
  const [fillDate, setFillDate] = useState("");

  const planKind = searchParams.get("kind") === "etf_real" ? "etf_real" : undefined;
  const planAlias = searchParams.get("alias") ?? undefined;
  const plans = useQuery({ queryKey: ["plans", planKind, planAlias], queryFn: () => api.plans({ kind: planKind, alias: planAlias }), staleTime: 60_000 });
  const [execution, setExecution] = useState<Plan | null>(null);
  const [executionReason, setExecutionReason] = useState("");
  const paper = useMutation({
    mutationFn: async (id: number) => (await request<{ status: string; orders: {
      code: string; shares: number; price: number; status: string;
    }[]; protection_review?: { code: string; issues: string[]; close_change: number | null }[];
      protection_close_change?: number | null }>(`/api/plans/${id}/paper-replay`)).data,
  });
  const actual = useQuery({
    queryKey: ["plan-execution", execution?.id],
    queryFn: async () => (await request<{ state: string; filled_shares: number | null; remaining_shares: number; order_available: boolean; execution_day: string | null; entry_trigger: number | null; entry_limit: number | null; overfilled_shares: number; order_issue?: string | null;
      broker_review?: { state: string; source?: string; observed_at?: string; available_cash?: number; sellable?: number;
        required_cash?: number; average_price?: number; price_difference?: number; issues: string[];
        orders: { order_id: string; plan_id?: number; state: string; shares: number; filled: number; mean_price?: number;
          reason?: string; submitted_at?: string; triggered_at?: string; finished_at?: string }[] } | null;
      recommendation?: { target_weight: number; rounded_weight: number; selection?: {
        as_of?: string; sleeve?: string | null; peers?: { code: string; reason: string }[] } } | null;
      quote_review?: { state: string; source?: string; quoted_at?: string; iopv_at?: string; spread?: number; premium?: number;
        halted?: boolean | null; creation_allowed?: boolean | null; redemption_allowed?: boolean | null; issues: string[] } | null }>(
      `/api/plans/${execution?.id}/execution`)).data,
    enabled: execution != null,
    refetchInterval: 30_000,
  });
  const changeExecution = useMutation({
    mutationFn: (event: "cancelled" | "skipped") => request(`/api/plans/${execution?.id}/execution`, {
      method: "POST", body: JSON.stringify({ event, note: executionReason }),
    }),
    onSuccess: () => {
      void actual.refetch();
      setExecutionReason("");
    },
  });
  const actions = useQuery({
    queryKey: ["action-plans", actionFilter],
    queryFn: () => api.actionPlans({ status: actionFilter }),
    staleTime: 60_000,
  });
  // 2026-11-23 ETF-only：场外基金撤出主链路，fund_profile（申购状态 / 限购 /
  // 持有期）不再有数据来源，这里保留一个「空的查询结果」而不是删掉整条链路：
  //   · 资产类型不是 fund 的方案走原分支（{kind:"na"}），行为不变；
  //   · 历史计划里残留的 fund 行显示「从未核查」——不是「开放申购」，
  //     也不是「本次读取失败」，这是三条不同的状态，不能互相冒充。
  const profilesQ = {
    data: { items: [] as FundProfile[], missing: [] as string[] },
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null as Error | null,
    refetch: () => undefined,
  };
  // ---- 重新生成计划（与选股/选基页共用同一个后台任务） ----
  //
  // 不传 mode = 条件单 + 两条业务线方案都重算。与选股页共用 "plan-gen-status"
  // 缓存键，所以两页同时开着也能看到同一个任务的进度。
  const genPlans = useMutation({
    mutationFn: () => api.generatePlans(),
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
  // 首次拿到的是「历史上某次已完成」的快照，不能当成刚完成而弹 toast。
  const seenFinished = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    const status = genStatus.data;
    if (!status) return;
    if (seenFinished.current === undefined) {
      seenFinished.current = status.finished_at ?? null;
      return;
    }
    if (status.finished_at && status.finished_at !== seenFinished.current) {
      seenFinished.current = status.finished_at;
      void queryClient.invalidateQueries({ queryKey: ["plans"] });
      void queryClient.invalidateQueries({ queryKey: ["action-plans"] });
      void queryClient.invalidateQueries({ queryKey: ["tracking"] });
      // 「任务跑完了」不等于「产出了方案」，更不等于「结论用的是新快照」：
      // 闸门全拦 / 候选为空时 finished_at 照样有值；排名层落后时照常生成但要披露。
      const summary = status.summary ?? null;
      const produced = Number(summary?.trade_plan ?? 0) + Number(summary?.action_plan ?? 0);
      if (status.error) {
        toast.push({ tone: "error", duration: 8000, message: status.error });
      } else if (produced > 0 && summary?.ranking_stale) {
        toast.push({
          tone: "warn",
          duration: 8000,
          message: `计划已生成 ${produced} 条，页面已刷新；但排名层快照落后，入选顺序基于旧快照（条件单参数用的是执行层最新行情，详见顶部横幅）`,
        });
      } else if (produced > 0) {
        toast.push({ tone: "success", message: `计划已生成 ${produced} 条，页面已刷新` });
      } else {
        toast.push({ tone: "info", message: "计划生成已结束，但本次没有产出方案（可重新生成或检查候选池）" });
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [genStatus.data, queryClient]);
  // code → Executability；null = 后端 missing，即「从未核查」（不是 open、不是 0）。
  const execByCode = useMemo(() => {
    const map = new Map<string, Executability | null>();
    for (const item of profilesQ.data?.items ?? []) map.set(item.code, toExecutability(item));
    for (const code of profilesQ.data?.missing ?? []) map.set(code, null);
    return map;
  }, [profilesQ.data]);
  // 严格区分「查询中 / 失败」与「从未核查」，绝不把失败显示成「未核查」。
  const execStateFor = (plan: ActionPlan): ExecState => {
    if (plan.asset_type !== "fund") return { kind: "na" };
    if (profilesQ.isError) return { kind: "error" };
    // 资料还没回来（含 disabled→enabled 的过渡）一律按「核查中」，不冒充「未核查」。
    if (profilesQ.isLoading || !profilesQ.data) return { kind: "loading" };
    return { kind: "checked", exec: execByCode.get(plan.code) ?? null };
  };
  const execForPlan = (plan: ActionPlan): Executability | null => {
    const state = execStateFor(plan);
    return state.kind === "checked" ? state.exec : null;
  };
  // 任务 3：持续跟踪「标记已执行的条件单」+「实际持仓」，给卖出 / 加仓 / 减仓建议。
  const trackQ = useQuery({
    queryKey: ["tracking"],
    queryFn: () => api.tracking(),
    staleTime: 30_000,
    // 切换回页面时按当前行情重算，让「挂完条件单后持续跟踪」真正持续
    refetchOnWindowFocus: true,
  });

  const track = useMutation({
    mutationFn: (payload: { id: number; fill_price: number; fill_date?: string }) =>
      api.trackPlan(payload.id, {
        fill_price: payload.fill_price,
        fill_date: payload.fill_date,
      }),
    onSuccess: () => {
      const code = tracking?.code;
      toast.push({
        tone: "success",
        message: "已记录真实成交价（口径：实盘执行）",
        action: code
          ? {
              label: "去持仓页录成交 →",
              onClick: () => navigate(`/positions?symbol=${encodeURIComponent(code)}&trade=1`),
            }
          : undefined,
      });
      setTracking(null);
      setFillPrice("");
      setFillDate("");
      // 录完成交后跟踪页与方案状态都变了：只失效 plans 会让「待执行」列表
      // 继续显示刚打过的那条，用户以为没记上。
      void queryClient.invalidateQueries({ queryKey: ["plans"] });
      void queryClient.invalidateQueries({ queryKey: ["action-plans"] });
      void queryClient.invalidateQueries({ queryKey: ["tracking"] });
    },
    onError: (error: Error) => toast.push({ tone: "error", message: error.message }),
  });

  const openTrack = (row: Plan) => {
    setTracking(row);
    // 预填委托价，但**必须由用户确认真实成交价**后才能提交
    setFillPrice(row.entry_limit != null ? String(row.entry_limit) : row.entry_trigger != null ? String(row.entry_trigger) : "");
    setFillDate("");
  };

  /**
   * 可执行方案的状态变更（冻结契约：pending → done|cancelled|skipped 幂等）。
   * 程序只记录「你打没打过这份方案」，**不代下单、不写持仓**。
   *
   * F03-6：`skipped`（主动跳过）与 `cancelled`（撤销/作废）语义不同——
   * 前者是"我看到了但决定不做"，后者是"这条建议本身不成立"。
   */
  const setActionStatus = useMutation({
    mutationFn: ({
      id,
      status,
    }: {
      id: number;
      status: "done" | "cancelled" | "skipped";
    }) => api.updateActionPlanStatus(id, status),
    onSuccess: (_plan, variables) => {
      const text =
        variables.status === "done"
          ? "已标记完成（程序不会自动下单）"
          : variables.status === "skipped"
            ? "已跳过（不计入执行率，但会与撤销分开统计）"
            : "已撤销该方案";
      toast.push({ tone: "success", message: text });
      void queryClient.invalidateQueries({ queryKey: ["action-plans"] });
    },
    onError: (error: Error) => toast.push({ tone: "error", message: error.message }),
  });

  const copyParams = (plan: ActionPlan) => {
    const text = [
      `${plan.code} ${plan.name}`,
      `动作：${ACTION_TEXT[plan.action]?.text ?? plan.action}`,
      `金额：${plan.amount != null ? fmtMoney(plan.amount) : "—"}`,
      `建议权重：${plan.suggested_weight != null ? `${(plan.suggested_weight * 100).toFixed(1)}%` : "—"}`,
      plan.trigger_type ? `触发：${plan.trigger_type} ${plan.trigger_value ?? ""}` : null,
      plan.stop_loss != null ? `止损：${plan.stop_loss}` : null,
      plan.take_profit != null ? `止盈：${plan.take_profit}` : null,
      plan.reason ? `理由：${plan.reason}` : null,
    ]
      .filter(Boolean)
      .join("\n");
    void navigator.clipboard.writeText(text);
    toast.push({ tone: "info", message: "参数已复制（执行要去你的券商 / 基金平台）" });
  };

  const planColumns: Column<Plan>[] = [
    {
      key: "action",
      header: "动作",
      width: 80,
      cell: (row) => {
        const meta = ACTION_TEXT[row.action] ?? { text: row.action, tone: "gray" as const };
        return <Badge tone={meta.tone}>{meta.text}</Badge>;
      },
    },
    { key: "code", header: "代码", width: 90, cell: (row) => <span className="mono">{row.code}</span> },
    { key: "name", header: "名称", cell: (row) => <span className="name-cell">{row.name}</span> },
    { key: "entry", header: "触发 / 止损", numeric: true, width: 150, cell: (row) => (
      <span className="tnum">
        {row.entry_trigger != null ? fmtNum(row.entry_trigger, priceDigits(row.asset_type)) : "—"} / {row.stop_price != null ? fmtNum(row.stop_price, priceDigits(row.asset_type)) : "—"}
      </span>
    ) },
    { key: "shares", header: "数量", numeric: true, width: 90, cell: (row) => (row.shares != null ? <span className="tnum">{row.shares}</span> : "—") },
    { key: "score", header: "评分", numeric: true, width: 70, cell: (row) => (row.score != null ? <span className="tnum">{fmtNum(row.score, 1)}</span> : "—") },
    { key: "reason", header: "理由", wrap: true, cell: (row) => <span className="text-3">{row.reasons.join("；") || "—"}</span> },
    {
      key: "source",
      header: "口径",
      width: 120,
      cell: (row) =>
        row.outcome_source === "actual" ? (
          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
            <Badge tone="green">实盘</Badge>
            <Link
              className="link-sm"
              to={`/plan?tab=track&code=${encodeURIComponent(row.code)}`}
              title="查看这条计划被跟踪后的后续操作建议"
            >
              查看跟踪 →
            </Link>
          </div>
        ) : (
          <Badge tone="gray">回放</Badge>
        ),
    },
    {
      key: "status",
      header: "状态",
      width: 90,
      cell: (row) => {
        const meta = PLAN_STATUS_TEXT[row.status] ?? { text: row.status, tone: "gray" as const };
        return <Badge tone={meta.tone}>{meta.text}</Badge>;
      },
    },
    {
      key: "ops",
      header: "操作",
      width: 110,
      cell: (row) =>
        row.kind === "etf_real" ? (
          <button className="btn ghost sm" onClick={() => setExecution(row)}>{row.ledger_alias ? `${row.ledger_alias} · ` : ""}成交与状态</button>
        ) : row.status === "pending" || row.status === "" ? (
          <button type="button" className="btn ghost sm" onClick={() => openTrack(row)} disabled={track.isPending}>
            标记已执行
          </button>
        ) : (
          <span className="text-3">—</span>
        ),
    },
  ];

  const actionColumns: Column<ActionPlan>[] = [
    {
      key: "action",
      header: "动作",
      width: 80,
      cell: (row) => {
        const meta = ACTION_TEXT[row.action] ?? { text: row.action, tone: "gray" as const };
        return <Badge tone={meta.tone}>{meta.text}</Badge>;
      },
    },
    { key: "code", header: "代码", width: 90, cell: (row) => <span className="mono">{row.code}</span> },
    { key: "name", header: "名称", cell: (row) => <span className="name-cell">{row.name}</span> },
    { key: "amount", header: "金额", numeric: true, width: 110, cell: (row) => <span className="tnum">{row.amount != null ? fmtMoney(row.amount, 0) : "—"}</span> },
    { key: "weight", header: "建议权重", numeric: true, width: 100, cell: (row) => (
      <span className="tnum">{row.suggested_weight != null ? `${(row.suggested_weight * 100).toFixed(1)}%` : "—"}</span>
    ) },
    {
      key: "exec",
      header: "可执行性",
      width: 190,
      cell: (row) => (
        <ExecCell
          assetType={row.asset_type}
          state={execStateFor(row)}
          onOpen={() => setDetail(row)}
        />
      ),
    },
    {
      key: "status",
      header: "状态",
      width: 90,
      cell: (row) => {
        const meta = PLAN_STATUS_TEXT[row.status] ?? { text: row.status, tone: "gray" as const };
        return <Badge tone={meta.tone}>{meta.text}</Badge>;
      },
    },
    {
      key: "ops",
      header: "操作",
      width: 190,
      cell: (row) => {
        const pending = row.status === "pending" || row.status === "";
        const busy = setActionStatus.isPending && setActionStatus.variables?.id === row.id;
        return (
          <div style={{ display: "flex", gap: 6, justifyContent: "flex-end" }}>
            <button type="button" className="btn ghost sm" onClick={() => copyParams(row)}>
              复制参数
            </button>
            {pending ? (
              <>
                <button
                  type="button"
                  className="btn ghost sm"
                  disabled={busy}
                  title="我看到了但决定不做（与「撤销」分开统计）"
                  onClick={() => setActionStatus.mutate({ id: row.id, status: "skipped" })}
                >
                  跳过
                </button>
                <button
                  type="button"
                  className="btn ghost sm"
                  disabled={busy}
                  title="这条建议本身不成立，作废"
                  onClick={() => setActionStatus.mutate({ id: row.id, status: "cancelled" })}
                >
                  撤销
                </button>
                <button
                  type="button"
                  className="btn secondary sm"
                  disabled={busy}
                  title="在券商 / 基金平台执行完后在这里记一笔；程序不会自动下单"
                  onClick={() => setActionStatus.mutate({ id: row.id, status: "done" })}
                >
                  标记完成
                </button>
              </>
            ) : null}
          </div>
        );
      },
    },
  ];

  // 后端 ACTION_TONE 用 orange，Badge 用 amber——同一橙色调两种叫法，这里归一。
  const toneToBadge = (tone: string): BadgeTone => (tone === "orange" ? "amber" : (tone as BadgeTone));

  // 跟踪表 / 卡片里的「关键价位」统一拼法：成交价 / 建仓 / 委托 / ATR / 止损 / 止盈 / 目标权重。
  // 后端新增的 atr / fill_price / entry_limit 都在这里显式呈现，缺失显示「—」不补 0。
  const keyLevels = (item: TrackingItem): string => {
    const bits: string[] = [];
    if (item.fill_price != null) bits.push(`成交 ${fmtNum(item.fill_price, 3)}`);
    const digits = priceDigits(item.asset_type);
    if (item.entry_trigger != null) bits.push(`建仓 ${fmtNum(item.entry_trigger, digits)}`);
    if (item.entry_limit != null) bits.push(`委托 ${fmtNum(item.entry_limit, digits)}`);
    if (item.atr != null) bits.push(`ATR ${fmtNum(item.atr, 3)}`);
    if (item.stop_price != null) bits.push(`止损 ${fmtNum(item.stop_price, digits)}`);
    if (item.take_profit?.length) bits.push(`止盈 ${fmtNum(Math.min(...item.take_profit), digits)}`);
    if (item.target_weight != null) bits.push(`目标 ${(item.target_weight * 100).toFixed(1)}%`);
    return bits.length ? bits.join(" · ") : "—";
  };

  // 后续计划卡片：把「卖出 / 减仓 / 加仓 / 持有」结构化呈现（紧急项红框），
  // 解决"挂完条件单后用户在哪里看后续计划"——总览 / 跟踪页点进来就能看到动作与关键价位。
  function TrackCard({ item, onMarket }: { item: TrackingItem; onMarket: (code: string) => void }) {
    // 紧急以后端 urgency 为唯一真相源，不再用 action 硬编码（sell/reduce 未必都是 high）。
    const urgent = item.urgency === "high";
    const containerStyle: CSSProperties = {
      border: `1px solid ${urgent ? "var(--danger-text)" : "var(--border-default)"}`,
      borderRadius: 10,
      padding: 12,
      background: "var(--bg-surface)",
    };
    return (
      <div style={containerStyle}>
        <div className="row-between">
          <div style={{ minWidth: 0 }}>
            <div className="plan-name">
              {item.code} {item.name ?? ""}
            </div>
            <div className="plan-meta">{item.source === "plan" ? "条件单跟踪" : "持仓跟踪"}</div>
          </div>
          <Badge tone={toneToBadge(item.tone)}>{item.action_label}</Badge>
        </div>
        <div className="mini-stats" style={{ marginTop: 8 }}>
          <div className="mini-stat">
            <div className="k">现价</div>
            <div className="v tnum">{item.price != null ? fmtNum(item.price, 3) : "—"}</div>
          </div>
          <div className="mini-stat">
            <div className="k">自成交盈亏</div>
            <div className="v tnum">
              {/* 后端 pnl_since_fill 是小数比率（0.0123 = 1.23%），percent=false 由 Delta 换算并补 ▲▼。 */}
              <Delta value={item.pnl_since_fill} kind="pct" percent={false} digits={1} />
            </div>
          </div>
          <div className="mini-stat">
            <div className="k">关键价位</div>
            <div className="v" style={{ fontSize: 12 }}>{keyLevels(item)}</div>
          </div>
        </div>
        <div className="text-3" style={{ fontSize: 12, marginTop: 8 }}>{item.reason}</div>
        <div style={{ marginTop: 8, display: "flex", gap: 6 }}>
          <button type="button" className="btn ghost sm" onClick={() => onMarket(item.code)}>
            查看行情
          </button>
        </div>
      </div>
    );
  }

  const trackColumns: Column<TrackingItem>[] = [
    {
      key: "action",
      header: "建议",
      width: 110,
      cell: (row) => <Badge tone={toneToBadge(row.tone)}>{row.action_label}</Badge>,
    },
    {
      key: "code",
      header: "代码",
      width: 90,
      cell: (row) => (
        <Link className="mono link-sm" to={`/market?code=${encodeURIComponent(row.code)}`} title="查看行情">
          {row.code}
        </Link>
      ),
    },
    { key: "name", header: "名称", cell: (row) => <span className="name-cell">{row.name ?? "—"}</span> },
    {
      key: "source",
      header: "口径",
      width: 90,
      cell: (row) =>
        row.source === "plan" ? (
          <Badge tone="green">条件单</Badge>
        ) : (
          <Badge tone="gray">持仓</Badge>
        ),
    },
    {
      key: "price",
      header: "现价",
      numeric: true,
      width: 90,
      cell: (row) => (row.price != null ? <span className="tnum">{fmtNum(row.price, 3)}</span> : "—"),
    },
    {
      key: "pnl",
      header: "盈亏(自成交)",
      numeric: true,
      width: 120,
      cell: (row) => <Delta value={row.pnl_since_fill} kind="pct" percent={false} digits={1} />,
    },
    {
      key: "levels",
      header: "关键价位",
      width: 240,
      cell: (row) => {
        const text = keyLevels(row);
        return (
          <span className="text-3" title={text}>
            {text}
          </span>
        );
      },
    },
    {
      key: "reason",
      header: "理由",
      wrap: true,
      cell: (row) => (
        <span className="text-3" title={row.reason}>
          {row.reason}
        </span>
      ),
    },
  ];

  // 跟踪页的下钻与紧急卡片数据源：聚焦某只标的（来自 URL ?code=），以及全部紧急项。
  const trackItems = trackQ.data?.items ?? [];
  const focusItem = codeFocus ? trackItems.find((i) => i.code === codeFocus) ?? null : null;
  // 紧急以后端 urgency 为准（与总览 / 跟踪卡片同一口径）。
  const urgentItems = trackItems.filter((it) => it.urgency === "high");
  const detailExec = detail ? execForPlan(detail) : null;

  // 方案 A：执行层 lag=1 也算未达到要求日，后端会拒绝重算，这里同步禁用按钮。
  const execLayer = freshness.data?.execution;
  const execLevel = execLayer?.level;
  const execBlocked = execLevel !== "ok";
  const staleNote = execBlocked ? (
    <div className="hint-line" style={{ marginBottom: 10, color: "var(--danger)" }}>
      <b>计划不会自动重算</b>：{execLayer?.message || "执行层行情新鲜度未知"}。
      条件单的触发价 / 止损价必须基于最新价格——用旧价格算出来的参数不安全。
      请先在顶部横幅点「同步行情」（只同步执行层持仓 / 在途 / 候选），
      完成后按钮会自动恢复，无需改配置。
    </div>
  ) : null;
  const generating = genPlans.isPending || Boolean(genStatus.data?.running);
  // 全量池闸门：后端 summary.blocked_by=universe_not_ready 时，把缺口逐条摆出来。
  const genSummary = (genStatus.data?.summary ?? null) as Record<string, unknown> | null;
  const universeBlocked = genSummary?.blocked_by === "universe_not_ready";
  const universeGate = (genSummary?.universe ?? null) as {
    readiness?: {
      message?: string;
      gaps?: Array<Record<string, unknown>>;
      estimates?: Record<string, string>;
    };
  } | null;
  const universeReadiness = universeGate?.readiness;

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">交易计划</h1>
          <p className="page-desc">查看归档条件单、研究方案与持仓跟踪。</p>
        </div>
        <div className="page-actions">
          <div className="tabs" role="tablist" aria-label="计划类型">
            <button type="button" role="tab" aria-selected={tab === "plan"} onClick={() => setTab("plan")}>
              条件单
            </button>
            <button type="button" role="tab" aria-selected={tab === "action"} onClick={() => setTab("action")}>
              可执行方案
            </button>
            <button type="button" role="tab" aria-selected={tab === "track"} onClick={() => setTab("track")}>
              持仓跟踪
            </button>
          </div>
        </div>
      </div>

      {tab === "plan" && <section className="card plan-daily" aria-labelledby="plan-daily-title">
        <span className="asset-icon"><WorkspaceIcon name="reports" size={20} /></span>
        <div><h2 id="plan-daily-title">独立账本的当日票据</h2><p>在对应日报核对执行日、价格和券商快照。</p></div>
        <div className="page-actions">
          <Link className="btn secondary" to="/reports?asset=etf">ETF 日报 <WorkspaceIcon name="arrow" size={15} /></Link>
          <Link className="btn secondary" to="/reports?asset=stock">股票日报 <WorkspaceIcon name="arrow" size={15} /></Link>
        </div>
      </section>}

      <FreshnessBanner
        freshness={freshness.data}
        onRefresh={() => {
          void queryClient.invalidateQueries({ queryKey: ["plans"] });
          void queryClient.invalidateQueries({ queryKey: ["action-plans"] });
          void queryClient.invalidateQueries({ queryKey: ["tracking"] });
          void queryClient.invalidateQueries({ queryKey: ["fund-profiles"] });
        }}
        refreshing={plans.isFetching || actions.isFetching || trackQ.isFetching || profilesQ.isFetching}
      />

      {universeBlocked ? (
        <div className="banner warn" role="alert" style={{ marginTop: 10 }}>
          <span className="banner-icon" aria-hidden="true">!</span>
          <span className="banner-text">
            <b>计划未生成：全量股票池 / 基金池未就绪。</b>{" "}
            {universeReadiness?.message || "不会用旧池或自选子集生成计划。"}
            {universeReadiness?.gaps && universeReadiness.gaps.length > 0 ? (
              <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
                {universeReadiness.gaps.map((gap, index) => (
                  <li key={`${String(gap.asset_type)}-${String(gap.kind)}-${index}`}>
                    {String(gap.message ?? "")}
                  </li>
                ))}
              </ul>
            ) : null}
            <div style={{ marginTop: 6 }}>
              <Link to="/pick">去选股 / 选基页查看补齐进度与缺口</Link>
              {universeReadiness?.estimates &&
              Object.keys(universeReadiness.estimates).length > 0 ? (
                <span className="text-3">
                  {" "}
                  · 预计耗时：
                  {Object.entries(universeReadiness.estimates)
                    .map(([key, value]) => `${key} ${value}`)
                    .join("；")}
                </span>
              ) : null}
            </div>
          </span>
        </div>
      ) : null}

      {tab === "plan" ? (
        <section className="card">
          <div className="card-head">
            <div>
              <h2 className="card-title">条件单</h2>
              <label>类型 <select value={planKind ?? ""} onChange={(event) => {
                const next = new URLSearchParams(searchParams);
                if (event.target.value) next.set("kind", event.target.value);
                else next.delete("kind");
                setSearchParams(next);
              }}>
                <option value="">全部</option><option value="etf_real">真实账户 ETF</option>
              </select></label>
              <div className="card-sub">
                {plans.data && plans.data.length > 0 ? (
                  <>
                    计划日 {fmtDate(plans.data[0].plan_date)} <PlanAgeBadge date={plans.data[0].plan_date} />{" "}
                    · 共 {plans.data.length} 条
                  </>
                ) : (
                  "尚未生成"
                )}
              </div>
            </div>
            <button
              type="button"
              className="btn secondary"
              disabled={generating || execBlocked}
              onClick={() => void genPlans.mutate()}
              title="执行层 lag≥1 时后端会拒绝重算（旧价格算出的条件单不安全）；同步执行层后按钮自动恢复"
            >
              {generating ? "生成中…" : "重新生成"}
            </button>
          </div>
          <div className="card-body">
            {staleNote}
            <AsyncBlock
              isLoading={plans.isLoading}
              isError={plans.isError}
              error={plans.error}
              isEmpty={(plans.data?.length ?? 0) === 0}
              empty="暂无交易计划。运行 afc plan 生成后，这里显示最新一版条件单参数。"
              skeletonRows={6}
              onRetry={() => void plans.refetch()}
            >
              <DataTable rows={plans.data ?? []} columns={planColumns} rowKey={(row) => row.id} />
            </AsyncBlock>
          </div>
        </section>
      ) : tab === "action" ? (
        <section className="card">
          <div className="card-head">
            <div>
              <h2 className="card-title">可执行方案</h2>
              <div className="card-sub">
                {actions.data?.plan_date ? (
                  <>
                    方案日 {fmtDate(actions.data.plan_date)} <PlanAgeBadge date={actions.data.plan_date} /> ·{" "}
                    可执行性只判断「现在能不能做」，不参与排序打分
                  </>
                ) : (
                  "尚未生成"
                )}
              </div>
            </div>
            <select
              className="select"
              value={actionFilter}
              onChange={(event) => setActionFilter(event.target.value as typeof actionFilter)}
              aria-label="按状态筛选方案"
            >
              <option value="">全部状态</option>
              <option value="pending">待执行</option>
              <option value="done">已完成</option>
              <option value="skipped">已跳过</option>
              <option value="expired">已过期</option>
              <option value="cancelled">已取消</option>
            </select>
          </div>
          <div className="card-body">
            {staleNote}
            <AsyncBlock
              isLoading={actions.isLoading}
              isError={actions.isError}
              error={actions.error}
              isEmpty={(actions.data?.items.length ?? 0) === 0}
              empty={
                actionFilter
                  ? "当前筛选下没有方案，试试「全部状态」。"
                  : "还没有可执行方案。运行 afc plan 生成后，这里会给出建仓 / 定投 / 止盈的具体参数。"
              }
              skeletonRows={6}
              onRetry={() => void actions.refetch()}
            >
              <DataTable
                rows={actions.data?.items ?? []}
                columns={actionColumns}
                rowKey={(row) => row.id}
                hint="可执行性取自基金资料（fund_profile）：「未核查」= 从未核查过，不等于「开放申购」；「未标注」= 未发现问题，不代表推荐"
              />
            </AsyncBlock>
            {/* 基金资料二级查询失败：不吞错，也绝不把「失败」显示成「未核查」。 */}
            {profilesQ.isError && (
              <div style={{ marginTop: 10 }}>
                <InlineError
                  error={profilesQ.error}
                  onRetry={() => void profilesQ.refetch()}
                  label="基金资料（可执行性）"
                />
              </div>
            )}
          </div>
        </section>
      ) : (
        <section className="card">
          <div className="card-head">
            <div>
              <h2 className="card-title">持仓跟踪</h2>
              <div className="card-sub">
                盯「标记已执行的条件单」+「实际持仓」；每次刷新按当前行情重新评估——
                止损 / 止盈 / 回踩加仓 / 超配减仓。程序只给建议，<b>不自动下单</b>
                {trackQ.data?.market_score != null ? ` · 市场温度 ${fmtNum(trackQ.data.market_score, 1)}` : ""}
                {trackQ.data
                  ? ` · 来源（条件单 ${trackQ.data.sources.plan_executed} / 持仓 ${trackQ.data.sources.holding}）· 生成于 ${fmtDateTime(trackQ.data.generated_at)}`
                  : ""}
              </div>
            </div>
            <button
              type="button"
              className="btn secondary"
              onClick={() => void trackQ.refetch()}
              disabled={trackQ.isFetching}
            >
              {trackQ.isFetching ? <span className="spinner" aria-hidden="true" /> : null}
              重新评估
            </button>
          </div>
          <div className="card-body">
            {/* 顶层 counts：按后端动作口径如实标注，不把「无」显示成 0。 */}
            {trackQ.data && (
              <div className="hint-line" style={{ marginBottom: 10 }}>
                动作分布：
                {Object.entries(trackQ.data.counts).length
                  ? Object.entries(trackQ.data.counts)
                      .map(([action, n]) => `${ACTION_TEXT[action]?.text ?? action} ${n}`)
                      .join(" · ")
                  : "—（本次无动作计数）"}{" "}
                · 共 {trackItems.length} 条
              </div>
            )}
            {focusItem ? (
              <div style={{ marginBottom: 14 }}>
                <div className="card-sub" style={{ marginBottom: 8 }}>
                  聚焦：{focusItem.code} {focusItem.name ?? ""} 的后续计划
                </div>
                <TrackCard item={focusItem} onMarket={(c) => navigate(`/market?code=${encodeURIComponent(c)}`)} />
                <div style={{ marginTop: 8 }}>
                  <button type="button" className="btn ghost sm" onClick={() => setSearchParams({ tab: "track" })}>
                    查看全部跟踪
                  </button>
                </div>
              </div>
            ) : null}
            {urgentItems.length > 0 ? (
              <div style={{ marginBottom: 14 }}>
                <div className="card-sub" style={{ marginBottom: 8 }}>
                  紧急（{urgentItems.length}）：后端 urgency=high 的高优先级建议，建议优先处理
                </div>
                <div
                  style={{
                    display: "grid",
                    gridTemplateColumns: "repeat(auto-fill, minmax(240px, 1fr))",
                    gap: 10,
                  }}
                >
                  {urgentItems.map((it) => (
                    <TrackCard
                      key={`${it.source}-${it.code}`}
                      item={it}
                      onMarket={(c) => navigate(`/market?code=${encodeURIComponent(c)}`)}
                    />
                  ))}
                </div>
              </div>
            ) : null}
            <AsyncBlock
              isLoading={trackQ.isLoading}
              isError={trackQ.isError}
              error={trackQ.error}
              isEmpty={(trackQ.data?.items.length ?? 0) === 0}
              empty="没有正在跟踪的标的。在「条件单」点「标记已执行」，或在「持仓」页录入持仓后，这里会持续给出卖出 / 加仓 / 减仓建议。"
              skeletonRows={6}
              onRetry={() => void trackQ.refetch()}
            >
              <DataTable
                rows={trackQ.data?.items ?? []}
                columns={trackColumns}
                rowKey={(row) => `${row.source}-${row.code}`}
                hint="橙 / 红＝建议减仓或止损（紧急）；绿＝可加仓；灰＝继续持有"
              />
            </AsyncBlock>
          </div>
        </section>
      )}

      <div className="hint-line" style={{ marginTop: 10 }}>
        「标记完成 / 取消」只记录你执行到哪一步（幂等，重复点同一状态不会报错），<b>不触发下单、不写持仓</b>；
        真实成交请去持仓页录入。「复制参数」永远可用——你仍可去平台确认或人工判断。
      </div>

      <div className="hint-line">
        持仓跟踪是「挂完条件单后不丢下你」的兜底：在「条件单」点「标记已执行」或「持仓」页录入后，
        这里会按当前行情持续给出下一步动作（卖出 / 减仓 / 加仓 / 持有），关键价位也会列出来提醒你。
      </div>

      <Modal open={execution != null} title={execution ? `${execution.code} · 计划 #${execution.id}` : ""}
        onClose={() => { setExecution(null); setExecutionReason(""); changeExecution.reset(); paper.reset(); }}>
        {actual.isError && <InlineError error={actual.error} />}
        {actual.data && <>
          <p>状态 {{ pending: "待执行", partial: "部分成交", filled: "已成交", overfilled: "超计划成交", expired: "已过期",
            skipped: "已跳过", cancelled: "已取消", rejected: "已拦截", hold: "继续持有" }[actual.data.state] ?? actual.data.state}
            {" · "}已成交 {actual.data.filled_shares ?? 0} 份 · 剩余 {actual.data.remaining_shares} 份
            {actual.data.overfilled_shares > 0 && ` · 超计划 ${actual.data.overfilled_shares} 份`}</p>
          {actual.data.recommendation && <details>
            <summary>归档推荐依据</summary>
            <p>目标 {(actual.data.recommendation.target_weight * 100).toFixed(1)}% · 整手后 {(actual.data.recommendation.rounded_weight * 100).toFixed(1)}%</p>
            {actual.data.recommendation.selection?.as_of && <p>数据日期 {actual.data.recommendation.selection.as_of}</p>}
            {actual.data.recommendation.selection?.peers?.map((peer) => <p key={peer.code}>{peer.code} · {peer.reason}</p>)}
          </details>}
          {actual.data.order_available && execution && (
            <section className="stack">
              <h3>限价条件单 · {actual.data.execution_day} 单日有效</h3>
              <p>{["buy", "add"].includes(execution.action) ? "买入，价格 ≥" : "卖出，价格 ≥"} {fmtNum(actual.data.entry_trigger, 3)}
                {" · 委托限价 "}{fmtNum(actual.data.entry_limit, 3)}
                {" · 待处理 "}{actual.data.remaining_shares} 份</p>
              <p>提交前核对实时价格、佣金、可用资金与已有挂单。</p>
            </section>
          )}
          {actual.data.quote_review && (
            <section className="stack">
              <strong>盘中快照 {actual.data.quote_review.source ?? ""}</strong>
              {actual.data.quote_review.quoted_at && <p>报价时间 {new Date(actual.data.quote_review.quoted_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}</p>}
              {actual.data.quote_review.iopv_at && <p>IOPV 时间 {new Date(actual.data.quote_review.iopv_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}</p>}
              {actual.data.quote_review.quoted_at && <p>
                停复牌 {actual.data.quote_review.halted == null ? "待核对" : actual.data.quote_review.halted ? "停牌" : "正常"}
                {" · 申购 "}{actual.data.quote_review.creation_allowed == null ? "待核对" : actual.data.quote_review.creation_allowed ? "开放" : "限制"}
                {" · 赎回 "}{actual.data.quote_review.redemption_allowed == null ? "待核对" : actual.data.quote_review.redemption_allowed ? "开放" : "限制"}
              </p>}
              {actual.data.quote_review.spread != null && <p>买卖价差 {fmtNum(actual.data.quote_review.spread * 100, 2)}%
                {actual.data.quote_review.premium != null && ` · 中间价溢价 ${fmtNum(actual.data.quote_review.premium * 100, 2)}%`}</p>}
              {actual.data.quote_review.issues.map((issue) => <p key={issue}>{issue}</p>)}
            </section>
          )}
          {actual.data.broker_review && <section className="stack">
            <strong>券商执行核对 {actual.data.broker_review.source ?? ""}</strong>
            {actual.data.broker_review.observed_at && <p>
              {new Date(actual.data.broker_review.observed_at).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}
              {actual.data.broker_review.available_cash != null && ` · 可用资金 ${fmtMoney(actual.data.broker_review.available_cash)}`}
              {actual.data.broker_review.sellable != null && ` · 可卖 ${actual.data.broker_review.sellable} 份`}
              {actual.data.broker_review.required_cash != null && ` · 剩余买单含费 ${fmtMoney(actual.data.broker_review.required_cash)}`}
            </p>}
            {actual.data.broker_review.issues.map((issue) => <p key={issue}>{issue}</p>)}
            {actual.data.broker_review.average_price != null && <p>
              券商成交均价 {fmtNum(actual.data.broker_review.average_price, 3)} · 相对限价差 {fmtNum(actual.data.broker_review.price_difference, 3)} 元
            </p>}
            {actual.data.broker_review.orders.map((order) => <div key={order.order_id}>
              {order.order_id} · {({ submitted: "已提交", triggered: "已触发", partial: "部分成交", filled: "已成交",
                cancelled: "已撤单", rejected: "券商拒绝", expired: "已到期", not_triggered: "未触发" })[order.state] ?? order.state}
              {order.plan_id === execution?.id ? " · 本计划" : " · 其他委托"}
              {" · "}{order.filled}/{order.shares} 份{order.reason && ` · ${order.reason}`}
              {[["提交", order.submitted_at], ["触发", order.triggered_at], ["结束", order.finished_at]].map(([label, value]) =>
                value && <div key={label}>{label} {new Date(value).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai" })}</div>)}
            </div>)}
            {execution?.ledger_alias && <Link to={`/account?alias=${encodeURIComponent(execution.ledger_alias)}#broker-review`}>更新券商快照</Link>}
          </section>}
          {["expired", "filled", "overfilled", "cancelled", "skipped"].includes(actual.data.state) &&
            actual.data.execution_day && execution &&
            <button type="button" className="btn secondary" disabled={paper.isPending}
              onClick={() => paper.mutate(execution.id)}>查看归档批次纸面回放</button>}
          {paper.isError && <InlineError error={paper.error} />}
          {paper.data && (
            <div className="stack">
              <strong>{{
                awaiting_close: "等待该日收盘行情", no_orders: "归档没有委托",
                corporate_action_review: "该日公司行动待核对", conservative_daily_replay: "单日保守回放",
              }[paper.data.status] ?? paper.data.status}</strong>
              {paper.data.orders.map((row) => <div key={row.code}>
                {row.code} · {row.shares > 0 ? `${row.shares} 份 / ${fmtNum(row.price, 3)} 元` :
                  ({ intraday_unknown: "日内顺序未知", not_triggered: "开盘未触发", gap_over_limit: "开盘超限价",
                    suspended: "无开盘报价", limit_down: "开盘跌停", gap_below_limit: "开盘低于卖出底价",
                    limit_up: "涨停未买入", below_lot: "不足一手",
                  }[row.status] ?? row.status)}
              </div>)}
              {!!paper.data.protection_review?.length && (
                <section className="stack">
                  <strong>参考保护价压力检查</strong>
                  {paper.data.protection_review.map((row) => <div key={row.code}>
                    {row.code} · {row.issues.map((status) => ({
                      missing_session: "日线不完整", limit_down: "开盘跌停", gap_below_stop: "开盘跳过保护价",
                      sellable_short: "可卖份额不足或待确认", fill_unverified: "保护价成交待核对",
                    }[status] ?? status)).join(" · ")}
                  </div>)}
                  {paper.data.protection_close_change != null && <p>
                    上述原有持仓若全数继续持有，收盘市值变动 {fmtNum(paper.data.protection_close_change, 2)} 元。
                  </p>}
                </section>
              )}
            </div>
          )}
          {!actual.data.order_available && execution && actual.data.remaining_shares > 0 &&
            ["pending", "partial", "expired"].includes(actual.data.state) &&
            <p>{actual.data.order_issue ?? (actual.data.execution_day ? "该条件单的有效交易日已结束。" : "早期归档计划。请从真实账本生成当期条件单。")}</p>}
          {["pending", "partial", "expired"].includes(actual.data.state) && execution && <>
            <Link className="btn secondary"
              to={execution.ledger_alias ? `/account?alias=${encodeURIComponent(execution.ledger_alias)}&plan_id=${execution.id}#ledger-import` : `/positions?trade=1&symbol=${encodeURIComponent(execution.code)}&plan_id=${execution.id}`}>录入成交</Link>
            {["pending", "partial"].includes(actual.data.state) && <>
            <label>原因 <input value={executionReason} onChange={(e) => setExecutionReason(e.target.value)} /></label>
            <button className="btn secondary" disabled={changeExecution.isPending || !executionReason.trim()}
              onClick={() => changeExecution.mutate("cancelled")}>取消余量</button>
            <button className="btn secondary" disabled={changeExecution.isPending || !executionReason.trim()}
              onClick={() => changeExecution.mutate("skipped")}>跳过余量</button>
            {changeExecution.isError && <InlineError error={changeExecution.error} />}
            </>}
          </>}
        </>}
      </Modal>
      <Modal open={detail != null} title={detail ? `${detail.code} ${detail.name} · 可执行性` : ""} onClose={() => setDetail(null)}>
        {detail && (
          <div className="stack" style={{ gap: 10 }}>
            <div className="mini-stats">
              <div className="mini-stat">
                <div className="k">动作</div>
                <div className="v" style={{ fontSize: 13 }}>{ACTION_TEXT[detail.action]?.text ?? detail.action}</div>
              </div>
              <div className="mini-stat">
                <div className="k">金额</div>
                <div className="v" style={{ fontSize: 13 }}>{detail.amount != null ? fmtMoney(detail.amount, 0) : "—"}</div>
              </div>
              <div className="mini-stat">
                <div className="k">建议 / 当前权重</div>
                <div className="v" style={{ fontSize: 13 }}>
                  {detail.suggested_weight != null ? `${(detail.suggested_weight * 100).toFixed(1)}%` : "—"} /{" "}
                  {detail.current_weight != null ? `${(detail.current_weight * 100).toFixed(1)}%` : "—"}
                </div>
              </div>
            </div>
            {detail.asset_type === "fund" &&
              (detailExec ? (
                <FundProfileBlock exec={detailExec} assetType={detail.asset_type} />
              ) : (
                <div className="softwarn">
                  {profilesQ.isError
                    ? "基金资料本次读取失败，暂无法判断可执行性（见「可执行方案」卡片底部错误提示）；这不是「从未核查」。"
                    : profilesQ.isLoading
                      ? "基金资料核查中…"
                      : "这只基金还没有资料记录（从未核查）。「没查过」不等于「查过没问题」——下单前请在基金平台确认申购状态。"}
                </div>
              ))}
            {detail.reason && (
              <div>
                <div className="text-3" style={{ fontSize: 12, marginBottom: 4 }}>理由</div>
                <p style={{ margin: 0, fontSize: 13, lineHeight: "20px" }}>{detail.reason}</p>
              </div>
            )}
            {detail.risk && (
              <div>
                <div className="text-3" style={{ fontSize: 12, marginBottom: 4 }}>风险</div>
                <p style={{ margin: 0, fontSize: 13, lineHeight: "20px" }}>{detail.risk}</p>
              </div>
            )}
          </div>
        )}
      </Modal>

      <Modal
        open={tracking != null}
        title={tracking ? `${tracking.code} ${tracking.name} · 记录真实成交` : ""}
        onClose={() => setTracking(null)}
      >
        {tracking && (
          <div className="stack" style={{ gap: 12 }}>
            <div className="hint-line">
              这里填的是<b>你在券商 App 的真实成交价</b>，不是计划价。系统会用它算执行滑点，
              并在成绩报表里归入「实盘执行」口径。程序不会下单、也不会写持仓——
              持仓请到「持仓」页录成交。
            </div>
            <label className="field">
              <span>成交价（必填）</span>
              <input
                className="input tnum"
                type="number"
                step="0.001"
                min="0"
                value={fillPrice}
                onChange={(event) => setFillPrice(event.target.value)}
                placeholder={tracking.entry_limit != null ? String(tracking.entry_limit) : "如 7.42"}
              />
            </label>
            <label className="field">
              <span>成交日（可选，默认今天）</span>
              <input
                className="input"
                type="date"
                value={fillDate}
                onChange={(event) => setFillDate(event.target.value)}
              />
            </label>
            <div className="hint-line">
              计划参考：触发价 {tracking.entry_trigger ?? "—"} ｜ 委托价 {tracking.entry_limit ?? "—"} ｜ 止损{" "}
              {tracking.stop_price ?? "—"}
            </div>
            <div className="row" style={{ justifyContent: "flex-end", gap: 8 }}>
              <button type="button" className="btn ghost" onClick={() => setTracking(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn primary"
                disabled={track.isPending || !fillPrice || Number(fillPrice) <= 0}
                onClick={() =>
                  track.mutate({
                    id: tracking.id,
                    fill_price: Number(fillPrice),
                    fill_date: fillDate || undefined,
                  })
                }
              >
                {track.isPending ? "提交中…" : "确认成交价"}
              </button>
            </div>
          </div>
        )}
      </Modal>
    </>
  );
}
