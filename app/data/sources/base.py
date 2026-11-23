"""数据源基础设施：统一接口 + 字段归一化 + 多源降级注册表。

设计目标（对应需求「必须支持多数据源自动降级」）
------------------------------------------------
* 每个源实现**同一套最小接口**（日线 / 基金净值 / 名称 / 可用性）。
* 字段名千差万别（东财中文列、新浪英文列、baostock 全小写），
  统一在 `normalize_frame()` 里归一化成内部标准字段。
* `SourceRegistry` 按优先级依次尝试，任一成功即返回；
  全部失败时抛出 `AllSourcesFailed`，附带每个源的具体原因，便于写入 `last_error`。
* 任一源不可用（未安装 / 网络不通）只降级，不影响整体。
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime
from typing import Any

import pandas as pd
from loguru import logger

from app.config import normalize_code
from app.utils.retry import AllSourcesFailed, InstrumentError, NoDataError, SourceError

# ---------------------------------------------------------------------------
# 标准数据结构
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DailyBar:
    """一行日线（内部标准结构）。"""

    code: str
    trade_date: date
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume: float | None = None
    amount: float | None = None
    pct_chg: float | None = None
    adjust: str = "qfq"
    #: 行情归属（daily_bars.asset_type）。源适配器不一定知道，默认 stock；
    #: 同步写入时会按标的自身的 asset_type 覆盖（见 sync._bar_rows）。
    asset_type: str = "stock"
    source: str = ""

    def to_row(self) -> dict[str, Any]:
        """转成可直接 upsert 到 daily_bars 的字典。"""
        return {f.name: getattr(self, f.name) for f in fields(self)}


@dataclass(slots=True)
class FundNav:
    """一行基金净值。"""

    code: str
    nav_date: date
    unit_nav: float | None = None
    acc_nav: float | None = None
    daily_return: float | None = None
    source: str = ""

    def to_row(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class InstrumentInfo:
    """标的基础信息。"""

    code: str
    name: str = ""
    asset_type: str = "stock"
    market: str = ""
    status: str = "active"


# ---------------------------------------------------------------------------
# 字段归一化
# ---------------------------------------------------------------------------

#: 中文/英文列名 -> 内部标准字段名
#:
#: 说明：不同数据源、不同版本的列名会变；这里做「一对一」映射。
#: 只要脚本与数据源用同一套编码，即使控制台把中文显示成乱码，匹配依然有效。
COLUMN_ALIASES: dict[str, str] = {
    # 日期
    "日期": "trade_date",
    "时间": "trade_date",
    "净值日期": "nav_date",
    "date": "trade_date",
    "trade_date": "trade_date",
    "nav_date": "nav_date",
    # 价格
    "开盘": "open",
    "今开": "open",
    "open": "open",
    "最高": "high",
    "high": "high",
    "最低": "low",
    "low": "low",
    "收盘": "close",
    "最新价": "close",
    "close": "close",
    # 量额
    "成交量": "volume",
    "volume": "volume",
    "成交额": "amount",
    "amount": "amount",
    # 涨跌
    "涨跌幅": "pct_chg",
    "涨跌额": "change",
    "日增长率": "pct_chg",
    "pct_chg": "pct_chg",
    # **baostock 用的是驼峰 `pctChg`**，之前漏了这条映射，导致
    # baostock 是数据源第一优先级、而它写进来的 `pct_chg` 全是 NULL：
    # 市场温度里的「情绪因子」（权重 0.15）因此**结构性失效**，
    # 每次都回落到中性分 50。当时实测全库 `pct_chg IS NOT NULL` = 0 行。
    "pctChg": "pct_chg",
    # 净值
    "单位净值": "unit_nav",
    "累计净值": "acc_nav",
    "unit_nav": "unit_nav",
    "acc_nav": "acc_nav",
    # 其他
    "振幅": "amplitude",
    "换手率": "turnover",
    "代码": "code",
    "名称": "name",
    "基金代码": "code",
    "基金简称": "name",
}

#: 需要转成数值的标准字段
_NUMERIC_FIELDS = ("open", "high", "low", "close", "volume", "amount", "pct_chg", "unit_nav", "acc_nav")


def to_float(value: Any) -> float | None:
    """安全转 float：空值、非数字、千分位、百分号都能处理，失败返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and pd.isna(value):
            return None
        return float(value)
    text = str(value).strip().replace(",", "").replace("%", "")
    if text in {"", "-", "--", "None", "nan", "NaN", "null"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def to_date(value: Any) -> date | None:
    """把各种日期写法转成 `datetime.date`。

    支持 `2024-01-15` / `20240115` / `2024/01/15` / datetime / pandas.Timestamp
    以及带时间戳的字符串。
    """
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, pd.Timestamp):
        return value.date()
    text = str(value).strip()
    if not text or text.lower() in {"nan", "nat", "none"}:
        return None
    for sep in (" ", "T"):
        if sep in text:
            text = text.split(sep, 1)[0]
    digits = text.replace("-", "").replace("/", "").replace(".", "")
    for fmt in ("%Y%m%d", "%Y%m", "%Y"):
        try:
            parsed = datetime.strptime(digits if fmt != "%Y" else text[:4], fmt)
            return parsed.date()
        except ValueError:
            continue
    return None


def normalize_frame(frame: pd.DataFrame, *, source: str = "") -> pd.DataFrame:
    """把任意数据源的 DataFrame 归一化成标准列。

    * 列名按 `COLUMN_ALIASES` 重命名；
    * 数值列强制转 float，非法值变 NaN 后删除价格为空的记录；
    * `trade_date` / `nav_date` 转成 date 对象；
    * 代码列统一归一化为 6 位（防止 `sz.000001` 这类带前缀的写法进库）。

    空帧（连列都没有）返回空 DataFrame 而不是报错：数据源失败时返回空表是常态，
    调用方统一用 `frame.empty` 判断，避免 KeyError 掩盖真正的失败原因。
    """
    empty = pd.DataFrame(columns=["trade_date", "open", "high", "low", "close", "volume"])
    if frame is None or len(frame) == 0 or len(frame.columns) == 0:
        return empty

    df = frame.copy()
    df.columns = [str(c).strip() for c in df.columns]
    rename = {c: COLUMN_ALIASES[c] for c in df.columns if c in COLUMN_ALIASES}
    df = df.rename(columns=rename)
    # 去掉重复列（不同中文列映射到同一标准名时）
    df = df.loc[:, ~df.columns.duplicated()]

    for col in _NUMERIC_FIELDS:
        if col in df.columns:
            df[col] = df[col].map(to_float)

    for date_col in ("trade_date", "nav_date"):
        if date_col in df.columns:
            df[date_col] = df[date_col].map(to_date)

    if "code" in df.columns:
        df["code"] = df["code"].map(normalize_code)

    # 删除关键字段为空（停牌占位行）的记录
    key = "trade_date" if "trade_date" in df.columns else ("nav_date" if "nav_date" in df.columns else None)
    if key:
        df = df[df[key].notna()]
        price_cols = [c for c in ("close", "unit_nav") if c in df.columns]
        if price_cols:
            df = df[df[price_cols].notna().any(axis=1)]

    if source:
        df["source"] = source
    return df.reset_index(drop=True)


#: 东财系接口返回的成交量单位是**手**：`ak.stock_zh_a_hist` / `ak.fund_etf_hist_em`
#: / `ak.index_zh_a_hist`、`ef.stock.get_quote_history` / `ef.fund.get_quote_history`。
#: 1 手 = 100 股（ETF 为 100 份）。库内契约是股/份（`app/models.py` 的 volume 列注释），
#: 所以「手」入库违反既有契约，换算只属于东财链路。
#: 新浪/腾讯兜底（`stock_zh_a_daily` / `fund_etf_hist_sina` / `stock_zh_index_daily`）
#: 三源同日对拍实测已是股/份，**再乘 100 就是把正确数据改错**。
VOLUME_LOT_SIZE = 100


def lots_to_shares(frame: pd.DataFrame) -> pd.DataFrame:
    """把东财系接口的「手」换算成库内契约的「股/份」。

    必须在 `normalize_frame` **之后**调用（volume 已 float 化、缺失为 NaN）。
    无 volume 列 / 空帧原样返回；NaN 保持 NaN（不填 0、不猜）；
    amount 不动——三源实测一致，单位是元。
    """
    if frame is None or len(frame) == 0 or "volume" not in frame.columns:
        return frame
    out = frame.copy()
    out["volume"] = out["volume"] * VOLUME_LOT_SIZE
    return out


def frame_to_bars(
    frame: pd.DataFrame,
    code: str,
    *,
    adjust: str = "qfq",
    source: str = "",
) -> list[DailyBar]:
    """归一化后的 DataFrame -> DailyBar 列表。

    数值一律过 `to_float`：`normalize_frame` 里 `.map(to_float)` 产出的 None
    会被 pandas 的 float64 dtype 推断**重新变回 NaN**，直接入库就是
    Postgres 的 `'NaN'::numeric`（实测 baostock 停牌日写出 9,027 行
    volume/amount 均为 NaN）。NaN 比任何数都大，会污染 SUM/AVG，
    且 `nan >= 0` 为假让量能闸门静默跳过——「无数据」必须是 NULL。
    """
    bars: list[DailyBar] = []
    if frame is None or len(frame) == 0 or "trade_date" not in frame.columns:
        return bars
    for record in frame.to_dict("records"):
        trade_date = record.get("trade_date")
        if not isinstance(trade_date, date):
            continue
        bars.append(
            DailyBar(
                code=normalize_code(record.get("code") or code),
                trade_date=trade_date,
                open=to_float(record.get("open")),
                high=to_float(record.get("high")),
                low=to_float(record.get("low")),
                close=to_float(record.get("close")),
                volume=to_float(record.get("volume")),
                amount=to_float(record.get("amount")),
                pct_chg=to_float(record.get("pct_chg")),
                adjust=adjust,
                source=source,
            )
        )
    return bars


def frame_to_navs(frame: pd.DataFrame, code: str, *, source: str = "") -> list[FundNav]:
    """归一化后的 DataFrame -> FundNav 列表（数值过 `to_float`，NaN 落库为 NULL）。"""
    navs: list[FundNav] = []
    if frame is None or len(frame) == 0:
        return navs
    if "nav_date" not in frame.columns and "trade_date" not in frame.columns:
        return navs
    for record in frame.to_dict("records"):
        nav_date = record.get("nav_date") or record.get("trade_date")
        if not isinstance(nav_date, date):
            continue
        navs.append(
            FundNav(
                code=normalize_code(record.get("code") or code),
                nav_date=nav_date,
                unit_nav=to_float(record.get("unit_nav")),
                acc_nav=to_float(record.get("acc_nav")),
                daily_return=to_float(record.get("pct_chg")),
                source=source,
            )
        )
    return navs


# ---------------------------------------------------------------------------
# 数据源接口
# ---------------------------------------------------------------------------

#: 资产类型 -> sync_state.data_type
_DATA_TYPE_BY_ASSET = {
    "stock": "stock_daily",
    "etf": "etf_daily",
    "index": "index_daily",
    "fund": "fund_nav",
}


def data_type_of(asset_type: str) -> str:
    """资产类型 -> sync_state.data_type。"""
    return _DATA_TYPE_BY_ASSET.get(asset_type, "stock_daily")


class BaseSource(ABC):
    """数据源抽象基类。

    子类只需实现自己**支持**的方法，不支持的抛 NotImplementedError，
    注册表会静默跳过（例如 efinance 没有场外基金净值接口）。
    """

    #: 源标识（写入 daily_bars.source / fund_nav.source）
    name: str = "base"
    #: 人类可读名称
    label: str = "基础数据源"
    #: 支持的资产类型
    supported: tuple[str, ...] = ("stock", "etf", "index", "fund")

    def __init__(self, *, timeout: int = 15, adjust: str = "qfq") -> None:
        self.timeout = timeout
        self.adjust = adjust

    # -- 能力 ---------------------------------------------------------------

    @abstractmethod
    def is_available(self) -> bool:
        """依赖是否就绪（库是否安装）。不是网络连通性检查。"""

    def supports(self, asset_type: str) -> bool:
        return asset_type in self.supported

    # -- 数据方法 ------------------------------------------------------------

    def fetch_daily_bars(
        self,
        code: str,
        start: date,
        end: date,
        *,
        asset_type: str = "stock",
        adjust: str | None = None,
    ) -> list[DailyBar]:
        """拉取 [start, end] 的日线。无数据时抛 NoDataError。"""
        raise NotImplementedError(f"{self.name} 不支持日线拉取")

    def fetch_fund_nav(self, code: str, start: date, end: date) -> list[FundNav]:
        """拉取 [start, end] 的基金净值。"""
        raise NotImplementedError(f"{self.name} 不支持基金净值拉取")

    def fetch_instruments(self, asset_type: str = "stock") -> list[InstrumentInfo]:
        """拉取标的名录（代码 + 名称）。"""
        raise NotImplementedError(f"{self.name} 不支持名录拉取")

    def fetch_name(self, code: str, *, asset_type: str = "stock") -> str:
        """拉取单个标的名称，失败返回空串。"""
        try:
            for item in self.fetch_instruments(asset_type):
                if item.code == normalize_code(code):
                    return item.name
        except Exception:  # noqa: BLE001
            return ""
        return ""

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<{type(self).__name__} name={self.name} adjust={self.adjust}>"


# ---------------------------------------------------------------------------
# 注册表：多源自动降级
# ---------------------------------------------------------------------------


@dataclass
class FetchAttempt:
    """一次源尝试的结果记录（用于简报与 last_error）。"""

    source: str
    ok: bool
    rows: int = 0
    error: str = ""
    no_data: bool = False
    #: 源正常应答，但这一只标的的载荷为空/不可解析（单只问题，不熔断）
    instrument_error: bool = False
    #: 该端点处于熔断冷却，本轮没有真正请求
    skipped: bool = False


@dataclass
class FetchResult:
    """多源拉取的最终结果。"""

    bars: list[DailyBar] = field(default_factory=list)
    navs: list[FundNav] = field(default_factory=list)
    source: str = ""
    attempts: list[FetchAttempt] = field(default_factory=list)
    no_data: bool = False  # 所有源都「成功但无数据」

    @property
    def rows(self) -> int:
        return len(self.bars) or len(self.navs)

    @property
    def ok(self) -> bool:
        return self.rows > 0

    def error_summary(self) -> str:
        """**真正的失败**原因摘要（写入 sync_state.last_error）。

        只统计「出错」的源；「成功但没数据」的源不算失败 —— 它代表停牌/未上市
        这类业务状态，调用方据此推进水位而不是反复重试。
        """
        return "; ".join(f"{a.source}: {a.error}" for a in self.attempts if not a.ok and not a.no_data)


class SourceRegistry:
    """按优先级组织的多源注册表。

    带**熔断**（circuit breaker）
    ============================
    一个数据源挂掉时，如果每只股票都还去问它一遍，代价是灾难性的：
    全历史单次请求 ~45 秒，3 源 × 2 重试 = 一台坏源就是 4.5 分钟/只，
    4,983 只就是 15 天。

    所以：某个源**连续失败**达到阈值后，临时跳过它（冷却期），
    过了冷却期再放它回来试一次（半开）。

    重要细节：**`NoDataError` 不算失败**。它表示"这个源根本没有这只股票"
    （北交所 920xxx 就是典型），对源的健康没有意义。
    把它算进熔断，会因为一批次新股把好源也熔断掉。
    """

    #: 连续失败多少次后熔断该源（旧 API：不带 code 时使用）
    FAIL_STREAK_THRESHOLD = 3
    #: 同一端点上，多少个**不同标的**在窗口内失败才判定端点不可用。
    #:
    #: 为什么按「不同标的」而不是「连续次数」：单只退市股/停牌股反复重试
    #: 3 次也会凑满 3 次，但那只是单只标的的问题，不该让整个端点停摆。
    FAIL_DISTINCT_CODES_THRESHOLD = 3
    #: 失败计数的滑动窗口（秒）。窗口外旧失败自动过期。
    FAIL_WINDOW_SECONDS = 600.0
    #: 熔断后冷却多少秒再放回来试
    COOLDOWN_SECONDS = 300.0

    def __init__(
        self,
        sources: Sequence[BaseSource] | None = None,
        *,
        priority_by_asset: dict[str, list[str]] | None = None,
    ) -> None:
        self._sources: list[BaseSource] = list(sources or [])
        #: 资产类型 -> 源名顺序。为空表示沿用注册顺序（旧行为）。
        self._priority_by_asset: dict[str, list[str]] = {
            str(k).strip().lower(): [str(v).strip().lower() for v in values if str(v).strip()]
            for k, values in (priority_by_asset or {}).items()
        }
        #: 名录缓存：asset_type -> {code: name}。见 `name_map` 的说明。
        self._name_cache: dict[str, dict[str, str]] = {}
        #: 熔断状态：端点键 -> 连续失败次数（仅观测/兼容旧 API）
        self._fail_streak: dict[str, int] = {}
        #: 熔断状态：端点键 -> 冷却结束的 monotonic 时刻
        self._disabled_until: dict[str, float] = {}
        #: 熔断归因：端点键 -> {标的代码: 最近失败时刻}
        #: 只有窗口内出现足够多的**不同**标的失败，才认为端点不可用。
        self._fail_codes: dict[str, dict[str, float]] = {}

    # -- 组装 ---------------------------------------------------------------

    def register(self, source: BaseSource, *, priority: int | None = None) -> None:
        if priority is None:
            self._sources.append(source)
        else:
            self._sources.insert(max(0, priority), source)

    def replace(self, sources: Sequence[BaseSource]) -> None:
        self._sources = list(sources)
        self._fail_streak.clear()
        self._disabled_until.clear()
        self._fail_codes.clear()

    @property
    def sources(self) -> list[BaseSource]:
        return list(self._sources)

    def _ordered(self, asset_type: str | None) -> list[BaseSource]:
        """按资产类型的优先级排序；未列出的源保持注册顺序排在末尾。

        全局 `priority` 决定注册顺序，这里只在它之上做「同类资产内部重排」。
        例：ETF 必须先试雪球 qfq，再试 akshare（其内部才轮到东财），
        而股票则先试 baostock/雪球。一套顺序硬套会让某类资产直接撞上东财。
        """
        order = (self._priority_by_asset or {}).get(asset_type or "") or []
        rank = {name: index for index, name in enumerate(order)}
        base = {id(src): index for index, src in enumerate(self._sources)}
        return sorted(
            self._sources,
            key=lambda src: (rank.get(src.name, len(order)), base[id(src)]),
        )

    # -- 熔断 ---------------------------------------------------------------

    @staticmethod
    def circuit_key(
        name: str, asset_type: str | None = None, adjust: str | None = None
    ) -> str:
        """熔断端点键：`源|资产:复权口径`。

        为什么按端点隔离：新浪的「个股日线」「指数」「ETF 不复权」是三个
        不同接口，一个接口限流不应该让另外两个也停摆。场外基金净值只有
        一个口径，键就是 `源|fund`。
        """
        if not asset_type:
            return name
        if asset_type == "fund":
            return f"{name}|fund"
        return f"{name}|{asset_type}:{adjust or 'default'}"

    def _is_circuit_open(self, key: str) -> bool:
        """该端点当前是否处于熔断（冷却）中。"""
        until = self._disabled_until.get(key)
        return until is not None and time.monotonic() < until

    def record_source_failure(
        self,
        name: str,
        *,
        asset_type: str | None = None,
        adjust: str | None = None,
        code: str | None = None,
    ) -> None:
        """记一次失败；只有**同一端点上多个不同标的**失败才熔断。

        * 传 `code`（正常取数路径）：按滑动窗口内不同标的数量判定，
          单只标的反复失败永远不会熔断；
        * 不传 `code`（旧调用/测试）：退回连续次数阈值，保持兼容。
        """
        key = self.circuit_key(name, asset_type, adjust)
        self._fail_streak[key] = self._fail_streak.get(key, 0) + 1

        if code is None:
            if self._fail_streak[key] >= self.FAIL_STREAK_THRESHOLD:
                self._disabled_until[key] = time.monotonic() + self.COOLDOWN_SECONDS
                logger.warning(
                    f"端点 {key} 连续失败 {self._fail_streak[key]} 次，"
                    f"熔断 {self.COOLDOWN_SECONDS:.0f} 秒（期间跳过它）"
                )
            return

        now = time.monotonic()
        bucket = self._fail_codes.setdefault(key, {})
        for failed_code, ts in list(bucket.items()):
            if now - ts > self.FAIL_WINDOW_SECONDS:
                bucket.pop(failed_code, None)
        bucket[str(code)] = now
        if len(bucket) >= self.FAIL_DISTINCT_CODES_THRESHOLD:
            self._disabled_until[key] = now + self.COOLDOWN_SECONDS
            logger.warning(
                f"端点 {key} 在 {self.FAIL_WINDOW_SECONDS:.0f} 秒内有 "
                f"{len(bucket)} 个不同标的失败（{sorted(bucket)[:5]}...），"
                f"判定该端点不可用，熔断 {self.COOLDOWN_SECONDS:.0f} 秒"
            )
            bucket.clear()

    def record_source_success(
        self,
        name: str,
        *,
        asset_type: str | None = None,
        adjust: str | None = None,
    ) -> None:
        """端点成功一次即清零（半开恢复），不影响其它端点。"""
        key = self.circuit_key(name, asset_type, adjust)
        if self._fail_streak.pop(key, None) is not None:
            logger.info(f"端点 {key} 恢复正常，已解除熔断计数")
        self._fail_codes.pop(key, None)
        self._disabled_until.pop(key, None)

    def available(
        self, *, asset_type: str | None = None, adjust: str | None = None
    ) -> list[BaseSource]:
        """可用（依赖就绪、该端点未熔断）且支持该资产类型的源，按优先级排序。"""
        ordered = [
            src
            for src in self._ordered(asset_type)
            if not asset_type or src.supports(asset_type)
        ]
        out: list[BaseSource] = []
        skipped: list[str] = []
        for src in ordered:
            key = self.circuit_key(src.name, asset_type, adjust)
            if self._is_circuit_open(key):
                skipped.append(key)
                continue
            try:
                if src.is_available():
                    out.append(src)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"数据源 {src.name} 可用性检查异常：{exc}")
        if skipped and not out:
            # 全部被熔断：不能静默返回空（调用方会误以为"没有支持的源"）。
            # 这里只放开**当前端点**的冷却，其它端点不受影响。
            logger.warning(
                f"端点 {skipped} 都在熔断冷却中，临时放开继续尝试，避免整个任务停摆"
            )
            for key in skipped:
                self._disabled_until.pop(key, None)
                self._fail_codes.pop(key, None)
            return ordered
        return out

    def get(self, name: str) -> BaseSource | None:
        for src in self._sources:
            if src.name == name:
                return src
        return None

    # -- 拉取（自动降级） ---------------------------------------------------

    def fetch_daily_bars(
        self,
        code: str,
        start: date,
        end: date,
        *,
        asset_type: str = "stock",
        adjust: str | None = None,
    ) -> FetchResult:
        return self._try_each(
            "日线",
            code,
            asset_type=asset_type,
            call=lambda src: src.fetch_daily_bars(code, start, end, asset_type=asset_type, adjust=adjust),
            want="bars",
            adjust=adjust,
        )

    def fetch_fund_nav(self, code: str, start: date, end: date) -> FetchResult:
        return self._try_each(
            "基金净值",
            code,
            asset_type="fund",
            call=lambda src: src.fetch_fund_nav(code, start, end),
            want="navs",
            adjust="nav",
        )

    def fetch_instruments(self, asset_type: str = "stock") -> list[InstrumentInfo]:
        """拉取标的名录，**同样走多源自动降级**。

        为什么要有这个方法
        ------------------
        早先名录拉取是各处**直接指定某个源**（例如只试 akshare），
        于是别的源明明支持，却因为第一个源挂了就整体失败——
        与"多源自动降级"的核心设计不一致。

        实测：库里的股票只有 2 只，量能因子（权重 0.20）与情绪因子
        （权重 0.15）合计 **35% 的权重空缺**；要扩池就必须能可靠地拿到名录。

        Returns:
            名录列表；所有源都失败时返回空列表（不抛异常，由调用方决定怎么提示）。
        """
        candidates = self.available(asset_type=asset_type)
        for src in candidates:
            try:
                items = src.fetch_instruments(asset_type)
            except Exception as exc:  # noqa: BLE001 - 换下一个源
                logger.debug(f"[名录] {src.name} 拉取失败：{exc}")
                continue
            if items:
                logger.info(f"[名录] {asset_type} 由 {src.name} 提供，共 {len(items)} 条")
                return list(items)
        return []

    def name_map(self, asset_type: str = "stock") -> dict[str, str]:
        """`代码 -> 名称` 映射，**一次拉取、进程内缓存**。

        为什么必须缓存
        --------------
        名录拉取一次要几秒到十几秒（baostock 全量 5000+ 条）。
        如果需要给 N 个代码取名，逐个调用 `fetch_name` 会让
        **同一次全量查询重复 N 遍**——实测给 80 只股票取名花了 20 分钟以上，
        而拉一次名录只要约 1 秒。

        用法（推荐）：
            names = registry.name_map("stock")
            for code in codes:
                print(names.get(code, code))
        """
        key = f"{asset_type}"
        cached = self._name_cache.get(key)
        if cached is not None:
            return cached
        mapping = {item.code: item.name for item in self.fetch_instruments(asset_type) if item.code}
        self._name_cache[key] = mapping
        return mapping

    def _try_each(
        self,
        what: str,
        code: str,
        *,
        asset_type: str,
        call: Any,
        want: str,
        adjust: str | None = None,
    ) -> FetchResult:
        """依次尝试各源；拿到数据即返回（这就是「自动降级」）。"""
        result = FetchResult()
        candidates = self.available(asset_type=asset_type, adjust=adjust)
        if not candidates:
            result.attempts.append(
                FetchAttempt(source="-", ok=False, error=f"没有可用的数据源支持 {asset_type}（检查依赖是否安装）")
            )
            logger.error(f"{what} {code}：无可用数据源")
            return result

        # 熔断跳过必须留下记录：否则真实被请求的源都 no_data 时，
        # `all(a.no_data)` 会制造"所有源都无数据"的假象，掩盖"有源没被请求"。
        for src in self._ordered(asset_type):
            if asset_type and not src.supports(asset_type):
                continue
            if src in candidates or not src.is_available():
                continue
            if self._is_circuit_open(self.circuit_key(src.name, asset_type, adjust)):
                result.attempts.append(
                    FetchAttempt(
                        source=src.name,
                        ok=False,
                        error="端点熔断冷却中，本轮未请求",
                        skipped=True,
                    )
                )

        for src in candidates:
            try:
                data = call(src)
            except NoDataError as exc:
                # **不算源失败**：它表示"这个源没有这只股票"（北交所 920xxx 就是典型），
                # 对源的健康没有意义。算进熔断会因为一批次新股把好源也熔断掉。
                result.attempts.append(
                    FetchAttempt(source=src.name, ok=False, error=str(exc) or "无数据", no_data=True)
                )
                logger.debug(f"{what} {code} 在 {src.name} 无数据：{exc}")
                continue
            except NotImplementedError:
                continue  # 该源不支持这类数据，静默跳过
            except Exception as exc:  # 单个源失败 -> 降级到下一个
                instrument_only = isinstance(exc, InstrumentError) or bool(
                    getattr(exc, "instrument_failed", False)
                )
                result.attempts.append(
                    FetchAttempt(
                        source=src.name,
                        ok=False,
                        error=f"{type(exc).__name__}: {exc}",
                        instrument_error=instrument_only,
                    )
                )
                if instrument_only:
                    # **单只标的的空响应/解析失败不熔断端点**：
                    # 退市股经常返回 200 + 空 body；同一批里还有北交所等
                    # 正常标的，若因为几只退市股把整个 akshare 端点停掉，
                    # 后面的正常标的就会被误伤。
                    logger.warning(
                        f"{what} {code} 源 {src.name} 返回空/不可解析，"
                        f"按单只标的失败处理（不熔断端点）：{type(exc).__name__}: {exc}"
                    )
                else:
                    # 真传输失败：按「端点 + 不同标的数」记账。
                    # 单只标的反复失败不会熔断；多个标的都失败才判定端点不可用。
                    self.record_source_failure(
                        src.name, asset_type=asset_type, adjust=adjust, code=code
                    )
                    logger.warning(
                        f"{what} {code} 源 {src.name} 失败，尝试降级：{type(exc).__name__}: {exc}"
                    )
                continue

            items = data or []
            if not items:
                # **空响应不构成无数据**：东财被重置/限流时经常返回空表而不抛异常，
                # 若标成 no_data，会把接口故障写成"停牌/未上市"，并可能推进水位。
                # 归为失败（no_data=False），保留水位等下次重试。
                result.attempts.append(
                    FetchAttempt(
                        source=src.name,
                        ok=False,
                        error="返回空（空响应不构成无数据）",
                        instrument_error=True,
                    )
                )
                logger.warning(f"{what} {code} 源 {src.name} 返回空，不作为无数据，继续降级")
                continue

            # 拿到数据 -> 源是健康的，端点失败计数清零（半开恢复）
            self.record_source_success(src.name, asset_type=asset_type, adjust=adjust)
            result.attempts.append(FetchAttempt(source=src.name, ok=True, rows=len(items)))
            result.source = src.name
            if want == "bars":
                result.bars = items
            else:
                result.navs = items
            if len(result.attempts) > 1:
                logger.info(f"{what} {code} 已降级到源 {src.name}，取得 {len(items)} 行")
            return result

        # 所有源都失败：只有「至少一个源明确确认无记录」且没有任何真传输失败时，
        # 才允许标记 no_data。
        #
        # 与旧版 `all(no_data)` 的差别：单只标的的空响应（instrument_error）
        # 不再一票否决 no_data。退市股常见组合是「雪球明确无记录 + 新浪空 body」，
        # 后者只是载荷不可用，不应把前者已经确认的结论抹掉。
        # 只要有一个源是连接/登录/超时失败（非 skipped），仍判 failed，保留水位。
        confirmed = [a for a in result.attempts if a.no_data]
        transport_failures = [
            a
            for a in result.attempts
            if not a.ok and not a.no_data and not a.instrument_error and not a.skipped
        ]
        if confirmed and not transport_failures:
            result.no_data = True
            logger.info(f"{what} {code}：已确认无数据（{len(confirmed)} 个源明确无记录）")
        else:
            logger.error(f"{what} {code}：所有数据源均失败 -> {result.error_summary()}")
        return result

    def all_sources_failed(self, what: str, result: FetchResult) -> AllSourcesFailed:
        """把失败结果包装成异常（需要向上抛出时用）。"""
        return AllSourcesFailed(what, {a.source: a.error or "无数据" for a in result.attempts})


def build_registry(
    priority: Iterable[str] | None = None,
    *,
    priority_by_asset: dict[str, list[str]] | None = None,
    adjust: str = "qfq",
    timeout: int = 15,
) -> SourceRegistry:
    """按配置的优先级构建注册表。

    未知的源名会被忽略（并记 warning），缺失依赖的源会在拉取时被跳过。

    构建时**先装网络超时保护**（`app.utils.netguard`）。
    没有它的话，`timeout=15` 只是个装饰性的属性：

        实测事故（2026-10-18）：baostock 的 socket 在服务端不返回数据时
        永久阻塞，补深任务跑到第 250 只后**整晚卡死**；
        而 `app.utils.retry` 只对抛异常生效，永久阻塞不抛异常，
        所以重试机制永远不会触发 —— "看着在跑，其实早死了"。
    """
    from app.data.sources import SOURCE_CLASSES
    from app.utils.netguard import install_network_guard

    # 装两层保护：裸 socket 默认超时 + requests 默认超时。
    # 幂等，重复构建注册表不会反复打补丁。
    #
    # **超时下限 60 秒**：全历史请求要传几千行，服务端分包发送，
    # 包间隔超过超时就会整次作废（实测 22.5 秒时所有老股票都拿不到全历史，
    # 表现是"一直在跑但数字不动"）。60 秒仍然是有界的，不会无限挂起。
    install_network_guard(max(60.0, float(timeout) * 1.5))

    registry = SourceRegistry(priority_by_asset=priority_by_asset)
    names = list(priority or ["baostock", "akshare", "xueqiu", "efinance"])
    for name in names:
        # **绝不 repr 未知元素**：调用方误传整个 settings 时，元素会是
        # `('database', DatabaseSettings(...password=...))` 这样的元组，
        # `{name!r}` 会把数据库口令与 api_key 整条写进日志（本轮实测触发）。
        # 只打印类型名；字符串才打印值，且截断到 40 字符。
        if not isinstance(name, str):
            logger.warning(
                f"数据源优先级里出现非字符串元素（类型 {type(name).__name__}），已忽略"
                f"（可用：{sorted(SOURCE_CLASSES)}）"
            )
            continue
        cls = SOURCE_CLASSES.get(name.strip().lower())
        if cls is None:
            logger.warning(f"未知数据源 {name.strip()[:40]!r}，已忽略（可用：{sorted(SOURCE_CLASSES)}）")
            continue
        registry.register(cls(adjust=adjust, timeout=timeout))
    if not registry.sources:
        # 兜底：按全部已注册源顺序
        for cls in SOURCE_CLASSES.values():
            registry.register(cls(adjust=adjust, timeout=timeout))
    return registry


__all__ = [
    "DailyBar",
    "FundNav",
    "InstrumentInfo",
    "BaseSource",
    "FetchAttempt",
    "FetchResult",
    "SourceRegistry",
    "build_registry",
    "normalize_frame",
    "lots_to_shares",
    "VOLUME_LOT_SIZE",
    "frame_to_bars",
    "frame_to_navs",
    "to_date",
    "to_float",
    "data_type_of",
    "COLUMN_ALIASES",
    "SourceError",
    "NoDataError",
]
