/**
 * 操作台（/console）：把后端 GET /api/actions 给出的手动动作渲染成按钮 + 参数表单。
 *
 * 契约（app/web/api_actions.py）：
 * 1. 目录由后端给出，前端只按 kind 渲染 —— 新增动作不需要改这个页面；
 * 2. 所有动作共用一个单线程执行器：同一时刻只能跑一个，重复发起返回 409 action_busy；
 * 3. 发起一律 202 + 轮询 /api/actions/status（running 时 1.5 秒一次，done/error 停），
 *    后端只保留最近一次的状态与结果，所以结果显示在 key 匹配的那张卡下方。
 */

import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AsyncBlock, InlineError } from "../components/AsyncBlock";
import { Badge, type BadgeTone } from "../components/Badge";
import { useToast } from "../components/Toast";
import { ApiError } from "../lib/api";
import { actionsApi } from "../lib/apiActions";
import { fmtDateTime } from "../lib/format";
import type { ActionInfo, ActionParamSpec, ActionStatus } from "../types/actions";

const CATALOG_KEY = ["actions", "catalog"] as const;
const STATUS_KEY = ["actions", "status"] as const;
/** running 时的轮询间隔；任务跑完立刻停（refetchInterval 返回 false）。 */
const POLL_MS = 1500;

const GROUP_DESC: Record<string, string> = {
  数据: "补行情、查缺口、刷新收益快照 —— 后面所有页面都吃这里的输出。",
  "ETF 条件单": "按最新收盘算目标组合与买卖价；每日报告是纯文本，原样展示。",
  模拟仓: "推进各策略账户的决策与结算，口径与真仓保持一致。",
  回测: "导出报告、DSR 准入、PBO 过拟合与模拟引擎对账。",
};

const STATE_BADGE: Record<ActionStatus["state"], { tone: BadgeTone; text: string }> = {
  idle: { tone: "gray", text: "空闲" },
  running: { tone: "blue", text: "运行中" },
  done: { tone: "green", text: "已完成" },
  error: { tone: "red", text: "失败" },
};

/** 表单值统一按字符串/布尔存，提交时再按 kind 归一成后端要的类型。 */
type FormValue = string | boolean;
type FormState = Record<string, Record<string, FormValue | undefined>>;

function initialValue(spec: ActionParamSpec): FormValue {
  if (spec.kind === "bool") return Boolean(spec.default);
  return spec.default == null ? "" : String(spec.default);
}

/**
 * 把卡片上的表单值归一成 POST body 的 params。
 * 可选参数留空 = 不下发，让后端用自己的默认值（而不是把空字符串塞进去）。
 */
function collectParams(
  action: ActionInfo,
  values: Record<string, FormValue | undefined>,
): { params: Record<string, unknown>; messages: string[]; names: string[] } {
  const params: Record<string, unknown> = {};
  const messages: string[] = [];
  const names: string[] = [];
  for (const spec of action.params) {
    const raw = values[spec.name] ?? initialValue(spec);
    if (spec.kind === "bool") {
      params[spec.name] = Boolean(raw);
      continue;
    }
    const text = String(raw).trim();
    if (!text) {
      if (spec.required) {
        messages.push(`请填写「${spec.label}」`);
        names.push(spec.name);
      }
      continue;
    }
    if (spec.kind === "int" || spec.kind === "money") {
      const numeric = Number(text);
      if (!Number.isFinite(numeric)) {
        messages.push(`「${spec.label}」需要是数字`);
        names.push(spec.name);
        continue;
      }
      params[spec.name] = spec.kind === "int" ? Math.trunc(numeric) : numeric;
      continue;
    }
    params[spec.name] = text;
  }
  return { params, messages, names };
}

/** result 是任意 JSON：ETF 条件单带 { text }，原样当多行文本展示；其它序列化成 JSON。 */
function resultText(result: unknown): string | null {
  if (result == null) return null;
  if (typeof result === "string") return result;
  if (typeof result === "object") {
    const text = (result as { text?: unknown }).text;
    if (typeof text === "string") return text;
    try {
      return JSON.stringify(result, null, 2);
    } catch {
      return String(result);
    }
  }
  return String(result);
}

function ResultBlock({ result }: { result: unknown }) {
  const text = resultText(result);
  if (text == null) return <div className="ops-muted">动作执行完成，但没有返回结果。</div>;
  return (
    <pre
      className="mono"
      style={
        {
          fontSize: 11,
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
          margin: "6px 0 0",
          maxHeight: 320,
          overflow: "auto",
        }
      }
    >
      {text}
    </pre>
  );
}

function ActionCard({
  action,
  status,
  values,
  running,
  submitting,
  blockedElsewhere,
  runError,
  fieldIssues,
  onChange,
  onRun,
}: {
  action: ActionInfo;
  status: ActionStatus | null;
  values: Record<string, FormValue | undefined>;
  /** 这个动作就是当前正在跑的那个 */
  running: boolean;
  /** 这个动作的 POST 正在飞 */
  submitting: boolean;
  /** 别的动作在跑 / 别的 POST 在飞，按钮要禁用 */
  blockedElsewhere: boolean;
  runError: string | null;
  fieldIssues: { messages: string[]; names: string[] } | null;
  onChange: (name: string, value: FormValue) => void;
  onRun: () => void;
}) {
  const mine = status && status.key === action.key ? status : null;
  const finished = mine && (mine.state === "done" || mine.state === "error") ? mine : null;
  const busy = submitting || running;
  const disabled = busy || blockedElsewhere;

  return (
    <article className="ops-op">
      <header>
        <h3>{action.label}</h3>
        <span className="ops-tags">
          {action.long ? <Badge tone="amber">耗时任务</Badge> : <Badge tone="gray">快速</Badge>}
          {running ? <Badge tone="blue">运行中</Badge> : null}
          {finished?.state === "done" ? <Badge tone="green">已完成</Badge> : null}
          {finished?.state === "error" ? <Badge tone="red">失败</Badge> : null}
        </span>
      </header>

      <p className="ops-summary">{action.description}</p>

      {action.params.length > 0 ? (
        <div className="stack" style={{ gap: 10 }}>
          {action.params.map((spec) => {
            const id = `${action.key}-${spec.name}`;
            const value = values[spec.name] ?? initialValue(spec);
            const invalid = fieldIssues?.names.includes(spec.name) ?? false;

            if (spec.kind === "bool") {
              return (
                <div className="field" key={spec.name}>
                  <label htmlFor={id} style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <input
                      id={id}
                      type="checkbox"
                      checked={Boolean(value)}
                      onChange={(event) => onChange(spec.name, event.target.checked)}
                    />
                    <span>{spec.label}</span>
                  </label>
                  {spec.help ? <div className="field-hint">{spec.help}</div> : null}
                </div>
              );
            }

            return (
              <div className="field" key={spec.name}>
                <label htmlFor={id}>
                  {spec.label}
                  {spec.required ? <span style={{ color: "var(--danger-text)" }}> *</span> : null}
                </label>
                {spec.kind === "select" ? (
                  <select
                    id={id}
                    className="select"
                    value={String(value)}
                    onChange={(event) => onChange(spec.name, event.target.value)}
                  >
                    {spec.required ? null : <option value="">（用后端默认值）</option>}
                    {(spec.options ?? []).map((option) => (
                      <option key={option} value={option}>
                        {option}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    id={id}
                    className={`input${spec.kind === "int" || spec.kind === "money" ? " tnum" : ""}`}
                    type={
                      spec.kind === "date"
                        ? "date"
                        : spec.kind === "int" || spec.kind === "money"
                          ? "number"
                          : "text"
                    }
                    step={spec.kind === "money" ? "0.01" : spec.kind === "int" ? "1" : undefined}
                    value={String(value)}
                    aria-invalid={invalid || undefined}
                    onChange={(event) => onChange(spec.name, event.target.value)}
                  />
                )}
                {spec.help ? <div className="field-hint">{spec.help}</div> : null}
              </div>
            );
          })}
        </div>
      ) : (
        <div className="hint-line">这个动作不需要参数，点「运行」即可。</div>
      )}

      {running ? (
        <div className="hint-line">这次运行的参数已经提交；改上面的值不会影响正在执行的这一次。</div>
      ) : null}

      {fieldIssues && fieldIssues.messages.length > 0 ? (
        <div className="field-error" role="alert">
          {fieldIssues.messages.map((message) => (
            <div key={message}>{message}</div>
          ))}
        </div>
      ) : null}

      {runError ? (
        <div className="ops-error" role="alert">
          {runError}
        </div>
      ) : null}

      <footer>
        <button
          type="button"
          className={`btn primary sm${busy ? " loading" : ""}`}
          disabled={disabled}
          title={blockedElsewhere ? "已有动作在跑，等它结束再发起" : undefined}
          onClick={onRun}
        >
          {busy ? <span className="spinner" aria-hidden="true" /> : null}
          {submitting ? "提交中…" : running ? "运行中…" : "运行"}
        </button>
      </footer>

      {finished ? (
        <div className="stack" style={{ gap: 2 }}>
          <div className="ops-muted">
            {finished.state === "done" ? "完成于" : "失败于"} {fmtDateTime(finished.finished_at)}
            {finished.job_id ? ` · ${finished.job_id}` : ""}
          </div>
          {finished.state === "error" ? (
            <div className="ops-error" role="alert">
              {finished.error ?? "动作执行失败，后端没有返回错误详情"}
            </div>
          ) : (
            <ResultBlock result={finished.result} />
          )}
        </div>
      ) : null}
    </article>
  );
}

export function Actions() {
  const toast = useToast();
  const queryClient = useQueryClient();
  const [form, setForm] = useState<FormState>({});
  const [formIssue, setFormIssue] = useState<{ key: string; messages: string[]; names: string[] } | null>(null);
  const [runError, setRunError] = useState<{ key: string; message: string } | null>(null);

  const catalogQuery = useQuery({
    queryKey: CATALOG_KEY,
    queryFn: actionsApi.catalog,
    staleTime: 5 * 60_000,
  });

  // 后端只有一个执行器：running 时 1.5 秒轮询，done/error 立刻停。
  const statusQuery = useQuery({
    queryKey: STATUS_KEY,
    queryFn: actionsApi.status,
    refetchInterval: (query) => (query.state.data?.state === "running" ? POLL_MS : false),
  });
  const status = statusQuery.data ?? null;
  const running = status?.state === "running";

  const run = useMutation({
    mutationFn: (input: { key: string; params: Record<string, unknown> }) =>
      actionsApi.run(input.key, input.params),
    onSuccess: (next) => {
      // 先把 202 返回的 running 快照塞进缓存，页面立刻进入轮询，不用等下一次 GET。
      queryClient.setQueryData(STATUS_KEY, next);
      setFormIssue(null);
      setRunError(null);
      toast.push({ tone: "info", message: `已开始「${next.label ?? "动作"}」，完成后结果显示在下方` });
    },
    onError: (error: Error, input) => {
      const busy = error instanceof ApiError && error.code === "action_busy";
      const message = busy ? "已有动作在跑，等它结束再发起" : error.message || "运行失败，请查看后端日志";
      setRunError({ key: input.key, message });
      toast.push({ tone: "error", message });
      // 409 说明别处（可能是另一个标签页）发起了动作，拉一次状态把正在跑的那个显示出来。
      if (busy) void queryClient.invalidateQueries({ queryKey: STATUS_KEY });
    },
  });

  const groups = useMemo(() => {
    const data = catalogQuery.data;
    if (!data) return [] as Array<{ name: string; actions: ActionInfo[] }>;
    const byGroup = new Map<string, ActionInfo[]>();
    for (const action of data.actions ?? []) {
      const list = byGroup.get(action.group) ?? [];
      list.push(action);
      byGroup.set(action.group, list);
    }
    const order = [...(data.groups ?? [])];
    for (const name of byGroup.keys()) {
      if (!order.includes(name)) order.push(name);
    }
    return order
      .filter((name) => (byGroup.get(name)?.length ?? 0) > 0)
      .map((name) => ({ name, actions: byGroup.get(name) ?? [] }));
  }, [catalogQuery.data]);

  const setValue = (actionKey: string, name: string, value: FormValue) => {
    setForm((prev) => {
      const current = prev[actionKey] ?? {};
      return { ...prev, [actionKey]: { ...current, [name]: value } };
    });
    setFormIssue((prev) => (prev && prev.key === actionKey ? null : prev));
  };

  const submit = (action: ActionInfo) => {
    const collected = collectParams(action, form[action.key] ?? {});
    if (collected.messages.length > 0) {
      setFormIssue({ key: action.key, messages: collected.messages, names: collected.names });
      return;
    }
    setFormIssue(null);
    setRunError(null);
    run.mutate({ key: action.key, params: collected.params });
  };

  const headBadge: { tone: BadgeTone; text: string } = status
    ? {
        tone: STATE_BADGE[status.state].tone,
        text:
          status.state === "idle"
            ? "空闲"
            : `${STATE_BADGE[status.state].text}${status.label ? ` · ${status.label}` : ""}`,
      }
    : statusQuery.isError
      ? { tone: "red", text: "状态读取失败" }
      : { tone: "gray", text: "状态读取中" };

  return (
    <>
      <div className="page-head">
        <div>
          <h1 className="page-title">操作台</h1>
          <p className="page-desc">
            后端所有手动动作都在这里：选参数、点运行、等结果。同一时刻只允许跑一个动作（补数在写行情时模拟仓不该同时读），
            动作在后台线程执行，刷新页面不会丢；后端只保留最近一次的状态与结果。
          </p>
        </div>
        <Badge tone={headBadge.tone}>{headBadge.text}</Badge>
      </div>

      <div className="stack" style={{ gap: 14 }}>
        {statusQuery.isError ? (
          <InlineError
            error={statusQuery.error}
            label="运行状态"
            onRetry={() => void statusQuery.refetch()}
          />
        ) : null}

        {status && status.state !== "idle" ? (
          <div className="hint-line">
            {status.state === "running" ? (
              <>
                正在执行「{status.label ?? status.key}」，{fmtDateTime(status.started_at)} 开始 · 每 1.5 秒刷新一次
              </>
            ) : (
              <>
                最近一次：{status.label ?? status.key} · {STATE_BADGE[status.state].text} ·{" "}
                {fmtDateTime(status.finished_at)}
              </>
            )}
          </div>
        ) : null}

        <AsyncBlock
          isLoading={catalogQuery.isLoading}
          isError={catalogQuery.isError}
          error={catalogQuery.error}
          isEmpty={(catalogQuery.data?.actions ?? []).length === 0}
          empty="后端还没有注册任何动作"
          skeletonHeight={240}
          onRetry={() => void catalogQuery.refetch()}
        >
          {groups.map((group) => (
            <section className="card" key={group.name}>
              <div className="card-head">
                <div>
                  <h2 className="card-title">{group.name}</h2>
                  <div className="card-sub">{GROUP_DESC[group.name] ?? "这些动作来自后端目录。"}</div>
                </div>
                <Badge tone="gray">{group.actions.length} 个动作</Badge>
              </div>
              <div className="card-body">
                <div className="ops-grid">
                  {group.actions.map((action) => {
                    const isRunning = running && status?.key === action.key;
                    const submitting = run.isPending && run.variables?.key === action.key;
                    const blockedElsewhere =
                      (running && status?.key !== action.key) ||
                      (run.isPending && run.variables?.key !== action.key);
                    return (
                      <ActionCard
                        key={action.key}
                        action={action}
                        status={status}
                        values={form[action.key] ?? {}}
                        running={isRunning}
                        submitting={submitting}
                        blockedElsewhere={blockedElsewhere}
                        runError={runError?.key === action.key ? runError.message : null}
                        fieldIssues={
                          formIssue?.key === action.key
                            ? { messages: formIssue.messages, names: formIssue.names }
                            : null
                        }
                        onChange={(name, value) => setValue(action.key, name, value)}
                        onRun={() => submit(action)}
                      />
                    );
                  })}
                </div>
              </div>
            </section>
          ))}
        </AsyncBlock>

        <p className="hint-line">
          动作清单由后端 <span className="mono">app/web/api_actions.py</span> 注册；后端新增动作会直接出现在这里，
          前端不需要跟着改。
        </p>
      </div>
    </>
  );
}
