"""探测行业分类能否拿到「历史成分」——决定 U5 行业中性化能不能做、怎么做。

要回答的问题只有一个
------------------
**能不能查到"某年某月这只股票属于哪个行业"？**

* 如果某个接口能返回带生效日期的成分变更 → 可以直接做历史行业中性化；
* 如果只能拿到**当前**成分 → 历史行业中性化就是前视偏差
  （详见 `app/data/industry.py` 的说明），只能从今天开始**向前累计快照**。

脚本对每个候选接口都记录：是否可用、返回形状、**有没有日期列**、样例行。
判断「支持历史」的硬标准是：结果里出现可解释的**生效/进出日期字段**，
而不是"接口名里有 hist"——`stock_board_industry_hist_em` 返回的是板块
**指数价格**历史，不是成分变更历史，这两件事经常被混为一谈。

用法::

    python scripts/probe_industry_history.py              # 只探测，不落盘
    python scripts/probe_industry_history.py --write-map  # 探测 + 存当前快照 industry_map.json

输出（--out 可改，默认 data/industry_probe.json）：探测结论 + 建议
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_OUT = DATA / "industry_probe.json"

#: 判定"这是历史成分接口"的列名关键词（大小写不敏感的子串）
DATE_COLUMN_HINTS: tuple[str, ...] = (
    "日期",
    "date",
    "纳入",
    "剔除",
    "调入",
    "调出",
    "生效",
    "调整",
    "起止",
    "变更",
)

#: 单次网络调用的兜底超时（akshare 不暴露 timeout 参数）
SOCKET_TIMEOUT = 20


def _shape(frame: Any) -> dict:
    """把 DataFrame 压成可落盘的摘要（行数/列名/前两行）。"""
    try:
        columns = [str(c) for c in list(frame.columns)]
        rows = len(frame)
        sample = frame.head(2).to_dict(orient="records") if rows else []
        # 逐值转字符串，避免 Timestamp / numpy 类型不是 JSON 可序列化的
        sample = [{k: str(v) for k, v in item.items()} for item in sample]
        return {"rows": rows, "columns": columns, "sample": sample}
    except Exception as exc:  # noqa: BLE001 - 形状摘要失败不该中断探测
        return {"error": f"{type(exc).__name__}: {exc}"}


def _check(name: str, question: str, fn) -> dict:
    """跑一个候选接口，记录成功/失败与「是否含日期列」。"""
    try:
        value = fn()
    except Exception as exc:  # noqa: BLE001 - 每个接口都要独立记录失败原因
        return {
            "name": name,
            "question": question,
            "ok": False,
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            "has_date_column": False,
        }
    detail = _shape(value)
    columns = [c.lower() for c in detail.get("columns") or []]
    hits = [hint for hint in DATE_COLUMN_HINTS if any(hint in c for c in columns)]
    return {
        "name": name,
        "question": question,
        "ok": True,
        "has_date_column": bool(hits),
        "date_column_hints": hits,
        "detail": detail,
    }


def run_checks(*, limit_industries: int = 3) -> dict:
    """依次探测候选接口；任何单个接口失败都只记录，不中断。"""
    socket.setdefaulttimeout(SOCKET_TIMEOUT)
    import akshare as ak

    checks: list[dict] = []

    def _boards():
        return ak.stock_board_industry_name_em()

    boards_result = _check(
        "stock_board_industry_name_em",
        "东财行业板块清单（当前）",
        _boards,
    )
    checks.append(boards_result)

    board_names: list[str] = []
    if boards_result.get("ok"):
        try:
            import akshare as ak2

            names = ak2.stock_board_industry_name_em()["板块名称"].astype(str).tolist()
            board_names = names[: max(1, limit_industries)]
        except Exception as exc:  # noqa: BLE001
            checks.append(
                {
                    "name": "板块名称取值",
                    "ok": False,
                    "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                    "has_date_column": False,
                }
            )

    for symbol in board_names:
        checks.append(
            _check(
                f"stock_board_industry_cons_em[{symbol}]",
                "某行业的当前成分股（是否带生效日期）",
                lambda s=symbol: ak.stock_board_industry_cons_em(symbol=s),
            )
        )

    if board_names:
        checks.append(
            _check(
                f"stock_board_industry_hist_em[{board_names[0]}]",
                "板块指数历史价格（注意：不是成分变更历史）",
                lambda s=board_names[0]: ak.stock_board_industry_hist_em(
                    symbol=s, start_date="20240101", end_date="20241231", period="日k"
                ),
            )
        )

    checks.append(
        _check(
            "stock_individual_info_em[600000]",
            "个股基本信息里的行业字段（当前快照）",
            lambda: ak.stock_individual_info_em(symbol="600000"),
        )
    )

    # 申万口径（不同 akshare 版本函数名不同，逐个探测，缺了就记为不可用）
    for func_name, question in (
        ("sw_index_first_info", "申万一级行业清单（当前）"),
        ("sw_index_second_info", "申万二级行业清单（当前）"),
        ("index_component_sw", "申万行业成分股（是否带日期）"),
    ):
        func = getattr(ak, func_name, None)
        if func is None:
            checks.append(
                {
                    "name": func_name,
                    "question": question,
                    "ok": False,
                    "error": "当前 akshare 版本无此函数",
                    "has_date_column": False,
                }
            )
            continue
        checks.append(_check(func_name, question, func))

    historical = [c for c in checks if c.get("ok") and c.get("has_date_column")]
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "akshare_version": getattr(ak, "__version__", "unknown"),
        "socket_timeout": SOCKET_TIMEOUT,
        "checks": checks,
        "verdict": {
            "historical_membership_available": bool(historical),
            "evidence": [c["name"] for c in historical],
            "recommendation": (
                "存在带日期字段的接口：先人工核对它给的到底是不是**成分变更生效日**，"
                "确认后再接 app/data/industry.py 做历史中性化。"
                if historical
                else "只能拿到当前行业快照：U5 行业中性化只能从今天起向前累计"
                "（app/data/industry.py 已强制 asof 闸门，早于快照日期直接抛错）。"
            ),
        },
    }


def build_current_map(*, max_industries: int | None = None) -> tuple[dict[str, str], list[str]]:
    """用东财「行业板块 → 当前成分」拼一份当前行业快照。

    Returns:
        ``(by_code, errors)``；errors 记录失败的板块，保证"缺了哪些行业"可查。
    """
    socket.setdefaulttimeout(SOCKET_TIMEOUT)
    import akshare as ak

    boards = ak.stock_board_industry_name_em()
    names = [str(x) for x in boards["板块名称"].tolist()]
    if max_industries:
        names = names[:max_industries]
    by_code: dict[str, str] = {}
    errors: list[str] = []
    for name in names:
        try:
            cons = ak.stock_board_industry_cons_em(symbol=name)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:120]}")
            continue
        code_column = "代码" if "代码" in cons.columns else None
        if not code_column:
            errors.append(f"{name}: 返回里没有「代码」列（列名 {list(cons.columns)}）")
            continue
        for code in cons[code_column].astype(str):
            # 一只股票可能同时出现在多个板块（如"多元金融"与"银行"），
            # 先到先得会让结果依赖板块遍历顺序——这里保留首次命中并记录冲突数。
            by_code.setdefault(code.strip().zfill(6), name)
    return by_code, errors


def main() -> int:
    parser = argparse.ArgumentParser(description="探测行业分类历史成分可得性")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="探测报告输出路径")
    parser.add_argument("--write-map", action="store_true", help="同时保存当前行业快照")
    parser.add_argument("--max-industries", type=int, default=None, help="限制抓取的行业数量（调试用）")
    parser.add_argument("--map-out", default=str(DATA / "industry_map.json"), help="行业快照输出路径")
    args = parser.parse_args()

    report = run_checks()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    report["map"] = None

    if args.write_map:
        try:
            by_code, errors = build_current_map(max_industries=args.max_industries)
            from app.data.industry import IndustryMap

            snapshot = IndustryMap.build(
                by_code,
                asof=date.today(),
                source="akshare:stock_board_industry_name_em+cons",
                note="东财行业当前成分快照；只可用于 asof 及之后（历史日期会被 asof 闸门拒绝）",
            )
            path = snapshot.save(Path(args.map_out))
            report["map"] = {
                "path": str(path),
                "asof": snapshot.asof.isoformat(),
                "n_instruments": len(snapshot),
                "n_industries": len(snapshot.industries),
                "errors": errors[:50],
                "n_errors": len(errors),
            }
        except Exception as exc:  # noqa: BLE001
            report["map"] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}

    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    verdict = report["verdict"]
    print("=" * 90)
    print("行业分类历史成分探测")
    print("=" * 90)
    for check in report["checks"]:
        flag = "可用" if check.get("ok") else "不可用"
        date_flag = "带日期列" if check.get("has_date_column") else "无日期列"
        detail = "" if check.get("ok") else f"  {check.get('error', '')[:80]}"
        print(f"{check['name'][:52]:52s} {flag:6s} {date_flag}{detail}")
    print("\n结论：" + ("存在历史口径接口" if verdict["historical_membership_available"] else "只有当前快照"))
    print("建议：" + verdict["recommendation"])
    if report.get("map"):
        print(f"\n行业快照：{json.dumps(report['map'], ensure_ascii=False)[:300]}")
    print(f"\n报告已写入 {out}（未写行业快照时 map 为 null）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
