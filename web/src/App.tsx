import { lazy } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { AppShell } from "./components/AppShell";

/**
 * 019：路由级代码分割。
 *
 * 此前 17 个页面全部静态 import，vite 打出单个 544 kB 的 JS 包，
 * 打开总览也要下载选股、消息面、设置等全部页面的代码。改为按路由懒加载，
 * Suspense 边界放在 AppShell 的内容区（导航与新鲜度横幅不跟着挂起），
 * 首屏只取当前页。本地单用户场景下 chunk 从本地服务取，切换几乎无感。
 */
const Overview = lazy(() => import("./pages/Overview").then((m) => ({ default: m.Overview })));
const Account = lazy(() => import("./pages/Account").then((m) => ({ default: m.Account })));
const Positions = lazy(() => import("./pages/Positions").then((m) => ({ default: m.Positions })));
const Plan = lazy(() => import("./pages/Plan").then((m) => ({ default: m.Plan })));
const Market = lazy(() => import("./pages/Market").then((m) => ({ default: m.Market })));
const Signals = lazy(() => import("./pages/Signals").then((m) => ({ default: m.Signals })));
const Score = lazy(() => import("./pages/Score").then((m) => ({ default: m.Score })));
const News = lazy(() => import("./pages/News").then((m) => ({ default: m.News })));
const Stocks = lazy(() => import("./pages/Stocks").then((m) => ({ default: m.Stocks })));
const Backtest = lazy(() => import("./pages/Backtest").then((m) => ({ default: m.Backtest })));
const Sim = lazy(() => import("./pages/Sim").then((m) => ({ default: m.Sim })));
const SimAccount = lazy(() => import("./pages/SimAccount").then((m) => ({ default: m.SimAccount })));
const SimJournal = lazy(() => import("./pages/SimJournal").then((m) => ({ default: m.SimJournal })));
const SimPosition = lazy(() => import("./pages/SimPosition").then((m) => ({ default: m.SimPosition })));
const PickScreen = lazy(() => import("./pages/Pick").then((m) => ({ default: m.PickScreen })));
const Reports = lazy(() => import("./pages/Reports").then((m) => ({ default: m.Reports })));
const Settings = lazy(() => import("./pages/Settings").then((m) => ({ default: m.Settings })));
const Ops = lazy(() => import("./pages/Ops").then((m) => ({ default: m.Ops })));
const Actions = lazy(() => import("./pages/Actions").then((m) => ({ default: m.Actions })));
const Placeholder = lazy(() => import("./pages/Placeholder").then((m) => ({ default: m.Placeholder })));

export function App() {
  const location = useLocation();
  return (
    <Routes>
      <Route element={<AppShell />}>
        <Route index element={<Overview />} />
        <Route path="account" element={<Account />} />
        <Route path="positions" element={<Positions />} />
        <Route path="plan" element={<Plan />} />
        <Route path="market" element={<Market />} />
        <Route path="signals" element={<Signals />} />
        <Route path="score" element={<Score />} />
        <Route path="news" element={<News />} />
        <Route path="stocks" element={<Stocks />} />
        <Route path="backtest" element={<Backtest />} />
        <Route path="sim" element={<Sim />} />
        <Route path="sim/account/:accountId" element={<SimAccount />} />
        <Route path="sim/journal" element={<SimJournal />} />
        <Route path="sim/position/:code" element={<SimPosition />} />
        {/* 选股 / 选 ETF 两个入口；旧地址 302 到选股，避免书签失效。
            2026-11-23 ETF-only：场外基金撤出，选基页只剩 ETF（路径保留，书签不失效）。 */}
        <Route path="pick" element={<Navigate to={"/pick/stocks" + location.search} replace />} />
        <Route path="pick/stocks" element={<PickScreen mode="stock" />} />
        <Route path="pick/funds" element={<PickScreen mode="fund" />} />
        <Route path="reports" element={<Reports />} />
        <Route path="settings" element={<Settings />} />
        <Route path="ops" element={<Ops />} />
        <Route path="console" element={<Actions />} />
        <Route path="*" element={<Placeholder title="页面不存在" />} />
      </Route>
    </Routes>
  );
}
