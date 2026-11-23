import type { ReactNode } from "react";

export function ErrorState({
  message,
  onRetry,
}: {
  message: string;
  onRetry?: () => void;
}) {
  return (
    <div className="empty" role="alert">
      <div className="empty-icon" aria-hidden="true">
        <svg width="22" height="22" viewBox="0 0 22 22" fill="none">
          <circle cx="11" cy="11" r="8" stroke="currentColor" strokeWidth="1.6" />
          <path d="M11 6.8v5" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
          <circle cx="11" cy="14.8" r="1" fill="currentColor" />
        </svg>
      </div>
      <div className="empty-title">加载失败</div>
      <div className="empty-desc">{message}</div>
      {onRetry && (
        <button type="button" className="btn secondary sm" onClick={onRetry}>
          重试
        </button>
      )}
    </div>
  );
}

export function EmptyState({
  title,
  desc,
  action,
}: {
  title: string;
  desc?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="empty">
      <div className="empty-icon" aria-hidden="true">
        <svg width="22" height="22" viewBox="0 0 22 22" fill="none">
          <rect x="3.5" y="6" width="15" height="11" rx="2" stroke="currentColor" strokeWidth="1.5" />
          <path d="M3.5 10h15" stroke="currentColor" strokeWidth="1.5" />
        </svg>
      </div>
      <div className="empty-title">{title}</div>
      {desc && <div className="empty-desc">{desc}</div>}
      {action}
    </div>
  );
}

export function Skeleton({ height = 12, width = "100%" }: { height?: number; width?: number | string }) {
  return <div className="skeleton" style={{ height, width }} />;
}
