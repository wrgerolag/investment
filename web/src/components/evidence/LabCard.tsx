import { useMutation, useQuery } from "@tanstack/react-query";
import { api } from "../../lib/api";
import type { LabExperimentSummary } from "../../types/pages";
import { Badge, type BadgeTone } from "../Badge";
import { AsyncBlock, InlineError } from "../AsyncBlock";
import { DataTable, type Column } from "../DataTable";
import { fmtDate, fmtNum } from "../../lib/format";

const STATUS_TONE: Record<string, BadgeTone> = {
  draft: "gray",
  running: "amber",
  aborted: "red",
  done: "green",
};

const STATUS_TEXT: Record<string, string> = {
  draft: "草稿",
  running: "运行中",
  aborted: "已中止",
  done: "已完成",
};

function LabStatusBadge({ status }: { status: string }) {
  return <Badge tone={STATUS_TONE[status] ?? "gray"}>{STATUS_TEXT[status] ?? status}</Badge>;
}

/**
 * 策略实验（R8）：预注册 -> 建臂 -> 回放 -> 评估。
 *
 * 页面只做两件有副作用的事：运行（后台线程）与评估（同步计算）。
 * 运行状态每 2 秒轮询一次、且只在 running 时轮询——空闲时一次都不打后端。
 * 评估结果只展示汇总，不在这里宣布「策略有效」：三态判定与 DSR 由后端算。
 */
export function LabCard() {
  const experiments = useQuery({
    queryKey: ["sim", "lab", "experiments"],
    queryFn: () => api.labExperiments(20),
    staleTime: 30_000,
  });
  const status = useQuery({
    queryKey: ["sim", "lab", "status"],
    queryFn: api.labRunStatus,
    refetchInterval: (query) => (query.state.data?.running ? 2000 : false),
  });
  const run = useMutation({
    mutationFn: (experimentId: string) => api.startLabRun(experimentId),
    onSuccess: () => {
      void experiments.refetch();
      void status.refetch();
    },
  });
  const evaluate = useMutation({
    mutationFn: (experimentId: string) => api.evaluateLabExperiment(experimentId),
    onSuccess: () => {
      void experiments.refetch();
    },
  });

  const rows = experiments.data?.items ?? [];
  const running = status.data?.running === true;
  const runningId = status.data?.experiment_id ?? null;
  const lastResult = status.data?.result ?? null;
  const summary = evaluate.data?.summary ?? null;

  const columns: Column<LabExperimentSummary>[] = [
    {
      key: "name",
      header: "实验",
      width: 260,
      cell: (row) => (
        <span>
          <span className="name-cell">{row.name || row.experiment_id}</span>
          <div className="text-3" style={{ fontSize: 11 }}>
            {row.experiment_id}
          </div>
        </span>
      ),
    },
    {
      key: "window",
      header: "回放窗口",
      width: 200,
      cell: (row) => (
        <span className="text-3">
          {fmtDate(row.window_start)} ~ {fmtDate(row.window_end)}
          {row.sample_out ? " · 样本外" : ""}
        </span>
      ),
    },
    { key: "status", header: "状态", width: 90, cell: (row) => <LabStatusBadge status={row.status} /> },
    {
      key: "arms",
      header: "臂",
      width: 120,
      numeric: true,
      cell: (row) => (
        <span className="tnum">
          {row.arms_done}/{row.arms}
          {row.arms_failed > 0 ? `（失败 ${row.arms_failed}）` : ""}
        </span>
      ),
    },
    {
      key: "kpi",
      header: "KPI",
      width: 120,
      cell: (row) => <span className="text-3">{row.kpi || "—"}</span>,
    },
    {
      key: "created_at",
      header: "登记日",
      width: 100,
      cell: (row) => <span className="text-3">{fmtDate(row.created_at)}</span>,
    },
    {
      key: "actions",
      header: "操作",
      width: 180,
      cell: (row) => (
        <span style={{ display: "inline-flex", gap: 6 }}>
          <button
            type="button"
            className="btn secondary sm"
            disabled={running || run.isPending}
            onClick={(event) => {
              event.stopPropagation();
              run.mutate(row.experiment_id);
            }}
          >
            运行
          </button>
          <button
            type="button"
            className="btn ghost sm"
            disabled={evaluate.isPending}
            onClick={(event) => {
              event.stopPropagation();
              evaluate.mutate(row.experiment_id);
            }}
          >
            评估
          </button>
        </span>
      ),
    },
  ];

  return (
    <section className="card" style={{ marginTop: 12 }}>
      <div className="card-head">
        <div>
          <h2 className="card-title">策略实验 · 预注册</h2>
          <div className="card-sub">
            先登记假设与判据，再建臂回放；评估按三态判定与 DSR，跑过一轮不等于有效。
            {running ? " 后台运行中，状态每 2 秒刷新。" : ""}
          </div>
        </div>
        <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
          {running && <Badge tone="amber">运行中 · {runningId}</Badge>}
          <button
            type="button"
            className="btn secondary"
            onClick={() => void experiments.refetch()}
            disabled={experiments.isFetching}
          >
            重新读取
          </button>
        </div>
      </div>
      <div className="card-body">
        {status.data?.error && (
          <div style={{ marginBottom: 8 }}>
            <InlineError error={new Error(status.data.error)} label="上次运行" />
          </div>
        )}
        {!running && lastResult && (
          <div className="text-3" style={{ marginBottom: 8 }}>
            上次运行：{lastResult.experiment_id} 跑了 {lastResult.n_ran} 个臂、跳过{" "}
            {lastResult.n_skipped} 个
            {lastResult.n_failed > 0 ? `、失败 ${lastResult.n_failed} 个` : ""}，状态{" "}
            {lastResult.status}，用时 {fmtNum(lastResult.elapsed_seconds, 1)} 秒
            {lastResult.stopped_by ? `（触发预算：${lastResult.stopped_by}）` : ""}。
          </div>
        )}
        {run.isError && (
          <div style={{ marginBottom: 8 }}>
            <InlineError error={run.error} label="启动实验" />
          </div>
        )}
        {evaluate.isError && (
          <div style={{ marginBottom: 8 }}>
            <InlineError error={evaluate.error} label="评估实验" />
          </div>
        )}
        {summary && (
          <div className="text-3" style={{ marginBottom: 8 }}>
            评估完成：{summary.n_evaluated}/{summary.n_arms} 个臂有指标
            {summary.mean_total_return != null
              ? `，平均总收益 ${fmtNum(summary.mean_total_return * 100, 2)}%`
              : ""}
            {summary.mean_excess_return != null
              ? `，平均超额 ${fmtNum(summary.mean_excess_return * 100, 2)}%`
              : ""}
            {summary.mean_dsr != null
              ? `，平均 DSR ${fmtNum(summary.mean_dsr, 3)}（准入线 ${fmtNum(summary.dsr_threshold, 2)}）`
              : ""}
            。
            {Object.entries(summary.verdicts ?? {})
              .map(([verdict, count]) => `${verdict} ${count}`)
              .join("；")}
          </div>
        )}
        <AsyncBlock
          isLoading={experiments.isLoading}
          isError={experiments.isError}
          error={experiments.error}
          isEmpty={rows.length === 0}
          empty="还没有登记实验。用 python -m app.cli sim-lab new 预注册、sim-lab arm 建臂——CLI 是唯一登记入口，页面只负责运行与评估。"
          skeletonRows={3}
          onRetry={() => void experiments.refetch()}
        >
          <DataTable
            rows={rows}
            columns={columns}
            rowKey={(row) => row.experiment_id}
            hint="运行在后台线程里跑回测；已完成的臂会跳过，所以反复点「运行」不会让流水翻倍。"
          />
        </AsyncBlock>
      </div>
    </section>
  );
}
