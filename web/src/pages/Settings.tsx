import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation } from "react-router-dom";
import type { ReactNode } from "react";
import { api } from "../lib/api";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock } from "../components/AsyncBlock";
import { DataTable, type Column } from "../components/DataTable";
import { AssetBadge, Badge } from "../components/Badge";
import { useToast } from "../components/Toast";
import { ResearchTrialTable } from "../components/evidence/ResearchTrialTable";
import { EditableSettingsPanel } from "../components/EditableSettingsPanel";
import { useJob } from "../hooks/useSyncJob";
import { fmtDate, fmtDateTime, fmtMoney, fmtNum } from "../lib/format";
import type { SettingsPosition } from "../types/pages";

type Tab = "watchlist" | "targets" | "params" | "sources" | "quality" | "sync" | "deepen" | "research";

const TABS: Array<{ key: Tab; label: string }> = [
  { key: "watchlist", label: "自选池" },
  { key: "targets", label: "目标权重" },
  { key: "params", label: "预算与参数" },
  { key: "sources", label: "数据源" },
  { key: "quality", label: "数据质量" },
  { key: "sync", label: "同步水位" },
  { key: "deepen", label: "补深任务" },
  { key: "research", label: "研究台账" },
];

const TAB_KEYS = new Set<string>(TABS.map((item) => item.key));

/** 键值对展示：标签与取值都显式给出，**不做通用猜测**——配置项的单位各不一样。 */
function DefList({ items }: { items: Array<{ label: string; value: ReactNode; title?: string }> }) {
  if (items.length === 0) return <div className="hint-line">没有可显示的内容。</div>;
  return (
    <dl className="kv-list">
      {items.map((item) => (
        <div key={item.label} style={{ display: "contents" }}>
          <dt title={item.title}>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/**
 * 基金/ETF 池刷新卡片（`afc pick refresh` 的按钮版）。
 *
 * 为什么单独一个按钮：选股粗筛层读 `universe` 的收益快照，其中**股票部分**
 * 由一键同步自动重算（本地日线，零网络），**基金/ETF 部分**来自网络排行接口，
 * 只能主动抓——不刷新的话基金池统计会无限期停在最后一次抓取的日子。
 *
 * 没有「停止」按钮不是遗漏：底层抓取没有逐批回调，给了就是假按钮
 * （详见 app/web/universe_job.py）。任务与一键同步/补深互斥。
 */
function UniverseRefreshCard() {
  const job = useJob("universe");
  const toast = useToast();
  const [starting, setStarting] = useState(false);
  const status = job.status;
  const running = Boolean(status?.running);
  const summary = status?.summary ?? null;

  const start = async () => {
    setStarting(true);
    try {
      const result = await job.start();
      toast.push({ tone: result.ok ? "success" : "error", message: result.message });
    } finally {
      setStarting(false);
    }
  };

  const funds = summary?.by_asset?.fund;
  const etfs = summary?.by_asset?.etf;

  return (
    <section className="card">
      <div className="card-head">
        <div>
          <h2 className="card-title">基金 / ETF 池刷新</h2>
          <div className="card-sub">选股粗筛层读的收益数据；股票部分随一键同步自动重算，这里管基金/ETF</div>
        </div>
        {running ? <Badge tone="green">刷新中</Badge> : <Badge tone="gray">空闲</Badge>}
      </div>
      <div className="card-body stack" style={{ gap: 8 }}>
        <div className="row-between">
          <span className="text-3" style={{ fontSize: 12 }}>
            {running ? status?.message || "正在抓取全市场标的池…" : "上次结果"}
          </span>
          <button type="button" className="btn secondary sm" onClick={() => void start()} disabled={running || starting}>
            {starting ? <span className="spinner" aria-hidden="true" /> : null}
            {running ? "刷新中…" : "刷新基金/ETF 池"}
          </button>
        </div>
        {summary && !running && (
          <div className="hint-line">
            {status?.message || "尚未刷新"}
            {funds != null && ` · 基金 ${funds.toLocaleString()} 只`}
            {etfs != null && ` · ETF ${etfs.toLocaleString()} 只`}
            {summary.seconds != null && ` · 耗时 ${summary.seconds.toFixed(0)} 秒`}
            {summary.rejected_returns ? ` · 拦下异常收益 ${summary.rejected_returns} 条` : ""}
          </div>
        )}
        {!summary && !running && (
          <div className="hint-line">还没有刷新记录。基金/ETF 收益来自网络排行，滞后会影响粗筛排序。</div>
        )}
        <div className="hint-line">
          约 3 万个标的，一次抓取名录与排行，通常几分钟；启动后无法中途停止。与一键同步、补深任务互斥。
        </div>
      </div>
    </section>
  );
}

function str(value: unknown): string {
  return value == null ? "" : String(value);
}

/** 0.15 →「15%」；缺失显示 —。先取到局部变量再判断，避免 num() 二次调用不被收窄。 */
function pctOrDash(value: unknown, digits = 0): string {
  const parsed = num(value);
  return parsed == null ? "—" : `${(parsed * 100).toFixed(digits)}%`;
}

function numOrDash(value: unknown, digits = 0, unit = ""): string {
  const parsed = num(value);
  return parsed == null ? "—" : `${fmtNum(parsed, digits)}${unit}`;
}

function moneyOrDash(value: unknown): string {
  const parsed = num(value);
  return parsed == null ? "—" : fmtMoney(parsed, 0);
}

const ADJUST_LABEL: Record<string, string> = { qfq: "前复权", hfq: "后复权", none: "不复权" };

export function Settings() {
  const freshness = useFreshness();
  const toast = useToast();
  const queryClient = useQueryClient();
  const location = useLocation();
  const [tab, setTab] = useState<Tab>("watchlist");

  // #hash 深链：研究台账从消息面「查看研究台账」跳进来，其余 tab 也可直接分享
  useEffect(() => {
    const key = location.hash.replace("#", "");
    if (TAB_KEYS.has(key)) setTab(key as Tab);
  }, [location.hash]);

  const query = useQuery({ queryKey: ["settings"], queryFn: api.settings, staleTime: 60_000 });
  const trials = useQuery({ queryKey: ["research", "trials"], queryFn: () => api.trials({ limit: 50 }), staleTime: 5 * 60_000 });
  // 数据质量与补深进度**按 Tab 懒加载**：两者各要扫一遍大表（约 2 秒），
  // 塞进 /api/settings 首屏会让每次进设置页白等 4 秒。只有切到对应 Tab 才请求。
  const qualityQuery = useQuery({
    queryKey: ["quality"],
    queryFn: () => api.quality(90),
    enabled: tab === "quality",
    staleTime: 5 * 60_000,
  });
  const deepenQuery = useQuery({
    queryKey: ["deepen-status"],
    queryFn: api.deepenStatus,
    enabled: tab === "deepen",
    // 补深是十几小时的长任务：跑着时 15 秒刷一次进度，空闲不轮询。
    // 每次查询要扫一遍日线表（约 2 秒），5 秒轮询会让数据库一直忙。
    refetchInterval: (q) => (q.state.data?.running === true ? 15000 : false),
    staleTime: 0,
  });
  const data = query.data;

  const createTrial = useMutation({
    mutationFn: api.createTrial,
    onSuccess: () => {
      toast.push({ tone: "success", message: "试验已登记。闸门只认 verdict=pass 的记录。" });
      void queryClient.invalidateQueries({ queryKey: ["research", "trials"] });
      void queryClient.invalidateQueries({ queryKey: ["sim", "accounts"] });
    },
    onError: (error: Error) => toast.push({ tone: "error", message: error.message }),
  });

  const watchlist = data?.watchlist;
  const groups: Array<{ label: string; codes: string[] }> = [
    { label: "股票", codes: watchlist?.stocks ?? [] },
    { label: "ETF", codes: watchlist?.etfs ?? [] },
    { label: "指数", codes: watchlist?.indices ?? [] },
    { label: "场外基金", codes: watchlist?.funds ?? [] },
  ];

  // ---- 目标权重：持仓目标 + 再平衡规则 + 策略与评分参数 ----
  const positions = data?.positions ?? [];
  const positionColumns: Column<SettingsPosition>[] = [
    { key: "code", header: "代码", cell: (row) => <span className="mono">{row.code}</span> },
    { key: "name", header: "名称", cell: (row) => row.name ?? "—" },
    {
      key: "asset_type",
      header: "类型",
      cell: (row) => (row.asset_type ? <AssetBadge type={row.asset_type} /> : "—"),
    },
    {
      key: "target_weight",
      header: "目标权重",
      numeric: true,
      cell: (row) => {
        const weight = num(row.target_weight);
        return weight == null ? <span className="text-3">未设</span> : <span className="tnum">{(weight * 100).toFixed(1)}%</span>;
      },
    },
  ];

  const targets = (data?.targets ?? {}) as Record<string, unknown>;
  const strategy = (data?.strategy ?? {}) as Record<string, unknown>;
  const scoring = (data?.scoring ?? {}) as Record<string, unknown>;

  // ---- 数据质量（懒加载：见 qualityQuery） ----
  const quality = (qualityQuery.data ?? {}) as Record<string, unknown>;
  const overview = (quality["行情概览"] ?? null) as Record<string, unknown> | null;
  const navQuality = (quality["基金净值"] ?? null) as Record<string, unknown> | null;
  const duplicates = Array.isArray(quality["重复记录"]) ? (quality["重复记录"] as unknown[]) : [];
  const abnormal = Array.isArray(quality["异常价格"]) ? (quality["异常价格"] as unknown[]) : [];
  const missingDays = Array.isArray(quality["缺失交易日"]) ? (quality["缺失交易日"] as Array<Record<string, unknown>>) : [];
  const healthy = quality["是否健康"];
  const missingColumns: Column<Record<string, unknown>>[] = [
    { key: "code", header: "代码", cell: (row) => <span className="mono">{str(row.code)}</span> },
    { key: "prev_date", header: "前一交易日", cell: (row) => fmtDate(str(row.prev_date) || null) },
    { key: "trade_date", header: "缺口后首日", cell: (row) => fmtDate(str(row.trade_date) || null) },
    { key: "missing_days", header: "缺失交易日", numeric: true, cell: (row) => <span className="tnum">{fmtNum(num(row.missing_days), 0)}</span> },
  ];

  // ---- 同步水位 ----
  const syncRows = (data?.sync_states ?? []) as Array<Record<string, unknown>>;
  const syncColumns: Column<Record<string, unknown>>[] = [
    { key: "code", header: "代码", cell: (row) => <span className="mono">{str(row.code)}</span> },
    { key: "data_type", header: "类型", cell: (row) => str(row.data_type) || "—" },
    { key: "adjust", header: "复权", cell: (row) => str(row.adjust) || "—" },
    { key: "last_date", header: "已同步至", cell: (row) => <span className="mono">{fmtDate(str(row.last_date) || null)}</span> },
    {
      key: "last_success_at",
      header: "最近成功",
      cell: (row) => (
        <span className="mono">{row.last_success_at ? fmtDateTime(str(row.last_success_at)) : "—"}</span>
      ),
    },
    {
      key: "retry_count",
      header: "重试",
      numeric: true,
      cell: (row) => {
        const retries = num(row.retry_count) ?? 0;
        // 重试次数是「警示」，不是股价下跌：不能用跌色 text-down 稀释红涨绿跌语义。
        return retries > 0
          ? <span className="tnum" style={{ color: "var(--warning-text)" }}>{retries}</span>
          : <span className="tnum">0</span>;
      },
    },
    {
      key: "last_error",
      header: "最近错误",
      cell: (row) => {
        const error = str(row.last_error);
        return error ? <span title={error}>{error.length > 60 ? `${error.slice(0, 60)}…` : error}</span> : "—";
      },
    },
  ];

  // ---- 补深任务（懒加载：见 deepenQuery） ----
  const deepen = (deepenQuery.data ?? {}) as Record<string, unknown>;
  const running = deepen.running === true;
  const percent = Math.max(0, Math.min(100, num(deepen.percent) ?? 0));

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">设置</h1>
          <p className="page-desc">管理预算和策略参数，查看自选池、数据源与任务配置。</p>
        </div>
        <div className="page-actions">
          <button
            type="button"
            className="btn secondary"
            onClick={() => {
              void query.refetch();
              // 当前 Tab 的懒加载数据一起刷新，避免"点了重新读取但数字没变"
              if (tab === "quality") void qualityQuery.refetch();
              if (tab === "deepen") void deepenQuery.refetch();
            }}
            disabled={query.isFetching || qualityQuery.isFetching || deepenQuery.isFetching}
          >
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={() => void query.refetch()} refreshing={query.isFetching} />

      <div className="settings-workspace card">
        <div className="card-head settings-navigation">
          <div className="tabs" role="tablist" aria-label="设置分区">
            {TABS.map((item) => (
              <button
                key={item.key}
                type="button"
                role="tab"
                aria-selected={tab === item.key}
                onClick={() => setTab(item.key)}
              >
                {item.label}
              </button>
            ))}
          </div>
        </div>
        <div className="card-body">
          <AsyncBlock isLoading={query.isLoading} isError={query.isError} error={query.error} isEmpty={false} skeletonRows={4} onRetry={() => void query.refetch()}>
            {tab === "params" && <EditableSettingsPanel />}
            {tab === "watchlist" && (
              <div className="grid-main">
                {groups.map((group) => (
                  <section key={group.label} className="card" style={{ boxShadow: "none" }}>
                    <div className="card-head">
                      <h3 className="card-title">{group.label}</h3>
                      <Badge tone="gray">{group.codes.length}</Badge>
                    </div>
                    <div className="card-body">
                      {group.codes.length === 0 ? (
                        <div className="hint-line">还没有{group.label}。</div>
                      ) : (
                        <div className="toolbar">
                          {group.codes.map((code) => (
                            <span key={code} className="badge gray xs mono">
                              {code}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  </section>
                ))}
              </div>
            )}

            {tab === "targets" && (
              <div className="stack" style={{ gap: 18 }}>
                <section>
                  <h3 className="card-title">持仓与目标权重</h3>
                  <div className="card-sub">目标权重存在配置文件里；「未设」表示程序不会主动往这个标的调仓</div>
                  <AsyncBlock isLoading={query.isLoading} isError={query.isError} error={query.error} isEmpty={positions.length === 0} skeletonRows={4} empty="还没有持仓。目标权重可先设，程序会在建议里提示如何建仓。">
                    <DataTable rows={positions} columns={positionColumns} rowKey={(row) => `${row.code}-${row.asset_type ?? ""}`} />
                  </AsyncBlock>
                </section>

                <section>
                  <h3 className="card-title">再平衡规则</h3>
                  <DefList
                    items={[
                      { label: "检查周期", value: numOrDash(targets.every_days, 0, " 个交易日") },
                      { label: "偏离触发阈值", value: pctOrDash(targets.drift_threshold) },
                      { label: "上次再平衡", value: targets.last_rebalance ? fmtDate(str(targets.last_rebalance)) : "从未" },
                      { label: "距今交易日", value: numOrDash(targets.trading_days_since, 0, " 天") },
                      { label: "实质性成交下限", value: moneyOrDash(targets.material_trade_floor) },
                      { label: "口径说明", value: str(targets.note) || "—" },
                    ]}
                  />
                </section>

                <section>
                  <h3 className="card-title">策略参数</h3>
                  <DefList
                    items={[
                      { label: "复权口径", value: ADJUST_LABEL[str(strategy.adjust)] ?? (str(strategy.adjust) || "—") },
                      {
                        label: "双均线",
                        value:
                          num(strategy.ma_fast) != null && num(strategy.ma_slow) != null
                            ? `MA${fmtNum(num(strategy.ma_fast), 0)} / MA${fmtNum(num(strategy.ma_slow), 0)}`
                            : "—",
                      },
                      { label: "单标的上限", value: pctOrDash(strategy.max_single_weight) },
                      { label: "回测初始资金", value: moneyOrDash(strategy.backtest_initial_cash) },
                      { label: "回测手续费率", value: pctOrDash(strategy.backtest_fee_rate, 2) },
                    ]}
                  />
                </section>

                <section>
                  <h3 className="card-title">市场温度评分</h3>
                  <DefList
                    items={[
                      { label: "趋势权重", value: pctOrDash(scoring.trend_weight) },
                      { label: "量能权重", value: pctOrDash(scoring.volume_weight) },
                      { label: "估值权重", value: pctOrDash(scoring.valuation_weight) },
                      { label: "资金权重", value: pctOrDash(scoring.capital_weight) },
                      { label: "情绪权重", value: pctOrDash(scoring.sentiment_weight) },
                      { label: "进攻阈值", value: numOrDash(scoring.attack_threshold, 0, " 以上") },
                      { label: "防守阈值", value: numOrDash(scoring.defend_threshold, 0, " 以下") },
                      { label: "进攻档股票上限", value: pctOrDash(scoring.attack_stock_cap) },
                      { label: "防守档股票上限", value: pctOrDash(scoring.defend_stock_cap) },
                      { label: "防守档债券下限", value: pctOrDash(scoring.defend_bond_floor) },
                    ]}
                  />
                </section>
              </div>
            )}

            {tab === "sources" && (
              <div className="stack" style={{ gap: 18 }}>
                <section>
                  <h3 className="card-title">数据源与限流</h3>
                  <div className="stack" style={{ gap: 10 }}>
                    <div className="row-between">
                      <span className="text-3" style={{ fontSize: 12 }}>优先级（前面的失败会自动降级）</span>
                      <span className="toolbar" style={{ justifyContent: "flex-end" }}>
                        {Array.isArray(data?.data_sources?.priority)
                          ? (data?.data_sources?.priority as string[]).map((source) => (
                              <span key={source} className="badge blue xs mono">
                                {source}
                              </span>
                            ))
                          : "—"}
                      </span>
                    </div>
                    <DefList
                      items={[
                        {
                          label: "请求最小间隔（秒）",
                          value: numOrDash(data?.data_sources?.request_interval_seconds, 1, " 秒（防封 IP）"),
                        },
                        { label: "最大重试", value: numOrDash(data?.data_sources?.max_retries, 0, " 次（指数退避 + 抖动）") },
                        { label: "单次超时", value: numOrDash(data?.data_sources?.timeout_seconds, 0, " 秒") },
                        { label: "长任务批大小", value: numOrDash(data?.data_sources?.batch_size, 0, " 行/事务") },
                      ]}
                    />
                  </div>
                </section>

                <section>
                  <h3 className="card-title">定时任务</h3>
                  <div className="card-sub">启动常驻调度：afc scheduler；只补一次：afc scheduler --once</div>
                  <AsyncBlock
                    isLoading={query.isLoading}
                    isError={query.isError}
                    error={query.error}
                    isEmpty={(data?.schedule ?? []).length === 0}
                    skeletonRows={4}
                    empty="还没有定时任务配置。"
                  >
                    <DataTable
                      rows={(data?.schedule ?? []) as Array<Record<string, unknown>>}
                      columns={[
                        { key: "task", header: "任务", cell: (row) => str(row["任务"]) || "—" },
                        { key: "time", header: "时间", cell: (row) => <span className="nowrap">{str(row["时间"]) || "—"}</span> },
                        { key: "desc", header: "说明", cell: (row) => <span className="text-3">{str(row["说明"]) || "—"}</span> },
                      ]}
                      rowKey={(row) => str(row["任务"])}
                    />
                  </AsyncBlock>
                </section>

                <section>
                  <h3 className="card-title">数据库</h3>
                  <DefList items={[{ label: "连接串（已脱敏）", value: <span className="mono">{data?.database?.dsn ?? "—"}</span> }]} />
                </section>
              </div>
            )}

            {tab === "quality" && (
              <div className="stack" style={{ gap: 14 }}>
                {qualityQuery.isLoading && (
                  <div className="hint-line">正在扫描最近 90 天数据（约 2 秒）…</div>
                )}
                {qualityQuery.isError && (
                  <div className="hint-line" style={{ color: "var(--danger)" }}>
                    数据质量读取失败：{qualityQuery.error.message}
                  </div>
                )}
                <div className="row-between">
                  <span className="text-3" style={{ fontSize: 12 }}>当前批次是否健康</span>
                  {healthy === true ? (
                    <Badge tone="green">健康</Badge>
                  ) : healthy === false ? (
                    <Badge tone="amber" title="有缺失或异常，详见下方">
                      不健康（有缺口）
                    </Badge>
                  ) : (
                    <Badge tone="gray">未知</Badge>
                  )}
                </div>
                <DefList
                  items={[
                    {
                      label: "近 90 天行情记录",
                      value: overview ? `${fmtNum(num(overview.total), 0)} 条` : "—",
                    },
                    { label: "窗口内覆盖标的", value: overview ? `${fmtNum(num(overview.codes), 0)} 个` : "—" },
                    {
                      label: "窗口内最新交易日",
                      value: overview ? fmtDate(str(overview.latest_trade_date) || null) : "—",
                    },
                    { label: "基金净值记录", value: navQuality ? `${fmtNum(num(navQuality.total), 0)} 条` : "—" },
                    { label: "异常净值", value: navQuality ? `${fmtNum(num(navQuality.bad_nav), 0)} 条` : "—" },
                    { label: "最新净值日", value: navQuality ? fmtDate(str(navQuality.latest_nav_date) || null) : "—" },
                    { label: "重复记录（抽样）", value: `${duplicates.length} 条` },
                    { label: "异常价格（抽样）", value: `${abnormal.length} 条` },
                    { label: "缺失交易日（抽样）", value: `${missingDays.length} 处` },
                  ]}
                />
                <div className="hint-line">
                  「窗口内」= 以全表最新交易日为锚点往前 90 天；<b>最新交易日取的是全表 max</b>，
                  会被少数 ETF / 指数拉高，整体水位请以顶部横幅为准（按多数标的的最新日期）。
                  重复 / 异常 / 缺失三项每项最多列 50 条，是<b>抽样</b>，不是全量计数。
                </div>

                {missingDays.length > 0 && (
                  <section>
                    <h3 className="card-title">缺失明细（前 5）</h3>
                    <DataTable rows={missingDays.slice(0, 5)} columns={missingColumns} rowKey={(row) => `${str(row.code)}-${str(row.trade_date)}`} />
                    <div className="hint-line" style={{ marginTop: 8 }}>
                      修复：<code>afc sync --codes &lt;代码&gt;</code>（自动补缺口）；仍缺则 <code>afc backfill --codes &lt;代码&gt;</code>
                    </div>
                  </section>
                )}

                <div className="hint-line">
                  这里只扫<b>最近 90 天</b>：全量体检（870 万行）要 39 秒，请在 CLI 运行 <code>afc quality</code>。
                </div>

                <section>
                  <h3 className="card-title">交易日历</h3>
                  <DefList
                    items={[
                      { label: "来源", value: data?.calendar?.source ?? "—" },
                      { label: "覆盖", value: `${fmtNum(num(data?.calendar?.count), 0)} 天` },
                      {
                        label: "区间",
                        value: `${fmtDate(data?.calendar?.min ?? null)} ~ ${fmtDate(data?.calendar?.max ?? null)}`,
                      },
                    ]}
                  />
                </section>
              </div>
            )}

            {tab === "sync" && (
              <div className="stack" style={{ gap: 10 }}>
                <UniverseRefreshCard />
                <div className="hint-line">每个「代码 × 数据类型 × 复权」组合一条水位记录；重试不为 0 说明这个源最近在失败。</div>
                <AsyncBlock isLoading={query.isLoading} isError={query.isError} error={query.error} isEmpty={syncRows.length === 0} skeletonRows={5} empty="还没有同步记录。运行 afc sync。">
                  <DataTable rows={syncRows} columns={syncColumns} rowKey={(row) => `${str(row.code)}-${str(row.data_type)}-${str(row.adjust)}`} />
                </AsyncBlock>
              </div>
            )}

            {tab === "deepen" && (
              <div className="stack" style={{ gap: 14 }}>
                {deepenQuery.isLoading && (
                  <div className="hint-line">正在统计补深进度（要扫一遍日线表，约 2 秒）…</div>
                )}
                {deepenQuery.isError && (
                  <div className="hint-line" style={{ color: "var(--danger)" }}>
                    补深进度读取失败：{deepenQuery.error.message}
                  </div>
                )}
                <div className="row-between">
                  <span className="text-3" style={{ fontSize: 12 }}>任务状态</span>
                  {running ? <Badge tone="green">运行中</Badge> : <Badge tone="gray">空闲</Badge>}
                </div>

                <div className="stack" style={{ gap: 6 }}>
                  <div className="row-between">
                    <span className="text-3" style={{ fontSize: 12 }}>进度</span>
                    <span className="tnum">{fmtNum(percent, 0)}%</span>
                  </div>
                  <div style={{ height: 8, borderRadius: 4, background: "var(--bg-subtle)", overflow: "hidden" }}>
                    <div
                      style={{
                        width: `${percent}%`,
                        height: "100%",
                        background: running ? "var(--brand-500)" : "var(--text-tertiary)",
                        transition: "width 240ms ease",
                      }}
                    />
                  </div>
                </div>

                <div className="mini-stats">
                  <div className="mini-stat">
                    <div className="k">股票总数</div>
                    <div className="v">{fmtNum(num(deepen.stocks_total), 0)}</div>
                  </div>
                  <div className="mini-stat">
                    <div className="k">待处理</div>
                    <div className="v">{fmtNum(num(deepen.pending), 0)}</div>
                  </div>
                  <div className="mini-stat">
                    <div className="k">K 线条数</div>
                    <div className="v">{fmtNum(num(deepen.bars_total), 0)}</div>
                  </div>
                  <div className="mini-stat">
                    <div className="k">库大小</div>
                    <div className="v">{str(deepen.db_size) || "—"}</div>
                  </div>
                  <div className="mini-stat">
                    <div className="k">最早数据</div>
                    <div className="v">{fmtDate(str(deepen.earliest_overall) || null)}</div>
                  </div>
                  <div className="mini-stat">
                    <div className="k">仅近期数据</div>
                    <div className="v">{fmtNum(num(deepen.stocks_recent_only), 0)} 只</div>
                  </div>
                </div>

                <DefList
                  items={[
                    { label: "开始时间", value: fmtDateTime(str(deepen.started_at) || null) },
                    { label: "最近进度", value: fmtDateTime(str(deepen.last_progress_at) || null) },
                    { label: "完成时间", value: fmtDateTime(str(deepen.finished_at) || null) },
                  ]}
                />

                {str(deepen.message) && (
                  <div className="banner info">
                    <span className="banner-text">{str(deepen.message)}</span>
                  </div>
                )}
                {str(deepen.error) && (
                  <div className="banner stale">
                    <span className="banner-text">{str(deepen.error)}</span>
                  </div>
                )}
                {deepen.stalled === true && (
                  <div className="banner warn">
                    <span className="banner-text">进度超过 10 分钟没有推进，可能卡在单只股票上。</span>
                  </div>
                )}

                <div className="hint-line">
                  补深是长任务（十几个小时）。进度存在数据库里，重启后看到的是真实进度而不是「未开始」。
                  本页只显示状态，没有启动 / 停止按钮：启动用命令行 <code>afc deepen</code>
                  （<code>--dry-run</code> 先预览待补只数、<code>--limit 500</code> 分批跑），停止在该终端按 Ctrl+C；
                  补深幂等、可断点续跑，已补的不会重做。「运行中 / 空闲」徽标只反映网页后台托管的线程，
                  命令行是独立进程——进度数字会照常推进，但徽标可能仍显示「空闲」。
                </div>
              </div>
            )}

            {tab === "research" && (
              <div className="stack" style={{ gap: 12 }}>
                <div className="hint-line">
                  研究台账是<b>事先写死</b>的假设与判定：闸门只读这里，没有 verdict=pass 的 news_event 记录，
                  D 账户就不会装配。事后改阈值等于自欺。
                </div>
                <AsyncBlock isLoading={trials.isLoading} isError={trials.isError} error={trials.error} isEmpty={false} skeletonRows={4}>
                  <ResearchTrialTable trials={trials.data ?? []} />
                </AsyncBlock>

                <div className="divider" />
                <form
                  className="form-grid"
                  onSubmit={(event) => {
                    event.preventDefault();
                    const form = event.currentTarget;
                    const formData = new FormData(form);
                    createTrial.mutate({
                      hypothesis: String(formData.get("hypothesis") ?? ""),
                      subject: String(formData.get("subject") ?? "news_event"),
                      verdict: String(formData.get("verdict") ?? "pending"),
                      notes: String(formData.get("notes") ?? "") || undefined,
                    });
                    form.reset();
                  }}
                >
                  <label className="field" style={{ gridColumn: "1 / -1" }}>
                    <span>假设</span>
                    <input className="input" name="hypothesis" required placeholder="例如：事件因子对 5 日后沪深 300 收益有正向预测力" />
                  </label>
                  <label className="field">
                    <span>对象</span>
                    <input className="input" name="subject" defaultValue="news_event" />
                  </label>
                  <label className="field">
                    <span>结论</span>
                    <select className="select" name="verdict" defaultValue="pending">
                      <option value="pending">pending</option>
                      <option value="pass">pass</option>
                      <option value="fail">fail</option>
                      <option value="inconclusive">inconclusive</option>
                    </select>
                  </label>
                  <label className="field" style={{ gridColumn: "1 / -1" }}>
                    <span>备注</span>
                    <input className="input" name="notes" placeholder="样本区间、数据来源、你自己的判断" />
                  </label>
                  <div style={{ gridColumn: "1 / -1" }}>
                    <button type="submit" className="btn secondary" disabled={createTrial.isPending}>
                      登记试验
                    </button>
                  </div>
                </form>
              </div>
            )}
          </AsyncBlock>
        </div>
      </div>

      <div className="hint-line" style={{ marginTop: 10 }}>
        配置文件：{data?.config_path ?? "—"}。本页不提供在线改配置——改错了会让整条流水线跑偏，
        请直接编辑配置文件或用 CLI。
      </div>
    </>
  );
}
