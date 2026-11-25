/**
 * 设置页「预算与参数」：白名单字段的就地编辑。
 *
 * 三条约束来自后端 app/settings_store.py：
 * 1. 只有白名单字段可写（凭据类永远不出现）；
 * 2. 百分比字段在配置里是小数（0.16），页面上按百分数显示（16%），保存时再除回去；
 * 3. 写入的是 data/settings_overrides.json 覆盖层，删除某个键就回退到 YAML/默认值。
 */

import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError } from "../lib/api";
import { settingsEditApi } from "../lib/apiBt";
import { AsyncBlock } from "./AsyncBlock";
import { Badge } from "./Badge";
import { useToast } from "./Toast";
import type { EditableField } from "../types/bt";

const QUERY_KEY = ["settings", "editable"] as const;

function scaleOf(field: EditableField): number {
  return field.kind === "percent" ? 100 : 1;
}

function displayOf(field: EditableField, value: unknown): string {
  if (field.kind === "bool") return "";
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return "";
  const scaled = numeric * scaleOf(field);
  return String(Number(scaled.toFixed(6)));
}

function canonicalOf(field: EditableField, raw: string): number {
  const numeric = Number(raw);
  return Number.isFinite(numeric) ? numeric / scaleOf(field) : 0;
}

function sameValue(a: unknown, b: unknown): boolean {
  if (typeof a === "boolean" || typeof b === "boolean") return Boolean(a) === Boolean(b);
  return Math.abs(Number(a) - Number(b)) < 1e-12;
}

export function EditableSettingsPanel() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const query = useQuery({ queryKey: QUERY_KEY, queryFn: settingsEditApi.load });
  const data = query.data;
  const [draft, setDraft] = useState<Record<string, number | boolean>>({});

  useEffect(() => {
    if (!data) return;
    const next: Record<string, number | boolean> = {};
    for (const field of data.fields) {
      const value = data.values[field.key];
      next[field.key] = field.kind === "bool" ? Boolean(value) : Number(value ?? 0);
    }
    setDraft(next);
  }, [data]);

  const dirtyKeys = useMemo(() => {
    if (!data) return [];
    return data.fields
      .map((field) => field.key)
      .filter((key) => !sameValue(draft[key], data.values[key]));
  }, [data, draft]);

  const save = useMutation({
    mutationFn: (changes: Record<string, number | boolean>) => settingsEditApi.save(changes),
    onSuccess: (payload) => {
      queryClient.setQueryData(QUERY_KEY, payload);
      toast.push({ tone: "success", message: "参数已保存（写入 " + payload.path + "）" });
    },
    onError: (error: unknown) => {
      toast.push({
        tone: "error",
        message: error instanceof ApiError ? error.message : "保存失败，请查看后端日志",
      });
    },
  });

  const reset = useMutation({
    mutationFn: (keys: string[]) => settingsEditApi.reset(keys),
    onSuccess: (payload) => {
      queryClient.setQueryData(QUERY_KEY, payload);
      toast.push({ tone: "info", message: "已恢复为配置文件/默认值" });
    },
    onError: (error: unknown) => {
      toast.push({
        tone: "error",
        message: error instanceof ApiError ? error.message : "恢复失败",
      });
    },
  });

  const groups = data?.groups?.length
    ? data.groups
    : Array.from(new Set((data?.fields ?? []).map((field) => field.group)));

  function renderInput(field: EditableField) {
    if (field.kind === "bool") {
      return (
        <input
          type="checkbox"
          checked={Boolean(draft[field.key])}
          onChange={(event) =>
            setDraft((prev) => ({ ...prev, [field.key]: event.target.checked }))
          }
        />
      );
    }
    const step = Math.max(field.step * scaleOf(field), 0.000001);
    return (
      <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
        <input
          className="input tnum"
          type="number"
          style={{ width: 160 }}
          step={step}
          min={field.minimum == null ? undefined : field.minimum * scaleOf(field)}
          max={field.maximum == null ? undefined : field.maximum * scaleOf(field)}
          value={displayOf(field, draft[field.key])}
          onChange={(event) =>
            setDraft((prev) => ({ ...prev, [field.key]: canonicalOf(field, event.target.value) }))
          }
        />
        {field.unit ? <span className="cell-sub">{field.unit}</span> : null}
      </span>
    );
  }

  const changes: Record<string, number | boolean> = {};
  for (const key of dirtyKeys) changes[key] = draft[key];

  return (
    <AsyncBlock
      isLoading={query.isLoading}
      isError={query.isError}
      error={query.error}
      isEmpty={false}
      skeletonRows={6}
      onRetry={() => void query.refetch()}
    >
      <div className="stack" style={{ gap: 14 }}>
        <div className="hint-line">
          这些参数会写入<span className="mono"> {data?.path ?? "data/settings_overrides.json"} </span>
          覆盖层（不是改 YAML）；删除某个键即回退到配置文件或默认值。
          预算与资金类参数同时影响回测页与 ETF 条件单的默认值。
        </div>

        {dirtyKeys.length > 0 ? (
          <div className="stack" style={{ gap: 8 }}>
            <div className="hint-line">待保存 {dirtyKeys.length} 项</div>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              <button
                type="button"
                className="btn primary"
                disabled={save.isPending}
                onClick={() => save.mutate(changes)}
              >
                {save.isPending ? "保存中…" : "保存全部改动"}
              </button>
              <button
                type="button"
                className="btn ghost"
                disabled={save.isPending}
                onClick={() => {
                  if (!data) return;
                  const next: Record<string, number | boolean> = { ...draft };
                  for (const key of dirtyKeys) {
                    const value = data.values[key];
                    next[key] = key in next && typeof value === "boolean" ? Boolean(value) : Number(value ?? 0);
                  }
                  setDraft(next);
                }}
              >
                放弃改动
              </button>
            </div>
          </div>
        ) : null}

        {groups.map((group) => {
          const fields = (data?.fields ?? []).filter((field) => field.group === group);
          if (!fields.length) return null;
          const groupDirty = dirtyKeys.filter((key) => fields.some((field) => field.key === key));
          return (
            <section key={group} className="card" style={{ boxShadow: "none" }}>
              <div className="card-head">
                <h3 className="card-title">{group}</h3>
                <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                  {groupDirty.length ? <Badge tone="gray">待保存 {groupDirty.length}</Badge> : null}
                  <button
                    type="button"
                    className="btn ghost sm"
                    disabled={reset.isPending}
                    onClick={() => reset.mutate(fields.map((field) => field.key))}
                  >
                    恢复本组默认
                  </button>
                </div>
              </div>
              <div className="card-body">
                <div className="stack" style={{ gap: 12 }}>
                  {fields.map((field) => (
                    <div
                      key={field.key}
                      style={{
                        display: "grid",
                        gridTemplateColumns: "minmax(180px, 260px) 1fr",
                        gap: 12,
                        alignItems: "start",
                      }}
                    >
                      <div>
                        <div style={{ fontWeight: 600 }}>
                          {field.label}
                          {field.restart_required ? (
                            <span style={{ marginLeft: 6 }}>
                              <Badge tone="gray" title="需要重启调度器/服务后生效">
                                重启生效
                              </Badge>
                            </span>
                          ) : null}
                        </div>
                        <div className="cell-sub mono">{field.key}</div>
                      </div>
                      <div>
                        {renderInput(field)}
                        {field.help ? <div className="hint-line" style={{ marginTop: 4 }}>{field.help}</div> : null}
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            </section>
          );
        })}

        <div className="hint-line">
          覆盖文件当前{data?.exists ? "存在" : "不存在（全部使用配置文件/默认值）"}；配置来源：
          <span className="mono"> {String(data?.config_path ?? "内置默认值")}</span>
        </div>
      </div>
    </AsyncBlock>
  );
}
