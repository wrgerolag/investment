import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// base 用 /app/：构建产物由 FastAPI 挂在 /app 下，与旧 Jinja2 看板（/）并存。
// 开发时访问 http://127.0.0.1:5173/app/，/api 代理到本地后端。
// snapshot 模式用于公网静态部署：站点独立挂在根路径，接口数据来自构建时的快照。
export default defineConfig(({ mode }) => ({
  base: mode === "snapshot" ? "/" : "/app/",
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": "http://127.0.0.1:8848" },
  },
  build: {
    outDir: "dist",
    target: "es2020",
    sourcemap: false,
  },
}));
