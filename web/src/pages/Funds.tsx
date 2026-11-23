import type { ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
import { useFreshness } from "../hooks/useFreshness";
import { FreshnessBanner } from "../components/FreshnessBanner";
import { AsyncBlock, InlineError } from "../components/AsyncBlock";
import { DataTable, type Column } from "../components/DataTable";
import { statusLabel } from "../lib/executability";
import type { FundProfile } from "../types/evidence";
import type { FundScreeningRow, FundSummaryRow, RankWindow } from "../types/pages";
import { fmtMoney, fmtNum, fmtDate, rankScopeLabel } from "../lib/format";

const STATUS_TONE: Record<string, "gray" | "amber" | "red" | "outline"> = {
  open: "gray",
  limited: "amber",
  suspended: "red",
  unknown: "outline",
};

const MIN_SAMPLE_DAYS = 60;

/** 同类排名：rank_1y（第几名）与 rank_total_1y（共几只）必须成对，缺任一显示「—」。 */
function rankPair(row: FundScreeningRow): string {
  if (typeof row.rank_1y !== "number" || typeof row.rank_total_1y !== "number") return "—";
  return `第 ${fmtNum(row.rank_1y, 0)} / 共 ${fmtNum(row.rank_total_1y, 0)}`;
}

/** 4433 法则口径（与后端 WINDOWS_4433 同源）：四关阈值固定，全过才算「通过」。 */
const LAW_4433 =
  "4433 法则（同类排名口径）：近 1 年前 40% + 近 2 年前 33% + 近 3 年前 33% + 近 6 个月前 33%，四关全过才算「通过」；缺排名 / 样本不足的窗口记「未判定」，不当作「未通过」。";

const WINDOW_STATUS_LABEL: Record<string, string> = {
  pass: "达标",
  fail: "未达标",
  missing: "缺失",
  small_sample: "样本不足",
};

/** 徽章 hover 提示：逐窗口（第几 / 共几 / 前百分之几 / 达标与否）+ 口径 + 截至日。 */
function windowsTooltip(row: FundScreeningRow): string {
  const scope = rankScopeLabel(row.rank_scope);
  const asOf = row.rank_as_of ? `排名截至 ${fmtDate(row.rank_as_of)}` : "排名截至 —";
  const windows = row.rank_windows ?? [];
  if (windows.length === 0) {
    return `${LAW_4433}\n当前口径「${scope}」无逐窗口明细；${asOf}。`;
  }
  const lines = windows.map((w) => {
    const rank = w.rank != null && w.total != null ? `第 ${fmtNum(w.rank, 0)} / 共 ${fmtNum(w.total, 0)}` : "无排名";
    const pctile = w.percentile != null ? `（前 ${fmtNum(w.percentile * 100, 1)}%）` : "";
    return `· ${w.label}：阈值前 ${fmtNum(w.threshold * 100, 0)}% → ${rank}${pctile} ${WINDOW_STATUS_LABEL[w.status] ?? w.status}`;
  });
  return `${LAW_4433}\n口径「${scope}」 · ${asOf}\n${lines.join("\n")}`;
}

/** 逐窗口明细（可见版，放进「查看筛选依据」折叠区）：四关阈值 + 排名 + 达标与否。 */
function WindowList({ windows }: { windows: RankWindow[] }) {
  return (
    <div style={{ marginTop: 2 }}>
      · 4433 逐窗口（同类排名）：
      <ul style={{ margin: "2px 0 0", paddingLeft: 18 }}>
        {windows.map((w) => {
          const mark = w.status === "pass" ? "✓" : w.status === "fail" ? "✕" : "○";
          const rank = w.rank != null && w.total != null ? `第 ${fmtNum(w.rank, 0)} / 共 ${fmtNum(w.total, 0)}` : "无排名";
          const pctile = w.percentile != null ? ` · 前 ${fmtNum(w.percentile * 100, 1)}%` : "";
          return (
            <li key={w.label} className="tnum">
              <span aria-hidden="true">{mark}</span> {w.label}（阈值前 {fmtNum(w.threshold * 100, 0)}%）：{rank}{pctile} · {WINDOW_STATUS_LABEL[w.status] ?? w.status}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

export function Funds() {
  const freshness = useFreshness();
  const query = useQuery({ queryKey: ["funds"], queryFn: api.fundsList, staleTime: 5 * 60_000 });
  // fundsList 已返回类型化行，不再强转 unknown[]：4433 字段可静态校验，去掉 as。
  const summaries: FundSummaryRow[] = query.data?.summaries ?? [];
  const screening: FundScreeningRow[] = query.data?.screening ?? [];

  const codes = summaries
    .map((row) => String(row.code ?? ""))
    .filter(Boolean)
    .slice(0, 50);

  const profiles = useQuery({
    queryKey: ["funds", "profiles", codes],
    queryFn: () => api.fundProfiles(codes),
    enabled: codes.length > 0,
    staleTime: 24 * 3600_000,
  });
  const profileByCode = new Map<string, FundProfile>(
    (profiles.data?.items ?? []).map((item) => [String(item.code), item]),
  );
  const missing = new Set(profiles.data?.missing ?? []);

  // 「重新读取」要同时刷新基金池与资料（可执行性 / 规模 / 类型）：旧版只 refetch
  // fundsList，profiles 缓存 24h，跑完 `afc fund refresh` 后点刷新看不到新资料。
  const refreshAll = () => {
    void query.refetch();
    if (codes.length > 0) void profiles.refetch();
  };
  const refreshing = query.isFetching || profiles.isFetching;

  /**
   * 资料行缺失时的诚实标注：查询失败 / 正在核查 / 从未核查，三者不可混为一谈。
   * 页面顶部另有 InlineError 报「查询失败」并给重试，不让整表伪装成「未核查」。
   */
  const profileAbsent = (): ReactNode => {
    if (profiles.isError) return <span className="text-3">查询失败</span>;
    if (profiles.isLoading) return <span className="text-3">核查中…</span>;
    return (
      <span className="badge dashed xs" title="没有资料行 = 从未核查（不等于「开放申购」）">
        未核查
      </span>
    );
  };

  const columns: Column<FundSummaryRow>[] = [
    { key: "code", header: "代码", width: 90, cell: (row) => <span className="mono">{String(row.code ?? "—")}</span> },
    { key: "name", header: "名称", cell: (row) => <span className="name-cell">{String(row.name ?? "—")}</span> },
    {
      key: "exec",
      header: "可执行性",
      width: 200,
      cell: (row) => {
        const code = String(row.code ?? "");
        const profile = profileByCode.get(code);
        if (!profile) return profileAbsent();
        const hasStale = (profile.rules ?? []).some((rule) => rule.rule === "stale_profile");
        return (
          <div>
            <span className={`badge ${STATUS_TONE[profile.purchase_status] ?? "outline"} xs`}>
              {statusLabel(profile.purchase_status, hasStale)}
            </span>
            <div className="exec-note">
              {profile.daily_limit_cny != null ? `日限 ${fmtMoney(profile.daily_limit_cny, 0)}` : "不限额"}
              {profile.lock_days ? ` · 持有 ${profile.lock_days} 天` : ""}
            </div>
          </div>
        );
      },
    },
    { key: "scale", header: "规模", numeric: true, width: 110, cell: (row) => {
      // /api/funds 的 fund_summary 不返回规模 / 类型；真相源是 /api/funds/profiles 的 FundProfile。
      const profile = profileByCode.get(String(row.code ?? ""));
      if (!profile) return profileAbsent();
      return <span className="tnum">{typeof profile.scale_cny === "number" ? fmtMoney(profile.scale_cny, 0) : "—"}</span>;
    } },
    { key: "nav", header: "单位净值", numeric: true, width: 100, cell: (row) => {
      const value = row.unit_nav ?? row.nav;
      return <span className="tnum">{typeof value === "number" ? value.toFixed(4) : "—"}</span>;
    } },
    { key: "type", header: "类型", width: 150, cell: (row) => {
      const profile = profileByCode.get(String(row.code ?? ""));
      if (!profile) return profileAbsent();
      return <span className="text-3">{profile.fund_type ?? "—"}</span>;
    } },
  ];

  const screeningColumns: Column<FundScreeningRow>[] = [
    { key: "code", header: "代码", width: 90, cell: (row) => <span className="mono">{String(row.code ?? "—")}</span> },
    { key: "name", header: "名称", cell: (row) => <span className="name-cell">{String(row.name ?? "—")}</span> },
    {
      key: "rank",
      header: <span title="池子多大 / 排第几：rank_1y（第几名）与 rank_total_1y（共几只）必须成对">同类排名（第 / 共）</span>,
      numeric: true,
      width: 132,
      cell: (row) => <span className="tnum">{rankPair(row)}</span>,
    },
    {
      key: "rank_scope",
      header: "排名口径",
      width: 104,
      // 后端英文口径一律中文化；unknown 不能说成「池内」。
      cell: (row) => <span className="text-3">{rankScopeLabel(row.rank_scope)}</span>,
    },
    {
      key: "rank_as_of",
      header: "排名截至",
      width: 96,
      cell: (row) => <span className="tnum text-3">{fmtDate(row.rank_as_of)}</span>,
    },
    {
      key: "days",
      header: <span title="净值样本天数，少于 60 天标「样本不足」">样本天数</span>,
      numeric: true,
      width: 104,
      cell: (row) => {
        const days = typeof row.days === "number" ? row.days : null;
        if (days == null) return <span className="text-3">—</span>;
        if (days < MIN_SAMPLE_DAYS) return <span className="badge amber xs">样本不足 {fmtNum(days, 0)} 天</span>;
        return <span className="tnum">{fmtNum(days, 0)} 天 · 够</span>;
      },
    },
    {
      key: "pass_4433",
      header: <span title={`${LAW_4433} null 或口径 unknown / expired 一律「未做判定」，不是「未通过」。`}>4433 判定</span>,
      width: 92,
      cell: (row) => {
        const scope = row.rank_scope;
        const pass = row.pass_4433;
        const tip = windowsTooltip(row);
        // 没判定就是没判定，绝不能把数据缺口说成「未通过」。
        if (pass == null || scope === "unknown" || scope === "expired") {
          return <span className="badge amber xs" title={tip}>未做判定</span>;
        }
        return pass
          ? <span className="badge green xs" title={tip}>通过</span>
          : <span className="badge gray xs" title={tip}>未通过</span>;
      },
    },
    {
      key: "score",
      header: "评分",
      numeric: true,
      width: 76,
      cell: (row) => (typeof row.score === "number" ? <span className="tnum">{fmtNum(row.score, 1)}</span> : "—"),
    },
    {
      key: "passed_quality",
      header: "质量门槛",
      width: 88,
      cell: (row) =>
        row.passed_quality
          ? <span className="badge green xs">通过</span>
          : <span className="badge gray xs">未通过</span>,
    },
  ];

  // 数组 / 嵌套字段不塞进表格列：有内容才展开 details（依据 / 拒绝原因 / 评分分解）。
  const hasDetails = screening.some(
    (row) =>
      (Array.isArray(row.reasons) && row.reasons.length > 0) ||
      (Array.isArray(row.reject_reasons) && row.reject_reasons.length > 0) ||
      (Array.isArray(row.rank_windows) && row.rank_windows.length > 0) ||
      (row.score_detail != null && Object.keys(row.score_detail).length > 0),
  );

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">基金池</h1>
          <p className="page-desc">自选基金池、4433 筛选与可执行性 · 可执行性只判断「能不能买」，不参与排序</p>
        </div>
        <div className="page-actions">
          <button type="button" className="btn secondary" onClick={refreshAll} disabled={refreshing}>
            {refreshing ? <span className="spinner" aria-hidden="true" /> : null}
            重新读取
          </button>
        </div>
      </div>

      <FreshnessBanner freshness={freshness.data} onRefresh={refreshAll} refreshing={refreshing} />

      <section className="card">
        <div className="card-head">
          <div>
            <h2 className="card-title">基金池</h2>
            <div className="card-sub">
              共 {summaries.length} 只 ·{" "}
              {profiles.isError
                ? "基金资料查询失败，可执行性 / 规模 / 类型暂不可用（见下方提示）"
                : profiles.isLoading
                  ? "基金资料核查中…"
                  : missing.size > 0
                    ? `${missing.size} 只从未核查（显示「未核查」而非「开放申购」）`
                    : "资料已核查"}
            </div>
          </div>
        </div>
        <div className="card-body">
          {/* 二级查询失败单独报：不吞错，也不把「查询失败」说成「从未核查」。 */}
          {profiles.isError && (
            <InlineError error={profiles.error} onRetry={() => void profiles.refetch()} label="基金资料" />
          )}
          <AsyncBlock
            isLoading={query.isLoading}
            isError={query.isError}
            error={query.error}
            isEmpty={summaries.length === 0}
            empty="自选池里还没有场外基金。用命令行 afc add-fund 代码1 代码2 加入（写入 config.yaml 并登记），再 afc funds 拉取净值。"
            skeletonRows={6}
            onRetry={() => void query.refetch()}
          >
            <DataTable rows={summaries} columns={columns} rowKey={(row) => String(row.code ?? row.name ?? "")} hint="未标注＝未发现问题，不代表推荐；可执行性不参与排序打分" />
          </AsyncBlock>
        </div>
      </section>

      <section className="card">
        <div className="card-head">
          <div>
            <h2 className="card-title">4433 筛选</h2>
            <div className="card-sub">
              表格同时给出「池子多大（共 Y）/ 排第几（第 X / 共 Y）/ 样本是否够（少于 60 天标样本不足）」三标注；绝对质量门槛不满足的会写明拒绝原因
            </div>
          </div>
        </div>
        <div className="card-body">
          <AsyncBlock
            isLoading={query.isLoading}
            isError={query.isError}
            error={query.error}
            isEmpty={screening.length === 0}
            empty="本次没有通过筛选的基金。样本不足或质量门槛未达标时，宁可空着也不凑数。"
            skeletonRows={5}
            onRetry={() => void query.refetch()}
          >
            <DataTable
              rows={screening}
              columns={screeningColumns}
              rowKey={(row, index) => `${String(row.code ?? "")}-${index}`}
              hint="4433 判定：null 或口径 unknown / expired 显示「未做判定」，不是「未通过」；排名口径不同不可互换"
            />
            {hasDetails && (
              <details style={{ marginTop: 10 }}>
                <summary className="card-sub" style={{ cursor: "pointer" }}>
                  查看 4433 逐窗口 / 筛选依据 / 拒绝原因 / 评分分解（数组与嵌套字段不塞进表格列）
                </summary>
                <ul style={{ margin: "8px 0 0", paddingLeft: 18, fontSize: 12, lineHeight: 1.9 }}>
                  {screening.map((row, index) => {
                    const reasons = row.reasons ?? [];
                    const rejects = row.reject_reasons ?? [];
                    const windows = row.rank_windows ?? [];
                    const detailEntries = row.score_detail ? Object.entries(row.score_detail) : [];
                    if (reasons.length === 0 && rejects.length === 0 && windows.length === 0 && detailEntries.length === 0) return null;
                    return (
                      <li key={`${String(row.code ?? "")}-${index}`}>
                        <span className="mono">{String(row.code ?? "—")}</span> {String(row.name ?? "")}
                        {windows.length > 0 ? <WindowList windows={windows} /> : null}
                        {reasons.length > 0 ? <div>· 依据：{reasons.join("；")}</div> : null}
                        {rejects.length > 0 ? <div>· 拒绝：{rejects.join("；")}</div> : null}
                        {detailEntries.length > 0 ? (
                          <div>
                            · 评分分解：
                            {detailEntries.map(([key, value]) => (
                              <span key={key} className="tnum" style={{ marginRight: 10 }}>
                                {key} {fmtNum(value, 1)}
                              </span>
                            ))}
                          </div>
                        ) : null}
                      </li>
                    );
                  })}
                </ul>
              </details>
            )}
          </AsyncBlock>
        </div>
      </section>

      <div className="hint-line" style={{ marginTop: 10 }}>
        筛选结果不是推荐：它只说明「在同一口径下排在哪里」。申购状态来自 akshare 快照，需手动运行
        <code>afc fund refresh</code> 核查入库（非每日自动刷新）；资料超过 7 天会标「资料过期」并按提醒处理（不硬拦）。
      </div>
    </>
  );
}
