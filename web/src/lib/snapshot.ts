/**
 * 静态快照模式（只读站点）。
 *
 * 本地运行走 FastAPI（真实接口）；部署到公网时后端（Python + PostgreSQL）不可用，
 * 于是构建前用 `scripts/export_static_snapshot.py` 把各个只读接口的响应导出成
 * 一个 JSON，构建时再拦截 `/api/*` 的 GET 请求，从快照里取数据。
 *
 * 规则
 * ----
 * * 只对 `/api/` 开头的请求生效，静态资源（js/css/json）照常走网络。
 * * 先精确匹配 `pathname + search`，再退到只匹配 `pathname`（忽略筛选参数），
 *   都找不到返回 404，页面按既有错误态渲染，不伪造数据。
 * * 写操作（POST / DELETE / PUT）一律返回 409：站点是只读快照，
 *   记账、同步、生成计划请在本地运行。
 */

export const SNAPSHOT_MODE = import.meta.env.VITE_SNAPSHOT === "1";

const SNAPSHOT_URL = `${import.meta.env.BASE_URL}snapshot/data.json`;

const READ_ONLY_MESSAGE = "当前是只读快照站点，写操作请在本地运行本程序后操作";

interface SnapshotBundle {
  generated_at: string | null;
  responses: Record<string, unknown>;
}

let bundlePromise: Promise<SnapshotBundle> | null = null;

function loadBundle(): Promise<SnapshotBundle> {
  if (!bundlePromise) {
    bundlePromise = fetch(SNAPSHOT_URL, { headers: { Accept: "application/json" } })
      .then(async (response) => {
        if (!response.ok) throw new Error(`快照读取失败（HTTP ${response.status}）`);
        return (await response.json()) as SnapshotBundle;
      })
      .catch((error: unknown) => {
        // 失败不缓存，下一次请求可以重试（例如网络抖动）
        bundlePromise = null;
        throw error;
      });
  }
  return bundlePromise;
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function resolveUrl(input: RequestInfo | URL): URL | null {
  try {
    if (typeof input === "string") return new URL(input, window.location.origin);
    if (input instanceof URL) return new URL(input.href);
    return new URL(input.url, window.location.origin);
  } catch {
    return null;
  }
}

/** 安装 `/api/*` 拦截；非快照模式是空操作。 */
export function installSnapshotApi(): void {
  if (!SNAPSHOT_MODE || typeof window === "undefined") return;

  const originalFetch = window.fetch.bind(window);

  window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = resolveUrl(input);
    if (!url || !url.pathname.startsWith("/api/")) {
      return originalFetch(input as RequestInfo, init);
    }

    const method = (init?.method ?? (typeof input === "object" && "method" in input ? input.method : "GET") ?? "GET")
      .toUpperCase();
    if (method !== "GET") {
      return jsonResponse(409, {
        error: { code: "snapshot_read_only", message: READ_ONLY_MESSAGE },
      });
    }

    let bundle: SnapshotBundle;
    try {
      bundle = await loadBundle();
    } catch (error) {
      return jsonResponse(503, {
        error: {
          code: "snapshot_unavailable",
          message: error instanceof Error ? error.message : "快照数据不可用",
        },
      });
    }

    const exact = bundle.responses[url.pathname + url.search];
    const byPath = bundle.responses[url.pathname];
    if (exact !== undefined) return jsonResponse(200, exact);
    if (byPath !== undefined) return jsonResponse(200, byPath);
    return jsonResponse(404, {
      error: { code: "snapshot_missing", message: "这份数据未包含在静态快照里（可在本地运行查看实时结果）" },
    });
  };
}
