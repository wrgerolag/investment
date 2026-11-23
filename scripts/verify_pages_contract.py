"""页面级前后端契约冒烟（只读，连本地库）。

前端 17 个页面消费的只读端点都在这里逐一请求一遍，检查：
1. HTTP 200；
2. 响应信封/裸 JSON 形状正确；
3. **页面实际读取的关键字段存在**（字段名变更或后端漏返回，都是这类
   检查发现的——历史上出现过 `saved → plans`、恒「—」的名称列等）。

用法（项目根目录）：
    python scripts/verify_pages_contract.py
    python scripts/verify_pages_contract.py --json   # 输出机器可读结果

只读：不发任何写请求、不启后台任务、不落库。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# `python scripts/xxx.py` 时 sys.path[0] 是 scripts/，需显式补项目根
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.web.api import router as api_router
from app.web.api_evidence import router as evidence_router
from app.web.api_pages import router as pages_router
from app.web.routes import router as legacy_router

# (名称, 路径, 形状, 必须存在的键, 备注)
# 形状：envelope = {data, meta}；raw = 旧看板裸 JSON
CHECKS: list[tuple[str, str, str, tuple[str, ...], str]] = [
    ("总览·新鲜度", "/api/freshness", "envelope", ("level", "message", "sources"), "四源分源快照"),
    ("总览·持仓", "/api/positions", "raw", ("total_value", "positions"), "旧看板复用"),
    ("总览·温度历史", "/api/score?days=30", "raw", (), "ScorePoint 列表"),
    ("总览·交易日历", "/api/calendar/today", "raw", (), "当日是否开市"),
    ("总览·组合建议", "/api/portfolio-advice", "envelope", ("suggestions", "drawdown_protect"), "F-TB2 风控"),
    ("总览·跟踪建议", "/api/tracking", "envelope", ("items", "generated_at"), "卖出/加仓/减仓"),
    # 这两个端点的 data 本身是数组，字段在顶层信封 / 数组元素里
    ("持仓·成交流水", "/api/trades", "envelope", (), "F03 归因字段"),
    ("计划·条件单", "/api/plans", "envelope", (), "按 kind 过滤"),
    ("计划·可执行方案", "/api/action-plans", "envelope", ("items", "plan_date"), "状态含 skipped/expired"),
    ("计划·任务状态", "/api/plans/generate/status", "envelope", ("running",), "心跳与超时"),
    ("行情·标的列表", "/api/market/instruments", "envelope", ("options", "default_code"), ""),
    ("行情·K线", "/api/market/klines?days=60", "envelope", ("code", "closes", "adjust", "candles"), "复权口径"),
    ("信号", "/api/signals?days=30", "envelope", ("items", "days"), "name 列"),
    ("市场温度明细", "/api/score/detail", "envelope", (), "因子权重"),
    ("基金池", "/api/funds", "envelope", ("codes", "summaries", "screening"), "FundScreeningRow"),
    ("股票池", "/api/stocks", "envelope", ("codes", "summaries", "screening"), ""),
    ("基金资料", "/api/funds/profiles?codes=000001", "envelope", ("items", "missing"), "rules 含过期判定"),
    ("回测", "/api/backtest?days=500", "envelope", ("options", "selected", "params"), "指标平铺"),
    ("选股", "/api/pick?asset_types=stock", "envelope", ("universe", "screen", "plans", "coverage"), "漏斗/参数/4433"),
    ("选基", "/api/pick?asset_types=fund,etf", "envelope", ("universe", "screen", "plans", "coverage", "coverage_warning"), "ETF 覆盖告警"),
    ("模拟仓·账户", "/api/sim/accounts", "envelope", ("accounts", "gate", "benchmark"), "双口径 total_return + unit_nav"),
    ("模拟仓·台账", "/api/sim/journal?days=30", "envelope", (), ""),
    ("模拟仓·审计", "/api/sim/audit?days=30", "envelope", ("findings",), ""),
    ("模拟仓·条件单跟单", "/api/sim/advice", "envelope", ("account", "config", "diagnostics", "orders", "labels"), "过期未触发不入胜率分母 + 短板按显式规则判定"),
    ("消息面·事件", "/api/news/events?limit=5", "envelope", (), ""),
    ("消息面·因子", "/api/news/factor?days=30", "envelope", (), ""),
    ("消息面·因子评估", "/api/news/factor/eval", "envelope", (), "样本不足三件套"),
    ("研究台账", "/api/research/trials?limit=5", "envelope", (), ""),
    ("报告列表", "/api/reports", "envelope", (), ""),
    ("设置", "/api/settings", "envelope", ("targets", "sync_states"), "quality/deepen 已拆为懒加载"),
    ("数据质量", "/api/quality?days=90", "raw", ("行情概览", "是否健康"), "全量体检走 CLI"),
    ("补深进度", "/api/deepen/status", "raw", ("running", "percent"), "按 Tab 懒加载"),
    ("健康检查", "/api/health", "raw", (), "launch.py 用它辨进程"),
    ("同步状态", "/api/sync/status", "envelope", ("running",), ""),
    ("全源刷新状态", "/api/refresh-all/status", "envelope", ("running",), ""),
    ("标的池刷新状态", "/api/universe/refresh/status", "envelope", ("running",), ""),
    ("消息面刷新状态", "/api/news/refresh/status", "envelope", ("running",), ""),
]

# 这些是「页面会读、但顶层键检查覆盖不到」的深层契约
DEEP_CHECKS: list[tuple[str, str, tuple[str, ...]]] = [
    ("/api/pick?asset_types=stock", "screen", ("层级计数", "参数", "说明", "候选")),
    ("/api/pick?asset_types=fund,etf", "screen", ("层级计数", "参数", "说明", "4433口径", "候选")),
    ("/api/portfolio-advice", "", ("suggestions", "risks", "notes", "target_stock_weight", "portfolio_vol_annualized")),
    ("/api/settings", "", ("targets", "schedule", "sync_states", "data_sources")),
]


def build_client() -> TestClient:
    app = FastAPI()
    app.state.settings = load_settings()
    for router in (legacy_router, api_router, pages_router, evidence_router):
        app.include_router(router)
    return TestClient(app)


def _body(response: Any, shape: str) -> Any:
    payload = response.json()
    if shape == "envelope":
        if not isinstance(payload, dict) or "data" not in payload:
            raise ValueError(f"响应不是 {{data, meta}} 信封：{str(payload)[:160]}")
        if "meta" not in payload:
            raise ValueError("信封缺 meta 键")
        return payload["data"]
    return payload


def run() -> tuple[list[dict[str, Any]], int]:
    client = build_client()
    results: list[dict[str, Any]] = []

    for name, path, shape, keys, note in CHECKS:
        item: dict[str, Any] = {"name": name, "path": path, "ok": False, "detail": ""}
        try:
            response = client.get(path, timeout=120)
            if response.status_code != 200:
                item["detail"] = f"HTTP {response.status_code}: {response.text[:160]}"
            else:
                body = _body(response, shape)
                if keys and not isinstance(body, dict):
                    # 不能静默跳过：数组响应里查字段等于什么都没查
                    item["detail"] = f"期望对象字段 {keys}，实际 data 是 {type(body).__name__}"
                else:
                    missing = [key for key in keys if key not in body]
                    if missing:
                        item["detail"] = f"缺字段 {missing}"
                    else:
                        item["ok"] = True
                        item["detail"] = (
                            f"keys={len(body)}" if isinstance(body, dict) else f"type={type(body).__name__}"
                        )
        except Exception as exc:  # noqa: BLE001 - 冒烟要把异常当失败，不要中断
            item["detail"] = f"{type(exc).__name__}: {exc}"
        if note:
            item["note"] = note
        results.append(item)

    for path, parent, keys in DEEP_CHECKS:
        item = {"name": f"深层字段 {path}", "path": path, "ok": False, "detail": ""}
        try:
            response = client.get(path, timeout=120)
            body = _body(response, "envelope")
            target = body.get(parent) if parent else body
            if not isinstance(target, dict):
                item["detail"] = f"{parent or 'data'} 不是对象：{type(target).__name__}"
            else:
                missing = [key for key in keys if key not in target]
                item["ok"] = not missing
                item["detail"] = (
                    f"缺字段 {missing}" if missing else f"命中 {len(keys)}/{len(keys)}"
                )
        except Exception as exc:  # noqa: BLE001
            item["detail"] = f"{type(exc).__name__}: {exc}"
        results.append(item)

    # /api/pick 的漏斗计数 / 评分参数 / 候选 4433 标注（019 后页面新增消费）
    pick_checks = (
        ("选股", "/api/pick?asset_types=stock", False),
        ("选基", "/api/pick?asset_types=fund,etf", True),
    )
    need_counts = ("池子总数", "收益字段缺失未入SQL", "窗口过滤剔除", "反追高剔除", "截断后候选")
    need_params = (
        "风险指标窗口（年）", "最少同类样本", "股票最少历史天数",
        "排除非正常状态", "最短历史日线",
    )
    for label, path, with_4433 in pick_checks:
        item = {"name": f"{label}·漏斗与参数", "path": path, "ok": False, "detail": ""}
        try:
            data = client.get(path, timeout=120).json()["data"]
            screen = data.get("screen") or {}
            counts = screen.get("层级计数") or {}
            params = screen.get("参数") or {}
            missing = [f"层级计数.{k}" for k in need_counts if k not in counts]
            missing += [f"参数.{k}" for k in need_params if k not in params]
            missing += [k for k in ("coverage_warning", "方案口径") if k not in data]
            if with_4433:
                cands = [c for group in (screen.get("候选") or {}).values() for c in group]
                if not cands:
                    missing.append("候选为空（无法校验 4433 标注）")
                else:
                    missing += [
                        f"候选.{k}"
                        for k in (
                            "rank_scope", "rank_as_of", "pass_4433", "rank_note",
                            # 019 后端补齐：「第几名 / 共几只 / 样本天数」
                            "rank_1y", "rank_total_1y", "nav_days",
                        )
                        if k not in cands[0]
                    ]
                if "4433口径" not in screen:
                    missing.append("screen.4433口径")
            item["ok"] = not missing
            item["detail"] = f"缺 {missing}" if missing else "漏斗/参数/4433 标注齐全"
        except Exception as exc:  # noqa: BLE001
            item["detail"] = f"{type(exc).__name__}: {exc}"
        results.append(item)

    # 数组型响应的元素字段（顶层检查覆盖不到）：F03 成交归因 4 字段
    item = {"name": "成交流水元素字段", "path": "/api/trades", "ok": False, "detail": ""}
    try:
        rows = client.get("/api/trades", timeout=120).json()["data"]
        if not isinstance(rows, list) or not rows:
            item["ok"] = True
            item["detail"] = "暂无成交记录，跳过元素检查"
        else:
            keys = ("plan_id", "suggested_price", "slippage_pct", "exec_source")
            missing = [key for key in keys if key not in rows[0]]
            item["ok"] = not missing
            item["detail"] = f"缺字段 {missing}" if missing else "F03 四字段齐全"
    except Exception as exc:  # noqa: BLE001
        item["detail"] = f"{type(exc).__name__}: {exc}"
    results.append(item)

    client.close()
    return results, sum(1 for item in results if not item["ok"])


def main() -> int:
    parser = argparse.ArgumentParser(description="页面级前后端契约冒烟")
    parser.add_argument("--json", action="store_true", help="输出 JSON 而不是表格")
    args = parser.parse_args()

    results, failed = run()
    if args.json:
        print(json.dumps({"total": len(results), "failed": failed, "items": results}, ensure_ascii=False, indent=2))
    else:
        for item in results:
            flag = "PASS" if item["ok"] else "FAIL"
            print(f"[{flag}] {item['name']:<24} {item['path']:<48} {item['detail']}")
        print(f"\n合计 {len(results)} 项，失败 {failed} 项。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
