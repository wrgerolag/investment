"""基线快照：证明重构只改结构、不改结论。

为什么需要它：
    036（身份）会改 daily_bars 的唯一键、037 会换复权口径、038 会加实验臂。
    任何一步出错，曲线数字都会变，但"变了"本身不能说明是修好了还是改坏了。
    先落一份基线，之后每次重构都跑 --check：数字动了就是"发现"，
    由人判断这是预期变化还是回归。

用法：
    python -m scripts.golden --update           # 生成/更新 data/golden/baseline.json
    python -m scripts.golden --check            # 比对；回测/模拟仓不一致 → 退出码 1
    python -m scripts.golden --check --strict   # API 漂移也算失败

注意：
    API 哈希依赖库内最新数据，每天同步后必然漂移，默认只警告。
    回测与模拟仓净值只依赖历史行，必须严格一致（容差 1e-6）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

BASELINE = Path("data/golden/baseline.json")
PREVIOUS = Path("data/golden/baseline.prev.json")
TOLERANCE = 1e-6
ROUND_DIGITS = 6

BACKTESTS: list[dict[str, str]] = [
    {
        "label": "510300-dual-ma-2020-2024-next_open",
        "code": "510300",
        "strategy": "dual-ma",
        "start": "2020-01-02",
        "end": "2024-12-31",
        "fill": "next_open",
    },
    {
        "label": "510300-dual-ma-2018-2026-close",
        "code": "510300",
        "strategy": "dual-ma",
        "start": "2018-01-02",
        "end": "2026-10-15",
        "fill": "close",
    },
    {
        "label": "000001-dual-ma-2020-2026-next_open",
        "code": "000001",
        "strategy": "dual-ma",
        "start": "2020-01-02",
        "end": "2026-10-15",
        "fill": "next_open",
    },
]

API_ENDPOINTS = [
    "/api/health",
    "/api/positions",
    "/api/quality",
    "/api/sim/accounts",
    "/api/sim/journal?days=30",
    "/api/settings",
    "/api/reports?limit=20",
    "/api/calendar/today",
]

BT_FIELDS = [
    "start",
    "end",
    "trade_count",
    "initial_cash",
    "final_value",
    "total_return",
    "annual_return",
    "max_drawdown",
    "volatility",
    "sharpe",
    "win_rate",
    "benchmark_return",
]


def _num(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        return round(float(value), ROUND_DIGITS)
    if isinstance(value, (int, float)):
        return round(float(value), ROUND_DIGITS)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _git_head() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return out.stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def _backtest_section(settings: Any) -> dict[str, Any]:
    from app.analysis import run_backtest

    items: dict[str, Any] = {}
    for case in BACKTESTS:
        try:
            result = run_backtest(
                settings,
                code=case["code"],
                strategy=case["strategy"],
                start=date.fromisoformat(case["start"]),
                end=date.fromisoformat(case["end"]),
                fill_mode=case["fill"],
            )
        except Exception as error:  # noqa: BLE001
            items[case["label"]] = {"error": f"{type(error).__name__}: {error}"}
            continue
        if result is None:
            items[case["label"]] = {"error": "no-data"}
            continue
        items[case["label"]] = {field: _num(getattr(result, field, None)) for field in BT_FIELDS}
    return items


def _sim_section(settings: Any) -> dict[str, Any]:
    from sqlalchemy import text

    from app.db import transaction

    with transaction(settings=settings) as conn:
        accounts = (
            conn.execute(
                text(
                    "SELECT id, name, strategy, status, cash, equity, last_settle_date"
                    " FROM sim_account ORDER BY id"
                )
            )
            .mappings()
            .all()
        )
        rows = (
            conn.execute(
                text(
                    "SELECT account_id, trade_date, cash, market_value, equity, position_count"
                    " FROM sim_equity ORDER BY account_id, trade_date"
                )
            )
            .mappings()
            .all()
        )

    series: dict[str, list[Any]] = {}
    for row in rows:
        series.setdefault(row["account_id"], []).append(row)

    items: dict[str, Any] = {}
    for acc in accounts:
        points = series.get(acc["id"], [])
        digest = hashlib.sha256()
        for point in points:
            digest.update(
                (
                    f"{point['trade_date']}|{_num(point['cash'])}|{_num(point['market_value'])}"
                    f"|{_num(point['equity'])}|{point['position_count']};"
                ).encode("utf-8")
            )
        items[acc["id"]] = {
            "name": acc["name"],
            "strategy": acc["strategy"],
            "status": acc["status"],
            "cash": _num(acc["cash"]),
            "equity": _num(acc["equity"]),
            "last_settle_date": str(acc["last_settle_date"]) if acc["last_settle_date"] else None,
            "equity_points": len(points),
            "first_date": str(points[0]["trade_date"]) if points else None,
            "last_date": str(points[-1]["trade_date"]) if points else None,
            "digest": digest.hexdigest()[:16],
        }
    return items


# 这些键每次请求都会变（服务器时间戳），不能进哈希
VOLATILE_KEYS = frozenset({"server_time", "generated_at", "duration_ms", "elapsed_ms"})


def _normalize(value: Any) -> Any:
    """把响应整理成与请求时刻无关的规范形式。

    为什么要排序列表：Python 的 set 迭代顺序受 PYTHONHASHSEED 影响，
    同一份数据两次进程启动可能给出不同的顺序，直接哈希会天天误报。
    排序后只比内容不比顺序；顺序本身由回测段和 sim 段的 ORDER BY 序列守着。
    """
    if isinstance(value, dict):
        result = {}
        for key in sorted(value, key=str):
            if str(key) in VOLATILE_KEYS:
                continue
            result[str(key)] = _normalize(value[key])
        return result
    if isinstance(value, list):
        items = [_normalize(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True))
    if isinstance(value, (Decimal, float)):
        return round(float(value), ROUND_DIGITS)
    if isinstance(value, (int, str, bool)) or value is None:
        return value
    return str(value)


def _api_section(settings: Any) -> dict[str, Any]:
    from fastapi.testclient import TestClient

    from app.web.app import create_app

    client = TestClient(create_app(settings))
    items: dict[str, Any] = {}
    for path in API_ENDPOINTS:
        try:
            response = client.get(path)
        except Exception as error:  # noqa: BLE001
            items[path] = {"error": f"{type(error).__name__}: {error}"}
            continue
        try:
            payload: Any = response.json()
        except Exception:  # noqa: BLE001
            payload = response.text
        blob = json.dumps(
            _normalize(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        items[path] = {
            "status": response.status_code,
            "bytes": len(blob.encode("utf-8")),
            "sha": hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16],
        }
    return items


def _diff(expected: Any, actual: Any, path: str, out: list[str]) -> None:
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(set(expected) | set(actual), key=str):
            if key not in expected:
                out.append(f"{path}.{key}: 基线缺失，现状={actual[key]!r}")
            elif key not in actual:
                out.append(f"{path}.{key}: 现状缺失，基线={expected[key]!r}")
            else:
                _diff(expected[key], actual[key], f"{path}.{key}", out)
        return
    if (
        isinstance(expected, (int, float))
        and isinstance(actual, (int, float))
        and not isinstance(expected, bool)
        and not isinstance(actual, bool)
    ):
        if abs(float(expected) - float(actual)) > TOLERANCE:
            out.append(f"{path}: 基线={expected} 现状={actual}")
        return
    if expected != actual:
        out.append(f"{path}: 基线={expected!r} 现状={actual!r}")


def _report(title: str, diffs: list[str]) -> None:
    if not diffs:
        print(f"  [OK] {title}")
        return
    print(f"  [DIFF] {title}（{len(diffs)} 处）")
    for line in diffs[:20]:
        print(f"        {line}")
    if len(diffs) > 20:
        print(f"        … 另有 {len(diffs) - 20} 处")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="重构基线快照（回测 + 模拟仓净值 + 只读 API）")
    parser.add_argument("--check", action="store_true", help="与基线比对")
    parser.add_argument("--update", action="store_true", help="生成或更新基线")
    parser.add_argument("--strict", action="store_true", help="API 漂移也判失败")
    parser.add_argument("--no-api", action="store_true", help="跳过 API 段（不起 FastAPI）")
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    args = parser.parse_args(argv)

    if not args.check and not args.update:
        parser.error("需要 --update 或 --check 之一")

    from app.config import load_settings

    settings = load_settings()

    print("[1/3] 回测")
    backtests = _backtest_section(settings)
    for label, payload in backtests.items():
        if "error" in payload:
            print(f"  [FAIL] {label}: {payload['error']}")
        else:
            print(
                f"  {label}: 收益 {payload['total_return']:.4f} 回撤 {payload['max_drawdown']:.4f}"
                f" 夏普 {payload['sharpe']} 交易 {payload['trade_count']}"
            )

    print("[2/3] 模拟仓净值")
    sim = _sim_section(settings)
    for account_id, payload in sim.items():
        print(
            f"  {account_id}: {payload['equity_points']} 天 {payload['first_date']}~{payload['last_date']}"
            f" 权益 {payload['equity']} digest {payload['digest']}"
        )

    api: dict[str, Any] = {}
    if not args.no_api:
        print("[3/3] 只读 API")
        api = _api_section(settings)
        for path, payload in api.items():
            print(f"  {path}: {payload.get('status')} {payload.get('bytes')}B {payload.get('sha')}")

    snapshot = {
        "generated_at": date.today().isoformat(),
        "git_head": _git_head(),
        "tolerance": TOLERANCE,
        "backtests": backtests,
        "sim": sim,
        "api": api,
    }

    path: Path = args.baseline
    if args.update:
        if path.exists():
            PREVIOUS.parent.mkdir(parents=True, exist_ok=True)
            PREVIOUS.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"旧基线备份到 {PREVIOUS}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        print(f"基线已写入 {path}（git {snapshot['git_head']}）")
        return 0

    if not path.exists():
        print(f"基线不存在：{path}，请先跑 --update")
        return 2

    expected = json.loads(path.read_text(encoding="utf-8"))

    hard: list[str] = []
    soft: list[str] = []
    for section, target in (("backtests", hard), ("sim", hard), ("api", soft)):
        diffs: list[str] = []
        _diff(expected.get(section, {}), snapshot.get(section, {}), section, diffs)
        _report(section, diffs)
        target.extend(diffs)

    print()
    if hard:
        print(f"结论：结论变了（{len(hard)} 处硬差异）——先判断是预期变化还是回归，再 --update")
        return 1
    if soft and args.strict:
        print(f"结论：API 漂移 {len(soft)} 处（--strict 判失败）")
        return 1
    if soft:
        print(f"结论：结论未变；API 有 {len(soft)} 处漂移（数据更新导致，非失败）")
        return 0
    print("结论：与基线完全一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
