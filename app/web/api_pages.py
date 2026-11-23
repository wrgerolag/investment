"""新前端（React SPA）**页面级只读 JSON 接口**。

`app/web/api.py` 覆盖 P0 壳（新鲜度 / 成交流水 / 计划 / SSE），
本模块补齐 Phase 2 各页面要用的取数端点：行情、信号、市场温度、基金、回测、选股。

与 `app/web/routes.py` 的关系
=============================
**纯复用，零业务逻辑**：每个端点都是把对应 Jinja2 页面函数里的取数片段
（lazy import + 同一批函数调用 + 同一批参数）搬到 JSON 出口，
并用 `ok()` / `fail()` 统一信封。现有页面行为不受影响。

**只读**：不写库、不 `persist=True`、不联网（`/api/pick` 的 `with_nav` 默认 0）。

数值与日期统一经 `_clean()`：内部先走 `_jsonable()`（NaN/NaT -> null，
date/datetime -> 字符串），再兜底 numpy 标量、`Decimal`、`inf`。
`datetime.date` 一律 `YYYY-MM-DD`。

返回字段契约（前端类型据此照抄；金额单位：元；比率均为小数，0.111 = 11.1%）
================================================================================

1) ``GET /api/market/instruments`` —— 自选池可选标的
---------------------------------------------------
``data.options[]``
    ``code``    : str，标的代码（6 位，已 normalize）
    ``type``    : str，`stock` / `etf` / `index` / `fund`（来自 config.yaml 的分组）
    ``name``    : str，中文名；取不到为 `""`（**不返回 null**）
``data.default_code`` : str，自选池第一个代码；池为空时为 `""`

2) ``GET /api/market/klines?code=&days=250`` —— K 线 / 基金净值曲线
--------------------------------------------------------------------
查询参数：``code`` 空则取自选池第一个；``days`` 被夹到 **30..1200**。
复权口径按标的类型（M-12）：``index`` 用 ``none``，``etf`` / ``stock`` 用
``settings.strategy.adjust``；fund 走 ``fund_nav``（单位净值，不复权）。
存量 ETF 若只有 ``none`` 口径，回退并**如实**把 ``adjust`` 返回成 ``none``。

``data.code``    : str
``data.name``    : str，中文名（取不到为代码本身）
``data.type``    : str，`stock` / `etf` / `index` / `fund`。
                   自选池内按 config.yaml 的分组声明；**池外按库内真实类型**
                   （`resolve_asset_type`：数据落表 → instruments → 内置指数名），
                   因为选股选基 / 计划 / 个股页的「查看行情」会带任意 code 进来。
                   前端 `priceDigits` 据此定精度（股票 2 / ETF 3 / 场外基金 4 位）。
``data.mode``    : str，`"bar"`（日线）或 `"nav"`（基金净值）
``data.adjust``  : str，本序列的复权口径：``qfq`` / ``hfq`` / ``none`` / ``nav``。
                   fund 走单位净值；index 不复权；ETF / 股票按配置（默认 qfq）。
                   **口径由后端按标的类型决定，页面不可切换**（019 补齐，此前标题恒「—」）。
``data.dates``   : list[str]，`YYYY-MM-DD`，升序
``data.candles`` : list[[open, close, low, high]]，单位元/份；
                   **nav 模式下四项都等于当日单位净值**
``data.closes``  : list[float|null]，收盘价 / 单位净值，与 dates 等长
``data.volume``  : list[float|null]，成交量（**股/份**，与 `daily_bars.volume` 的
                   schema 口径一致；东财系接口返回的「手」已在适配层 ×100）；nav 模式为空
``data.ma``      : {"MA20": list[float|null], "MA60": list[float|null]}，
                   **长度与 closes 一致**，不足窗口的部分为 null；
                   两个键始终存在（空数据时为空数组）

3) ``GET /api/signals?days=30&trade_date=`` —— 历史信号
--------------------------------------------------------
``days`` 被夹到 **1..365**（自然日，不是交易日）；
``trade_date`` 为空表示按 `days` 回溯；格式非法时按「为空」处理（与页面一致）。
最多 300 行（`limit=300`，沿用页面）。

``data.items[]`` —— 后端行原样，字段不重命名：
    ``trade_date`` : str，`YYYY-MM-DD`
    ``code``       : str
    ``signal_type``: str，`buy` / `sell` / `hold` 等
    ``score``      : float|null，信号强度分（0..100）
    ``reason``     : str|null
    ``strategy``   : str，如 `dual-ma`
``data.days``       : int，实际生效的回溯天数
``data.trade_date`` : str，实际使用的交易日；`""` 表示按 days 回溯

4) ``GET /api/score/detail`` —— 市场温度明细 + 历史
---------------------------------------------------
``data.latest`` : object|null —— **本地没有任何行情时为 null**（不造 0 分）
    ``trade_date``      : str，`YYYY-MM-DD`
    ``total_score``     : float，0..100
    ``position_advice`` : str，`进攻` / `均衡` / `防守`
    ``factors[]``       : {``name``: str, ``score``: float 0..100,
                           ``weight``: float 0..1（已归一化）,
                           ``note``: str, ``excluded``: bool（True = 样本不足，未参与加权）}
    ``detail``          : object，后端原始明细（含中文键：`仓位建议` / `权重` / `警告` 等）
    ``warnings[]``      : list[str]，`detail["警告"]` 的原样拷贝（无警告为 `[]`）
``data.history[]`` : list，按日期升序：
    ``trade_date`` str / ``total_score`` float /
    ``trend_score`` ``volume_score`` ``valuation_score`` ``capital_score``
    ``sentiment_score``：float|null / ``position_advice`` str|null
    （最多 250 条，取库里**最近** 250 条后升序）
``data.thresholds`` : {``attack``: float, ``defend``: float}，0..100 的评分阈值

5) ``GET /api/funds`` —— 自选基金一览 + 4433 筛选
--------------------------------------------------
``data.summaries[]``
    ``code`` str / ``name`` str / ``nav`` float|null（单位净值，元/份）/
    ``nav_date`` str|null（`YYYY-MM-DD`）/ ``days`` int|null（净值样本数）/
    ``annual_return`` float|null（小数）/ ``max_drawdown`` float|null（小数，负数）/
    ``sharpe`` float|null
    —— 无净值时只有 `code` / `name` / `nav=null` / `nav_date=null`，其余键缺失
``data.screening[]`` —— `FundScreeningRow` 原样 dump：
    ``code`` str / ``name`` str / ``start_date`` ``end_date`` str|null /
    ``days`` int / ``total_return`` ``annual_return`` ``max_drawdown``
    ``volatility`` float（小数）/ ``sharpe`` float|null /
    ``return_1y`` ``return_2y`` ``return_3y`` ``return_5y`` float|null /
    ``rank_1y`` ``rank_2y`` ``rank_3y`` int|null /
    ``rank_total_1y`` ``rank_total_2y`` ``rank_total_3y`` int|null（分位的分母）/
    ``rank_scope`` str（``peer_market`` 全市场同类 / ``pool`` 池内近似 / ``unknown`` 无可用排名）/
    ``rank_as_of`` str|null（排名取数日期，仅 peer_market 有值）/
    ``pass_4433`` bool / ``reasons`` ``reject_reasons`` list[str] /
    ``score`` float / ``passed_quality`` bool / ``score_detail`` object
``data.codes`` : list[str]，`settings.watchlist.funds` 原样

6) ``GET /api/backtest?code=&strategy=dual-ma&fast=20&slow=60&cash=100000``
---------------------------------------------------------------------------
``data.options``   : list[str]，自选**股票 + ETF + 基金**代码（页面口径，无名称）
``data.selected``  : str，实际回测代码（`code` 为空取 options[0]）
``data.strategy``  : str，`dual-ma` / `dca` / `grid`（小写）
``data.params``    : {``fast``: int, ``slow``: int, ``cash``: float}
``data.result``    : object|null —— 本地无行情 / 代码无效时为 null
    ``code`` ``name`` ``strategy`` str / ``start`` ``end`` str（`YYYY-MM-DD`）/
    ``initial_cash`` ``final_value`` float（元）/
    ``total_return`` ``annual_return`` ``max_drawdown`` ``volatility``
    ``win_rate`` ``benchmark_return`` float（小数）/
    ``sharpe`` float / ``trade_count`` int /
    ``equity_curve[]``: {``date`` str, ``equity`` float 元, ``close`` float,
                        ``position`` float 0..1} /
    ``trades[]``: {``trade_date`` str, ``side`` str, ``price`` ``shares``
                  ``amount`` ``fee`` float, ``reason`` str} /
    ``params`` object（策略自身参数，键可能是中文）/
    ``notes`` list[str]
``data.comparison[]`` —— 同一标的三策略对比（中文键，后端原样）：
    ``策略`` str / ``总收益%`` ``年化%`` ``回撤%`` ``夏普`` ``买入持有%`` float /
    ``交易数`` int
    —— 每个策略都按 config 默认参数各跑一次，**不是** `fast`/`slow` 的当前值

7) ``GET /api/pick?with_nav=0&asset_types=`` —— 标的池 / 筛选 / 已存方案 / ETF 覆盖
---------------------------------------------------------------------------
``with_nav=1`` 会逐只拉净值（慢、可能联网），默认 0 只做粗筛。
``asset_types`` 逗号分隔（``stock`` / ``fund,etf``），空 = 全市场；
**universe / screen / plans 三处同步过滤**，选股页与选基页各拿自己的池子。

``data.universe`` : {``总数``: int, ``明细``: [{``asset_type`` str,
                    ``category`` str|null, ``n`` int}]}
``data.market``   : object|null —— 市场温度摘要
    ``trade_date`` str / ``total_score`` float / ``position_advice`` str /
    ``warnings`` list[str]
``data.screen``   : object|null —— `ScreenReport.to_dict()` 原样（中文键）：
    ``日期`` str / ``扫描标的数`` ``通过粗筛`` ``完成精算`` int /
    ``候选``: {类别: [{``code`` ``name`` ``asset_type`` ``category`` str,
                      ``score`` float, ``ret_1m``..``ret_3y`` float|null,
                      ``nav_days`` int, ``annual_return`` ``max_drawdown``
                      ``volatility`` ``sharpe`` float|null,
                      ``is_index_fund`` bool, ``reasons`` ``risks`` list[str],
                      ``source`` str}]} /
    ``剔除统计``: {原因: int} / ``说明`` list[str]
``data.plans[]``  : list，`action_plan` 行原样（近 7 天、最多 80 条）：
    ``plan_date`` str / ``action`` ``code`` ``name`` ``category`` str /
    ``amount`` ``suggested_weight`` ``current_weight`` ``dca_amount``
    ``dca_times`` ``trigger_value`` ``stop_loss`` ``take_profit``
    ``score`` float|null / ``dca_period`` ``reason`` ``risk`` ``status`` str|null
``data.coverage`` : {``总数``: int, ``有收益数据的``: int,
                    ``明细``: [{``category`` str, ``总数`` int,
                                ``有近1年`` int, ``有近6月`` int}]}

错误信封
========
所有端点内部异常返回 ``fail(500, "internal_error", ..., details={"where": "<端点>"})``，
并 `logger.exception` 记完整堆栈；**不会**把异常抛给前端变成整页 500。
参数非法返回 400 `bad_request`（仅 `/api/backtest` 的 fast/slow/cash/strategy 做校验）。
"""

from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy import text

from app.config import normalize_code
from app.db import read_df
from app.web.api import _jsonable, fail, ok
from app.web.routes import _f, _load_action_plans, _rolling_mean

router = APIRouter(prefix="/api", tags=["pages"])

#: `/api/market/klines` 的 days 允许区间
MIN_KLINE_DAYS = 30
MAX_KLINE_DAYS = 1200

#: `/api/signals` 的 days 允许区间（自然日）
MAX_SIGNAL_DAYS = 365

#: 与 `routes.signals_page` 一致：一次最多 300 行
SIGNAL_LIMIT = 300

#: `/api/pick` 的 asset_types 允许值：选股页 = stock，选基页 = fund,etf
PICK_ASSET_TYPES = frozenset({"stock", "etf", "fund"})


# ---------------------------------------------------------------------------
# 序列化与通用工具
# ---------------------------------------------------------------------------


def _clean(key: str, value: Any) -> Any:
    """把任意嵌套结构转成严格 JSON 可编码的形状。

    先走 `_jsonable()`（复用它的 NaN/NaT/date/datetime 规则），
    再兜底它没覆盖的类型：numpy 标量、`Decimal`、`inf`、pandas `Timestamp`。
    **必须递归**：`JSONResponse` 只会在最外层兜底，嵌套里的 date/NaN 会直接 500。
    """
    if isinstance(value, dict):
        return {str(k): _clean(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(key, item) for item in value]
    if value is None:
        return None

    try:
        cleaned = _jsonable(key, value)
    except (TypeError, ValueError):
        # `_jsonable` 对 "id" 会强转 int，值不是数字时不要让它把整页拖垮
        cleaned = value

    if cleaned is None:
        return None
    if isinstance(cleaned, bool) or isinstance(cleaned, (int, str)):
        return cleaned
    if isinstance(cleaned, float):
        return cleaned if math.isfinite(cleaned) else None
    if isinstance(cleaned, Decimal):
        return float(cleaned) if cleaned.is_finite() else None
    if isinstance(cleaned, (datetime, date)):
        return cleaned.isoformat()
    if hasattr(cleaned, "item"):  # numpy 标量
        return _clean(key, cleaned.item())
    if hasattr(cleaned, "isoformat"):  # pandas.Timestamp
        return str(cleaned.isoformat())[:10]
    return str(cleaned)


def _settings(request: Request):
    return request.app.state.settings


def _internal_error(where: str, exc: Exception) -> JSONResponse:
    """统一 500：记完整堆栈，前端只拿到一个可读的 where。"""
    logger.exception(f"[API/pages] {where} 失败：{type(exc).__name__}: {exc}")
    return fail(
        500,
        "internal_error",
        "服务端处理失败，请查看后端日志",
        details={"where": where},
    )


def _watch_pairs(settings: Any) -> list[tuple[str, str]]:
    """自选池 -> [(code, type)]，顺序与 `routes.market_page` 完全一致。"""
    watch = settings.watchlist
    return (
        [(c, "stock") for c in watch.stocks]
        + [(c, "etf") for c in watch.etfs]
        + [(c, "index") for c in watch.indices]
        + [(c, "fund") for c in watch.funds]
    )


def _instrument_names(
    settings: Any, pairs: list[tuple[str, str]]
) -> dict[tuple[str, str], str]:
    """批量取 `(asset_type, code) -> 名称`，一次查询，避免下拉框 N+1。

    为什么要按类型取：A 股 / 基金 / 指数共用 6 位代码空间，`000905` 既是
    "中证500"（指数）也是"厦门港务"（股票）。扁平 `code -> name` 会让指数
    显示股票名（实测行情页下拉框就是这样）。来源优先级：
    `instruments`（按类型）→ `universe`（补 ETF 全名）→ `INDEX_NAMES` 静态表。
    名称只是展示，任何异常都退化为空表，不能影响接口。
    """
    names: dict[tuple[str, str], str] = {}
    codes = sorted({normalize_code(code) for code, _ in pairs if code})
    if codes:
        try:
            frame = read_df(
                text(
                    "SELECT code, asset_type, name FROM instruments "
                    "WHERE code = ANY(:codes) AND name IS NOT NULL AND name <> ''"
                ),
                {"codes": codes},
            )
            for row in frame.to_dict("records"):
                names[(str(row["asset_type"]), str(row["code"]))] = str(row["name"])
        except Exception as exc:  # noqa: BLE001 - 名称只是展示
            logger.debug(f"[API/pages] 批量读取标的名称失败（忽略）：{exc}")
        try:
            frame = read_df(
                text(
                    "SELECT code, asset_type, name FROM universe "
                    "WHERE code = ANY(:codes) AND name IS NOT NULL AND name <> ''"
                ),
                {"codes": codes},
            )
            for row in frame.to_dict("records"):
                names.setdefault(
                    (str(row["asset_type"]), str(row["code"])), str(row["name"])
                )
        except Exception as exc:  # noqa: BLE001 - universe 可能还没建
            logger.debug(f"[API/pages] 从 universe 补名称失败（忽略）：{exc}")

    from app.config import INDEX_NAMES

    for code, asset_type in pairs:
        code = normalize_code(code)
        if not code:
            continue
        if asset_type == "index" and INDEX_NAMES.get(code):
            names[(asset_type, code)] = INDEX_NAMES[code]
        if names.get((asset_type, code)):
            continue
        # 最后兜底：旧解析器（按 resolve_asset_type 找任意类型的名字）。
        # 可能跨类型，但总比让页面显示空名好；指数已在上面用静态表兜住。
        try:
            from app.analysis import get_instrument_name

            fallback = str(get_instrument_name(settings, code) or "")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[API/pages] 取 {code} 名称失败（忽略）：{exc}")
            fallback = ""
        if fallback and fallback != code:
            names[(asset_type, code)] = fallback
    return names


def _instrument_name(settings: Any, code: str, asset_type: str | None = None) -> str:
    """取单个标的的中文名（按类型精确匹配）；取不到返回空串。"""
    normalized = normalize_code(code)
    if not normalized:
        return ""
    kind = asset_type or ""
    return _instrument_names(settings, [(normalized, kind)]).get((kind, normalized), "")


def _ma_series(closes: list[float | None], window: int) -> list[float | None]:
    """均线序列，**长度与 closes 对齐**。

    页面里的写法是 `[None] * (window-1) + _rolling_mean(...)`；
    当样本不足一个窗口时它会比 closes 还长（30 根 K 线配 MA60 会得到 59 个点），
    前端按索引对齐时间轴时就会错位，所以这里统一裁到 closes 的长度。
    """
    values = [None] * (window - 1) + _rolling_mean(closes, window)
    return values[: len(closes)]


# ---------------------------------------------------------------------------
# 1. 自选池可选标的
# ---------------------------------------------------------------------------


@router.get("/market/instruments")
def api_market_instruments(request: Request) -> JSONResponse:
    """自选池可选标的：`{options: [{code, type, name}], default_code}`。"""
    try:
        settings = _settings(request)
        pairs = _watch_pairs(settings)
        names = _instrument_names(settings, pairs)
        options = [
            {"code": code, "type": kind, "name": names.get((kind, normalize_code(code)), "")}
            for code, kind in pairs
        ]
        return ok({"options": options, "default_code": pairs[0][0] if pairs else ""})
    except Exception as exc:  # noqa: BLE001
        return _internal_error("market_instruments", exc)


# ---------------------------------------------------------------------------
# 2. K 线 / 基金净值
# ---------------------------------------------------------------------------


def _load_bar_series(
    code: str, adjust: str, days: int, asset_type: str = "stock"
) -> dict[str, Any]:
    """日线序列（逻辑与 `routes.market_page` 的 load() 一致）。

    `asset_type` 必须与 `adjust` 一起下推：000905 的 none 是指数、
    qfq 是股票，只按 code + adjust 取会在口径回退时读到另一类序列。
    """
    empty: dict[str, Any] = {
        "mode": "bar",
        "dates": [],
        "candles": [],
        "closes": [],
        "volume": [],
        "ma": {"MA20": [], "MA60": []},
    }
    frame = read_df(
        text(
            """
            SELECT trade_date, open, high, low, close, volume
            FROM daily_bars
            WHERE code = :code AND adjust = :adjust AND asset_type = :asset_type
            ORDER BY trade_date DESC LIMIT :limit
            """
        ),
        {"code": code, "adjust": adjust, "asset_type": asset_type, "limit": days},
    )
    if frame.empty:
        return empty

    frame = frame.iloc[::-1].reset_index(drop=True)
    dates = [str(d)[:10] for d in frame["trade_date"]]
    opens = [_f(v) for v in frame["open"]]
    closes = [_f(v) for v in frame["close"]]
    lows = [_f(v) for v in frame["low"]]
    highs = [_f(v) for v in frame["high"]]
    volumes = [_f(v, 0) for v in frame["volume"]]
    return {
        "mode": "bar",
        "dates": dates,
        "candles": [
            [o, c, low, h] for o, c, low, h in zip(opens, closes, lows, highs, strict=False)
        ],
        "closes": closes,
        "volume": volumes,
        "ma": {"MA20": _ma_series(closes, 20), "MA60": _ma_series(closes, 60)},
    }


def _load_nav_series(code: str, days: int) -> dict[str, Any]:
    """基金净值序列：candles 用 `[nav, nav, nav, nav]`（与页面一致）。"""
    empty: dict[str, Any] = {
        "mode": "nav",
        "dates": [],
        "candles": [],
        "closes": [],
        "volume": [],
        "ma": {"MA20": [], "MA60": []},
    }
    frame = read_df(
        text(
            """
            SELECT nav_date, unit_nav
            FROM fund_nav WHERE code = :code ORDER BY nav_date DESC LIMIT :limit
            """
        ),
        {"code": code, "limit": days},
    )
    if frame.empty:
        return empty

    frame = frame.iloc[::-1].reset_index(drop=True)
    dates = [str(d)[:10] for d in frame["nav_date"]]
    closes = [_f(v) for v in frame["unit_nav"]]
    return {
        "mode": "nav",
        "dates": dates,
        "candles": [[c, c, c, c] for c in closes],
        "closes": closes,
        "volume": [],
        "ma": {"MA20": _ma_series(closes, 20), "MA60": _ma_series(closes, 60)},
    }


@router.get("/market/klines")
def api_market_klines(
    request: Request,
    code: str = "",
    days: int = 250,
) -> JSONResponse:
    """K 线 / 净值曲线（只读本地库）。`days` 被夹到 30..1200。"""
    try:
        settings = _settings(request)
        days = max(MIN_KLINE_DAYS, min(MAX_KLINE_DAYS, int(days)))
        pairs = _watch_pairs(settings)
        selected = normalize_code(code) if code else (pairs[0][0] if pairs else "")
        # 池内以**用户声明**为准；池外必须查真实类型，不能一律当股票。
        # 选股选基 / 计划 / 个股页的「查看行情」都带任意 code 进来，实测 518880
        # （黄金ETF华安）被判成 stock，前端 priceDigits 从 ETF 的 3 位掉到 2 位
        # （7.897 显示成 7.90），徽章也写着 stock。
        selected_type = next((t for c, t in pairs if c == selected), "")
        if not selected_type and selected:
            from app.analysis.prices import resolve_asset_type

            selected_type = resolve_asset_type(settings, selected)
        selected_type = selected_type or "stock"

        if not selected:
            payload: dict[str, Any] = {
                "code": "",
                "name": "",
                "type": "stock",
                **_load_bar_series("", "none", 0),
            }
            return ok(_clean("", payload))

        if selected_type == "fund":
            adjust = "nav"
            series = _load_nav_series(selected, days)
        else:
            # M-12：口径按标的类型定——**指数 none，ETF 与股票走配置的复权口径**。
            # 早先这里把 ETF 也强制 none，而 ETF 日线从 2026-10-23 起只同步 qfq，
            # 于是行情页画的是两个月前的旧价格（实测 510300 停在 10-22，
            # 页面却照常显示，只有曲线末尾看起来"最近没动"）。
            from app.config import adjust_for_asset

            adjust = adjust_for_asset(selected_type, settings.strategy.adjust)
            series = _load_bar_series(selected, adjust, days, selected_type)
            if not series["dates"] and adjust != "none":
                # 存量过渡：M-12 之前同步的 ETF 只有 none 口径。
                # 回退到 none 并**如实标注 adjust=none**，不拿空图糊弄用户。
                series = _load_bar_series(selected, "none", days, selected_type)
                adjust = "none"

        payload = {
            "code": selected,
            "name": _instrument_name(settings, selected, selected_type),
            "type": selected_type,
            # 019：页面标题显示「K 线（—）」是因为这里一直没返回口径。
            "adjust": adjust,
            **series,
        }
        return ok(_clean("", payload))
    except Exception as exc:  # noqa: BLE001
        return _internal_error("market_klines", exc)


# ---------------------------------------------------------------------------
# 3. 信号
# ---------------------------------------------------------------------------


@router.get("/signals")
def api_signals(
    request: Request,
    days: int = 30,
    trade_date: str = "",
) -> JSONResponse:
    """历史信号（行原样返回，字段不重命名）。"""
    try:
        from app.analysis import load_signals

        settings = _settings(request)
        days = max(1, min(MAX_SIGNAL_DAYS, int(days)))

        target: date | None = None
        if trade_date.strip():
            try:
                target = date.fromisoformat(trade_date.strip())
            except ValueError:
                # 与 `routes.signals_page` 一致：非法日期按未指定处理
                target = None

        rows = load_signals(settings, trade_date=target, days=days, limit=SIGNAL_LIMIT)
        items = [
            {str(k): _clean(str(k), v) for k, v in row.items()} for row in rows
        ]
        # 019：`load_signals` 只返回 code，页面「名称」列恒显示「—」。
        # 批量补中文名（一次查询，避免逐行取名的 N+1），**按自选池声明的类型**
        # 精确匹配——信号代码可能重码（000905 既是中证500 也是厦门港务）。
        codes = sorted({normalize_code(str(it.get("code") or "")) for it in items if it.get("code")})
        if codes:
            try:
                pref = {normalize_code(c): t for c, t in _watch_pairs(settings)}
                names = _instrument_names(settings, [(c, pref.get(c, "")) for c in codes])
                for it in items:
                    code = normalize_code(str(it.get("code") or ""))
                    name = names.get((pref.get(code, ""), code), "")
                    if name:
                        it["name"] = name
                    else:
                        it["name"] = it.get("name") or ""
            except Exception as exc:  # noqa: BLE001 - 名称只是展示，不能影响信号
                logger.debug(f"[API/pages] 批量补信号名称失败（忽略）：{exc}")
        return ok(
            {
                "items": items,
                "days": days,
                "trade_date": target.isoformat() if target else "",
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _internal_error("signals", exc)


# ---------------------------------------------------------------------------
# 4. 市场温度明细
# ---------------------------------------------------------------------------


@router.get("/score/detail")
def api_score_detail(request: Request) -> JSONResponse:
    """市场温度：最新评分（含因子拆解）+ 历史 + 阈值。无行情时 `latest=null`。"""
    try:
        from app.analysis import compute_market_score, market_score_history

        settings = _settings(request)
        # persist=False：只读接口绝不落库
        market = compute_market_score(settings, persist=False)
        history = market_score_history(settings, days=250)

        latest: dict[str, Any] | None = None
        if market is not None:
            detail = market.detail or {}
            latest = {
                "trade_date": market.trade_date.isoformat(),
                "total_score": market.total_score,
                "position_advice": market.position_advice,
                "factors": [
                    {
                        "name": factor.name,
                        "score": factor.score,
                        "weight": factor.weight,
                        "note": factor.note,
                        "excluded": factor.excluded,
                    }
                    for factor in market.factors
                ],
                "detail": detail,
                "warnings": list(detail.get("警告") or []),
            }

        payload = {
            "latest": latest,
            "history": history,
            "thresholds": {
                "attack": settings.scoring.attack_threshold,
                "defend": settings.scoring.defend_threshold,
            },
        }
        return ok(_clean("", payload))
    except Exception as exc:  # noqa: BLE001
        return _internal_error("score_detail", exc)


# ---------------------------------------------------------------------------
# 5. 基金
# ---------------------------------------------------------------------------


@router.get("/funds")
def api_funds(request: Request) -> JSONResponse:
    """自选基金一览 + 4433 筛选（`persist=False`）。"""
    try:
        from app.analysis import fund_summary, screen_funds

        settings = _settings(request)
        summaries = fund_summary(settings)
        screening = [row.model_dump() for row in screen_funds(settings, persist=False)]
        payload = {
            "summaries": summaries,
            "screening": screening,
            "codes": list(settings.watchlist.funds),
        }
        return ok(_clean("", payload))
    except Exception as exc:  # noqa: BLE001
        return _internal_error("funds", exc)


@router.get("/stocks")
def api_stocks(request: Request) -> JSONResponse:
    """自选股票一览 + 评分概览（与 `/funds` 对称；评分复用选股筛选器，仅股票、不联网）。

    `screening` 来自系统唯一的选股筛选器 `InstrumentScreener`
    （`asset_types=["stock"]`、`with_nav=False`），只把结果按自选池代码过滤出来；
    不在候选里的股票标记 `passed=False` 并说明原因，绝不假装它们通过了筛选。
    """
    try:
        from app.analysis import stock as stock_mod
        from app.analysis.screener import InstrumentScreener, ScreenSettings

        settings = _settings(request)
        summaries = stock_mod.stock_summary(settings)

        cand_map: dict[str, Any] = {}
        try:
            report = InstrumentScreener(settings, ScreenSettings()).run(
                asset_types=["stock"], with_nav=False
            )
            for items in report.candidates.values():
                for cand in items:
                    if cand.asset_type == "stock":
                        cand_map[normalize_code(cand.code)] = cand
        except Exception as exc:  # noqa: BLE001 - 评分概览失败不影响股票池本身
            # 全量池未就绪不是「评分失败」：必须明确阻断，不能把整池都标成未通过。
            from app.data.universe_gate import UniverseNotReady

            if isinstance(exc, UniverseNotReady):
                return fail(409, "universe_not_ready", str(exc), details=exc.details())
            logger.warning(f"股票评分概览失败（不影响股票池）：{type(exc).__name__}: {exc}")

        screening: list[dict[str, Any]] = []
        for s in summaries:
            cand = cand_map.get(normalize_code(str(s["code"])))
            if cand is not None:
                screening.append(
                    {
                        "code": cand.code,
                        "name": cand.name,
                        "score": round(cand.score, 2),
                        "ret_1y": cand.ret_1y,
                        "annual_return": cand.annual_return,
                        "sharpe": cand.sharpe,
                        "max_drawdown": cand.max_drawdown,
                        "passed": True,
                        "reasons": cand.reasons,
                    }
                )
            else:
                screening.append(
                    {
                        "code": s["code"],
                        "name": s["name"],
                        "score": None,
                        "passed": False,
                        "reasons": ["未进入候选（不满足趋势一致性或样本不足）"],
                    }
                )

        payload = {
            "summaries": summaries,
            "screening": screening,
            "codes": list(settings.watchlist.stocks),
        }
        return ok(_clean("", payload))
    except Exception as exc:  # noqa: BLE001
        return _internal_error("stocks", exc)


# ---------------------------------------------------------------------------
# 6. 回测
# ---------------------------------------------------------------------------


@router.get("/backtest")
def api_backtest(
    request: Request,
    code: str = "",
    strategy: str = "dual-ma",
    fast: int = 20,
    slow: int = 60,
    cash: float = 100000.0,
) -> JSONResponse:
    """单标回测 + 三策略对比（只读，不落库）。"""
    try:
        from app.analysis import compare_strategies, run_backtest

        settings = _settings(request)
        strategy = (strategy or "dual-ma").strip().lower()
        if strategy in ("dual_ma", "ma"):
            strategy = "dual-ma"
        if strategy not in ("dual-ma", "dca", "grid"):
            return fail(
                400,
                "bad_request",
                "strategy 只能是 dual-ma / dca / grid",
                details={"strategy": strategy},
            )
        if min(fast, slow) < 1:
            return fail(
                400, "bad_request", "fast / slow 必须为正整数", details={"fast": fast, "slow": slow}
            )
        if strategy == "dual-ma" and fast >= slow:
            return fail(
                400,
                "bad_request",
                "dual-ma 要求 fast < slow",
                details={"fast": fast, "slow": slow},
            )
        if cash <= 0:
            return fail(400, "bad_request", "cash 必须为正数", details={"cash": cash})

        watch = settings.watchlist
        options = watch.stocks + watch.etfs + watch.funds
        selected = normalize_code(code) if code else (options[0] if options else "")

        result = (
            run_backtest(
                settings,
                code=selected,
                strategy=strategy,
                initial_cash=cash,
                fast=fast,
                slow=slow,
            )
            if selected
            else None
        )
        comparison = compare_strategies(settings, selected) if selected else []

        payload = {
            "options": options,
            "selected": selected,
            "strategy": strategy,
            "params": {"fast": fast, "slow": slow, "cash": cash},
            "result": result.model_dump() if result is not None else None,
            "comparison": comparison,
        }
        return ok(_clean("", payload))
    except ValueError as exc:
        return fail(400, "bad_request", str(exc), details={"where": "backtest"})
    except Exception as exc:  # noqa: BLE001
        return _internal_error("backtest", exc)


# ---------------------------------------------------------------------------
# 7. 自主选股选基
# ---------------------------------------------------------------------------


@router.get("/pick")
def api_pick(request: Request, with_nav: int = 0, asset_types: str = "") -> JSONResponse:
    """全市场标的池概况 + 筛选候选 + 已存方案 + ETF 收益覆盖。

    `with_nav=0`（默认）只做粗筛，不联网、不拉净值。
    **默认关闭缓存**：筛选结果依赖库里的最新行情；019 之前 docstring 写
    「不加缓存」但 ``run()`` 默认 ``use_cache=True``，实际会命中当日旧结果。

    `asset_types`（逗号分隔，可空）把三块数据限定在同一批资产类型里：
    选股页传 `stock`，选基页传 `fund,etf`，空 = 全市场（旧行为）。
    universe / screen / plans **必须同步过滤**——否则「候选池规模」会拿
    全市场当分母，而候选只有一半资产，池子口径就自相矛盾了。
    ETF 收益覆盖只与基金相关，纯选股请求不再白查一次。
    """
    try:
        from app.analysis.market_score import compute_market_score
        from app.analysis.screener import InstrumentScreener, ScreenSettings
        from app.data.etf_backfill import etf_return_coverage
        from app.data.universe import universe_stats

        settings = _settings(request)
        types = [t.strip().lower() for t in (asset_types or "").split(",") if t.strip()]
        invalid = sorted(set(types) - PICK_ASSET_TYPES)
        if invalid:
            return fail(
                400,
                "bad_request",
                f"不支持的 asset_types：{', '.join(invalid)}",
                details={"allowed": sorted(PICK_ASSET_TYPES)},
            )

        # 全集且最新是前置条件：快照陈旧时立即启动后台补齐并返回 409，
        # 绝不拿旧池/子集继续筛。页面拿到 details 后展示缺口与进度。
        from app.data.universe_gate import UniverseNotReady, ensure_universe_ready

        try:
            readiness = ensure_universe_ready(settings, asset_types=types or None, wait=False)
        except UniverseNotReady as exc:
            return fail(409, "universe_not_ready", str(exc), details=exc.details())

        universe = universe_stats(settings)
        universe["收益快照截至"] = readiness.as_of
        universe["目标交易日"] = (
            readiness.expected.isoformat() if readiness.expected else None
        )
        if types:
            details = [row for row in universe.get("明细") or [] if str(row.get("asset_type")) in types]
            universe = {"总数": sum(int(row.get("n") or 0) for row in details), "明细": details}

        market = compute_market_score(settings, persist=False)
        market_payload = (
            {
                "trade_date": market.trade_date.isoformat(),
                "total_score": market.total_score,
                "position_advice": market.position_advice,
                "warnings": list((market.detail or {}).get("警告") or []),
            }
            if market is not None
            else None
        )

        screen = InstrumentScreener(settings, ScreenSettings()).run(
            with_nav=bool(with_nav), asset_types=types or None, use_cache=False
        )
        # 覆盖度是 ETF 口径；纯选股页面不需要，省一次查询
        coverage = (
            etf_return_coverage(settings)
            if (not types or "etf" in types)
            else {}
        )
        screen_dict = screen.to_dict() if screen is not None else None
        # 019 / H-4：选基链路接上 4433 同类排名标注。原实现 /api/pick
        # 从不触达 screen_funds，页面却宣称「看 4433」。标注函数不存在或
        # 缓存过期时都要在「说明」里讲清，不能静默当作已判定。
        if screen_dict is not None and (
            not types or any(t in ("fund", "etf") for t in types)
        ):
            note = ""
            try:
                from app.analysis.fund import annotate_peer_4433

                codes = [
                    c["code"]
                    for items in screen_dict.get("候选", {}).values()
                    for c in items
                ]
                ann = annotate_peer_4433(settings, codes) or {}
                # 019：「池子多大 / 排第几 / 样本够不够」必须真有数。
                # 排名分子分母由 annotate 从保鲜期缓存带回；净值样本天数
                # 按 code 一次批量查（不逐只），ETF 没有净值时留空并显示「—」，
                # 由页面标注「ETF 无净值，用价格序列近似」。
                nav_days: dict[str, int] = {}
                if codes:
                    try:
                        frame = read_df(
                            text(
                                "SELECT code, count(*) AS nav_days FROM fund_nav "
                                "WHERE code = ANY(:codes) GROUP BY code"
                            ),
                            {"codes": [str(c) for c in codes]},
                        )
                        nav_days = {
                            str(r["code"]): int(r["nav_days"])
                            for r in frame.to_dict("records")
                        }
                    except Exception as exc:  # noqa: BLE001 - 样本天数只是展示，不能影响筛选
                        logger.debug(f"[API/pages] 批量取净值样本天数失败（忽略）：{exc}")
                for items in screen_dict.get("候选", {}).values():
                    for cand in items:
                        info = ann.get(str(cand.get("code"))) or {}
                        cand["rank_scope"] = info.get("rank_scope") or "unknown"
                        cand["pass_4433"] = info.get("pass_4433")
                        cand["rank_note"] = info.get("note")
                        cand["rank_as_of"] = info.get("rank_as_of")
                        cand["rank_1y"] = info.get("rank_1y")
                        cand["rank_total_1y"] = info.get("rank_total_1y")
                        cand["nav_days"] = nav_days.get(str(cand.get("code")))
                note = (
                    "4433 排名口径随候选给出：peer_market=全市场同类、pool=池内近似、"
                    "unknown=无排名、expired=缓存过期；不同口径的分位不可互换。"
                    if ann
                    else "同类排名缓存不可用或已过期：本次未做 4433 判定，"
                    "执行 afc fund rank 更新（不是「4433 未通过」）。"
                )
            except Exception as exc:  # noqa: BLE001
                note = f"4433 标注不可用（{type(exc).__name__}），本次未做判定。"
            screen_dict["4433口径"] = note
            screen_dict["说明"] = list(screen_dict.get("说明") or []) + [note]

        coverage_warning = ""
        if coverage:
            total_etf = int(coverage.get("总数") or 0)
            with_ret = int(coverage.get("有收益数据的") or 0)
            if total_etf and with_ret / total_etf < 0.2:
                coverage_warning = (
                    f"ETF 腿只覆盖 {with_ret}/{total_etf} 只有区间收益的标的："
                    "本次「基金 / ETF 筛选」实质只覆盖场外基金，ETF 结论不完整。"
                    "可执行 `afc etf-returns --sync N` 分批补日线后重试。"
                )
                if screen_dict is not None:
                    screen_dict["说明"] = list(screen_dict.get("说明") or []) + [
                        coverage_warning
                    ]
        payload = {
            "universe": universe,
            "market": market_payload,
            "screen": screen_dict,
            "plans": _load_action_plans(settings, asset_types=types or None),
            "coverage": coverage,
            "coverage_warning": coverage_warning,
            "方案口径": (
                "可执行方案由后台任务按业务线生成（with_nav=1，score 含精算加分）；"
                "与本页默认粗筛候选的 score 不同源，数值不直接可比"
            ),
        }
        return ok(_clean("", payload))
    except Exception as exc:  # noqa: BLE001
        return _internal_error("pick", exc)


@router.get("/portfolio-advice")
def api_portfolio_advice(request: Request) -> JSONResponse:
    """组合调整建议（F-TB2 新增 SPA 出口）。

    只读：传入 ``persist=False`` 的市场评分，``build_portfolio_advice`` 不写库。
    除既有调仓建议外，额外返回组合层风险控制字段：
    ``portfolio_vol_annualized`` / ``portfolio_drawdown`` / ``drawdown_protect``，
    以及方法披露 ``portfolio_vol_method`` / ``portfolio_drawdown_method``
    与尾部风险画像 ``tail_risk``（VaR/CVaR/蒙特卡洛/情景压力，可为 null）。
    """
    try:
        settings = _settings(request)
        from app.analysis.market_score import compute_market_score
        from app.analysis.portfolio import build_portfolio_advice

        market = compute_market_score(settings, persist=False)
        advice = build_portfolio_advice(settings, market=market)
        if advice is None:
            return ok(None)
        payload = {
            "trade_date": advice.trade_date.isoformat(),
            "total_score": advice.total_score,
            "advice": advice.advice,
            "target_stock_weight": advice.target_stock_weight,
            "target_fund_weight": advice.target_fund_weight,
            "current_stock_weight": advice.current_stock_weight,
            "current_fund_weight": advice.current_fund_weight,
            "total_value": advice.total_value,
            "rebalance_triggered": advice.rebalance_triggered,
            "trigger_reason": advice.trigger_reason,
            "portfolio_vol_annualized": advice.portfolio_vol_annualized,
            "portfolio_drawdown": advice.portfolio_drawdown,
            "portfolio_vol_method": advice.portfolio_vol_method,
            "portfolio_drawdown_method": advice.portfolio_drawdown_method,
            "tail_risk": advice.tail_risk,
            "drawdown_protect": advice.drawdown_protect,
            "suggestions": [s.model_dump() for s in advice.suggestions],
            "risks": advice.risks,
            "notes": advice.notes,
        }
        return ok(_clean("", payload))
    except Exception as exc:  # noqa: BLE001
        return _internal_error("portfolio-advice", exc)


#: 样本外滚动检验产物里，逐 fold 只保留这些键（丢掉 params/日收益大数组，
#: 前端诚实卡片用不到，且 daily_returns 有上千个浮点，整包回传既慢又无意义）。
_WF_FOLD_KEYS = (
    "account", "strategy", "test_year", "test_window",
    "total_return", "annual_return", "max_drawdown", "sharpe",
    "trades", "win_rate", "profit_factor",
    "t_stat", "p_value", "significant_at_5pct",
)
#: 训练/验证/全区间分段评估保留的键。
_VALID_SEG_KEYS = (
    "account", "strategy", "segment", "start", "end", "days",
    "total_return", "annual_return", "max_drawdown", "sharpe",
    "trades", "win_rate", "profit_factor",
    "t_stat", "p_value", "significant_at_5pct",
)


def _read_data_json(name: str) -> dict[str, Any] | None:
    """读 ``data/<name>``；缺失/损坏返回 None（诚实降级，绝不 500 白屏）。"""
    import json

    from app.config import PROJECT_ROOT

    path = PROJECT_ROOT / "data" / name
    if not path.is_file():
        return None
    try:
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.warning(f"[API/pages] 读取 {name} 失败：{exc}")
        return None
    return data if isinstance(data, dict) else None


@router.get("/validation")
def api_validation(request: Request) -> JSONResponse:
    """策略样本外检验结论（只读，不连库）。

    把 ``scripts/validate_strategies.py`` 的两份产物诚实呈现给前端：

    * ``data/walk_forward.json`` —— 按年滚动样本外（train=前3年/test=第4年），
      汇总 OOS 日收益的 t 检验：``t_stat`` / ``p_value`` / ``significant_at_5pct``
      / ``oos_mean_return`` / ``verdict``，外加逐 fold 表现与失效参数告警；
    * ``data/validation.json`` —— 训练段选参、验证段（OOS）与全区间分段评估。

    这两份文件早就存在，但前端 Backtest/Sim 页此前写着「后端未提供统计显著性
    （p 值）」——与事实不符。本端点就是把已有的 p 值/结论摆到台面上，
    让用户看到「胜率高 ≠ 期望收益显著为正」。**只读取、不重算、不写库。**

    回撤口径沿用产物原值（sim/metrics 约定：负数表示回撤），前端按负号展示。
    文件缺失时对应段为 None 并在 ``notes`` 写明，``available`` 反映是否至少
    拿到了 walk_forward——绝不假装已检验。
    """
    notes: list[str] = []
    wf_raw = _read_data_json("walk_forward.json")
    valid_raw = _read_data_json("validation.json")

    walk_forward: dict[str, Any] | None = None
    if wf_raw is not None:
        folds = [
            {k: f.get(k) for k in _WF_FOLD_KEYS}
            for f in wf_raw.get("folds", [])
            if isinstance(f, dict)
        ]
        walk_forward = {
            "window": wf_raw.get("window"),
            "train_years": wf_raw.get("train_years"),
            "fold_count": len(folds),
            "rule": wf_raw.get("rule"),
            "t_stat": wf_raw.get("t_stat"),
            "p_value": wf_raw.get("p_value"),
            "significant_at_5pct": wf_raw.get("significant_at_5pct"),
            "oos_mean_return": wf_raw.get("oos_mean_return"),
            "verdict": wf_raw.get("verdict"),
            "folds": folds,
            "warnings": wf_raw.get("warnings", []),
        }
    else:
        notes.append(
            "未找到 data/walk_forward.json：尚未运行 "
            "`python scripts/validate_strategies.py --walk-forward`，无样本外结论可展示。"
        )

    holdout: dict[str, Any] | None = None
    if valid_raw is not None:
        def _segs(key: str) -> list[dict[str, Any]]:
            return [
                {k: s.get(k) for k in _VALID_SEG_KEYS}
                for s in valid_raw.get(key, [])
                if isinstance(s, dict)
            ]

        holdout = {
            "train_window": valid_raw.get("train_window"),
            "valid_window": valid_raw.get("valid_window"),
            "selection": valid_raw.get("selection"),
            "oos_eval_count": valid_raw.get("oos_eval_count"),
            "valid": _segs("valid"),
            "full": _segs("full"),
        }
    else:
        notes.append(
            "未找到 data/validation.json：尚未运行 "
            "`python scripts/validate_strategies.py --out data/validation.json`。"
        )

    generated_at = (wf_raw or {}).get("generated_at") or (valid_raw or {}).get("generated_at")
    payload = {
        "available": walk_forward is not None,
        "generated_at": generated_at,
        "walk_forward": walk_forward,
        "holdout": holdout,
        "notes": notes,
    }
    return ok(_clean("", payload))


@router.get("/param-consistency")
def api_param_consistency(request: Request) -> JSONResponse:
    """参数一致性闸门（只读）：准入结论 vs 生产配置 vs 标的池充足度。

    解决「验证的是一套、跑的是另一套」的静默脱节：

    * ``severity=blocking``：准入已通过（``pass``）却有参数未回接生产——必须处理；
    * ``severity=expected``：未准入（``insufficient`` / ``reject``），不回接是预期，
      但必须显式披露「为什么没生效」；
    * ``severity=unknown``：准入报告缺失，需人工确认；
    * ``pool_warnings``：账户标的池小于可识别下限，参数档位差异不可当作结论。

    只读，绝不改写 config.yaml。
    """
    try:
        settings = _settings(request)
        from app.analysis.param_guard import check_param_consistency

        report = check_param_consistency(settings)
        return ok(_clean("", report.to_dict()))
    except Exception as exc:  # noqa: BLE001
        return _internal_error("param-consistency", exc)


__all__ = ["router"]
