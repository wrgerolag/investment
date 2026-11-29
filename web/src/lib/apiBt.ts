/**
 * 组合回测（/api/bt/*）与可写设置（/api/settings/editable）的调用层。
 *
 * 与 lib/api.ts 的分工：那边是「今日/组合/选股」的读接口集合，这里是本轮新增的
 * 回测与参数写入；两者共用同一个 request（信封解包 + ApiError 归一）。
 */

import { request } from "./api";
import type {
  BtAdmission,
  BtPolicyInfo,
  BtRunDetail,
  BtRunRow,
  EditableSettingsPayload,
} from "../types/bt";

export interface BtRunStatus {
  running: boolean;
  name?: string | null;
  policy?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  result?: Record<string, unknown> | null;
  error?: string | null;
}

export interface BtStartRequest {
  start: string;
  end: string;
  policy: string;
  params?: string;
  cash: number;
  benchmark?: string;
  name?: string;
  participation?: number;
  etfPlanDefaults?: boolean;
  allowHoldout?: boolean;
  purpose?: string;
}

export const btApi = {
  policies: async (): Promise<BtPolicyInfo[]> => (await request<BtPolicyInfo[]>("/api/bt/policies")).data,

  runs: async (limit = 20): Promise<BtRunRow[]> =>
    (await request<BtRunRow[]>("/api/bt/runs?limit=" + limit)).data,

  detail: async (runId: string, tradeLimit = 500): Promise<BtRunDetail> =>
    (
      await request<BtRunDetail>(
        "/api/bt/runs/" + encodeURIComponent(runId) + "?trade_limit=" + tradeLimit,
      )
    ).data,

  runStatus: async (): Promise<BtRunStatus> => (await request<BtRunStatus>("/api/bt/run/status")).data,

  start: async (body: BtStartRequest): Promise<BtRunStatus> => {
    const query = new URLSearchParams({
      start: body.start,
      end: body.end,
      policy: body.policy,
      cash: String(body.cash),
      benchmark: body.benchmark ?? "510300",
      name: body.name ?? "",
      participation: String(body.participation ?? 0.05),
      etf_plan_defaults: String(body.etfPlanDefaults ?? false),
      allow_holdout: String(body.allowHoldout ?? false),
      purpose: body.purpose ?? "",
    });
    if (body.params && body.params.trim()) query.set("params", body.params.trim());
    return (
      await request<BtRunStatus>("/api/bt/run?" + query.toString(), { method: "POST" })
    ).data;
  },

  admit: async (
    runId: string,
    options: { family?: string; nTrials?: number; record?: boolean } = {},
  ): Promise<BtAdmission> => {
    const query = new URLSearchParams();
    if (options.family) query.set("family", options.family);
    if (options.nTrials) query.set("n_trials", String(options.nTrials));
    if (options.record) query.set("record", "true");
    const suffix = query.toString() ? "?" + query.toString() : "";
    return (
      await request<BtAdmission>(
        "/api/bt/runs/" + encodeURIComponent(runId) + "/admit" + suffix,
        { method: "POST" },
      )
    ).data;
  },

  report: async (runId: string): Promise<{ files: string[] }> =>
    (
      await request<{ files: string[] }>(
        "/api/bt/runs/" + encodeURIComponent(runId) + "/report",
        { method: "POST" },
      )
    ).data,

  compare: async (ids: string[] = [], limit = 8): Promise<Array<Record<string, unknown>>> => {
    const query = new URLSearchParams({ limit: String(limit) });
    if (ids.length) query.set("ids", ids.join(","));
    return (await request<Array<Record<string, unknown>>>("/api/bt/compare?" + query.toString()))
      .data;
  },
};

export const settingsEditApi = {
  load: async (): Promise<EditableSettingsPayload> =>
    (await request<EditableSettingsPayload>("/api/settings/editable")).data,

  save: async (changes: Record<string, number | boolean>): Promise<EditableSettingsPayload> =>
    (
      await request<EditableSettingsPayload>("/api/settings/editable", {
        method: "PUT",
        body: JSON.stringify({ changes }),
      })
    ).data,

  reset: async (keys?: string[]): Promise<EditableSettingsPayload> =>
    (
      await request<EditableSettingsPayload>("/api/settings/editable/reset", {
        method: "POST",
        body: JSON.stringify(keys && keys.length ? { keys } : {}),
      })
    ).data,
};
