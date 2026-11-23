import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";

export type ToastTone = "success" | "error" | "info" | "warn";

export interface ToastItem {
  id: number;
  tone: ToastTone;
  message: string;
  /** 一个可选动作：多为「撤销」，也可以是「去持仓页录成交」「查看跟踪」等跳转 */
  action?: { label: string; onClick: () => void | Promise<void> };
  duration?: number;
}

interface ToastContextValue {
  push: (toast: Omit<ToastItem, "id">) => number;
  dismiss: (id: number) => void;
}

const ToastContext = createContext<ToastContextValue | null>(null);

let seq = 0;

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const timers = useRef(new Map<number, number>());

  const dismiss = useCallback((id: number) => {
    setItems((list) => list.filter((item) => item.id !== id));
    const timer = timers.current.get(id);
    if (timer) {
      window.clearTimeout(timer);
      timers.current.delete(id);
    }
  }, []);

  const push = useCallback(
    (toast: Omit<ToastItem, "id">) => {
      const id = ++seq;
      const duration = toast.duration ?? (toast.action ? 8000 : 5000);
      setItems((list) => [...list.slice(-2), { ...toast, id, duration }]);
      const timer = window.setTimeout(() => dismiss(id), duration);
      timers.current.set(id, timer);
      return id;
    },
    [dismiss],
  );

  useEffect(() => {
    const map = timers.current;
    return () => {
      map.forEach((timer) => window.clearTimeout(timer));
      map.clear();
    };
  }, []);

  const value = useMemo(() => ({ push, dismiss }), [push, dismiss]);

  return (
    <ToastContext.Provider value={value}>
      {children}
      {createPortal(
        <div className="toast-wrap">
          {items.map((item) => (
            <div
              key={item.id}
              className={`toast ${item.tone}`}
              role={item.tone === "error" ? "alert" : "status"}
              aria-live={item.tone === "error" ? "assertive" : "polite"}
            >
              <span className="toast-msg">{item.message}</span>
              {item.action && (
                <button
                  type="button"
                  className="toast-action"
                  onClick={() => {
                    void item.action?.onClick();
                    dismiss(item.id);
                  }}
                >
                  {item.action.label}
                </button>
              )}
              <button
                type="button"
                className="toast-action"
                aria-label="关闭提示"
                onClick={() => dismiss(item.id)}
                style={{ color: "var(--text-tertiary)" }}
              >
                ×
              </button>
              {/* 设计规范 6.4：5 秒（有动作 8 秒）倒计时进度条 */}
              <span
                className="toast-progress"
                aria-hidden="true"
                style={{ animationDuration: `${item.duration ?? 5000}ms` }}
              />
            </div>
          ))}
        </div>,
        document.body,
      )}
    </ToastContext.Provider>
  );
}

export function useToast() {
  const ctx = useContext(ToastContext);
  if (!ctx) throw new Error("useToast 必须在 ToastProvider 内使用");
  return ctx;
}
