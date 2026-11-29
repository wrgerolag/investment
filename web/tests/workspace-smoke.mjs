import assert from "node:assert/strict";
import { chromium } from "playwright-core";

const base = process.env.AFC_SMOKE_URL ?? "http://127.0.0.1:8848";
const browser = await chromium.launch({
  executablePath: process.env.AFC_SMOKE_CHROMIUM,
  args: ["--no-sandbox"],
});
try {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(12_000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(base + "/app/");
  await page.getByRole("region", { name: "每日操作" }).getByRole("link", { name: "查看ETF日报" }).waitFor();
  await page.getByRole("navigation", { name: "手机快捷导航" }).getByRole("link", { name: "日报" }).click();
  await page.getByRole("navigation", { name: "资产日报" }).getByRole("link", { name: "股票日报" }).click();
  await page.locator('nav[aria-label="资产日报"] a[aria-current=page]').filter({ hasText: "股票日报" }).waitFor();
  await page.getByRole("link", { name: "市场简报归档" }).click();
  await page.getByRole("heading", { name: "归档日期" }).waitFor();
  await page.getByRole("link", { name: "收盘操作" }).click();
  await page.locator('nav[aria-label="资产日报"] a[aria-current=page]').filter({ hasText: "股票日报" }).waitFor();
  await page.keyboard.press("Control+k");
  const search = page.getByRole("textbox", { name: "搜索页面" });
  await search.fill("回测");
  await search.press("Enter");
  await page.getByRole("heading", { name: "回测", exact: true }).waitFor();

  const response = await page.goto(base + "/app/account");
  assert.equal(response?.status(), 200);
  await page.getByRole("heading", { name: "真实账本", exact: true }).waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);

  await page.getByRole("navigation", { name: "手机快捷导航" }).getByRole("link", { name: "账本" }).click();
  await page.getByRole("heading", { name: "ETF 独立账本", exact: true }).waitFor();
  await page.getByRole("navigation", { name: "资产账本" }).getByRole("link", { name: "股票账本" }).click();
  await page.getByRole("heading", { name: "股票独立账本", exact: true }).waitFor();
  const desktop = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  await desktop.goto(base + "/app/");
  await desktop.getByRole("complementary", { name: "主导航" }).getByRole("link", { name: "真实账本" }).click();
  await desktop.getByRole("heading", { name: "ETF 独立账本", exact: true }).waitFor();
  await desktop.close();

  await page.goto(base + "/app/backtest");
  await page.getByRole("tab", { name: "组合策略" }).click();
  await page.getByRole("button", { name: "运行组合回测" }).waitFor();
  const invalid = await page.request.post(base + "/api/bt/run?start=not-a-date&end=2024-01-05");
  assert.equal(invalid.status(), 422);
  const protectedWindow = await page.request.post(base + "/api/bt/run?start=2025-01-02&end=2025-01-10");
  assert.equal(protectedWindow.status(), 400);
  const wrongOrigin = await page.request.post(base + "/api/bt/run?start=not-a-date&end=2024-01-05", {
    headers: { Origin: "https://workspace.invalid" },
  });
  assert.equal(wrongOrigin.status(), 403);
  assert.deepEqual(errors, []);

  const settlement = await browser.newPage({ viewport: { width: 390, height: 844 } });
  const session = "2026-11-27";
  await settlement.clock.setFixedTime(new Date(`${session}T15:20:00+08:00`));
  await settlement.route((url) => url.pathname === "/api/closing-report", (route) => route.fulfill({ json: {
    data: { report: null, execution_waiting: null, execution_phase: "settlement", live: {}, live_issue: null,
      delivery_time: "18:30", web_delivery_running: true, execution: {
        day: "2026-11-26", execution_day: session, account: "investment-stock", status: "actions",
        generated_at: "2026-11-26T18:30:00+08:00", revision: "settlement-fixture", asset_scope: "stock", messages: [],
        tickets: [{ key: "stop", code: "600000", asset_type: "stock", role: "protection_stop", side: "sell",
          shares: 100, operator: "<=", trigger: 11.5, limit: 11.49, reason: "收盘流程检查", operation: "new",
          valid_on: session, cancel_ids: [], old_trigger: null, old_limit: null }],
      },
    },
  } }));
  await settlement.goto(base + "/app/reports?asset=stock");
  const closed = settlement.getByRole("heading", { name: "今日执行已结束" });
  await closed.waitFor();
  const result = settlement.locator(".closing-report").filter({ has: closed });
  assert.match(await result.getByRole("link", { name: "导入成交" }).getAttribute("href"), /section=entries/);
  assert.match(await result.getByRole("link", { name: "日终对账" }).getAttribute("href"), /section=reconcile/);
  assert.equal(await result.getByRole("link", { name: "上传盘中报价" }).count(), 0);
  await settlement.close();
} finally {
  await browser.close();
}
