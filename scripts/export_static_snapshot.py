"""导出静态站点快照：把本地只读接口的响应打包成部署用的 JSON。

为什么需要它
------------
本项目是「Python 后端 + React 前端」，公网部署只支持静态站点，
后端（PostgreSQL / 行情源 / 调度器）无法上线。于是构建前先把
`/api/*` 只读接口的当前响应导出成一个 JSON，前端在快照模式下
直接读这份数据（见 `web/src/lib/snapshot.ts`）。写操作一律不可用。

用法
----
    python scripts/export_static_snapshot.py

产物：`web/public/snapshot/data.json`
之后 `cd web && npm run build:snapshot` 得到可部署的 `web/dist`。

安全
----
任何键名包含 api_key / password / token / secret 的字段一律打码，
`config_path` 换成占位符；快照只发布页面展示用的业务数据。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUTPUT = ROOT / "web" / "public" / "snapshot" / "data.json"

#: 固定导出的只读端点。键是请求路径，值是可选的查询参数默认值。
BASE_REQUESTS: list[tuple[str, dict[str, str] | None]] = [
    ("/api/health", None),
    ("/api/freshness", None),
    ("/api/positions", None),
    ("/api/score", {"days": "250"}),
    ("/api/score/detail", None),
    ("/api/calendar/today", None),
    ("/api/signals", {"days": "30"}),
    ("/api/tracking", None),
    ("/api/portfolio-advice", None),
    ("/api/validation", None),
    ("/api/sim/accounts", None),
    ("/api/paper/status", None),
    ("/api/sim/advice", None),
    ("/api/sim/journal", {"days": "120"}),
    ("/api/sim/audit", {"days": "30"}),
    ("/api/news/events", {"limit": "20"}),
    ("/api/news/factor", {"days": "30"}),
    ("/api/news/factor/eval", None),
    ("/api/research/trials", {"limit": "50"}),
    ("/api/action-plans", None),
    ("/api/market/instruments", None),
    ("/api/funds", None),
    ("/api/stocks", None),
    ("/api/backtest", None),
    ("/api/pick", None),
    ("/api/pick", {"asset_types": "stock"}),
    ("/api/pick", {"asset_types": "fund,etf"}),
    ("/api/plans", {"days": "30"}),
    ("/api/trades", {"limit": "50", "offset": "0"}),
    ("/api/reports", {"limit": "120"}),
    ("/api/settings", None),
    ("/api/quality", {"days": "90"}),
    ("/api/deepen/status", None),
    # 后台任务状态：快照站点永远是"空闲"，避免前端反复 404
    ("/api/sync/status", None),
    ("/api/refresh-all/status", None),
    ("/api/universe/refresh/status", None),
    ("/api/news/refresh/status", None),
    ("/api/plans/generate/status", None),
    ("/api/universe/readiness", None),
    ("/api/universe/readiness", {"asset_types": "stock"}),
    ("/api/universe/readiness", {"asset_types": "fund,etf"}),
]

MASKED_KEYS = ("api_key", "password", "token", "secret", "app_secret", "access_key")


def _scrub(value: object) -> object:
    """递归打码：密钥类字段遮住，本机绝对路径不对外。"""
    if isinstance(value, dict):
        cleaned: dict[str, object] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(word in lowered for word in MASKED_KEYS):
                cleaned[key] = "***" if item else ""
            elif key == "config_path":
                cleaned[key] = "config.yaml"
            else:
                cleaned[key] = _scrub(item)
        return cleaned
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    return value


def _query(params: dict[str, str] | None) -> str:
    if not params:
        return ""
    return "?" + "&".join(f"{key}={quote(str(value), safe=',')}" for key, value in params.items())


def main() -> int:
    from fastapi.testclient import TestClient

    from app.config import load_settings
    from app.web.app import create_app

    settings = load_settings()
    app = create_app(settings)
    client = TestClient(app)

    responses: dict[str, object] = {}
    failures: list[str] = []

    def record(path: str, params: dict[str, str] | None = None, *, key: str | None = None) -> object | None:
        query = _query(params)
        try:
            result = client.get(path, params=params)
        except Exception as error:  # noqa: BLE001 - 单个端点失败不拖垮整体导出
            failures.append(f"{path}{query} -> {type(error).__name__}: {error}")
            return None
        if result.status_code != 200:
            failures.append(f"{path}{query} -> HTTP {result.status_code}")
            return None
        try:
            payload = result.json()
        except ValueError:
            failures.append(f"{path}{query} -> 非 JSON 响应")
            return None
        responses[key or (path + query)] = _scrub(payload)
        return payload

    # 1) 固定端点
    for path, params in BASE_REQUESTS:
        payload = record(path, params)
        # 同时按纯路径存一份：页面带筛选参数时（如 days=60）退回到默认快照
        if params and payload is not None and path not in responses:
            responses[path] = _scrub(payload)

    # 2) 行情 K 线：自选池里每只标的各导一份
    instruments = responses.get("/api/market/instruments")
    options = []
    if isinstance(instruments, dict):
        data = instruments.get("data") if isinstance(instruments.get("data"), dict) else instruments
        options = list((data or {}).get("options") or [])  # type: ignore[union-attr]
    for option in options[:80]:
        code = str(option.get("code") or "").strip()
        if not code:
            continue
        record("/api/market/klines", {"code": code, "days": "250"}, key=f"/api/market/klines?code={code}&days=250")

    # 3) 消息面详情：首页每条事件各导一份
    events = responses.get("/api/news/events")
    items = []
    if isinstance(events, dict):
        data = events.get("data") if isinstance(events.get("data"), dict) else events
        items = list((data or {}).get("items") or [])  # type: ignore[union-attr]
    for item in items[:20]:
        news_id = item.get("id") if isinstance(item, dict) else None
        if news_id is None:
            continue
        record(f"/api/news/events/{news_id}")

    # 4) 日报正文：列表里每份各导一份
    reports = responses.get("/api/reports")
    report_items = []
    if isinstance(reports, dict):
        data = reports.get("data") if isinstance(reports.get("data"), dict) else reports
        report_items = list((data or {}).get("items") or [])  # type: ignore[union-attr]
    for item in report_items[:30]:
        trade_date = item.get("trade_date") if isinstance(item, dict) else None
        if not trade_date:
            continue
        record(f"/api/reports/{trade_date}")

    # 5) 基金画像：基金池里的代码一次取全
    funds = responses.get("/api/funds")
    codes: list[str] = []
    if isinstance(funds, dict):
        data = funds.get("data") if isinstance(funds.get("data"), dict) else funds
        codes = [str(code) for code in ((data or {}).get("codes") or [])]  # type: ignore[union-attr]
    if codes:
        joined = ",".join(codes)
        record(
            "/api/funds/profiles",
            {"codes": joined},
            key=f"/api/funds/profiles?codes={quote(joined, safe='')}",
        )

    # 6) 模拟仓个股明细
    accounts = responses.get("/api/sim/accounts")
    sim_codes: list[str] = []
    if isinstance(accounts, dict):
        data = accounts.get("data") if isinstance(accounts.get("data"), dict) else accounts
        for account in (data or {}).get("accounts") or []:  # type: ignore[union-attr]
            for holding in account.get("positions") or []:
                code = str(holding.get("code") or "").strip()
                if code and code not in sim_codes:
                    sim_codes.append(code)
    for code in sim_codes[:40]:
        record("/api/sim/position", {"code": code})

    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "responses": responses,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    size_mb = OUTPUT.stat().st_size / 1024 / 1024
    print(f"写出 {OUTPUT.relative_to(ROOT)}：{len(responses)} 个响应，{size_mb:.2f} MB")
    if failures:
        print(f"跳过 {len(failures)} 个端点：")
        for line in failures[:20]:
            print("  -", line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
