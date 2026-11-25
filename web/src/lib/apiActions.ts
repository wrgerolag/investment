/**
 * 操作台的调用层（/api/actions）：目录、全局状态、发起动作。
 *
 * 与 lib/api.ts 共用同一个 request（信封解包 + ApiError 归一）；
 * 长动作一律 202 + 轮询 status（与 lib/apiBt.ts 的写法一致）。
 */

import { request } from "./api";
import type { ActionCatalog, ActionStatus } from "../types/actions";

export const actionsApi = {
  catalog: async (): Promise<ActionCatalog> => (await request<ActionCatalog>("/api/actions")).data,

  status: async (): Promise<ActionStatus> => (await request<ActionStatus>("/api/actions/status")).data,

  /** 202 + meta.started；已有动作在跑时抛 ApiError(409, "action_busy")，未知 key 抛 404。 */
  run: async (key: string, params: Record<string, unknown> = {}): Promise<ActionStatus> =>
    (
      await request<ActionStatus>(`/api/actions/${encodeURIComponent(key)}`, {
        method: "POST",
        body: JSON.stringify({ params }),
      })
    ).data,
};
