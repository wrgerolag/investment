"""模拟仓、报告、设置、以及**证据层**的只读数据出口。

与 `api_pages.py` 分工：那里是行情 / 信号 / 温度 / 基金 / 回测 / 选股，
这里是模拟仓、台账、报告、设置，以及 v1.1 新增的消息面与闸门。

证据层的四条口径（与 docs/design/design-spec.html §14.6 一致，前端照此渲染）
==========================================================================
1. **拿不到就给 null，不补 0**：n_events 不达标的交易日不写 news_factor，
   所以 `news/factor.today` 可以是 null；0 会被读成「中性」，那是伪造数据。
2. **一条事件不构成一天**：`market_factor` 在单条事件时恒等于 ±1.0。
   样本天数、因子序列、闸门、评估全部只认
   `news_factor.sample_days()`（当前提示词版本 + 当天事件数 ≥ 2）。
   曾经各查各的，财经早餐的逐日汇总帖把样本注水到 260 天、闸门假性通过。
3. **闸门是 2 项前置 + 3 条否决线**：前置（样本 / 标注）不足时，
   三条否决线 `status=insufficient`、`current=null`，界面显示「—」而不是 ✗。
4. **审计的 severity 由服务端算**，严重度映射只在这里定义一次。
"""

from __future__ import annotations

import dataclasses
import json
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.config import normalize_code
from app.db import fetch_scalar, get_engine, read_df
from app.models import research_trial
from app.web.api import fail, ok
from app.web.api_pages import _clean, _internal_error, _settings

router = APIRouter(prefix="/api", tags=["evidence"])

#: 市场级因子在 news_factor.factor 列上的键（与 app.analysis.news_factor 一致）
MARKET_FACTOR_KEY = "market_dir"

#: 闸门看的试验对象（与 app.analysis.news_factor.GATE_SUBJECT 一致）
GATE_SUBJECT = "news_event"

#: 三类矛盾的严重度：**服务端算**，前端不猜
AUDIT_SEVERITY = {
    "target_up_no_action": "high",
    "exit_but_bought": "high",
    "target_up_but_sold": "medium",
}

#: 预登记否决线（事后改阈值等于自欺，所以只在这里定义一次）
THRESHOLDS = {
    "ic_min": 0.03,
    "p_max": 0.10,
    "precision_min": 0.70,
    "min_sample_days": 30,
    "min_labeled": 30,
}


def _records(frame: Any) -> list[dict[str, Any]]:
    """DataFrame → 干净的字典列表（日期 / NaN 都在 _clean 里处理）。"""
    if frame is None or getattr(frame, "empty", True):
        return []
    return [_record(row) for row in frame.to_dict("records")]


def _record(row: Any) -> dict[str, Any]:
    """单行（RowMapping / dict）→ 干净 dict，与 _records 同口径。"""
    return {str(key): _clean(str(key), value) for key, value in dict(row).items()}


def _model_dict(value: Any) -> Any:
    """pydantic BaseModel / dataclass → 干净 dict。

    **不能直接 `_clean()`**：`_clean` 对不认识的类型会 `str()` 化，
    于是 `settings.data_sources` 会变成一整行 repr 字符串
    （`priority=['baostock', ...]`），前端按对象渲染就全乱。
    配置区全是 pydantic BaseModel，`model_dump(mode="json")` 才是正确出口。
    """
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return _clean("model", dump(mode="json"))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _clean("model", dataclasses.asdict(value))
    return _clean("model", value)


#: 需要在响应里打码的字段名（小写匹配）。`data_sources` 里可能带同花顺 api_key。
_SECRET_KEYS = ("api_key", "apikey", "token", "secret", "password", "passwd")


def _mask_secrets(value: Any) -> Any:
    """递归把密钥字段打码（保留末 4 位，便于确认"配的是哪一把"）。

    为什么不把整份 `data_sources` 原样返回：前端只用 priority / interval /
    retries / timeout，**从不使用 api_key**，但 pydantic dump 会把
    `sk-fuyao-…` 原样送进浏览器（页面脚本、浏览器扩展、调试面板都能读）。
    本地单用户也没有理由把密钥摊在响应里。
    """
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, item in value.items():
            if (
                str(key).lower() in _SECRET_KEYS
                and isinstance(item, str)
                and item.strip()
            ):
                # 短密钥不留尾 4 位：8 位的值露一半等于没打码
                secret = item.strip()
                masked[key] = f"****{secret[-4:]}" if len(secret) >= 12 else "****"
            else:
                masked[key] = _mask_secrets(item)
        return masked
    if isinstance(value, list):
        return [_mask_secrets(item) for item in value]
    return value


def _as_dict(value: Any) -> Any:
    """dataclass / 对象 → 字典。不认识就原样返回，交给 _clean 兜底。"""
    if value is None or isinstance(value, (str, int, float, bool, list, dict)):
        return value
    if hasattr(value, "to_dict"):
        try:
            return _clean("", value.to_dict())
        except Exception:  # noqa: BLE001
            pass
    if hasattr(value, "__dict__"):
        return _clean("", dict(vars(value)))
    return _clean("", value)


def _json_field(value: Any) -> Any:
    """JSON 列可能是字符串也可能是 dict（PG 会返回 dict）。"""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:  # noqa: BLE001
            return None
    return value


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 闸门：D 账户为什么没启动
# ---------------------------------------------------------------------------


def _gate(settings: Any) -> dict[str, Any]:
    """2 项前置 + 3 条否决线。

    前置不足时后三项**不判定**：`status=insufficient`、`current=null`。
    否则用户会看到「3/5 达成」这类把未判定算成通过的自相矛盾文案。

    `sample_days` 走 `news_factor.sample_days()` —— 与页面 KPI、评估同一个数，
    口径只允许有一处定义（历史上这里各查各的，导致闸门被单条汇总帖注满）。
    """
    from app.analysis.news_factor import sample_days as real_sample_days

    sample_days = real_sample_days(settings)

    rows = _records(
        read_df(
            text(
                """
                SELECT id, verdict, result_json, created_at FROM research_trial
                WHERE subject = :subject ORDER BY created_at DESC LIMIT 1
                """
            ),
            {"subject": GATE_SUBJECT},
        )
    )
    trial = rows[0] if rows else None
    result: dict[str, Any] = _json_field(trial.get("result_json")) if trial else None
    result = result if isinstance(result, dict) else {}

    def pick(*keys: str) -> float | None:
        for key in keys:
            value = result.get(key)
            if isinstance(value, (int, float)):
                return float(value)
        return None

    labeled = pick("标注条数", "labeled_count", "n_labels", "labels")
    ic = pick("IC（时序）", "ic", "IC")
    p_value = pick("p（近似）", "p")
    precision = pick("precision", "命中率", "精确率")

    prereq_ok = sample_days >= THRESHOLDS["min_sample_days"] and (
        labeled is not None and labeled >= THRESHOLDS["min_labeled"]
    )
    labeled_status = (
        "insufficient" if labeled is None else ("pass" if labeled >= THRESHOLDS["min_labeled"] else "fail")
    )

    def status(current: float | None, ok: bool) -> str:
        if not prereq_ok or current is None:
            return "insufficient"
        return "pass" if ok else "fail"

    reasons: list[dict[str, Any]] = [
        {
            "key": "sample_days",
            "threshold": THRESHOLDS["min_sample_days"],
            "current": sample_days,
            "status": "pass" if sample_days >= THRESHOLDS["min_sample_days"] else "fail",
            "unit": "days",
        },
        {
            "key": "labeled_count",
            "threshold": THRESHOLDS["min_labeled"],
            "current": None if labeled is None else int(labeled),
            "status": labeled_status,
            "unit": "count",
        },
        {
            "key": "ic",
            "threshold": THRESHOLDS["ic_min"],
            "current": None if (not prereq_ok or ic is None) else round(abs(ic), 4),
            "status": status(ic, ic is not None and abs(ic) >= THRESHOLDS["ic_min"]),
            "unit": "ratio",
        },
        {
            "key": "p",
            "threshold": THRESHOLDS["p_max"],
            "current": None if (not prereq_ok or p_value is None) else round(p_value, 4),
            "status": status(p_value, p_value is not None and p_value < THRESHOLDS["p_max"]),
            "unit": "ratio",
        },
        {
            "key": "precision",
            "threshold": THRESHOLDS["precision_min"],
            "current": None if (not prereq_ok or precision is None) else round(precision, 4),
            "status": status(precision, precision is not None and precision >= THRESHOLDS["precision_min"]),
            "unit": "ratio",
        },
    ]

    if trial is None:
        state = "unconfigured"
    elif str(trial.get("verdict")) != "pass":
        state = "not_passed"
    else:
        # 闸门已过，再看账户是不是被用户在配置里关掉了
        enabled = True
        try:
            from app.sim.runner import SimRunner

            status_payload = SimRunner(settings).status()
            for account in status_payload.get("accounts", []):
                identifier = str(account.get("id") or account.get("account_id") or "")
                if identifier == "D-news-event" or "news" in identifier.lower():
                    enabled = bool(account.get("enabled", True))
        except Exception:  # noqa: BLE001
            enabled = True
        state = "running" if enabled else "stopped"

    return {"state": state, "reasons": reasons, "trial_id": trial.get("id") if trial else None}


# ---------------------------------------------------------------------------
# 模拟仓
# ---------------------------------------------------------------------------


@router.get("/sim/accounts")
def sim_accounts(request: Request) -> JSONResponse:
    """模拟账户 + D 账户闸门 + 基准代码。

    D 账户即使未装配也要出现在列表里（`enabled: false`），
    「少一行」会让人以为系统漏了，而实际是闸门没过——这两件事必须分得开。
    """
    settings = _settings(request)
    try:
        from app.sim.metrics import compare_accounts
        from app.sim.runner import SimRunner

        runner = SimRunner(settings)
        status = runner.status()
        accounts = _clean("accounts", status.get("accounts", [])) or []
        # PerformanceMetrics 有 to_dict()，必须先转字典再序列化——
        # 直接把 dataclass 丢给 _clean 会被 str() 成一行字，前端就拿不到字段了
        metrics_by_id: dict[str, Any] = {}
        for item in compare_accounts(settings) or []:
            payload = item.to_dict() if hasattr(item, "to_dict") else item
            if isinstance(payload, dict):
                metrics_by_id[str(payload.get("account_id") or "")] = _clean("metrics", payload)

        merged: list[dict[str, Any]] = []
        for account in accounts:
            if not isinstance(account, dict):
                continue
            identifier = str(account.get("id") or account.get("account_id") or "")
            item = dict(account)
            item["account_id"] = identifier
            # enabled 由账户 status 派生：active = 运行中，paused/closed = 停用。
            # 前端 Sim 页的「状态」列只读 enabled，不读 status——
            # 这里补上，否则真实账户永远显示「运行中」。
            item["enabled"] = str(item.get("status") or "active") == "active"
            item["metrics"] = metrics_by_id.get(identifier)
            merged.append(item)

        has_news = any("news" in str(item["account_id"]).lower() for item in merged)
        if not has_news:
            merged.append(
                {
                    "account_id": "D-news-event",
                    "id": "D-news-event",
                    "name": "D · 事件驱动（未装配）",
                    "enabled": False,
                    "metrics": None,
                }
            )

        return ok(
            {
                "accounts": merged,
                "event_account_blocked": bool(getattr(runner, "event_account_blocked", False)),
                "gate": _gate(settings),
                "benchmark": _clean("benchmark", settings.simulation.benchmark),
            }
        )
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.accounts", error)


@router.get("/paper/status")
def paper_status(request: Request) -> JSONResponse:
    """纸面台账状态：最后快照、落后交易日、缺口、可补日。"""
    settings = _settings(request)
    try:
        from app.analysis import paper_tracking

        return ok(paper_tracking.status(settings))
    except Exception as error:  # noqa: BLE001
        return _internal_error("paper.status", error)


@router.post("/paper/catch-up")
def paper_catch_up(request: Request) -> JSONResponse:
    """一键补齐：按交易日重放模拟仓结算，再补纸面快照（幂等）。"""
    settings = _settings(request)
    try:
        from app.analysis import paper_tracking

        return ok(paper_tracking.catch_up(settings))
    except Exception as error:  # noqa: BLE001
        return _internal_error("paper.catch_up", error)


@router.get("/sim/journal")
def sim_journal(
    request: Request,
    account: str = "",
    code: str = "",
    days: int = 30,
    start: str = "",
    end: str = "",
) -> JSONResponse:
    """每日操作台账：当天成交了什么、为什么没成交。"""
    settings = _settings(request)
    try:
        from app.sim.journal import journal_stats, load_journal
        from app.sim.runner import SimRunner

        status = SimRunner(settings).status()
        accounts_meta = [
            {"id": str(item.get("id")), "name": item.get("name"), "strategy": item.get("strategy")}
            for item in (status.get("accounts", []) or [])
        ]
        ids = [item["id"] for item in accounts_meta]
        account_id = account or (ids[0] if ids else "")
        if not account_id:
            return ok({"account": "", "accounts": accounts_meta, "days": [], "stats": {}})

        journals = load_journal(
            settings,
            account_id,
            code=normalize_code(code) if code else None,
            start=_parse_date(start),
            end=_parse_date(end),
            limit_days=max(5, min(int(days), 600)),
        )
        return ok(
            {
                "account": account_id,
                "accounts": accounts_meta,
                "days": _clean("days", [_model_dict(item) for item in (journals or [])]),
                "stats": _clean("stats", journal_stats(journals or []) or {}),
            }
        )
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.journal", error)


@router.get("/sim/position")
def sim_position(request: Request, account: str = "", code: str = "") -> JSONResponse:
    """单个标的在模拟仓里的完整过程。"""
    settings = _settings(request)
    if not code.strip():
        return fail(400, "code_required", "缺少 code 参数")
    try:
        from app.sim.journal import load_position_detail
        from app.sim.runner import SimRunner

        status = SimRunner(settings).status()
        ids = [str(item.get("id")) for item in (status.get("accounts", []) or [])]
        account_id = account or (ids[0] if ids else "")
        detail = load_position_detail(settings, account_id, normalize_code(code))
        return ok({"account": account_id, "code": normalize_code(code), "detail": _model_dict(detail) if detail is not None else None})
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.position", error)


def _positions_with_prices(settings: Any, positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给持仓补最新价与浮动盈亏。

    价格取不到时**退化为成本价**并显式标注 `price_source=cost_fallback`：
    此时浮动盈亏恒为 0，页面必须写明「不是真实盈亏」，不能假装持平
    （与 /sim/position 的 L-11 口径一致）。
    """
    rows = [dict(item) for item in positions]
    if not rows:
        return []
    engine = get_engine(settings)

    # 按 asset_type 分组查：同 6 位代码可能同时是股票与 ETF，必须限定类型，
    # 否则会拿到另一条序列的价格（回测/展示都会错得无声无息）。
    by_type: dict[str, list[str]] = {}
    for item in rows:
        kind = str(item.get("asset_type") or "stock")
        by_type.setdefault(kind, []).append(str(item.get("code") or ""))

    prices: dict[tuple[str, str], dict[str, Any]] = {}
    for kind, codes in by_type.items():
        codes = [code for code in codes if code]
        if not codes:
            continue
        params = {f"c{i}": code for i, code in enumerate(codes)}
        names = ", ".join(f":{key}" for key in params)
        if kind == "fund":
            frame = read_df(
                text(
                    f"""
                    SELECT DISTINCT ON (code) code, unit_nav AS price, nav_date AS price_date
                    FROM fund_nav WHERE code IN ({names})
                    ORDER BY code, nav_date DESC
                    """  # noqa: S608 - 占位符由本函数生成，值全部走参数
                ),
                params,
                engine=engine,
            )
        else:
            frame = read_df(
                text(
                    f"""
                    SELECT DISTINCT ON (code) code, close AS price, trade_date AS price_date
                    FROM daily_bars WHERE asset_type = :kind AND code IN ({names})
                    ORDER BY code, trade_date DESC
                    """  # noqa: S608 - 同上
                ),
                {**params, "kind": kind},
                engine=engine,
            )
        for record in frame.to_dict("records"):
            prices[(str(record["code"]), kind)] = {
                "price": float(record["price"]),
                "price_date": _clean("price_date", record.get("price_date")),
            }

    for item in rows:
        kind = str(item.get("asset_type") or "stock")
        shares = float(item.get("shares") or 0)
        cost_price = float(item.get("cost_price") or 0)
        quote = prices.get((str(item.get("code") or ""), kind))
        last_price = quote["price"] if quote else None
        market_value = shares * (last_price if last_price is not None else cost_price)
        cost_amount = shares * cost_price
        item.update(
            {
                "last_price": last_price,
                "price_date": quote["price_date"] if quote else None,
                "price_source": "market" if quote else "cost_fallback",
                "market_value": round(market_value, 2),
                "unrealized": round(market_value - cost_amount, 2),
                "unrealized_pct": (market_value / cost_amount - 1) if cost_amount else None,
            }
        )
    return rows


def _universe_members(settings: Any, codes: list[str]) -> list[dict[str, Any]]:
    """固定自选池的成员名称/类型（只读 universe 清单，不读行情）。

    手写 universe 的账户没有冻结快照，但详情页同样要能回答
    「这个仓到底能买什么」——列出配置里的标的，并明确标为固定池。
    """
    codes = [code for code in dict.fromkeys(codes) if code]
    if not codes:
        return []
    params = {f"c{i}": code for i, code in enumerate(codes)}
    names = ", ".join(f":{key}" for key in params)
    frame = read_df(
        text(
            f"""
            SELECT DISTINCT ON (code) code, name, asset_type, category
            FROM universe WHERE code IN ({names})
            ORDER BY code, array_position(ARRAY['stock','etf','index','fund'], asset_type)
            """  # noqa: S608 - 占位符由本函数生成，值全部走参数
        ),
        params,
        engine=get_engine(settings),
    )
    found = {str(row["code"]): row for row in frame.to_dict("records")}
    return [
        {
            "code": code,
            "name": str(found.get(code, {}).get("name") or ""),
            "asset_type": str(found.get(code, {}).get("asset_type") or ""),
            "category": str(found.get(code, {}).get("category") or ""),
        }
        for code in codes
    ]


@router.get("/sim/account")
def sim_account(request: Request, account: str = "", days: int = 40) -> JSONResponse:
    """单个模拟仓的完整视图（账户详情页的唯一数据出口）。

    台账 `/sim/journal` 按「天」回答「那天做了什么」；这里按「账户」回答
    「这个仓是什么策略、在什么池子里选、现在拿了什么、赚没赚、最近怎么操作」。
    两边成交/决策来自同几张表，口径一致。

    池成员来自**冻结快照**（sim_account.universe_json），不是现算的：
    详情页看到的池子必须就是它实际交易的池子，否则「为什么买了这只」
    在第二天就解释不通了。
    """
    settings = _settings(request)
    try:
        from app.sim.journal import load_journal
        from app.sim.metrics import summarize_account
        from app.sim.runner import SimRunner
        from app.strategies.registry import describe_strategies

        runner = SimRunner(settings)
        status_payload = runner.status()
        rows = [row for row in (status_payload.get("accounts") or []) if isinstance(row, dict)]
        ids = [str(row.get("id")) for row in rows]
        account_id = (account or "").strip() or (ids[0] if ids else "")
        row = next((item for item in rows if str(item.get("id")) == account_id), None)
        if row is None:
            return fail(404, "account_not_found", f"模拟仓 {account_id or '(空)'} 不存在")

        window = max(1, min(int(days), 250))
        journals = load_journal(settings, account_id, limit_days=window) or []

        trades: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []
        for day in journals:
            for trade in day.trades:
                item = _model_dict(trade)
                item["trade_date"] = day.trade_date.isoformat()
                trades.append(item)
            decisions.append(
                {
                    "trade_date": day.trade_date.isoformat(),
                    "regime": day.regime,
                    "regime_label": day.regime_label,
                    "equity": day.equity,
                    "drawdown": day.drawdown,
                    "position_count": day.position_count,
                    "targets": dict(day.targets or {}),
                    "skipped": [_model_dict(item) for item in day.skipped],
                    "notes": day.notes,
                }
            )

        engine = get_engine(settings)
        total_points = int(
            fetch_scalar(
                text("SELECT count(*) FROM sim_equity WHERE account_id = :aid"),
                {"aid": account_id},
                engine=engine,
            )
            or 0
        )
        curve = read_df(
            text(
                """
                SELECT trade_date, cash, market_value, equity, drawdown, position_count, dividend_credited
                FROM sim_equity WHERE account_id = :aid
                ORDER BY trade_date DESC LIMIT :n
                """
            ),
            {"aid": account_id, "n": 400},
            engine=engine,
        )
        equity_series = list(reversed(_records(curve)))

        positions = _positions_with_prices(settings, row.get("positions") or [])

        configs = {str(item.id): item for item in runner.accounts()}
        config = configs.get(account_id)
        universe_payload: dict[str, Any] | None = None
        if config is not None:
            # 全市场池有几千只成员，详情页只需要知道「池子多大、规则是什么、
            # 前几只长什么样」；整份下发会让接口和页面都变成 5000 行表格。
            member_limit = 200
            if getattr(config, "pool", None):
                result = runner.pool_of(config)
                members = [_model_dict(member) for member in result.members]
                universe_payload = {
                    "kind": "dynamic",
                    "as_of": result.as_of.isoformat(),
                    "spec": _model_dict(result.spec),
                    "stats": dict(result.stats or {}),
                    "member_count": len(members),
                    "members_truncated": len(members) > member_limit,
                    "members": members[:member_limit],
                }
            else:
                codes = [normalize_code(item) for item in runner.universe_of(config)]
                members = _universe_members(settings, codes)
                universe_payload = {
                    "kind": "advice" if str(config.strategy) == "advice-follow" else "fixed",
                    "as_of": None,
                    "spec": None,
                    "stats": None,
                    "member_count": len(members),
                    "members_truncated": False,
                    "members": members,
                }

        extra = read_df(
            text("SELECT params_json, notes, created_at, updated_at FROM sim_account WHERE id = :aid"),
            {"aid": account_id},
            engine=engine,
        )
        extra_row = extra.to_dict("records")[0] if not extra.empty else {}

        account_payload = dict(row)
        account_payload.pop("positions", None)
        account_payload["id"] = account_id
        account_payload["account_id"] = account_id
        account_payload["enabled"] = str(row.get("status") or "active") == "active"
        account_payload["params"] = _json_field(extra_row.get("params_json")) or {}
        account_payload["notes"] = extra_row.get("notes")
        account_payload["created_at"] = _clean("created_at", extra_row.get("created_at"))
        account_payload["updated_at"] = _clean("updated_at", extra_row.get("updated_at"))

        strategy = next(
            (item for item in describe_strategies() if item.get("name") == row.get("strategy")),
            None,
        )
        strategy_payload = _model_dict(strategy) if strategy else None
        if strategy_payload is not None:
            # describe_strategies() 用无参构造，params 只有类默认值；账户落库的
            # params_json 是「默认值 + 账户覆写」合并后的生效参数。这里把两者
            # 分开下发，前端才能如实显示「哪些参数被账户改过」。
            defaults = dict(strategy_payload.get("params") or {})
            overrides = dict(account_payload.get("params") or {})
            strategy_payload["params_effective"] = {**defaults, **overrides}
            strategy_payload["overrides"] = sorted(
                key for key, value in overrides.items() if defaults.get(key) != value
            )
        metrics = summarize_account(settings, account_id)

        return ok(
            {
                "account": _clean("account", account_payload),
                "strategy": strategy_payload,
                "metrics": _model_dict(metrics) if metrics else None,
                "universe": _clean("universe", universe_payload),
                "positions": _clean("positions", positions),
                "trades": _clean("trades", trades),
                "decisions": _clean("decisions", decisions),
                "equity_series": equity_series,
                "equity_points": total_points,
                "window_days": window,
                "accounts": [
                    {"id": str(item.get("id")), "name": item.get("name"), "strategy": item.get("strategy")}
                    for item in rows
                ],
            }
        )
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.account", error)


@router.get("/sim/audit")
def sim_audit(request: Request, days: int = 30) -> JSONResponse:
    """意图 vs 成交的矛盾。

    被拒原因（T+1 / 不足一手 / 涨跌停）**不算矛盾**——那是执行不了，不是没执行。
    能统计到的被拒条数放 `excluded.rejected`，拿不到给 0（前端文案是静态说明，不谎报数字）。

    `checked` = 窗口内可审的台账天数。**0 条矛盾 ≠ 一致**：一条台账都没有时
    前端必须说「没有可审的台账」，而不是「目标与成交一致」。
    """
    settings = _settings(request)
    try:
        from app.analysis.decision_audit import audit_range

        window = max(1, min(int(days), 365))
        findings = audit_range(settings, days=window)
        checked = int(
            fetch_scalar(
                text("SELECT count(*) FROM sim_decision WHERE trade_date >= :start"),
                {"start": date.today() - timedelta(days=window)},
                engine=get_engine(settings),
            )
            or 0
        )
        items: list[dict[str, Any]] = []
        rejected = 0
        for finding in findings or []:
            payload = _as_dict(finding)
            if not isinstance(payload, dict):
                continue
            kind = str(payload.get("kind") or "")
            payload["severity"] = AUDIT_SEVERITY.get(kind, "medium")
            skipped = payload.get("skipped") or payload.get("rejected") or []
            rejected += len(skipped) if isinstance(skipped, list) else 0
            items.append(payload)
        return ok({"findings": items, "checked": checked, "excluded": {"rejected": rejected}})
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.audit", error)


@router.get("/sim/advice")
def sim_advice(request: Request, account: str = "") -> JSONResponse:
    """E 账户「条件单跟单」的完整台账 + 策略可用性诊断。

    与 `/sim/accounts` 的绩效口径**故意不同**：这里回答的是
    「推荐的条件单在真实约束下能不能成交、成交后赚不赚、哪里被卡住」，
    所以过期未触发单独成一类（`expired_not_filled`），不进胜率分母——
    没成交就没有仓位，把它算成亏损会凭空压低胜率。

    未装配（`config.enabled=false`）时同样返回完整结构而不是 404：
    「少一张卡」会被读成系统漏了功能，而实际是开关没开，这两件事必须分得开。
    """
    settings = _settings(request)
    try:
        from app.sim.advice import advice_report

        report = advice_report(settings, account.strip() or None)
        # labels 是**后端常量的 str->str 映射**，不能过 `_clean`：
        # 共享的 `_jsonable` 按列名强转，`key == "filled"` 一律 bool()
        # （对 trade_plan.filled 是对的），会把状态标签「已成交（持仓中）」
        # 变成 true，前端就渲染出一个布尔值当中文标签。
        raw_labels = report.get("labels") or {}
        labels = {
            group: {str(k): str(v) for k, v in (raw_labels.get(group) or {}).items()}
            for group in ("status", "outcome", "reject")
        }
        return ok(
            {
                "account": _clean("account", report.get("account") or {}),
                "config": _clean("config", report.get("config") or {}),
                "diagnostics": _clean("diagnostics", report.get("diagnostics") or {}),
                "orders": _clean("orders", report.get("orders") or []),
                "labels": labels,
            }
        )
    except Exception as error:  # noqa: BLE001
        return _internal_error("sim.advice", error)


# ---------------------------------------------------------------------------
# 消息面
# ---------------------------------------------------------------------------


@router.get("/news/events")
def news_events(
    request: Request,
    limit: int = 50,
    cursor: str = "",
    date_from: str = "",
    category: str = "",
    q: str = "",
) -> JSONResponse:
    """事件列表（游标分页，cursor = "news_date|id"）。

    未抽取时 `event = null`。**「没抽取」不等于「中性」**，前端必须分开显示。

    事件只 JOIN **当前提示词版本**：同一天的新闻在 v1..v4 各抽过一次，
    不过滤就会一条新闻出四行（前端 key 撞车），而且把作废的旧版本结论
    当成当前判断显示给用户。

    `total` 是**过滤后**（不含游标）的总条数：前端用「已加载 / 共 N 条」
    说明还有多少没翻，而不是让一页看起来像全部。
    """
    from app.data.news import CATEGORY_GROUPS
    from app.data.news_event import NEWS_EVENT_PROMPT

    limit = max(1, min(int(limit), 200))
    filters: list[str] = []
    filter_params: dict[str, Any] = {}
    if date_from.strip():
        filters.append("n.news_date >= :date_from")
        filter_params["date_from"] = date_from.strip()
    if category.strip():
        broad = category.strip()
        # 页面 Tab 是六个大类，库里存的是细分分类；未知值按精确匹配处理
        group = CATEGORY_GROUPS.get(broad, (broad,))
        placeholders = ", ".join(f":cat_{index}" for index in range(len(group)))
        filters.append(f"n.category IN ({placeholders})")
        filter_params.update({f"cat_{index}": value for index, value in enumerate(group)})
    if q.strip():
        filters.append("(n.title ILIKE :q OR n.keywords::text ILIKE :q)")
        filter_params["q"] = f"%{q.strip()}%"

    params: dict[str, Any] = {
        "limit": limit,
        "version": NEWS_EVENT_PROMPT.version,
        **filter_params,
    }
    where = list(filters)
    if cursor.strip() and "|" in cursor:
        cursor_date, cursor_id = cursor.split("|", 1)
        try:
            params["cursor_date"] = cursor_date
            params["cursor_id"] = int(cursor_id)
            where.append("(n.news_date, n.id) < (:cursor_date, :cursor_id)")
        except ValueError:
            pass
    filter_clause = f" WHERE {' AND '.join(filters)}" if filters else ""
    clause = f" WHERE {' AND '.join(where)}" if where else ""

    try:
        total = int(
            fetch_scalar(
                text(f"SELECT COUNT(*) FROM news_items n{filter_clause}"),
                filter_params,
            )
            or 0
        )
        rows = _records(
            read_df(
                text(
                    f"""
                    SELECT n.id, n.news_date, n.source, n.category, n.title, n.url, n.summary,
                           n.importance, n.keywords,
                           e.event_type, e.direction, e.magnitude, e.certainty, e.horizon_days,
                           e.evidence_span
                    FROM news_items n
                    LEFT JOIN news_event e ON e.news_id = n.id AND e.prompt_version = :version
                    {clause}
                    ORDER BY n.news_date DESC, n.id DESC
                    LIMIT :limit
                    """
                ),
                params,
            )
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            keywords = row.get("keywords")
            if isinstance(keywords, str):
                try:
                    keywords = json.loads(keywords)
                except Exception:  # noqa: BLE001
                    keywords = [item for item in keywords.split(",") if item]
            event = None
            if row.get("event_type"):
                event = {
                    "event_type": row.get("event_type"),
                    "direction": row.get("direction"),
                    "magnitude": row.get("magnitude"),
                    "certainty": row.get("certainty") or "unknown",
                    "horizon_days": row.get("horizon_days"),
                    "evidence_span": row.get("evidence_span"),
                }
            items.append(
                {
                    "id": row.get("id"),
                    "news_date": row.get("news_date"),
                    "source": row.get("source"),
                    "category": row.get("category"),
                    "title": row.get("title"),
                    "url": row.get("url"),
                    "summary": row.get("summary"),
                    "importance": row.get("importance"),
                    "keywords": keywords or [],
                    "event": event,
                }
            )
        last = items[-1] if items else None
        latest = fetch_scalar(text("SELECT MAX(news_date) FROM news_items"))
        return ok(
            {
                "items": items,
                "next_cursor": f"{last['news_date']}|{last['id']}" if last and len(items) == limit else None,
                "total": total,
                "latest_news_date": _clean("latest", latest),
            }
        )
    except Exception as error:  # noqa: BLE001
        return _internal_error("news.events", error)


@router.get("/news/events/{news_id}")
def news_event_detail(news_id: int) -> JSONResponse:
    """单条新闻 + 抽取出的事件 + 关联实体（事件只取当前提示词版本）。"""
    from app.data.news_event import NEWS_EVENT_PROMPT

    try:
        rows = _records(
            read_df(
                text(
                    """
                    SELECT n.*, e.event_type, e.direction, e.magnitude, e.certainty,
                           e.horizon_days, e.entities_json, e.codes_json, e.evidence_span
                    FROM news_items n
                    LEFT JOIN news_event e ON e.news_id = n.id AND e.prompt_version = :version
                    WHERE n.id = :id
                    """
                ),
                {"id": news_id, "version": NEWS_EVENT_PROMPT.version},
            )
        )
        if not rows:
            return fail(404, "news_not_found", f"没有 id={news_id} 的新闻")
        row = rows[0]
        event = None
        if row.get("event_type"):
            event = {
                "event_type": row.get("event_type"),
                "direction": row.get("direction"),
                "magnitude": row.get("magnitude"),
                "certainty": row.get("certainty") or "unknown",
                "horizon_days": row.get("horizon_days"),
                "evidence_span": row.get("evidence_span"),
            }
        return ok({"news": row, "event": event, "entities": _json_field(row.get("entities_json")) or []})
    except Exception as error:  # noqa: BLE001
        return _internal_error("news.event_detail", error)


@router.get("/news/factor")
def news_factor(request: Request, days: int = 30) -> JSONResponse:
    """市场级事件因子序列（-1 ~ +1）与**消息面水位**。

    三条口径：
    1. 只读**当前提示词版本**且当天事件数达标的天（`news_factor.sample_days`
       是唯一的数，闸门、KPI、评估都读它）；
    2. `today = null` 只表示"这一天没有可用因子"，具体为什么由 `status` 说清楚：
       没抓到新闻 / 抓到了没抽取 / 抽取了但当天事件太少不成因子；
    3. 水位字段（新闻条数、最新新闻日、最近一次物化时间）全部来自库，
       不写常量——用户点完「立即刷新数据」必须能在页面上看到动没动。
    """
    from app.analysis.news_factor import MIN_EVENTS_PER_DAY
    from app.analysis.news_factor import sample_days as real_sample_days
    from app.data.news_event import NEWS_EVENT_PROMPT

    days = max(5, min(int(days), 365))
    version_label = f"news_event@{NEWS_EVENT_PROMPT.version}"
    latest_trade_date = _clean("latest", fetch_scalar(text("SELECT MAX(trade_date) FROM daily_bars")))
    latest_news_date = _clean("latest", fetch_scalar(text("SELECT MAX(news_date) FROM news_items")))
    latest_text = str(latest_trade_date)[:10] if latest_trade_date else None
    news_text = str(latest_news_date)[:10] if latest_news_date else None
    # 「今天」取两者较新者：周末/节假日没有新日线，但新闻与因子照常有
    target_text = max(filter(None, [latest_text, news_text]), default=None)

    try:
        sample_days = real_sample_days(_settings(request))
        rows = _records(
            read_df(
                text(
                    """
                    SELECT trade_date, value AS factor, n_events
                    FROM news_factor
                    WHERE factor = :key AND source_version = :version AND n_events >= :minimum
                    ORDER BY trade_date DESC LIMIT :limit
                    """
                ),
                {
                    "key": MARKET_FACTOR_KEY,
                    "version": version_label,
                    "minimum": MIN_EVENTS_PER_DAY,
                    "limit": days,
                },
            )
        )
        rows = rows[::-1]

        today = None
        if rows and target_text and str(rows[-1].get("trade_date"))[:10] == target_text:
            last = rows[-1]
            today = {
                "trade_date": last.get("trade_date"),
                "factor": last.get("factor"),
                "n_events": last.get("n_events"),
                "source_version": version_label,
            }

        news_count = (
            int(
                fetch_scalar(
                    text("SELECT COUNT(*) FROM news_items WHERE news_date = :day"), {"day": target_text}
                )
                or 0
            )
            if target_text
            else 0
        )
        event_count = (
            int(
                fetch_scalar(
                    text(
                        "SELECT COUNT(*) FROM news_event"
                        " WHERE news_date = :day AND prompt_version = :version"
                    ),
                    {"day": target_text, "version": NEWS_EVENT_PROMPT.version},
                )
                or 0
            )
            if target_text
            else 0
        )
        factor_at = _clean("factor_at", fetch_scalar(text("SELECT MAX(computed_at) FROM news_factor")))
        # news_items 没有"入库时间"列，所以用最新一条的**发布时间**当抓取水位：
        # 它真实反映"消息面最后动到几点"，用户点完刷新能看到它前进。
        latest_published = _clean(
            "latest_published",
            fetch_scalar(
                text("SELECT MAX(published_at) FROM news_items WHERE news_date = :day"), {"day": target_text}
            )
            if target_text
            else None,
        )

        if today is not None:
            status = "ok" if sample_days >= THRESHOLDS["min_sample_days"] else "insufficient_sample"
        elif news_count == 0:
            status = "not_fetched"
        elif event_count == 0:
            status = "not_extracted"
        elif event_count < MIN_EVENTS_PER_DAY:
            # 抽到了事件、但少于 2 条：`market_factor` 在单条时恒等于 ±1.0，
            # 那是样本残缺而不是「今天中性」，所以不成因子，也不能算「无事件」。
            status = "few_events"
        else:
            status = "no_events"

        values = [row["factor"] for row in rows if isinstance(row.get("factor"), (int, float))]
        return ok(
            {
                "status": status,
                "today": today,
                "items": rows,
                "meta": {
                    "sample_days": sample_days,
                    "threshold_days": THRESHOLDS["min_sample_days"],
                    "min_events_per_day": MIN_EVENTS_PER_DAY,
                    "prompt_version": NEWS_EVENT_PROMPT.version,
                    "target_date": target_text,
                    "news_count": news_count,
                    "event_count": event_count,
                    "latest_news_date": news_text,
                    "latest_published_at": latest_published,
                    "factor_at": factor_at,
                    "factor_mean": (sum(values) / len(values)) if values else None,
                    "last_success_at": rows[-1].get("trade_date") if rows else None,
                    "pipeline": {"fetched": bool(news_count), "extracted": bool(event_count)},
                },
            }
        )
    except Exception as error:  # noqa: BLE001
        return _internal_error("news.factor", error)


@router.get("/news/factor/eval")
def news_factor_eval(request: Request) -> JSONResponse:
    """因子评估：时序 IC + 显著性 + 否决线判定。

    precision / 标注条数来自人工标注（在试验的 result_json 里），
    取不到就给 null —— 前端显示「—」，不能编一个数出来让闸门看起来更接近通过。
    """
    settings = _settings(request)
    try:
        from app.analysis.event_eval import evaluate_event_factor
        from app.analysis.news_factor import MIN_EVENTS_PER_DAY

        evaluation = evaluate_event_factor(settings, horizon=5)
        rows = _records(
            read_df(
                text("SELECT result_json FROM research_trial WHERE subject = :subject ORDER BY created_at DESC LIMIT 1"),
                {"subject": GATE_SUBJECT},
            )
        )
        result = _json_field(rows[0].get("result_json")) if rows else None
        result = result if isinstance(result, dict) else {}

        def pick(*keys: str) -> float | None:
            for key in keys:
                value = result.get(key)
                if isinstance(value, (int, float)):
                    return float(value)
            return None

        labeled = pick("标注条数", "labeled_count", "n_labels")
        return ok(
            {
                "verdict": evaluation.verdict,
                "sample_days": evaluation.n_days,
                "min_events_per_day": MIN_EVENTS_PER_DAY,
                "labeled_count": None if labeled is None else int(labeled),
                "ic": _clean("ic", evaluation.ic),
                "t": _clean("t", evaluation.t),
                "p": _clean("p", evaluation.p),
                "precision": pick("precision", "命中率", "精确率"),
                "thresholds": THRESHOLDS,
                "reasons": list(evaluation.reasons or []),
            }
        )
    except Exception as error:  # noqa: BLE001
        return _internal_error("news.factor.eval", error)


# ---------------------------------------------------------------------------
# 研究台账
# ---------------------------------------------------------------------------


@router.get("/research/trials")
def research_trials(request: Request, subject: str = "", limit: int = 50) -> JSONResponse:
    """研究台账。**事先写死假设与判定**，闸门只认 verdict=pass。"""
    limit = max(1, min(int(limit), 200))
    where = " WHERE subject = :subject" if subject.strip() else ""
    params: dict[str, Any] = {"limit": limit}
    if subject.strip():
        params["subject"] = subject.strip()
    try:
        items = _records(
            read_df(
                text(f"SELECT * FROM research_trial{where} ORDER BY created_at DESC, id DESC LIMIT :limit"),
                params,
            )
        )
        for item in items:
            for key in ("config_json", "result_json"):
                item[key] = _json_field(item.get(key))
        return ok({"items": items})
    except Exception as error:  # noqa: BLE001
        return _internal_error("research.trials", error)


@router.post("/research/trials", status_code=201)
def create_trial(request: Request, payload: dict[str, Any]) -> JSONResponse:
    """登记一条试验。subject=news_event 时 verdict 必填（否则闸门读不出结论）。"""
    hypothesis = str(payload.get("hypothesis") or "").strip()
    subject = str(payload.get("subject") or "").strip()
    if not hypothesis or not subject:
        return fail(422, "validation_error", "hypothesis 与 subject 必填")
    verdict = payload.get("verdict")
    if subject == GATE_SUBJECT and verdict not in ("pending", "pass", "fail", "inconclusive"):
        return fail(422, "validation_error", "subject=news_event 时 verdict 必须是 pending/pass/fail/inconclusive 之一")

    values = {
        "hypothesis": hypothesis,
        "subject": subject,
        "config_json": json.dumps(payload.get("config_json") or {}, ensure_ascii=False),
        "result_json": json.dumps(payload.get("result_json") or {}, ensure_ascii=False),
        "verdict": verdict or "pending",
        "notes": payload.get("notes"),
        "created_at": datetime.now(),
    }
    try:
        with get_engine().begin() as connection:
            inserted = connection.execute(research_trial.insert().values(**values).returning(research_trial.c.id))
            trial_id = inserted.scalar_one()
    except Exception as error:  # noqa: BLE001
        return _internal_error("research.trials.create", error)
    return ok({"id": trial_id, **values, "config_json": payload.get("config_json") or {}, "result_json": payload.get("result_json") or {}}, status_code=201)


# ---------------------------------------------------------------------------
# 基金资料（可执行性）
# ---------------------------------------------------------------------------


@router.get("/funds/profiles")
def fund_profiles(request: Request, codes: str = "") -> JSONResponse:
    """基金资料：申购状态 / 限购 / 持有期。只回答「能不能执行」，不参与排序打分。

    `missing` = 从未核查。**必须与 purchase_status=open 区分**：
    「没查过」不等于「查过没问题」——把缺失代码伪装成 open 会让闸门形同虚设。
    """
    if not codes.strip():
        return fail(400, "codes_required", "codes 不能为空（逗号分隔，最多 50 个）")
    wanted = [normalize_code(item) for item in codes.split(",") if item.strip()][:50]
    if not wanted:
        return fail(400, "codes_required", "codes 解析不出有效代码")
    try:
        from app.data.fund_profile import MAX_PROFILE_AGE_DAYS

        items = _records(
            read_df(
                text("SELECT * FROM fund_profile WHERE code = ANY(:codes)"),
                {"codes": wanted},
            )
        )
        today = date.today()
        for item in items:
            if not isinstance(item, dict):
                continue
            # 资料过期判定权**只归后端**（阈值 7 天不得出现在前端）。
            # 这里补出 stale_profile 规则，前端 Funds 页的「资料过期」徽章才会生效——
            # 否则 profile.rules 恒为空，徽章是死代码。
            rules: list[dict[str, str]] = []
            fetched_at = item.get("fetched_at")
            age = -1
            if hasattr(fetched_at, "date"):
                try:
                    age = (today - fetched_at.date()).days
                except Exception:  # noqa: BLE001
                    age = -1
            elif isinstance(fetched_at, str) and fetched_at:
                try:
                    age = (today - datetime.fromisoformat(fetched_at[:10]).date()).days
                except ValueError:
                    age = -1
            if age >= MAX_PROFILE_AGE_DAYS:
                rules.append(
                    {
                        "code": "stale_profile",
                        "rule": "stale_profile",
                        "level": "warn",
                        "reason": f"资料已 {age} 天未更新（阈值 {MAX_PROFILE_AGE_DAYS} 天）",
                    }
                )
            item["rules"] = rules
        found = {str(item.get("code")) for item in items}
        return ok({"items": items, "missing": [code for code in wanted if code not in found]})
    except Exception as error:  # noqa: BLE001
        return _internal_error("funds.profiles", error)


# ---------------------------------------------------------------------------
# 可执行方案
# ---------------------------------------------------------------------------


@router.get("/action-plans")
def action_plans(request: Request, plan_date: str = "", status: str = "") -> JSONResponse:
    """可执行方案（建仓 / 定投 / 止盈 / 减仓 / 持有 / 观察）。"""
    try:
        conditions: list[str] = []
        params: dict[str, Any] = {}
        if plan_date.strip():
            conditions.append("plan_date = :plan_date")
            params["plan_date"] = plan_date.strip()
        if status.strip():
            conditions.append("status = :status")
            params["status"] = status.strip()
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        latest = fetch_scalar(text("SELECT MAX(plan_date) FROM action_plan"))
        rows = _records(
            read_df(
                text(f"SELECT * FROM action_plan{where} ORDER BY plan_date DESC, priority DESC NULLS LAST LIMIT 200"),
                params,
            )
        )
        return ok({"items": rows, "plan_date": _clean("plan_date", latest)})
    except Exception as error:  # noqa: BLE001
        return _internal_error("action-plans", error)


@router.post("/action-plans/{plan_id}/status")
def update_action_plan(request: Request, plan_id: int, payload: dict[str, Any] | None = None) -> JSONResponse:
    """把一条可执行方案标记为「完成 / 撤销 / 跳过」。

    契约（design-spec §14.6 + F03-6）：``pending → done|cancelled|skipped``
    **幂等**——重复点「标记完成」返回当前行而不是报错；终态互改返回 409，
    避免把执行过的方案悄悄改没。非法 status → 422。

    `skipped` 是「看到了但决定不做」，`cancelled` 是「这条建议本身不成立」；
    两者都不计入执行率，但归因统计要分开看。
    """
    from app.analysis.action_plan import mark_action_plan_status

    status = str((payload or {}).get("status") or "").strip()
    if status not in ("done", "cancelled", "skipped"):
        return fail(422, "validation_error", "status 必须是 done / cancelled / skipped")
    try:
        row = mark_action_plan_status(_settings(request), plan_id, status)
    except LookupError as exc:
        return fail(404, "not_found", str(exc))
    except ValueError as exc:
        return fail(409, "conflict", str(exc))
    except Exception as error:  # noqa: BLE001
        return _internal_error("action-plans.status", error)
    return ok({"plan": _record(row)})


# ---------------------------------------------------------------------------
# 报告与设置
# ---------------------------------------------------------------------------


@router.get("/reports")
def reports(request: Request, limit: int = 120) -> JSONResponse:
    """日报列表 + 最新一份正文。"""
    settings = _settings(request)
    limit = max(1, min(int(limit), 365))
    try:
        from app.analysis import list_reports, load_report

        history = _clean("history", list_reports(settings, limit=limit) or [])
        target = history[0].get("trade_date") if history else None
        content = _clean("content", load_report(settings, target)) if target else None
        return ok({"items": history, "latest": content})
    except Exception as error:  # noqa: BLE001
        return _internal_error("reports", error)


@router.get("/settings")
def settings_view(request: Request) -> JSONResponse:
    """设置页只读快照。

    **数据质量与补深进度不在这份响应里**（2026-11-16 拆出）：
    它们各自要扫一遍大表（quality 90 天约 1.8 秒、deepen 进度约 2.1 秒），
    而设置页默认打开的是自选池 / 目标仓位；把两个重查询塞进首屏请求，
    等于每次进设置页都白等 4 秒。现在按 Tab 懒加载：
    `/api/quality`、`/api/deepen/status`。

    配置区（data_sources / strategy / scoring / database）必须走 `_model_dict`：
    它们是 pydantic BaseModel，直接 `_clean()` 会被 `str()` 化成一行 repr，
    前端拿到字符串当对象渲染，整个数据源页会按字符裂成键值对。
    `database` 只给脱敏连接串（`safe_dsn()`）；`data_sources` 里的 api_key
    由 `_mask_secrets()` 打码——**密钥不进 JSON**。
    """
    settings = _settings(request)
    try:
        from app.analysis import load_positions, rebalance_summary
        from app.data.calendar import get_calendar
        from app.scheduler import describe_schedule
        from app.web.routes import _load_sync_states

        calendar = get_calendar()
        return ok(
            {
                "config_path": str(settings.config_path),
                "watchlist": _clean(
                    "watchlist",
                    {
                        "stocks": list(settings.watchlist.stocks),
                        "etfs": list(settings.watchlist.etfs),
                        "indices": list(settings.watchlist.indices),
                        "funds": list(settings.watchlist.funds),
                    },
                ),
                "positions": _clean("positions", load_positions(settings) or []),
                "targets": _model_dict(rebalance_summary(settings) or {}),
                "scoring": _model_dict(settings.scoring),
                "data_sources": _mask_secrets(_model_dict(settings.data_sources)),
                "strategy": _model_dict(settings.strategy),
                "database": {"dsn": str(settings.database.safe_dsn())},
                "schedule": _clean("schedule", describe_schedule(settings) or []),
                "calendar": {
                    "source": _clean("source", getattr(calendar, "source", None)),
                    "count": len(calendar),
                    "min": _clean("min", getattr(calendar, "min_date", None)),
                    "max": _clean("max", getattr(calendar, "max_date", None)),
                },
                "sync_states": _clean("sync_states", _load_sync_states(settings) or []),
            }
        )
    except Exception as error:  # noqa: BLE001
        return _internal_error("settings", error)
