import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, HashRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App } from "./App";
import { ToastProvider } from "./components/Toast";
import { installSnapshotApi, SNAPSHOT_MODE } from "./lib/snapshot";
import "./styles/global.css";
import "./styles/evidence.css";
import "./styles/workspace.css";

// 快照模式下把 /api/* 只读请求接到构建时导出的静态数据（非快照模式是空操作）
installSnapshotApi();

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      staleTime: 15_000,
      refetchOnWindowFocus: false,
    },
  },
});

// vite base 是 /app/，路由 basename 取去掉末尾斜杠的形式；
// 快照站点挂在根路径且用 hash 路由，不需要 basename
const basename = SNAPSHOT_MODE ? "" : import.meta.env.BASE_URL.replace(/\/$/, "") || "/";

// 静态托管没有服务端路由回退，快照站点改用 hash 路由，刷新/直链都不会 404
const Router = SNAPSHOT_MODE ? HashRouter : BrowserRouter;

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <ToastProvider>
        <Router basename={basename}>
          <App />
        </Router>
      </ToastProvider>
    </QueryClientProvider>
  </StrictMode>,
);
