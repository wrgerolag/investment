import type { ReactNode } from "react";
import { ErrorState, EmptyState } from "./States";

/**
 * 四态容器（设计规范 4.4）：loading / empty / error / ready。
 * 每个数据块都套一层，页面里不再各写一遍 if 分支。
 */
export function AsyncBlock({
  isLoading,
  isError,
  error,
  isEmpty,
  empty,
  skeletonHeight = 120,
  skeletonRows = 0,
  onRetry,
  children,
}: {
  isLoading: boolean;
  isError?: boolean;
  error?: unknown;
  isEmpty?: boolean;
  empty?: ReactNode;
  skeletonHeight?: number;
  skeletonRows?: number;
  onRetry?: () => void;
  children: ReactNode;
}) {
  if (isLoading) {
    if (skeletonRows > 0) {
      return (
        <div className="stack">
          {Array.from({ length: skeletonRows }).map((_, index) => (
            <div key={index} className="skeleton" style={{ height: 34 }} />
          ))}
        </div>
      );
    }
    return <div className="skeleton" style={{ height: skeletonHeight }} />;
  }
  if (isError) {
    return <ErrorState message={error instanceof Error ? error.message : "加载失败"} onRetry={onRetry} />;
  }
  if (isEmpty) {
    return typeof empty === "string" ? <EmptyState title={empty} /> : (empty ?? <EmptyState title="暂无数据" />);
  }
  return <>{children}</>;
}

/**
 * KPI 行加载态：加载中把 0 渲染成 `¥0.00` / `0 个标的` 属于
 * 「空值伪装成真实数据」（设计规范 12 诚实标注），必须显示骨架。
 */
export function KpiSkeleton({ count = 4 }: { count?: number }) {
  return (
    <div className="kpi-row" role="status" aria-label="数据加载中">
      {Array.from({ length: count }).map((_, index) => (
        <div className="kpi-card" key={index}>
          <div className="skeleton" style={{ height: 12, width: "45%" }} />
          <div className="skeleton kpi-skeleton" />
          <div className="skeleton" style={{ height: 10, width: "60%", marginTop: 6 }} />
        </div>
      ))}
    </div>
  );
}

/** 二级查询失败的行内提示：不吞错，也不把「查询失败」说成「从未核查」。 */
export function InlineError({
  error,
  onRetry,
  label = "辅助数据",
}: {
  error?: unknown;
  onRetry?: () => void;
  label?: string;
}) {
  const detail = error instanceof Error ? error.message : "请求失败";
  return (
    <div className="inline-error" role="alert">
      <span>{label}读取失败：{detail}</span>
      {onRetry && (
        <button type="button" className="btn ghost sm" onClick={onRetry}>
          重试
        </button>
      )}
    </div>
  );
}
