"""ETF 日线（19 列）字段映射与归一化。

契约见 `docs/design/data-package-import.md` §2.2。实测表头（ETF_Daily_2005_2025
与 ETF_Daily_2026 完全一致，可拼接）：

    datetime,code,name,open,close,high,low,volume,amount,pct_chg,amplitude,
    pre_close,limit_up,limit_down,nav,acc_nav,discount_rate,total_assets,total_shares

与设计文档的已知偏差（已在报告点名，实现按文档语义 + 实测表头）：

1. 文档写「18 列」，实测是 **19 列**：多出 `amplitude`（振幅，%）。按 §2.2「amplitude
   不落库」跳过，列为可选（存在则忽略，不存在也不报错）。
2. 文档未给 ETF 的 volume/amount 单位。实测 510300.SH 2012-05-28：
   close 2.6040、volume 12,775,187.69、amount 3,285,755.32 ->
   amount/volume = 0.2572 千元/手 = 2.572 元/份，与 close 同一量级，
   说明 ETF 源文件同样是「volume 手、amount 千元」，按库内契约（migrations/022：
   daily_bars.volume 单位股/份）换算 x100 / x1000。该换算写进 `assert_unit_ratio`。
3. `total_assets` 实测单位是元（28,040,645,000 对应 280 亿规模），`total_shares`
   是份，与 §2.2 一致，不再换算。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.config import normalize_code
from app.data.import_pkg.reader import (
    CsvTable,
    SchemaError,
    exchange_of,
    is_code_like,
    parse_date_iso,
    scaled,
    to_decimal,
)

#: 源文件表头（实测 19 列）
ETF_HEADER: tuple[str, ...] = (
    "datetime",
    "code",
    "name",
    "open",
    "close",
    "high",
    "low",
    "volume",
    "amount",
    "pct_chg",
    "amplitude",
    "pre_close",
    "limit_up",
    "limit_down",
    "nav",
    "acc_nav",
    "discount_rate",
    "total_assets",
    "total_shares",
)

#: 必须出现的数据列（name/amplitude 只用于诊断，缺失不报错）
REQUIRED_COLUMNS: tuple[str, ...] = (
    "datetime",
    "code",
    "open",
    "close",
    "high",
    "low",
    "volume",
    "amount",
    "pct_chg",
    "pre_close",
)

#: 手 -> 份
VOLUME_LOT_SIZE = 100
#: 千元 -> 元
AMOUNT_KILO = 1000

#: 资产类型（daily_bars.asset_type）
ASSET_TYPE = "etf"
#: 复权口径：入库只存不复权价（设计 §4）
ADJUST = "none"
#: 来源标记
SRC = "pkg:etf-daily"

#: 单位自洽容差
UNIT_RATIO_TOLERANCE = Decimal("0.1")


@dataclass(frozen=True, slots=True)
class EtfDailyRow:
    """一行 ETF 日线归一化结果。

    同时承载 `daily_bars`（价格量）与 `etf_daily_ext`（净值/涨跌停）两部分，
    由 loader 分别写入；不拆成两个对象是为了保证两部分共用同一 (code, trade_date)。
    """

    code: str
    asset_type: str
    trade_date: date
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    pre_close: Decimal | None
    pct_chg: Decimal | None
    #: 份
    volume: Decimal | None
    #: 元
    amount: Decimal | None
    adjust: str = ADJUST
    src: str = SRC
    exchange: str | None = None
    name: str | None = None
    #: 以下进 etf_daily_ext
    limit_up: Decimal | None = None
    limit_down: Decimal | None = None
    nav: Decimal | None = None
    acc_nav: Decimal | None = None
    discount_rate: Decimal | None = None
    #: 元
    total_assets: Decimal | None = None
    #: 份
    total_shares: Decimal | None = None


def _validate_header(header: Sequence[str]) -> None:
    missing = [column for column in REQUIRED_COLUMNS if column not in header]
    if missing:
        raise SchemaError(f"ETF 日线表头缺列：{missing}；实际表头：{list(header)}")


def verify_date_order(rows: Sequence[EtfDailyRow]) -> None:
    """抽查日期单调递增（单代码文件按日期升序；乱序说明拼接口径有问题）。"""
    previous: date | None = None
    for row in rows:
        if previous is not None and row.trade_date <= previous:
            raise SchemaError(f"ETF 日线日期未严格递增：{row.code} {previous} -> {row.trade_date}")
        previous = row.trade_date


def _unit_ratio(row: EtfDailyRow) -> Decimal | None:
    """amount/volume 与 close 的比值（换算正确时应≈1）。"""
    if not row.volume or not row.amount or not row.close:
        return None
    return (row.amount / row.volume) / row.close


def assert_unit_ratio(rows: Sequence[EtfDailyRow], *, upper_sample: int = 2000) -> None:
    """ETF 单位换算断言：amount/volume 必须落在 close 的 ±10%。

    实测依据：510300.SH 2012-05-28 amount/volume = 0.2572 千元/手 = 2.572 元/份，
    close 2.6040（差 1.2%，属成交均价与收盘价之差，不是单位错误）。
    """
    checked = 0
    for row in rows:
        ratio = _unit_ratio(row)
        if ratio is None:
            continue
        if abs(ratio - 1) > UNIT_RATIO_TOLERANCE:
            raise SchemaError(
                f"ETF 单位自洽失败：{row.code} {row.trade_date} amount/volume="
                f"{row.amount / row.volume if row.volume else '?'} 与 close={row.close} 比值 {ratio} 越界"
            )
        checked += 1
        if checked >= upper_sample:
            return


def normalize_row(
    raw: Sequence[str],
    header: Sequence[str],
    *,
    default_code: str | None = None,
    default_exchange: str | None = None,
) -> EtfDailyRow:
    """一行源数据 -> `EtfDailyRow`（按列名取值，容忍列序变化）。"""
    record = dict(zip(header, raw, strict=False))

    def cell(name: str) -> Any:
        return record.get(name)

    code = cell("code")
    normalized = normalize_code(code) if code not in (None, "") else (default_code or "")
    if not normalized or not is_code_like(normalized):
        raise SchemaError(f"ETF 代码非法：{code!r}（成员兜底 {default_code!r}）")

    raw_date = cell("datetime")
    if raw_date in (None, ""):
        raise SchemaError(f"ETF 交易日期为空：{normalized}")
    trade_date = parse_date_iso(raw_date)

    name = str(cell("name") or "").strip() or None

    return EtfDailyRow(
        code=normalized,
        asset_type=ASSET_TYPE,
        trade_date=trade_date,
        open=to_decimal(cell("open"), field="open"),
        high=to_decimal(cell("high"), field="high"),
        low=to_decimal(cell("low"), field="low"),
        close=to_decimal(cell("close"), field="close"),
        pre_close=to_decimal(cell("pre_close"), field="pre_close"),
        pct_chg=to_decimal(cell("pct_chg"), field="pct_chg"),
        volume=scaled(to_decimal(cell("volume"), field="volume"), VOLUME_LOT_SIZE),
        amount=scaled(to_decimal(cell("amount"), field="amount"), AMOUNT_KILO),
        exchange=exchange_of(code) or exchange_of(default_exchange or "") or None,
        name=name,
        limit_up=to_decimal(cell("limit_up"), field="limit_up"),
        limit_down=to_decimal(cell("limit_down"), field="limit_down"),
        nav=to_decimal(cell("nav"), field="nav"),
        acc_nav=to_decimal(cell("acc_nav"), field="acc_nav"),
        discount_rate=to_decimal(cell("discount_rate"), field="discount_rate"),
        total_assets=to_decimal(cell("total_assets"), field="total_assets"),
        total_shares=to_decimal(cell("total_shares"), field="total_shares"),
    )


def iter_rows(
    table: CsvTable,
    *,
    default_code: str | None = None,
    default_exchange: str | None = None,
) -> Any:
    """`CsvTable` -> `EtfDailyRow` 生成器，产出 `(row, line_no, cells)`。"""
    _validate_header(table.header)
    for cells in table:
        if not any(cell for cell in cells):
            continue
        yield normalize_row(
            cells,
            table.header,
            default_code=default_code,
            default_exchange=default_exchange,
        ), table.line_no, cells


def bar_columns() -> tuple[str, ...]:
    """daily_bars 写入列。"""
    return (
        "code",
        "asset_type",
        "trade_date",
        "open",
        "high",
        "low",
        "close",
        "pre_close",
        "pct_chg",
        "volume",
        "amount",
        "adjust",
        "source",
    )


def ext_columns() -> tuple[str, ...]:
    """etf_daily_ext 写入列（设计 §5）。"""
    return (
        "code",
        "trade_date",
        "limit_up",
        "limit_down",
        "nav",
        "acc_nav",
        "discount_rate",
        "total_assets",
        "total_shares",
    )
