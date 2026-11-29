import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import {
  api,
  ApiError,
  type AdjustPositionPayload,
  type AdjustPositionResult,
  type Position,
  type Side,
  type Trade,
} from "../lib/api";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { KpiCard } from "../components/KpiCard";
import { Delta } from "../components/Delta";
import { KpiSkeleton } from "../components/AsyncBlock";
import { AssetBadge, Badge, SideBadge } from "../components/Badge";
import { DataTable, type Column } from "../components/DataTable";
import { Modal } from "../components/Modal";
import { useToast } from "../components/Toast";
import { EmptyState, ErrorState } from "../components/States";
import { fmtDelta, fmtMoney, fmtNum, priceDigits } from "../lib/format";
import { SNAPSHOT_MODE } from "../lib/snapshot";

/** 快照站点是只读的：写入口一律禁用，避免用户填完表单才被 409 拒绝。 */
const READ_ONLY_TITLE = "只读快照站点不支持写入，请在本机运行时操作";

interface TradeForm {
  code: string;
  side: Side;
  shares: string;
  price: string;
  fee: string;
  trade_date: string;
  notes: string;
  /** F03：关联计划 id（空 = 手工成交，归入「无法归因」之外的手工桶） */
  plan_id: string;
  /** 关联计划带出的建议价，用于计算执行滑点 */
  suggested_price: string;
}

interface AdjustForm {
  code: string;
  name: string;
  mode: "value" | "shares";
  amount: string;
  cost_amount: string;
  price: string;
  note: string;
}

const emptyAdjustForm = (): AdjustForm => ({
  code: "",
  name: "",
  mode: "value",
  amount: "",
  cost_amount: "",
  price: "",
  note: "",
});

// 必须用**本地**年月日：toISOString() 是 UTC，东八区每天 08:00 之前
// 会退回前一天，录入成交时默认日期就错一天。
const todayISO = () => {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
};

const emptyForm = (): TradeForm => ({
  code: "",
  side: "buy",
  shares: "",
  price: "",
  fee: "",
  trade_date: todayISO(),
  notes: "",
  plan_id: "",
  suggested_price: "",
});

function lockBadge(position: Position) {
  if (!position.min_holding_days) return null;
  if (!position.buy_date) {
    return <Badge tone="outline" title="缺建仓日，无法判断是否已过锁定期">锁定期未知</Badge>;
  }
  const unlock = new Date(position.buy_date);
  unlock.setDate(unlock.getDate() + position.min_holding_days);
  if (new Date() < unlock) {
    const text = `${String(unlock.getMonth() + 1).padStart(2, "0")}-${String(unlock.getDate()).padStart(2, "0")}`;
    return <Badge tone="amber" title={`${position.min_holding_days} 天最短持有期`}>锁定至 {text}</Badge>;
  }
  return null;
}

/** 权重偏离是「警示」而不是股价上涨：用 warning/danger，不能拿红涨绿跌色表达。 */
function driftColor(drift: number): string | undefined {
  const value = Math.abs(drift * 100);
  if (value >= 10) return "var(--danger-text)";
  if (value >= 5) return "var(--warning-text)";
  return undefined;
}

const EXEC_SOURCE_LABEL: Record<string, string> = {
  manual: "手动录入",
  plan: "按计划",
  adjust: "调仓",
};

export function Positions() {
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const toast = useToast();
  const freshness = useFreshness();

  const [form, setForm] = useState<TradeForm>(emptyForm);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [submitting, setSubmitting] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<Trade | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [adjustOpen, setAdjustOpen] = useState(false);
  const [adjustForm, setAdjustForm] = useState<AdjustForm>(emptyAdjustForm);
  const [adjustErrors, setAdjustErrors] = useState<Record<string, string>>({});
  const [adjusting, setAdjusting] = useState(false);

  const symbol = searchParams.get("symbol");
  const modalOpen = searchParams.get("trade") === "1" || Boolean(symbol);

  const positionsQuery = useQuery({ queryKey: ["positions"], queryFn: api.positions });
  const tradesQuery = useQuery({ queryKey: ["trades", { limit: 10 }], queryFn: () => api.trades({ limit: 10 }) });
  // F03：可关联的待执行计划（只取买入方向；减仓/清仓不在「录成交」这里配对）
  const plansQuery = useQuery({
    queryKey: ["plans", { days: 10 }],
    queryFn: () => api.plans({ days: 10 }),
    staleTime: 60_000,
  });
  const realPlans = useQuery({ queryKey: ["plans", "etf_real", 10],
    queryFn: () => api.plans({ kind: "etf_real", days: 10, alias: "" }), staleTime: 60_000 });
  const linkedId = searchParams.get("plan_id");
  const pendingPlans = [...new Map([...(plansQuery.data ?? []), ...(realPlans.data ?? [])]
    .map((item) => [item.id, item])).values()].filter(
    (item) => item.status === "pending" && !item.blocked && ["buy", "add", "sell", "reduce", "exit"].includes(item.action),
  );
  const linkedPlan = pendingPlans.find((item) => String(item.id) === linkedId);
  useEffect(() => {
    if (!linkedPlan) return;
    setForm((previous) => ({ ...previous, code: linkedPlan.code, plan_id: String(linkedPlan.id),
      side: ["buy", "add"].includes(linkedPlan.action) ? "buy" : "sell",
      asset_type: linkedPlan.asset_type === "etf" ? "etf" : "stock",
      suggested_price: String(linkedPlan.entry_limit ?? linkedPlan.entry_trigger ?? ""),
    }));
  }, [linkedPlan?.id]); // Plan preselection follows the URL when opening the form.
  const matchingPlans = form.code.trim()
    ? pendingPlans.filter((item) => item.code === form.code.trim())
    : [];

  const positions = positionsQuery.data?.positions ?? [];
  const totalValue = positionsQuery.data?.total_value ?? 0;
  const totalCost = positions.reduce((sum, item) => sum + item.shares * item.cost_price, 0);
  // 缺行情的持仓后端按成本价估值、profit 恒为 0。把它计入汇总等于把「未知」写成「没亏」。
  const priced = positions.filter((item) => !item.price_source || item.price_source === "现价");
  const costValued = positions.length - priced.length;
  const pricedCost = priced.reduce((sum, item) => sum + item.shares * item.cost_price, 0);
  const totalProfit = priced.reduce((sum, item) => sum + (item.profit || 0), 0);
  const profitPct = pricedCost > 0 ? (totalProfit / pricedCost) * 100 : 0;
  const weightSum = positions.reduce((sum, item) => sum + (item.weight || 0), 0);

  const openModal = () => setSearchParams({ trade: "1" }, { replace: true });
  const closeModal = () => {
    setSearchParams({}, { replace: true });
    setErrors({});
  };

  useEffect(() => {
    if (!modalOpen) {
      setForm(emptyForm());
      setSubmitting(false);
    }
  }, [modalOpen]);

  // 从「交易计划 → 标记已执行」带过来的 ?symbol= 直接预填标的代码并打开录入框
  useEffect(() => {
    if (modalOpen && symbol) {
      setForm((prev) => ({ ...prev, code: symbol.trim() }));
    }
  }, [modalOpen, symbol]);

  const invalidateLedger = () => {
    void queryClient.invalidateQueries({ queryKey: ["positions"] });
    void queryClient.invalidateQueries({ queryKey: ["trades", { limit: 10 }] });
    void queryClient.invalidateQueries({ queryKey: ["freshness"] });
  };

  const validate = (): boolean => {
    const next: Record<string, string> = {};
    if (!form.code.trim()) next.code = "请填写标的代码";
    const shares = Number(form.shares);
    if (!form.shares || !Number.isFinite(shares) || shares <= 0) next.shares = "份额必须为正数";
    const price = Number(form.price);
    if (!form.price || !Number.isFinite(price) || price <= 0) next.price = "价格必须为正数";
    if (form.fee && (!Number.isFinite(Number(form.fee)) || Number(form.fee) < 0)) {
      next.fee = "费用不能为负";
    }
    if (!form.trade_date) next.trade_date = "请选择成交日期";
    setErrors(next);
    return Object.keys(next).length === 0;
  };

  const submitTrade = async () => {
    if (!validate()) return;
    setSubmitting(true);
    try {
      const result = await api.recordTrade({
        code: form.code.trim(),
        side: form.side,
        shares: Number(form.shares),
        price: Number(form.price),
        fee: form.fee ? Number(form.fee) : 0,
        trade_date: form.trade_date,
        notes: form.notes.trim() || undefined,
        plan_id: form.plan_id ? Number(form.plan_id) : undefined,
        suggested_price: form.suggested_price ? Number(form.suggested_price) : undefined,
      });
      closeModal();
      invalidateLedger();
      const sideText = form.side === "buy" ? "买入" : "卖出";
      const tradeId = result.trade_id;
      toast.push({
        tone: "success",
        message: `已记录 ${sideText} ${form.code.trim()} ${fmtNum(Number(form.shares), 0)} 份 @ ${Number(form.price).toFixed(3)}`,
        action:
          tradeId != null
            ? {
                label: "撤销",
                onClick: async () => {
                  try {
                    await api.deleteTrade(tradeId);
                    invalidateLedger();
                    toast.push({ tone: "info", message: "成交已撤销，持仓已回滚" });
                  } catch (error) {
                    const message = error instanceof ApiError ? error.message : "撤销失败";
                    toast.push({ tone: "error", message: `撤销失败：${message}` });
                  }
                },
              }
            : undefined,
      });
    } catch (error) {
      const message = error instanceof ApiError ? error.message : "录入失败";
      toast.push({ tone: "error", message });
    } finally {
      setSubmitting(false);
    }
  };

  const confirmDelete = async () => {
    if (!pendingDelete) return;
    setDeleting(true);
    try {
      const result = await api.deleteTrade(pendingDelete.id);
      setPendingDelete(null);
      invalidateLedger();
      toast.push({
        tone: "success",
        message: result.note || "成交已撤销，持仓已回滚",
      });
    } catch (error) {
      const message = error instanceof ApiError ? error.message : "撤销失败";
      toast.push({ tone: "error", message: `撤销失败：${message}` });
    } finally {
      setDeleting(false);
    }
  };

  const openAdjust = (position?: Position) => {
    setAdjustForm({
      ...emptyAdjustForm(),
      code: position?.code ?? "",
      name: position?.name ?? "",
      // 从行内进入时预填现价，用户可直接改；按市值调整时会用它折算份额
      price: position?.price ? String(position.price) : "",
    });
    setAdjustErrors({});
    setAdjustOpen(true);
  };

  const validateAdjust = (): boolean => {
    const next: Record<string, string> = {};
    if (!adjustForm.code.trim()) next.code = "请填写标的代码";
    const amount = Number(adjustForm.amount);
    if (!adjustForm.amount || !Number.isFinite(amount) || amount < 0) {
      next.amount = adjustForm.mode === "value" ? "目标金额必须≥0（填 0 表示清仓）" : "份额必须≥0（填 0 表示清仓）";
    }
    if (adjustForm.cost_amount) {
      const cost = Number(adjustForm.cost_amount);
      if (!Number.isFinite(cost) || cost < 0) next.cost_amount = "成本金额不能为负";
    }
    if (adjustForm.price) {
      const price = Number(adjustForm.price);
      if (!Number.isFinite(price) || price <= 0) next.price = "折算价必须为正数";
    }
    setAdjustErrors(next);
    return Object.keys(next).length === 0;
  };

  const submitAdjust = async () => {
    if (!validateAdjust()) return;
    setAdjusting(true);
    try {
      const payload: AdjustPositionPayload = {
        code: adjustForm.code.trim(),
        ...(adjustForm.mode === "value"
          ? { market_value: Number(adjustForm.amount) }
          : { shares: Number(adjustForm.amount) }),
        ...(adjustForm.cost_amount ? { cost_amount: Number(adjustForm.cost_amount) } : {}),
        ...(adjustForm.price ? { price: Number(adjustForm.price) } : {}),
        ...(adjustForm.note.trim() ? { note: adjustForm.note.trim() } : {}),
      };
      const result: AdjustPositionResult = await api.adjustPosition(payload);
      setAdjustOpen(false);
      invalidateLedger();
      toast.push({
        tone: "success",
        message: result.position_removed
          ? `已清空 ${result.code} 的持仓`
          : `已校准 ${result.code}：${fmtNum(result.before.shares, 0)} → ${fmtNum(result.after.shares, 0)} 份`,
        action: {
          label: "撤销",
          onClick: async () => {
            try {
              await api.adjustPosition({
                code: result.code,
                asset_type: result.asset_type,
                shares: result.before.shares,
                cost_amount: result.before.shares * result.before.cost_price,
                ...(result.price > 0 ? { price: result.price } : {}),
                note: "撤销上一次校准",
              });
              invalidateLedger();
              toast.push({ tone: "info", message: "校准已撤销，持仓已还原" });
            } catch (error) {
              const message = error instanceof ApiError ? error.message : "撤销失败";
              toast.push({ tone: "error", message: `撤销失败：${message}` });
            }
          },
        },
      });
      if (result.warnings.length > 0) {
        toast.push({ tone: "info", message: result.warnings.join("；") });
      }
    } catch (error) {
      const message = error instanceof ApiError ? error.message : "校准失败";
      toast.push({ tone: "error", message });
    } finally {
      setAdjusting(false);
    }
  };

  const columns: Column<Position>[] = useMemo(
    () => [
      {
        key: "name",
        header: "代码 / 名称",
        sticky: true,
        width: 200,
        cell: (row) => (
          <div>
            <div className="plan-name">{row.name || row.code}</div>
            <span className="cell-sub mono">{row.code}</span>
          </div>
        ),
      },
      { key: "asset", header: "类型", width: 84, cell: (row) => <AssetBadge type={row.asset_type} /> },
      { key: "shares", header: "份额", numeric: true, cell: (row) => fmtNum(row.shares, 0) },
      { key: "cost", header: "成本价", numeric: true, cell: (row) => fmtNum(row.cost_price, priceDigits(row.asset_type)) },
      {
        key: "price",
        header: "现价",
        numeric: true,
        cell: (row) => (
          <div>
            {row.price != null ? fmtNum(row.price, priceDigits(row.asset_type)) : "—"}
            {row.price_source && row.price_source !== "现价" ? (
              <span
                className="cell-sub"
                title="未取到行情，市值与浮动盈亏按成本价估算，不代表真实盈亏"
              >
                {row.price_source}
              </span>
            ) : (
              row.price_date && <span className="cell-sub">{row.price_date.slice(5)} 收盘</span>
            )}
          </div>
        ),
      },
      { key: "value", header: "市值", numeric: true, cell: (row) => fmtMoney(row.market_value) },
      {
        key: "profit",
        header: "浮动盈亏",
        numeric: true,
        cell: (row) =>
          row.price_source && row.price_source !== "现价" ? (
            <span className="text-3" title="未取到行情，市值按成本价估，浮动盈亏未知（不是 0）">
              —
            </span>
          ) : (
            <div className="stack" style={{ gap: 2 }}>
              {/* 019：金额与涨跌都必须 ▲▼ 双编码，颜色不能单独承担含义 */}
              <Delta value={row.profit} kind="money" />
              <Delta value={row.profit_pct} percent className="cell-sub" />
            </div>
          ),
      },
      { key: "weight", header: "权重", numeric: true, cell: (row) => `${(row.weight * 100).toFixed(1)}%` },
      {
        key: "drift",
        header: "偏离",
        numeric: true,
        cell: (row) => (
          <span
            className="tnum"
            style={{ color: driftColor(row.drift) }}
            title={row.target_weight != null ? `目标 ${(row.target_weight * 100).toFixed(0)}%` : "未设目标"}
          >
            {row.target_weight != null
              ? `${row.drift > 0 ? "+" : ""}${(row.drift * 100).toFixed(1)}pt`
              : "—"}
          </span>
        ),
      },
      { key: "lock", header: "状态", width: 110, cell: (row) => lockBadge(row) ?? <span className="text-3">—</span> },
      {
        key: "actions",
        header: "操作",
        width: 72,
        cell: (row) => (
          <button
            type="button"
            className="btn ghost sm"
            onClick={() => openAdjust(row)}
            disabled={SNAPSHOT_MODE}
            title={SNAPSHOT_MODE ? READ_ONLY_TITLE : undefined}
          >
            调整
          </button>
        ),
      },
    ],
    [],
  );

  const adjustPriceForPreview =
    Number(adjustForm.price) > 0
      ? Number(adjustForm.price)
      : (positions.find((p) => p.code === adjustForm.code.trim())?.price ?? 0);
  const adjustAmount = Number(adjustForm.amount);
  const adjustPreview =
    !adjustForm.amount || !Number.isFinite(adjustAmount) || adjustAmount < 0
      ? null
      : adjustForm.mode === "shares"
        ? `预计市值 ≈ ${fmtMoney(adjustAmount * adjustPriceForPreview)}`
        : adjustPriceForPreview > 0
          ? `预计份额 ≈ ${fmtNum(adjustAmount / adjustPriceForPreview, 2)} 份（按 ${fmtNum(adjustPriceForPreview, 3)} 折算）`
          : "填写折算价后可预览份额";

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">持仓</h1>
          <p className="page-desc">核对持仓市值、目标权重与实际成交流水。</p>
        </div>
        <div className="page-actions">
          <button
            type="button"
            className="btn secondary"
            onClick={() => openAdjust()}
            disabled={SNAPSHOT_MODE}
            title={SNAPSHOT_MODE ? READ_ONLY_TITLE : undefined}
          >
            调整持仓金额
          </button>
          <button
            type="button"
            className="btn primary"
            onClick={openModal}
            disabled={SNAPSHOT_MODE}
            title={SNAPSHOT_MODE ? READ_ONLY_TITLE : undefined}
          >
            录入成交
          </button>
        </div>
      </div>

      <FreshnessBanner
        freshness={freshness.data}
        onRefresh={() => {
          void freshness.refetch();
          void positionsQuery.refetch();
          void tradesQuery.refetch();
        }}
        refreshing={freshness.isFetching || positionsQuery.isFetching}
      />

      {/* 查询失败时 KPI 显示「—」而不是 0：加载失败 ≠ 没有持仓（诚实标注） */}
      {positionsQuery.isLoading ? (
        <KpiSkeleton count={4} />
      ) : (
      <div className="kpi-row">
        <KpiCard
          label="持仓市值 · 不含现金"
          value={positionsQuery.isError ? "—" : fmtMoney(totalValue)}
          sub={positionsQuery.isError ? "查询失败" : `${positions.length} 个标的`}
        />
        <KpiCard
          label="持仓成本 · 加权平均"
          value={positionsQuery.isError ? "—" : fmtMoney(totalCost)}
          sub={positionsQuery.isError ? "—" : "含买入手续费"}
        />
        <KpiCard
          label="浮动盈亏 · 市值 − 成本"
          value={positionsQuery.isError || priced.length === 0 ? "—" : <Delta value={totalProfit} kind="money" />}
          sub={
            positionsQuery.isError
              ? "—"
              : priced.length === 0
                ? `${costValued} 只全部缺行情，盈亏未知`
                : costValued > 0
                  ? `${fmtDelta(profitPct)} · 仅 ${priced.length} 只有行情`
                  : fmtDelta(profitPct)
          }
          subTone={positionsQuery.isError || priced.length === 0 ? "neutral" : totalProfit > 0 ? "up" : totalProfit < 0 ? "down" : "neutral"}
        />
        <KpiCard
          label="仓位权重合计"
          value={positionsQuery.isError ? "—" : `${(weightSum * 100).toFixed(1)}%`}
          sub={positionsQuery.isError ? "—" : "按持仓市值占比"}
        />
      </div>
      )}

      {positionsQuery.isError ? (
        <div className="card">
          <ErrorState message={(positionsQuery.error as Error).message} onRetry={() => void positionsQuery.refetch()} />
        </div>
      ) : (
        <section className="card">
          <div className="card-head">
            <div>
              <h2 className="card-title">持仓明细</h2>
              <div className="card-sub">数字列右对齐 · 红涨绿跌 · 偏离 ≥5pt 琥珀警示、≥10pt 危险色告警（均为警示色，非涨跌色）</div>
            </div>
            <span className="text-3" style={{ fontSize: 12 }}>
              共 {positions.length} 条
            </span>
          </div>
          <div className="card-body flush">
            <DataTable
              rows={positions}
              columns={columns}
              rowKey={(row) => `${row.code}-${row.asset_type}`}
              loading={positionsQuery.isLoading}
              empty={
                <EmptyState
                  title="还没有持仓记录"
                  desc="导入交易流水，或从右上角「录入成交」添加第一笔。"
                  action={
                    <button
                      type="button"
                      className="btn secondary sm"
                      onClick={openModal}
                      disabled={SNAPSHOT_MODE}
                      title={SNAPSHOT_MODE ? READ_ONLY_TITLE : undefined}
                    >
                      录入成交
                    </button>
                  }
                />
              }
              summary={
                positions.length > 0
                  ? [
                      `合计 · ${positions.length} 个标的${costValued > 0 ? `（盈亏仅计 ${priced.length} 只）` : ""}`,
                      "—",
                      "—",
                      "—",
                      "—",
                      fmtMoney(totalValue),
                      priced.length === 0 ? (
                        <span className="text-3">—</span>
                      ) : (
                        <span>
                          <Delta value={totalProfit} kind="money" />（{fmtDelta(profitPct)}）
                        </span>
                      ),
                      `${(weightSum * 100).toFixed(1)}%`,
                      "—",
                      "—",
                      "—",
                    ]
                  : undefined
              }
            />
          </div>
        </section>
      )}

      <div className="grid-main">
        <section className="card">
          <div className="card-head">
            <div>
              <h2 className="card-title">成交流水 · 最近 10 笔</h2>
              <div className="card-sub">撤销会同时把持仓回滚到成交之前（单笔反向，不重放历史）</div>
            </div>
            <span className="text-3" style={{ fontSize: 12 }}>
              共 {tradesQuery.data?.meta.total ?? "—"} 笔
            </span>
          </div>
          <div className="card-body flush">
            {tradesQuery.isLoading ? (
              <div className="stack" style={{ padding: 16 }}>
                <div className="skeleton" style={{ height: 30 }} />
                <div className="skeleton" style={{ height: 30 }} />
                <div className="skeleton" style={{ height: 30 }} />
              </div>
            ) : tradesQuery.isError ? (
              <ErrorState message={(tradesQuery.error as Error).message} onRetry={() => void tradesQuery.refetch()} />
            ) : (tradesQuery.data?.items.length ?? 0) === 0 ? (
              <EmptyState title="暂无成交流水" desc="录入第一笔成交后，这里会显示流水与撤销入口。" />
            ) : (
              <>
              <div className="hint-line" style={{ padding: "0 0 8px" }}>
                成交归因：滑点 =（成交价 − 建议价）/ 建议价，买入为正表示买贵、卖出为正表示卖得有利；
                来源 manual=手动录入 / plan=按计划 / adjust=调仓。缺失显示「—」，不代表 0。
              </div>
              <div className="table-wrap">
                <table className="data-table">
                  <caption className="sr-only">成交流水，含成交归因与滑点</caption>
                  <thead>
                    <tr>
                      <th scope="col">日期</th>
                      <th scope="col">方向</th>
                      <th scope="col">标的</th>
                      <th scope="col" className="num">份额</th>
                      <th scope="col" className="num">价格</th>
                      <th scope="col" className="num">金额</th>
                      <th scope="col" className="num">费用</th>
                      <th scope="col" className="num" title="(成交价 − 建议价)/建议价">滑点</th>
                      <th scope="col" title="成交来源与关联的条件单 id">来源 / 计划</th>
                      <th scope="col" style={{ width: 76 }}>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {tradesQuery.data?.items.map((trade) => (
                      <tr key={trade.id}>
                        <td className="mono" style={{ fontSize: 12 }}>{trade.trade_date}</td>
                        <td><SideBadge side={trade.side} /></td>
                        <td className="name-cell">
                          {trade.name || trade.code}
                          <span className="cell-sub mono">{trade.code}</span>
                        </td>
                        <td className="num">{fmtNum(trade.shares, 0)}</td>
                        <td className="num">{fmtNum(trade.price, 3)}</td>
                        <td className="num">{fmtMoney(trade.amount)}</td>
                        <td className="num">{fmtNum(trade.fee, 2)}</td>
                        <td className="num">
                          {trade.slippage_pct != null ? (
                            <Delta value={trade.slippage_pct * 100} percent digits={2} />
                          ) : (
                            <span className="text-3">—</span>
                          )}
                        </td>
                        <td className="num">
                          <span>{EXEC_SOURCE_LABEL[String(trade.exec_source ?? "")] ?? (trade.exec_source || "—")}</span>
                          {trade.plan_id != null && (
                            <span className="cell-sub mono">
                              <Link to="/plan?tab=plan" className="link" title="在交易计划页查看该条件单">
                                条件单 #{trade.plan_id}
                              </Link>
                              {trade.suggested_price != null ? ` · 建议价 ${fmtNum(trade.suggested_price, 3)}` : ""}
                            </span>
                          )}
                        </td>
                        <td className="num">
                          <button
                            type="button"
                            className="btn ghost sm"
                            onClick={() => setPendingDelete(trade)}
                            aria-label={`撤销 ${trade.code} 的这笔成交`}
                            disabled={SNAPSHOT_MODE}
                            title={SNAPSHOT_MODE ? READ_ONLY_TITLE : undefined}
                          >
                            撤销
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              </>
            )}
          </div>
        </section>

        <div className="col">
          <section className="card">
            <div className="card-head">
              <h2 className="card-title">账本口径</h2>
            </div>
            <div className="card-body stack" style={{ gap: 10 }}>
              <div className="hint-line">
                盈亏只由「这里录入的成交」驱动；交易计划页的「标记已执行」不会写持仓，避免同一笔买入被记两遍。
              </div>
              <div className="hint-line">
                「调整持仓金额」是人工校准：直接改份额/成本，不生成流水，也不参与成交撤销；
                校准会在持仓备注里留痕，保存后可用 toast 的「撤销」按原值还原。
              </div>
              <div className="hint-line">
                撤销单笔成交会按成交价反推：买入回滚加权成本、卖出成本不变；若之后已卖出过导致反推会得负持仓，
                接口会返回 409 并拒绝，而不是硬算一个错误成本。
              </div>
              <div className="divider" />
              <div className="hint-line">
                场外基金最短持有期（锁定期）内不可赎回；缺建仓日会显示「锁定期未知」，不会假定为可赎回。
              </div>
            </div>
          </section>
        </div>
      </div>

      <Modal
        open={adjustOpen}
        title="调整持仓金额（人工校准）"
        onClose={() => setAdjustOpen(false)}
        footer={
          <>
            <button type="button" className="btn secondary" onClick={() => setAdjustOpen(false)} disabled={adjusting}>
              取消
            </button>
            <button type="button" className="btn primary" onClick={() => void submitAdjust()} disabled={adjusting}>
              {adjusting ? <span className="spinner" aria-hidden="true" /> : null}
              保存校准
            </button>
          </>
        }
      >
        <div className="form-grid">
          <div className="field span2">
            <label htmlFor="adjust-code">标的代码</label>
            <input
              id="adjust-code"
              className="input mono"
              list="adjust-code-options"
              placeholder="如 600519 / 510300 / 009267"
              value={adjustForm.code}
              aria-invalid={Boolean(adjustErrors.code)}
              onChange={(event) => {
                const code = event.target.value;
                setAdjustForm({
                  ...adjustForm,
                  code,
                  name: positions.find((p) => p.code === code.trim())?.name ?? "",
                });
              }}
            />
            <datalist id="adjust-code-options">
              {positions.map((p) => (
                <option key={`${p.code}-${p.asset_type}`} value={p.code}>
                  {p.name}
                </option>
              ))}
            </datalist>
            {adjustErrors.code && <div className="field-error">{adjustErrors.code}</div>}
            {adjustForm.name && <div className="cell-sub">{adjustForm.name}</div>}
          </div>

          <div className="field span2">
            <label>调整方式</label>
            <div className="seg" role="group" aria-label="调整方式">
              <button
                type="button"
                className={`seg-item${adjustForm.mode === "value" ? " active" : ""}`}
                onClick={() => setAdjustForm({ ...adjustForm, mode: "value" })}
              >
                按持有金额
              </button>
              <button
                type="button"
                className={`seg-item${adjustForm.mode === "shares" ? " active" : ""}`}
                onClick={() => setAdjustForm({ ...adjustForm, mode: "shares" })}
              >
                按份额
              </button>
            </div>
          </div>

          <div className="field span2">
            <label htmlFor="adjust-amount">
              {adjustForm.mode === "value" ? "目标持有金额（¥）" : "目标份额 / 股数"}
            </label>
            <input
              id="adjust-amount"
              className="input tnum"
              inputMode="decimal"
              placeholder={adjustForm.mode === "value" ? "50000" : "1000"}
              value={adjustForm.amount}
              aria-invalid={Boolean(adjustErrors.amount)}
              onChange={(event) => setAdjustForm({ ...adjustForm, amount: event.target.value })}
            />
            {adjustErrors.amount && <div className="field-error">{adjustErrors.amount}</div>}
            {adjustPreview && <div className="cell-sub">{adjustPreview}</div>}
          </div>

          <div className="field">
            <label htmlFor="adjust-cost">成本金额（可选）</label>
            <input
              id="adjust-cost"
              className="input tnum"
              inputMode="decimal"
              placeholder="留空 = 保持原成本价"
              value={adjustForm.cost_amount}
              aria-invalid={Boolean(adjustErrors.cost_amount)}
              onChange={(event) => setAdjustForm({ ...adjustForm, cost_amount: event.target.value })}
            />
            {adjustErrors.cost_amount && <div className="field-error">{adjustErrors.cost_amount}</div>}
          </div>

          <div className="field">
            <label htmlFor="adjust-price">折算价（可选）</label>
            <input
              id="adjust-price"
              className="input tnum"
              inputMode="decimal"
              placeholder="留空 = 最新行情"
              value={adjustForm.price}
              aria-invalid={Boolean(adjustErrors.price)}
              onChange={(event) => setAdjustForm({ ...adjustForm, price: event.target.value })}
            />
            {adjustErrors.price && <div className="field-error">{adjustErrors.price}</div>}
          </div>

          <div className="field span2">
            <label htmlFor="adjust-note">备注（可选）</label>
            <input
              id="adjust-note"
              className="input"
              placeholder="如：按券商 App 市值校准"
              value={adjustForm.note}
              onChange={(event) => setAdjustForm({ ...adjustForm, note: event.target.value })}
            />
          </div>
        </div>
        <div className="hint-line" style={{ marginTop: 14 }}>
          这是人工校准，不写成交流水，也不影响成交流水与「撤销成交」；保存后可用 toast 的「撤销」还原。
          目标填 0 表示清仓；成本金额留空表示保持原成本价（新建持仓会按折算价计成本并提示）。
        </div>
      </Modal>

      <Modal
        open={modalOpen}
        title="录入一笔成交"
        onClose={closeModal}
        footer={
          <>
            <button type="button" className="btn secondary" onClick={closeModal} disabled={submitting}>
              取消
            </button>
            <button type="button" className="btn primary" onClick={() => void submitTrade()} disabled={submitting}>
              {submitting ? <span className="spinner" aria-hidden="true" /> : null}
              保存成交
            </button>
          </>
        }
      >
        <div className="form-grid">
          <div className="field span2">
            <label htmlFor="trade-code">标的代码</label>
            <input
              id="trade-code"
              className="input mono"
              placeholder="如 600519 / 510300 / 009267"
              value={form.code}
              aria-invalid={Boolean(errors.code)}
              aria-describedby={errors.code ? "trade-code-error" : undefined}
              onChange={(event) => setForm({ ...form, code: event.target.value })}
            />
            {errors.code && (
              <div className="field-error" id="trade-code-error">
                {errors.code}
              </div>
            )}
          </div>

          {matchingPlans.length > 0 && (
            <div className="field span2">
              <label htmlFor="trade-plan">关联计划（可选）</label>
              <select
                id="trade-plan"
                className="input"
                value={form.plan_id}
                onChange={(event) => {
                  const id = event.target.value;
                  const picked = matchingPlans.find((item) => String(item.id) === id);
                  const suggested =
                    picked?.entry_limit != null
                      ? String(picked.entry_limit)
                      : picked?.entry_trigger != null
                        ? String(picked.entry_trigger)
                        : "";
                  setForm({
                    ...form,
                    plan_id: id,
                    side: picked ? (["buy", "add"].includes(picked.action) ? "buy" : "sell") : form.side,
                    suggested_price: suggested,
                    price: form.price || suggested,
                  });
                }}
              >
                <option value="">不关联（手工成交）</option>
                {matchingPlans.map((item) => (
                  <option key={item.id} value={item.id}>
                    #{item.id} {item.plan_date} · {["buy", "add"].includes(item.action) ? "买入" : "卖出"} · 触发{" "}
                    {item.entry_trigger ?? "—"} / 委托 {item.entry_limit ?? "—"}
                  </option>
                ))}
              </select>
              <div className="hint-line">
                关联后记录建议价并计算执行滑点（买入为正 = 买贵了）；标的不一致时后端会拒绝。
              </div>
            </div>
          )}

          <div className="field span2">
            <label>方向</label>
            <div className="seg" role="group" aria-label="成交方向">
              <button
                type="button"
                className={`seg-item${form.side === "buy" ? " active" : ""}`}
                onClick={() => setForm({ ...form, side: "buy" })}
              >
                买入
              </button>
              <button
                type="button"
                className={`seg-item${form.side === "sell" ? " active" : ""}`}
                onClick={() => setForm({ ...form, side: "sell" })}
              >
                卖出
              </button>
            </div>
          </div>

          {form.side === "sell" && (
            <div className="field span2">
              <div className="hint-line">
                卖出 / 减仓不关联计划（计划归因只看买入方向），因此不会进入「交易计划 → 持仓跟踪」的减仓后建议；
                真实减仓后请在那里结合行情自行判断下一步。
              </div>
            </div>
          )}

          <div className="field">
            <label htmlFor="trade-shares">份额 / 股数</label>
            <input
              id="trade-shares"
              className="input tnum"
              inputMode="decimal"
              placeholder="100"
              value={form.shares}
              aria-invalid={Boolean(errors.shares)}
              onChange={(event) => setForm({ ...form, shares: event.target.value })}
            />
            {errors.shares && <div className="field-error">{errors.shares}</div>}
          </div>

          <div className="field">
            <label htmlFor="trade-price">成交价</label>
            <input
              id="trade-price"
              className="input tnum"
              inputMode="decimal"
              placeholder="12.860"
              value={form.price}
              aria-invalid={Boolean(errors.price)}
              onChange={(event) => setForm({ ...form, price: event.target.value })}
            />
            {errors.price && <div className="field-error">{errors.price}</div>}
          </div>

          <div className="field">
            <label htmlFor="trade-fee">费用（可选）</label>
            <input
              id="trade-fee"
              className="input tnum"
              inputMode="decimal"
              placeholder="佣金 / 印花税，留空按 0"
              value={form.fee}
              aria-invalid={Boolean(errors.fee)}
              onChange={(event) => setForm({ ...form, fee: event.target.value })}
            />
            {errors.fee && <div className="field-error">{errors.fee}</div>}
          </div>

          <div className="field">
            <label htmlFor="trade-date">成交日期</label>
            <input
              id="trade-date"
              className="input"
              type="date"
              value={form.trade_date}
              onChange={(event) => setForm({ ...form, trade_date: event.target.value })}
            />
            {errors.trade_date && <div className="field-error">{errors.trade_date}</div>}
          </div>

          <div className="field span2">
            <label htmlFor="trade-notes">备注（可选）</label>
            <input
              id="trade-notes"
              className="input"
              placeholder="如：定投扣款 / 调仓第一部分"
              value={form.notes}
              onChange={(event) => setForm({ ...form, notes: event.target.value })}
            />
          </div>
        </div>
        <div className="hint-line" style={{ marginTop: 14 }}>
          只记录、不下单。保存后可在下方成交流水里撤销；撤销会同步回滚持仓。
        </div>
      </Modal>

      <Modal
        open={pendingDelete != null}
        title="撤销这笔成交？"
        onClose={() => setPendingDelete(null)}
        footer={
          <>
            <button type="button" className="btn secondary" onClick={() => setPendingDelete(null)} disabled={deleting}>
              取消
            </button>
            <button type="button" className="btn danger" onClick={() => void confirmDelete()} disabled={deleting}>
              {deleting ? <span className="spinner" aria-hidden="true" /> : null}
              确认撤销
            </button>
          </>
        }
      >
        {pendingDelete && (
          <div className="stack" style={{ gap: 8 }}>
            <div>
              <SideBadge side={pendingDelete.side} />{" "}
              <strong>{pendingDelete.name || pendingDelete.code}</strong>{" "}
              {fmtNum(pendingDelete.shares, 0)} 份 @ {fmtNum(pendingDelete.price, 3)}
            </div>
            <div className="hint-line">
              日期 {pendingDelete.trade_date} · 金额 {fmtMoney(pendingDelete.amount)}。撤销后流水删除、持仓回滚；
              若持有后又卖出过导致无法安全反推，接口会拒绝并说明原因。
            </div>
          </div>
        )}
      </Modal>
    </>
  );
}
