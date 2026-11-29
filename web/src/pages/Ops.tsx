import { DailyReadiness } from "../components/DailyReadiness";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { AsyncBlock } from "../components/AsyncBlock";
import { Badge } from "../components/Badge";
import { Modal } from "../components/Modal";
import { useToast } from "../components/Toast";
import { fmtDateTime } from "../lib/format";
import {
  ApiError,
  opsApi,
  request,
  type OperationSpec,
  type OpsDataStatus,
  type OpsHistoryEntry,
  type OpsStatus,
  type SchedulerStatus,
} from "../lib/api";

const RUN_STATUS: Record<string, { tone: "green" | "red" | "amber" | "gray"; text: string }> = {
  ok: { tone: "green", text: "成功" },
  failed: { tone: "red", text: "失败" },
  missed: { tone: "amber", text: "未执行" },
  stopped: { tone: "gray", text: "已停止" },
  unknown: { tone: "amber", text: "结果未知" },
};

const LEVEL_TONE = { ok: "green", warn: "amber", stale: "red" } as const;

function errText(error: unknown): string {
  return error instanceof ApiError ? error.message : error instanceof Error ? error.message : "请求失败";
}

function duration(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)} 秒`;
  const minutes = Math.floor(seconds / 60);
  const rest = Math.round(seconds % 60);
  return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分钟`;
}

function LastRun({ entry }: { entry: OpsHistoryEntry | null }) {
  if (!entry) return <span className="ops-muted">还没有执行记录</span>;
  const tone = RUN_STATUS[entry.status] ?? RUN_STATUS.unknown;
  return (
    <span className="ops-last">
      <Badge tone={tone.tone}>{tone.text}</Badge>
      <span className="ops-muted">
        {fmtDateTime(entry.finished_at)} · 用时 {duration(entry.seconds)}
      </span>
      {entry.summary ? <span className="ops-result">{entry.summary}</span> : null}
      {entry.error ? <span className="ops-error">{entry.error}</span> : null}
    </span>
  );
}

/** 进度条：有 done/total 就画真实比例，没有就画不确定态（不编百分比）。 */
function ProgressBar({ current }: { current: NonNullable<OpsStatus["current"]> }) {
  const ratio = current.progress;
  return (
    <div className={`ops-bar ${ratio == null ? "indeterminate" : ""}`} role="progressbar" aria-valuenow={ratio == null ? undefined : Math.round(ratio * 100)}>
      <span style={ratio == null ? undefined : { width: `${Math.max(2, ratio * 100)}%` }} />
    </div>
  );
}

function SchedulerCard({
  status,
  busy,
  onStart,
  onStop,
}: {
  status: SchedulerStatus;
  busy: boolean;
  onStart: () => void;
  onStop: () => void;
}) {
  const last = status.last_run;
  return (
    <section className="card">
      <div className="card-head">
        <div>
          <div className="card-title">自动调度</div>
          <div className="card-sub">
            调度器跑在 Web 进程里：关掉服务或结束进程，它就会停止，数据不再自动更新。
          </div>
        </div>
        <Badge tone={status.running ? "green" : "red"}>{status.running ? "运行中" : "已停止"}</Badge>
      </div>

      {!status.running ? (
        <div className="ops-alert danger">
          <strong>调度器已停止。</strong>
          行情、模拟仓、纸面台账和交易计划都不会再自动执行，数据会随着交易日推移越来越旧。
          {status.configured_enabled
            ? " 配置里是启用的，但当前进程没有在跑（可能是刚启动的 Web 还没有拉起，或被人为停掉）。"
            : " 配置里也没有启用自动调度。"}
        </div>
      ) : (
        <div className="ops-alert ok">
          正在按配置执行，下次任务见下表。启动时间：{fmtDateTime(status.started_at)}
          {status.source === "page" ? "（由页面手动启动）" : "（随 Web 启动）"}。
        </div>
      )}

      <div className="ops-actions">
        <button type="button" className="btn primary sm" disabled={status.running || busy} onClick={onStart}>
          启动调度器
        </button>
        <button type="button" className="btn secondary sm" disabled={!status.running || busy} onClick={onStop}>
          停止调度器
        </button>
        {last ? (
          <span className="ops-muted">
            最近一次：{fmtDateTime(last.started_at ?? last.scheduled_at)} · {last.job_id} ·{" "}
            {(RUN_STATUS[last.status] ?? RUN_STATUS.unknown).text}
            {last.error ? `（${last.error}）` : ""}
          </span>
        ) : (
          <span className="ops-muted">本进程还没有可展示的执行记录。</span>
        )}
      </div>

      {status.jobs.length > 0 ? (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>任务</th>
                <th>下次执行</th>
              </tr>
            </thead>
            <tbody>
              {status.jobs.slice(0, 8).map((job) => (
                <tr key={job.id}>
                  <td>{job.name || job.id}</td>
                  <td>{job.next_run ? fmtDateTime(job.next_run) : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {status.recent.length > 0 ? (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>计划时间</th>
                <th>任务</th>
                <th>结果</th>
                <th>是否按时</th>
              </tr>
            </thead>
            <tbody>
              {status.recent.slice(0, 6).map((run, index) => {
                const tone = RUN_STATUS[run.status] ?? RUN_STATUS.unknown;
                const late = run.late_seconds;
                return (
                  <tr key={`${run.job_id}-${run.scheduled_at}-${index}`}>
                    <td>{run.scheduled_at ? fmtDateTime(run.scheduled_at) : "—"}</td>
                    <td>{run.job_id}</td>
                    <td>
                      <Badge tone={tone.tone}>{tone.text}</Badge>
                      {run.error ? <div className="ops-error">{run.error}</div> : null}
                    </td>
                    <td className="ops-muted">
                      {run.status === "missed"
                        ? "到点未执行"
                        : late == null
                          ? "—"
                          : late > 60
                            ? `迟到 ${duration(late)}`
                            : "按时"}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : null}
    </section>
  );
}

export function Ops() {
  const toast = useToast();
  const [catalog, setCatalog] = useState<OperationSpec[]>([]);
  const [status, setStatus] = useState<OpsStatus | null>(null);
  const [data, setData] = useState<OpsDataStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [confirmOp, setConfirmOp] = useState<OperationSpec | null>(null);
  const [submitting, setSubmitting] = useState("");
  const [schedulerBusy, setSchedulerBusy] = useState(false);
  const wasRunning = useRef(false);
  const attempts = useQuery({
    queryKey: ["ops-attempts"],
    queryFn: async () => (await request<{ id: number; operation: string; status: string; reason: string | null;
      account_alias: string | null; first_day: string | null; last_day: string | null; started_at: string;
    }[]>("/api/ops/attempts")).data,
    refetchInterval: 15_000,
  });

  const loadOverview = useCallback(async () => {
    try {
      const [cat, snapshot, fresh] = await Promise.all([
        opsApi.catalog(),
        opsApi.status(),
        opsApi.dataStatus(),
      ]);
      setCatalog(cat.operations);
      setStatus(snapshot);
      setData(fresh);
      setError(null);
    } catch (exc) {
      setError(exc);
    } finally {
      setLoading(false);
    }
  }, []);

  const refreshStatus = useCallback(async () => {
    try {
      setStatus(await opsApi.status());
    } catch {
      /* 轮询失败不打断页面，保留上一次状态 */
    }
  }, []);

  useEffect(() => {
    void loadOverview();
  }, [loadOverview]);

  useEffect(() => {
    const timer = window.setInterval(() => void refreshStatus(), 2500);
    return () => window.clearInterval(timer);
  }, [refreshStatus]);

  // 任务刚跑完：刷新目录（带上次结果）与数据新鲜度
  useEffect(() => {
    const now = Boolean(status?.running);
    if (wasRunning.current && !now) {
      void loadOverview();
    }
    wasRunning.current = now;
  }, [status?.running, loadOverview]);

  const otherBusy = Boolean(status?.other && !status.running);
  const current = status?.current ?? null;
  const runnable = !current && !otherBusy;

  const start = useCallback(
    async (op: OperationSpec, confirmed: boolean) => {
      setSubmitting(op.id);
      try {
        const result = await opsApi.run(op.id, confirmed);
        setStatus(result.state);
        toast.push({ tone: "success", message: result.message });
        setConfirmOp(null);
      } catch (exc) {
        toast.push({ tone: "error", message: errText(exc) });
      } finally {
        setSubmitting("");
      }
    },
    [toast],
  );

  const requestRun = useCallback(
    (op: OperationSpec) => {
      if (op.danger) {
        setConfirmOp(op);
        return;
      }
      void start(op, false);
    },
    [start],
  );

  const stopCurrent = useCallback(async () => {
    try {
      const result = await opsApi.stop();
      toast.push({ tone: "info", message: result.message });
      await refreshStatus();
    } catch (exc) {
      toast.push({ tone: "error", message: errText(exc) });
    }
  }, [refreshStatus, toast]);

  const schedulerAction = useCallback(
    async (action: "start" | "stop") => {
      setSchedulerBusy(true);
      try {
        const result = action === "start" ? await opsApi.startScheduler() : await opsApi.stopScheduler();
        toast.push({ tone: "success", message: result.message });
        await refreshStatus();
      } catch (exc) {
        toast.push({ tone: "error", message: errText(exc) });
      } finally {
        setSchedulerBusy(false);
      }
    },
    [refreshStatus, toast],
  );

  const staleRows = useMemo(() => (data?.rows ?? []).filter((row) => row.level !== "ok"), [data?.rows]);

  return (
    <>
      <div className="page-head">
      <div>
        <h1 className="page-title">运维</h1>
        <p className="page-desc">
          查看行情同步、调度器、维护任务和恢复记录。
        </p>
      </div>
      {data ? (
        <Badge tone={staleRows.length ? "amber" : "green"}>
          {staleRows.length ? `${staleRows.length} 项数据落后` : "数据已是最新"}
        </Badge>
      ) : null}
    </div>

    <DailyReadiness operations />

    <div className="stack maintenance-stack">
      <AsyncBlock
        isLoading={loading}
        isError={Boolean(error)}
        error={error}
        onRetry={() => {
          setLoading(true);
          void loadOverview();
        }}
        skeletonHeight={260}
      >
        {current ? (
          <section className="card ops-running" aria-live="polite">
            <div className="card-head">
              <div>
                <div className="card-title">正在执行：{current.title}</div>
                <div className="card-sub">{current.message}</div>
              </div>
              <Badge tone="blue">已用 {duration(current.elapsed_seconds)}</Badge>
            </div>
            <ProgressBar current={current} />
            <div className="ops-actions">
              <span className="ops-muted">
                {current.done != null && current.total
                  ? `已完成 ${current.done} / ${current.total}`
                  : "该操作没有逐条进度，只能看阶段与耗时"}
                {current.can_stop ? " · 可以中途停止" : " · 不支持中途停止"}
              </span>
              {current.can_stop ? (
                <button type="button" className="btn secondary sm" onClick={() => void stopCurrent()}>
                  停止当前任务
                </button>
              ) : null}
            </div>
          </section>
        ) : null}

        {otherBusy && status?.other ? (
          <div className="ops-alert warn">
            <strong>{status.other.label}正在执行</strong>（已 {duration(status.other.elapsed_seconds)}）：
            {status.other.message}。等它结束后这里的按钮才会恢复可用。
          </div>
        ) : null}

        <section className="card">
          <div className="card-head">
            <div>
              <div className="card-title">数据新鲜度</div>
              <div className="card-sub">
                以「应当已经有的最新交易日」为基准。落后天数为 0 才算当天数据齐了
                {data?.expected_trade_date ? `；当前基准是 ${data.expected_trade_date}` : ""}。
              </div>
            </div>
            <button type="button" className="btn ghost sm" onClick={() => void loadOverview()}>
              刷新
            </button>
          </div>
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>数据</th>
                  <th>最新日期</th>
                  <th>落后</th>
                  <th>覆盖</th>
                </tr>
              </thead>
              <tbody>
                {(data?.rows ?? []).map((row) => (
                  <tr key={row.key}>
                    <td>
                      {row.label}
                      <div className="ops-muted">{row.table}</div>
                    </td>
                    <td>{row.latest ?? "无数据"}</td>
                    <td>
                      <Badge tone={LEVEL_TONE[row.level]}>
                        {row.lag === 0 ? "最新" : `${row.lag} 个交易日`}
                      </Badge>
                    </td>
                    <td className="ops-muted">{row.detail}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>

        {status?.scheduler ? (
          <SchedulerCard
            status={status.scheduler}
            busy={schedulerBusy}
            onStart={() => void schedulerAction("start")}
            onStop={() => void schedulerAction("stop")}
          />
        ) : null}

        <section className="card">
          <div className="card-head">
            <div>
              <div className="card-title">维护操作</div>
              <div className="card-sub">
                同一时刻只允许一个长任务。灰色按钮表示现在有其他任务在跑，鼠标悬停可看原因。
              </div>
            </div>
          </div>
          <div className="ops-grid">
            {catalog.map((op) => {
              const isThis = current?.op_id === op.id;
              const disabled = submitting === op.id || isThis || (!runnable && !isThis);
              const tip = isThis
                ? "这个操作正在执行"
                : !runnable
                  ? current
                    ? `「${current.title}」正在执行，等它结束`
                    : status?.other?.message
                  : undefined;
              return (
                <article className={`ops-op ${op.danger ? "danger" : ""}`} key={op.id}>
                  <header>
                    <h3>{op.title}</h3>
                    <span className="ops-tags">
                      {op.danger ? <Badge tone="red">耗时 / 影响大</Badge> : <Badge tone="green">日常</Badge>}
                      <Badge tone="gray">{op.can_stop ? "可中途停止" : "不可中途停止"}</Badge>
                    </span>
                  </header>
                  <p className="ops-summary">{op.summary}</p>
                  <dl className="ops-meta">
                    <div>
                      <dt>影响数据</dt>
                      <dd>{op.affects}</dd>
                    </div>
                    <div>
                      <dt>预计耗时</dt>
                      <dd>{op.eta}</dd>
                    </div>
                    <div>
                      <dt>前置条件</dt>
                      <dd>{op.prerequisites}</dd>
                    </div>
                    <div>
                      <dt>上次执行</dt>
                      <dd>
                        <LastRun entry={op.last_run} />
                      </dd>
                    </div>
                  </dl>
                  <footer>
                    <button
                      type="button"
                      className={`btn sm ${op.danger ? "danger" : "primary"}`}
                      disabled={disabled}
                      title={tip}
                      onClick={() => requestRun(op)}
                    >
                      {isThis ? "执行中…" : op.action_label}
                    </button>
                  </footer>
                </article>
              );
            })}
          </div>
        </section>

        <section className="card">
          <div className="card-head">
            <div>
              <div className="card-title">最近执行记录</div>
              <div className="card-sub">每个操作保留最近一次结果；刷新页面或重启 Web 后仍能看到。</div>
            </div>
          </div>
          {(status?.history ?? []).length === 0 ? (
            <p className="ops-muted">还没有执行过运维操作。</p>
          ) : (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>结束时间</th>
                    <th>操作</th>
                    <th>结果</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>
                  {(status?.history ?? []).slice(0, 10).map((entry, index) => {
                    const tone = RUN_STATUS[entry.status] ?? RUN_STATUS.unknown;
                    return (
                      <tr key={`${entry.op_id}-${entry.finished_at}-${index}`}>
                        <td>{fmtDateTime(entry.finished_at)}</td>
                        <td>{entry.title}</td>
                        <td>
                          <Badge tone={tone.tone}>{tone.text}</Badge>
                          <div className="ops-muted">用时 {duration(entry.seconds)}</div>
                        </td>
                        <td>
                          {entry.summary || "—"}
                          {entry.error ? <div className="ops-error">{entry.error}</div> : null}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <section className="card">
          <h2 className="card-title">行情、流水与计划尝试记录</h2>
          {attempts.isError && <p className="ops-error">{errText(attempts.error)}</p>}
          {attempts.data?.length === 0 && <p className="ops-muted">暂无记录。</p>}
          {!!attempts.data?.length && <div className="table-wrap"><table className="table">
            <thead><tr><th>开始时间</th><th>操作</th><th>日期</th><th>结果</th></tr></thead>
            <tbody>{attempts.data.slice(0, 10).map((a) => <tr key={a.id}>
              <td>{fmtDateTime(a.started_at)}</td>
              <td>{({ market_sync: "行情同步", ledger_import: "流水导入", etf_plan_preview: "计划预览",
                etf_plan_publish: "计划归档" })[a.operation] ?? a.operation}{a.account_alias && ` · ${a.account_alias}`}</td>
              <td>{a.first_day ?? "待确认"}{a.last_day && a.last_day !== a.first_day && ` 至 ${a.last_day}`}</td>
              <td>{({ started: "未记录结果", done: "完成", failed: "失败", stopped: "已停止" })[a.status] ?? a.status}
                {a.reason && <div>{a.reason}</div>}</td>
            </tr>)}</tbody>
          </table></div>}
        </section>
        <p className="ops-footnote">
          数据基准 {data?.as_of ?? "—"} · 状态更新 {fmtDateTime(status?.server_time)} · 进度每 2.5 秒自动刷新
        </p>
      </AsyncBlock>
    </div>

      <Modal
        open={Boolean(confirmOp)}
        title={`确认执行：${confirmOp?.title ?? ""}`}
        onClose={() => setConfirmOp(null)}
        footer={
          <>
            <button type="button" className="btn ghost sm" onClick={() => setConfirmOp(null)}>
              取消
            </button>
            <button
              type="button"
              className="btn danger sm"
              disabled={Boolean(submitting)}
              onClick={() => confirmOp && void start(confirmOp, true)}
            >
              确认执行
            </button>
          </>
        }
      >
        {confirmOp ? (
          <div className="ops-confirm">
            <p>{confirmOp.summary}</p>
            <ul>
              <li>
                <strong>会影响：</strong>
                {confirmOp.affects}
              </li>
              <li>
                <strong>预计耗时：</strong>
                {confirmOp.eta}
              </li>
              <li>
                <strong>中途停止：</strong>
                {confirmOp.can_stop ? "可以，当前这一只处理完就停" : "不可以，通常几分钟内结束"}
              </li>
              <li>
                <strong>前置条件：</strong>
                {confirmOp.prerequisites}
              </li>
            </ul>
            <p className="ops-warn-text">
              运行期间不能再启动其他长任务；关掉后端服务会中止任务，需要重新执行。
            </p>
          </div>
        ) : null}
      </Modal>
    </>
  );
}
