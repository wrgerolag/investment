import { useQuery } from "@tanstack/react-query";
import { api } from "../lib/api";
import { SNAPSHOT_MODE } from "../lib/snapshot";

/**
 * 数据新鲜度：每页常驻横幅的数据源。
 * 60s 轮询 + 窗口聚焦刷新；标签页隐藏时 TanStack Query 默认仍会跑，
 * 但本地单用户量级可以忽略（一次查询只读 max(trade_date)）。
 *
 * 快照模式下数据不会变化：关掉周期轮询与聚焦刷新，避免每个标签页
 * 每分钟空转一次；横幅上的「重新读取」仍会手动失效并重取。
 */
export function useFreshness() {
  return useQuery({
    queryKey: ["freshness"],
    queryFn: api.freshness,
    staleTime: SNAPSHOT_MODE ? Infinity : 30_000,
    refetchInterval: SNAPSHOT_MODE ? false : 60_000,
    refetchOnWindowFocus: !SNAPSHOT_MODE,
    placeholderData: (prev) => prev,
  });
}
