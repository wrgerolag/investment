"""每日全市场补数（收盘后跑一次）：股票快照 + ETF/指数缺口 + 复权因子。

设计：`docs/design/data-gap-fill-and-daily-refresh.md` §3。

为什么需要
----------
`afc sync` 是**逐只**发 HTTP 的：全市场 5,800 只股票要 2 小时以上，没法每天跑。
而收盘后的**全市场快照**（新浪 `stock_zh_a_spot`）一次调用就返回 5,500+ 只的
当日 OHLCV（70 页、约 25 秒），所以日更的分工是：

======================  ==========================================================
资产                    日更方式
======================  ==========================================================
股票                    一次快照 → 一次批量 upsert（本模块 `fill_stock_spot`）
ETF / 指数              快照覆盖不全，按**缺失名单**逐只 sync（约 8 分钟）
复权因子                `factor.maintain_daily_factors`（1 次全市场事件查询）
======================  ==========================================================

时点约束
--------
快照是「当日最新」：15:05（`CLOSE_READY`）之前抓到的是**未收盘价**，落库会污染
当日 K 线。因此默认只允许收盘后补**当天**；要盘中抓必须显式 `force=True`。
历史缺口补不了（接口没有历史快照），用 `afc sync --codes/--all`。
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime
from datetime import time as dtime
from pathlib import Path
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import text

from app.config import normalize_code
from app.data.sources.base import normalize_frame, to_float
from app.db import get_engine, read_df, upsert, upsert_batch
from app.models import CONFLICT_KEYS, daily_bars, instruments

#: 抓当日快照的最早时点：A 股 15:00 收盘，留 5 分钟给交易所结算/新浪刷新。
CLOSE_READY = dtime(15, 5)

#: 写入 `daily_bars.source` 的标记（与逐只同步的 `baostock:...`/`akshare:...` 区分）。
SPOT_SOURCE = "sina:spot"

#: 快照水位（sync_state），用于体检与幂等判断。
SPOT_STATE_CODE = "__snapshot__"
SPOT_STATE_TYPE = "stock_spot"

#: daily_bars 的冲突键：唯一真源在 models.CONFLICT_KEYS，迁移 036 之后是四列（含 asset_type）。
CONFLICT_COLUMNS = tuple(CONFLICT_KEYS["daily_bars"])

AUDIT_DIR = Path(__file__).resolve().parents[2] / "data" / "audit"

#: 快照里的**非股票**代码：2 开头是深市 B 股、5 开头是场内基金（ETF/LOF）、
#: 900 开头是沪市 B 股。**注意 920 开头是北交所**，不能按「9 = B 股」一刀切。
_NON_STOCK_PREFIXES = ("2", "5")
_SH_B_SHARE_PREFIX = "900"


# ---------------------------------------------------------------------------
# 纯函数（可离线测试）
# ---------------------------------------------------------------------------


def market_of(code: str) -> str | None:
    """按代码段推断交易所：`SH`/`SZ`/`BJ`。"""
    code = normalize_code(code)
    if len(code) != 6:
        return None
    if code.startswith("92"):
        return "BJ"
    head = code[0]
    if head in {"6", "9"}:
        return "SH"
    if head in {"0", "3"}:
        return "SZ"
    if head in {"4", "8"}:
        return "BJ"
    return None

def _is_stock_code(code: str) -> bool:
    """快照行是否是 A 股（过滤 B 股与场内基金）。"""
    if len(code) != 6 or not code.isdigit():
        return False
    if code.startswith(_NON_STOCK_PREFIXES) or code.startswith(_SH_B_SHARE_PREFIX):
        return False
    return True


def resolve_day(day: date | None, now: datetime, *, force: bool = False) -> date:
    """校验「补哪一天」：只允许补当天，且默认必须收盘后。

    Raises:
        ValueError: 指定了历史日期，或收盘前没有 `force`。
    """
    today = now.date()
    if day is not None and day != today:
        raise ValueError(
            f"快照只覆盖当天（{today:%Y-%m-%d}）：历史缺口请用 afc sync --codes/--all"
        )
    if now.time() < CLOSE_READY and not force:
        raise ValueError(
            f"收盘 {CLOSE_READY:%H:%M} 之后才能抓当日快照（当前 {now:%H:%M}）；"
            "确实要落盘中数据请加 --force"
        )
    return today


def _positive(value: Any) -> float | None:
    number = to_float(value)
    return number if number is not None and number > 0 else None


def spot_rows(frame: pd.DataFrame, day: date) -> list[dict[str, Any]]:
    """把快照 DataFrame 转成 `daily_bars` 行。

    过滤规则（每条都有实际例子）：
    * 成交量 0：停牌股在快照里仍在，但**没有成交**，落库会造出假 K 线；
    * 代码 2/9/5 开头：B 股与场内基金，不属于 stock 日线；
    * 收盘价缺失/为 0：新股未开盘、退市摘牌当天的占位行。
    """
    if frame is None or len(frame) == 0:
        return []
    rows: list[dict[str, Any]] = []
    for record in frame.to_dict("records"):
        code = normalize_code(record.get("code"))
        if not _is_stock_code(code):
            continue
        close = _positive(record.get("close"))
        volume = _positive(record.get("volume"))
        if close is None or volume is None:
            continue
        open_ = _positive(record.get("open")) or close
        high = _positive(record.get("high")) or close
        low = _positive(record.get("low")) or close
        rows.append(
            {
                "code": code,
                "asset_type": "stock",
                "trade_date": day,
                "open": open_,
                "high": max(high, close),
                "low": min(low, close),
                "close": close,
                "volume": volume,
                "amount": _positive(record.get("amount")) or 0.0,
                "pct_chg": to_float(record.get("pct_chg")),
                "adjust": "none",
                "source": SPOT_SOURCE,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# 快照抓取
# ---------------------------------------------------------------------------


def fetch_stock_spot() -> pd.DataFrame:
    """新浪全市场 A 股快照（1 次调用，约 25 秒，5,500+ 行）。"""
    import akshare as ak

    raw = ak.stock_zh_a_spot()
    return normalize_frame(raw, source=SPOT_SOURCE)


def _register_instruments(engine: Any, rows: list[dict[str, Any]]) -> int:
    """把快照里出现、库里没有的代码登记进 instruments（新股上市即被发现）。"""
    seen: dict[str, dict[str, Any]] = {}
    for row in rows:
        seen.setdefault(
            row["code"],
            {
                "code": row["code"],
                "asset_type": "stock",
                "market": market_of(row["code"]),
                "status": "active",
                "lifecycle_status": "active",
            },
        )
    if not seen:
        return 0
    return upsert(
        instruments,
        list(seen.values()),
        ["code", "asset_type"],
        engine=engine,
        do_nothing=True,
    )


def missing_codes(engine: Any, asset_type: str, day: date) -> list[str]:
    """当日没有不复权日线的在场标的（ETF/指数逐只补数用）。"""
    sql = text(
        """
        SELECT i.code
        FROM instruments i
        WHERE i.asset_type = :asset_type
          AND i.status = 'active'
          AND NOT EXISTS (
              SELECT 1 FROM daily_bars b
              WHERE b.code = i.code
                AND b.asset_type = i.asset_type
                AND b.trade_date = :day
                AND b.adjust = 'none'
          )
        ORDER BY i.code
        """
    )
    frame = read_df(sql, {"asset_type": asset_type, "day": day}, engine=engine)
    if frame is None or frame.empty:
        return []
    return [str(code) for code in frame["code"].tolist()]


def _save_state(engine: Any, code: str, data_type: str, day: date) -> None:
    """水位只进不退（与 `factor.save_sync_day` 同一套写法）。"""
    update = text(
        """
        UPDATE sync_state
        SET last_date = CASE
                WHEN last_date IS NULL OR last_date < :day THEN :day
                ELSE last_date
            END,
            updated_at = CURRENT_TIMESTAMP
        WHERE code = :code AND data_type = :data_type AND adjust = 'none'
        """
    )
    insert = text(
        "INSERT INTO sync_state (code, data_type, adjust, last_date) "
        "VALUES (:code, :data_type, 'none', :day)"
    )
    with engine.begin() as conn:
        result = conn.execute(update, {"code": code, "data_type": data_type, "day": day})
        if result.rowcount == 0:
            conn.execute(insert, {"code": code, "data_type": data_type, "day": day})


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _fill_spot(engine: Any, day: date, summary: dict[str, Any]) -> None:
    started = time.perf_counter()
    frame = fetch_stock_spot()
    rows = spot_rows(frame, day)
    written = 0
    registered = 0
    if rows:
        written = upsert_batch(
            daily_bars,
            rows,
            conflict_cols=CONFLICT_COLUMNS,
            engine=engine,
        )
        registered = _register_instruments(engine, rows)
    summary["spot"] = {
        "rows": len(rows),
        "written": written,
        "registered": registered,
        "seconds": round(time.perf_counter() - started, 1),
    }
    logger.info(f"股票快照：{len(rows)} 只，写入 {written} 行，新登记 {registered} 只")
    if not rows:
        raise RuntimeError("股票快照为空：接口异常或全市场休市，请检查网络")


def _fill_asset_type(
    settings: Any,
    engine: Any,
    asset_type: str,
    day: date,
    summary: dict[str, Any],
    *,
    enabled: bool,
) -> None:
    if not enabled:
        summary[asset_type] = {"skipped": "disabled"}
        return
    from app.data.sync import sync_watchlist

    codes = missing_codes(engine, asset_type, day)
    if not codes:
        summary[asset_type] = {"missing": 0, "written": 0, "failed": 0}
        return
    report = sync_watchlist(settings, only=asset_type, codes=codes, as_of=day)
    detail = report.summary()
    summary[asset_type] = {
        "missing": len(codes),
        "written": detail["写入行数"],
        "failed": detail["失败"],
        "elapsed_seconds": detail["耗时秒"],
    }
    logger.info(
        f"{asset_type} 补数：缺 {len(codes)} 只，写入 {detail['写入行数']} 行，"
        f"失败 {detail['失败']} 只"
    )


def fill_day(
    settings: Any = None,
    day: date | None = None,
    *,
    now: datetime | None = None,
    force: bool = False,
    etf: bool = True,
    index: bool = True,
    factors: bool = True,
    lifecycle: bool = True,
    engine: Any = None,
) -> dict[str, Any]:
    """把**当天**的全市场行情与因子补到最新，返回结构化简报。

    Args:
        day: 只能是当天（默认 `now.date()`）；历史缺口走 `afc sync`。
        now: 注入当前时间（测试用）；默认 `datetime.now()`。
        force: 收盘前也允许落库（盘中调试用，会写入未收盘价）。
        etf / index / factors / lifecycle: 分项开关（排查问题时可以只跑其中一段）。
            `lifecycle` 自带 7 天到期判断，每天调用也只在到期那天真正重算。
        engine: 注入 Engine（测试/长任务连接池）。

    流程：股票快照 → ETF/指数缺口 → 复权因子日更 → 生命周期（7 天到期）→ 水位 → 审计 JSON。
    任何一段失败都只记进 `errors`，**不让后面几段停摆**：补救是重跑本函数，
    upsert 幂等，重复跑不会造出重复行。
    """
    from app.config import load_settings

    settings = settings or load_settings()
    now = now or datetime.now()
    target = resolve_day(day, now, force=force)
    engine = engine or get_engine(settings)

    started = time.perf_counter()
    summary: dict[str, Any] = {
        "day": target.isoformat(),
        "started_at": now.isoformat(timespec="seconds"),
        "status": "ok",
        "spot": {},
        "etf": {},
        "index": {},
        "factor": {},
        "lifecycle": {},
        "errors": [],
    }

    from app.data.calendar import get_calendar

    calendar = get_calendar(engine)
    if not calendar.is_trading_day(target):
        summary["status"] = "skipped"
        summary["note"] = f"{target} 不是交易日"
        return summary

    # 1) 股票：一次快照
    try:
        _fill_spot(engine, target, summary)
    except Exception as exc:  # noqa: BLE001 - 单段失败不影响后续补数
        summary["errors"].append(f"股票快照失败：{exc}")
        logger.warning(f"股票快照失败：{exc}")

    # 2) ETF / 指数：按缺失名单逐只补
    for asset_type, enabled in (("etf", etf), ("index", index)):
        try:
            _fill_asset_type(settings, engine, asset_type, target, summary, enabled=enabled)
        except Exception as exc:  # noqa: BLE001
            summary["errors"].append(f"{asset_type} 补数失败：{exc}")
            logger.warning(f"{asset_type} 补数失败：{exc}")

    # 3) 复权因子
    if factors:
        try:
            from app.data.factor import maintain_daily_factors

            summary["factor"] = maintain_daily_factors(engine, end=target)
        except Exception as exc:  # noqa: BLE001
            summary["errors"].append(f"复权因子失败：{exc}")
            logger.warning(f"复权因子失败：{exc}")
    else:
        summary["factor"] = {"skipped": "disabled"}

    # 4) 生命周期（退市名录 7 天到期才重算）
    if lifecycle:
        try:
            from app.data.lifecycle import refresh_lifecycle

            summary["lifecycle"] = refresh_lifecycle(engine, now=now)
        except Exception as exc:  # noqa: BLE001
            summary["errors"].append(f"生命周期刷新失败：{exc}")
            logger.warning(f"生命周期刷新失败：{exc}")
    else:
        summary["lifecycle"] = {"skipped": "disabled"}

    # 5) 水位 + 审计
    try:
        _save_state(engine, SPOT_STATE_CODE, SPOT_STATE_TYPE, target)
    except Exception as exc:  # noqa: BLE001
        summary["errors"].append(f"水位写入失败：{exc}")

    summary["elapsed_seconds"] = round(time.perf_counter() - started, 1)
    if summary["errors"]:
        summary["status"] = "partial"
    _write_audit(summary)
    return summary


def _write_audit(summary: dict[str, Any]) -> None:
    try:
        AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        path = AUDIT_DIR / f"data_fill_{summary['day'].replace('-', '')}.json"
        path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except Exception as exc:  # noqa: BLE001 - 审计写失败不该让补数失败
        logger.debug(f"补数审计写入失败：{exc}")


__all__ = [
    "CLOSE_READY",
    "SPOT_SOURCE",
    "SPOT_STATE_CODE",
    "SPOT_STATE_TYPE",
    "fetch_stock_spot",
    "fill_day",
    "market_of",
    "missing_codes",
    "resolve_day",
    "spot_rows",
]
