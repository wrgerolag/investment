import type React from "react";
import { Suspense, useEffect, useMemo, useRef, useState } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { useFreshness } from "../hooks/useFreshness";
import { useServerEvents } from "../hooks/useServerEvents";
import { api } from "../lib/api";
import { SNAPSHOT_MODE } from "../lib/snapshot";
import { fmtDate } from "../lib/format";
import type { TrackingItem } from "../types/pages";
import { useToast } from "./Toast";
import { Modal } from "./Modal";
import { FreshnessProvider } from "./FreshnessBanner";

interface NavItem {
  to: string;
  label: string;
  p0?: boolean;
}

/** 后端 urgency 优先；旧数据缺字段时按动作兜底。 */
function isUrgentAdvice(item: TrackingItem): boolean {
  if (item.urgency) return item.urgency === "high";
  return item.action === "sell" || item.action === "reduce";
}

/** 页面 chunk 首次加载时的骨架；只占内容区，不动壳层。 */
function PageFallback() {
  return (
    <div className="stack" role="status" aria-label="页面加载中">
      <div className="skeleton" style={{ height: 28, width: "30%" }} />
      <div className="skeleton" style={{ height: 72 }} />
      <div className="skeleton" style={{ height: 220 }} />
    </div>
  );
}

const NAV: Array<{ group: string; items: NavItem[] }> = [
  { group: "今日", items: [{ to: "/", label: "总览", p0: true }] },
  { group: "组合", items: [{ to: "/positions", label: "持仓", p0: true }, { to: "/plan", label: "交易计划" }] },
  {
    group: "市场",
    items: [
      { to: "/market", label: "行情" },
      { to: "/signals", label: "信号" },
      { to: "/score", label: "市场温度" },
      { to: "/news", label: "消息面" },
    ],
  },
  {
    group: "策略",
    items: [
      // 选股 / 选 ETF = 全市场筛选；股票池 = 自己的自选，两者不能混称。
      // 2026-11-23 ETF-only：场外基金撤出，选基页已改为「选 ETF」，基金池页删除。
      { to: "/pick/stocks", label: "选股" },
      { to: "/pick/funds", label: "选 ETF" },
      { to: "/stocks", label: "股票池" },
      { to: "/backtest", label: "回测" },
      { to: "/sim", label: "模拟仓" },
    ],
  },
  {
    group: "系统",
    items: [
      { to: "/ops", label: "运维" },
      { to: "/console", label: "操作台" },
      { to: "/reports", label: "报告" },
      { to: "/settings", label: "设置" },
    ],
  },
];

const TITLES: Record<string, string> = Object.fromEntries(
  NAV.flatMap((group) => group.items.map((item) => [item.to, item.label])),
);

const CHIP_TEXT = (level: string, latest: string | null) => {
  if (level === "unknown") return "数据状态未知";
  if (!latest) return "暂无行情数据";
  if (level === "ok") return `数据 ${fmtDate(latest)}`;
  if (level === "warn") return `滞后 ${fmtDate(latest)}`;
  return `已过期 ${fmtDate(latest)}`;
};

const LIVE_TEXT: Record<string, string> = {
  connecting: "连接中",
  live: "实时",
  polling: "轮询",
  snapshot: "快照",
};

const LIVE_TITLE: Record<string, string> = {
  connecting: "正在连接实时更新通道…",
  live: "实时更新已连接：同步或抓取新闻后，页面会自动更新",
  polling: "实时通道不可用，已降级为轮询（每 15 秒检查一次数据水位）",
  snapshot: "只读快照站点：数据为最近一次导出，写操作请在本机运行时进行",
};

export function AppShell() {
  const location = useLocation();
  const navigate = useNavigate();
  const { data: freshness } = useFreshness();
  // 持仓跟踪紧急角标：标记已执行的条件单 / 实际持仓触发止损卖出或止盈减仓时计数。
  const trackingQuery = useQuery({
    queryKey: ["tracking"],
    queryFn: api.tracking,
    staleTime: 60_000,
  });
  // 019：紧急度以后端 `urgency` 为准（high / normal / low），
  // 只有旧数据没带该字段时才按 action 兜底，不再前端自行定义紧急。
  const urgentCount = (trackingQuery.data?.items ?? []).filter(isUrgentAdvice).length;
  const toast = useToast();
  const live = useServerEvents((payload) => {
    // 主动推送：持仓跟踪的紧急项（止损卖出 / 止盈减仓）集合发生变化时提醒用户。
    // 后端只在 (code, action) 紧急集合真的变了才推，所以这里不会刷屏。
    const urgent = ((payload?.items ?? []) as TrackingItem[]).filter(isUrgentAdvice);
    if (urgent.length === 0) return;
    const sells = urgent.filter((it) => it.action === "sell").length;
    const reduces = urgent.filter((it) => it.action === "reduce").length;
    const parts: string[] = [];
    if (sells > 0) parts.push(`${sells} 项止损卖出`);
    if (reduces > 0) parts.push(`${reduces} 项止盈减仓`);
    toast.push({
      tone: sells > 0 ? "error" : "info",
      message: `持仓跟踪更新：${parts.join("，")}，建议查看后续操作`,
      action: { label: "查看跟踪 →", onClick: () => navigate("/plan?tab=track") },
    });
  });
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [exitOpen, setExitOpen] = useState(false);
  const [exiting, setExiting] = useState(false);
  const [exitError, setExitError] = useState<string | null>(null);
  const [stopped, setStopped] = useState(false);

  // ---- 命令面板（Ctrl/Cmd+K）：快速跳转到页面 ----
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [paletteQuery, setPaletteQuery] = useState("");
  const [paletteActive, setPaletteActive] = useState(0);
  const paletteInputRef = useRef<HTMLInputElement>(null);

  const paletteItems = useMemo(() => {
    const q = paletteQuery.trim().toLowerCase();
    const all = NAV.flatMap((g) => g.items.map((it) => ({ to: it.to, label: it.label, group: g.group })));
    if (!q) return all;
    return all.filter((it) => it.label.toLowerCase().includes(q) || it.to.toLowerCase().includes(q));
  }, [paletteQuery]);

  useEffect(() => {
    setDrawerOpen(false);
  }, [location.pathname]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen((open) => !open);
      } else if (event.key === "Escape" && paletteOpen) {
        setPaletteOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [paletteOpen]);

  useEffect(() => {
    if (paletteOpen) {
      setPaletteQuery("");
      setPaletteActive(0);
      // 打开后聚焦输入框
      requestAnimationFrame(() => paletteInputRef.current?.focus());
    }
  }, [paletteOpen]);

  useEffect(() => {
    setPaletteActive(0);
  }, [paletteQuery]);

  const goPalette = (to: string) => {
    setPaletteOpen(false);
    if (to !== location.pathname) navigate(to);
  };

  const onPaletteKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setPaletteActive((i) => Math.min(i + 1, Math.max(paletteItems.length - 1, 0)));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setPaletteActive((i) => Math.max(i - 1, 0));
    } else if (event.key === "Enter") {
      event.preventDefault();
      const item = paletteItems[paletteActive];
      if (item) goPalette(item.to);
    }
  };

  const title = TITLES[location.pathname] ?? (location.pathname.startsWith("/sim/") ? "模拟仓" : "投研驾驶舱");
  const level = freshness?.level ?? "unknown";
  const chipClass = level === "ok" ? "ok" : level === "warn" ? "warn" : level === "stale" ? "stale" : "unknown";

  const openExit = () => {
    setExitError(null);
    setExitOpen(true);
  };

  const confirmExit = async () => {
    setExiting(true);
    setExitError(null);
    try {
      await api.shutdown();
      setExitOpen(false);
      setStopped(true);
    } catch (error) {
      setExitError(error instanceof Error ? error.message : "退出失败，请稍后重试");
    } finally {
      setExiting(false);
    }
  };

  if (stopped) {
    return (
      <div className="exit-screen">
        <div className="exit-card" role="status" aria-live="polite">
          <span className="exit-icon" aria-hidden="true">
            <svg width="24" height="24" viewBox="0 0 18 18" fill="none">
              <path d="M9 2.5v6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
              <path
                d="M5.4 4.7a5.8 5.8 0 1 0 7.2 0"
                stroke="currentColor"
                strokeWidth="1.6"
                strokeLinecap="round"
              />
            </svg>
          </span>
          <h1>本地服务已退出</h1>
          <p>后台线程已停止，数据已保存在本地数据库。可以关闭此页面。</p>
          <p className="exit-hint">再次双击桌面启动快捷方式即可启动；停止服务用桌面退出图标。</p>
        </div>
      </div>
    );
  }

  return (
    <div className="shell">
      <a className="skip-link" href="#main">跳到主内容</a>
      {drawerOpen && (
        <div className="sidebar-backdrop" aria-hidden="true" onClick={() => setDrawerOpen(false)} />
      )}
      <aside className={`sidebar${drawerOpen ? " open" : ""}`} aria-label="主导航">
        <div className="sidebar-head">
          <div className="logo-mark" aria-hidden="true" />
          <div className="product-name">投研驾驶舱</div>
        </div>
        <nav className="nav">
          {NAV.map((group) => (
            <div key={group.group}>
              <div className="nav-group">
                <span>{group.group}</span>
              </div>
              {group.items.map((item) => (
                <NavLink
                  key={item.to}
                  to={item.to}
                  end={item.to === "/"}
                  className={({ isActive }) => `nav-item${isActive ? " active" : ""}`}
                  title={item.label}
                >
                  <span className="nav-label">
                    {item.label}
                    {item.to === "/plan" && urgentCount > 0 ? (
                      <span
                        style={{
                          marginLeft: 6,
                          display: "inline-flex",
                          alignItems: "center",
                          justifyContent: "center",
                          minWidth: 18,
                          height: 18,
                          padding: "0 5px",
                          borderRadius: 9,
                          fontSize: 11,
                          fontWeight: 700,
                          background: "var(--danger-text)",
                          color: "var(--bg-surface)",
                          lineHeight: 1,
                          verticalAlign: "middle",
                        }}
                        title={`${urgentCount} 项持仓跟踪需关注（卖出 / 减仓）`}
                      >
                        {urgentCount}
                      </span>
                    ) : null}
                  </span>
                  <span className="nav-initial" aria-hidden="true">
                    {item.label.slice(0, 1)}
                  </span>
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
        <div className="sidebar-foot">
          <div className="row">
            <span>数据截至</span>
            <strong style={{ color: "var(--text-secondary)", fontWeight: 500 }}>
              {freshness?.latest_trade_date ? fmtDate(freshness.latest_trade_date) : "—"}
            </strong>
          </div>
          <div className="row" style={{ marginTop: 4 }}>
            <span>{SNAPSHOT_MODE ? "v0.1 · 只读快照" : "v0.1 · 本地"}</span>
          </div>
        </div>
      </aside>

      <div className="main">
        <header className="topbar">
          <div className="topbar-left">
            <button
              type="button"
              className="icon-btn menu-btn"
              aria-label="打开导航"
              onClick={() => setDrawerOpen((open) => !open)}
            >
              <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
                <path d="M2.5 5h13M2.5 9h13M2.5 13h13" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
              </svg>
            </button>
            <span className="topbar-title">{title}</span>
          </div>
          <div className="topbar-right">
            <button
              type="button"
              className="searchbox"
              aria-label="快速跳转（Ctrl+K）"
              onClick={() => setPaletteOpen(true)}
            >
              <svg width="14" height="14" viewBox="0 0 14 14" fill="none">
                <circle cx="6" cy="6" r="4.2" stroke="currentColor" strokeWidth="1.4" />
                <path d="M9.4 9.4L12 12" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
              </svg>
              跳转页面　Ctrl+K
            </button>
            <span className={`live-dot ${live}`} role="status" title={LIVE_TITLE[live] ?? ""}>
              <span className="live-dot-glyph" aria-hidden="true" />
              {LIVE_TEXT[live] ?? live}
            </span>
            <span className={`chip ${chipClass}`} title={freshness?.message ?? ""}>
              {CHIP_TEXT(level, freshness?.latest_trade_date ?? null)}
            </span>
            <button
              type="button"
              className="icon-btn exit-btn"
              aria-label="退出投资助手"
              title="退出服务"
              onClick={openExit}
              style={SNAPSHOT_MODE ? { display: "none" } : undefined}
            >
              <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
                <path d="M9 2.5v6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
                <path
                  d="M5.4 4.7a5.8 5.8 0 1 0 7.2 0"
                  stroke="currentColor"
                  strokeWidth="1.6"
                  strokeLinecap="round"
                />
              </svg>
            </button>
            <span className="avatar" aria-label="本地用户">
              我
            </span>
          </div>
        </header>
        <main className="content" id="main">
          {/* 019：横幅在壳层统一注入，所有页面（含 404 与未来新页）自动常驻；
              页面里保留的旧 <FreshnessBanner /> 调用会退化为 no-op，不会重复渲染。 */}
          <FreshnessProvider>
            {/* 路由级懒加载的边界放在内容区：挂起时导航、顶栏与新鲜度横幅仍在，
                不会出现整页白屏或用户以为服务挂了。 */}
            <Suspense fallback={<PageFallback />}>
              <Outlet />
            </Suspense>
          </FreshnessProvider>
        </main>
      </div>

      <Modal
        open={exitOpen}
        title="退出投资助手"
        onClose={() => {
          if (!exiting) setExitOpen(false);
        }}
        footer={
          <>
            <button
              type="button"
              className="btn secondary"
              onClick={() => setExitOpen(false)}
              disabled={exiting}
            >
              取消
            </button>
            <button
              type="button"
              className={`btn danger${exiting ? " loading" : ""}`}
              onClick={() => void confirmExit()}
              disabled={exiting}
            >
              {exiting ? "正在退出…" : "退出服务"}
            </button>
          </>
        }
      >
        <p className="exit-note">
          将停止本机后台服务，并中断正在运行的补深任务（进度已保存，可再次启动）。数据已写入本地数据库，退出后本页面将无法继续使用。
        </p>
        <p className="exit-note">再次双击桌面快捷方式即可重新启动。</p>
        {exitError && (
          <div className="exit-error" role="alert">
            退出失败：{exitError}
            <br />
            也可以用桌面「退出投资助手」快捷方式或命令行 <code>afc stop</code> 停止服务。
          </div>
        )}
      </Modal>

      <Modal open={paletteOpen} title="快速跳转（Ctrl+K）" onClose={() => setPaletteOpen(false)}>
        <input
          ref={paletteInputRef}
          className="input"
          style={{ width: "100%", marginBottom: 10 }}
          placeholder="搜索页面（回车跳转）…"
          value={paletteQuery}
          onChange={(event) => setPaletteQuery(event.target.value)}
          onKeyDown={onPaletteKeyDown}
        />
        <div style={{ maxHeight: 320, overflow: "auto" }}>
          {paletteItems.length === 0 ? (
            <div className="text-3" style={{ padding: "10px 4px" }}>
              没有匹配的页面
            </div>
          ) : (
            paletteItems.map((item, idx) => (
              <button
                key={item.to}
                type="button"
                onMouseEnter={() => setPaletteActive(idx)}
                onClick={() => goPalette(item.to)}
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  width: "100%",
                  textAlign: "left",
                  padding: "8px 10px",
                  border: 0,
                  borderRadius: 6,
                  cursor: "pointer",
                  background: idx === paletteActive ? "var(--brand-50)" : "transparent",
                  color: "var(--text-primary)",
                }}
              >
                <span style={{ color: "var(--text-tertiary)", fontSize: 12, minWidth: 36 }}>{item.group}</span>
                <span style={{ flex: 1 }}>{item.label}</span>
                <span className="mono" style={{ color: "var(--text-tertiary)", fontSize: 12 }}>
                  {item.to}
                </span>
              </button>
            ))
          )}
        </div>
      </Modal>
    </div>
  );
}
