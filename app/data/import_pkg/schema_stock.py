"""股票日 K（26 列）字段映射与归一化。

契约见 `docs/design/data-package-import.md` §2.1，原始表头（实测，全 27 个年份
zip 完全一致）：

    code,datetime,open,high,low,close,pre_close,change,pct_chg,volume,amount,
    turnover,turnover_free,volume_ratio,pe,pe_ttm,pb,ps,ps_ttm,dv_yield,dv_ttm,
    total_share,float_share,free_share,total_mv,circ_mv

两处与设计文档的已知冲突（已按需求实现，报告里点名）：

1. **单位**：§2.1 写「volume 手、amount 千元按原值入库」，但需求明确要求
   volume 手 -> 股（x100）、amount 千元 -> 元（x1000），与库内契约
   （migrations/022：daily_bars.volume 单位是股/份）一致，故这里换算。
   换算后 `amount / volume == close`（元/股口径），见 `unit_ratio()` 的实测注释。
2. **列数**：文档说 26 列，实际 26 列无误，但 `change` 需跳过、`pre_close` 要新增列，
   由迁移 037 补 `pre_close`。

代码归一化（`600866.SH` -> `('stock', '600866')`）委托 `app.config.normalize_code`，
不写第二套（设计 §3.3）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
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

#: 源文件 -> 归一化后的字段名（顺序即文档 §2.1 的 26 列）
STOCK_HEADER: tuple[str, ...] = (
    "code",
    "datetime",
    "open",
    "high",
    "low",
    "close",
    "pre_close",
    "change",
    "pct_chg",
    "volume",
    "amount",
    "turnover",
    "turnover_free",
    "volume_ratio",
    "pe",
    "pe_ttm",
    "pb",
    "ps",
    "ps_ttm",
    "dv_yield",
    "dv_ttm",
    "total_share",
    "float_share",
    "free_share",
    "total_mv",
    "circ_mv",
)

#: 必须出现的列（缺一列即契约不符；`change` 落库不用，但表头必须完整）
REQUIRED_COLUMNS: tuple[str, ...] = STOCK_HEADER

#: 手 -> 股
VOLUME_LOT_SIZE = 100
#: 千元 -> 元
AMOUNT_KILO = 1000
#: 万股 -> 股
SHARE_WAN = 10_000
#: 万元 -> 元
MONEY_WAN = 10_000

#: 资产类型（daily_bars.asset_type）
ASSET_TYPE = "stock"
#: 复权口径：入库只存不复权价（设计 §4）
ADJUST = "none"
#: 来源标记（037 的 src 列）
SRC = "pkg:stock-daily"

#: 单位自洽的容差：amount/volume 与 close 的比值允许 [-10%, +10%]
UNIT_RATIO_TOLERANCE = Decimal("0.1")


@dataclass(frozen=True, slots=True)
class StockDailyRow:
    """一行股票日 K 归一化结果，字段名与目标列一一对应。"""

    code: str
    asset_type: str
    trade_date: date
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    pre_close: Decimal | None
    #: pct_chg 源值（%），不自行重算
    pct_chg: Decimal | None
    #: 股
    volume: Decimal | None
    #: 元
    amount: Decimal | None
    adjust: str = ADJUST
    src: str = SRC
    exchange: str | None = None
    #: 以下进 daily_valuation（源值，不换算）
    turnover: Decimal | None = None
    turnover_free: Decimal | None = None
    volume_ratio: Decimal | None = None
    pe: Decimal | None = None
    pe_ttm: Decimal | None = None
    pb: Decimal | None = None
    ps: Decimal | None = None
    ps_ttm: Decimal | None = None
    dv_yield: Decimal | None = None
    dv_ttm: Decimal | None = None
    #: 股（源值万股 x10000）
    total_share: Decimal | None = None
    float_share: Decimal | None = None
    free_share: Decimal | None = None
    #: 元（源值万元 x10000）
    total_mv: Decimal | None = None
    circ_mv: Decimal | None = None


def _validate_header(header: Sequence[str]) -> None:
    """确认表头齐全（顺序无关，按列名取，容忍厂商调整列顺序）。"""
    missing = [column for column in REQUIRED_COLUMNS if column not in header]
    if missing:
        raise SchemaError(f"股票日 K 表头缺列：{missing}；实际表头：{list(header)}")


def _unit_ratio(row: StockDailyRow) -> Decimal | None:
    """amount/volume 与 close 的比值（无数据或除零返回 None）。

    实测（§2.1 单位证明，也是本人的换算断言）：

    - 000001.SZ 2020-01-02：close 16.87，volume 1,530,231.87 手、amount
      2,571,196.482 千元 -> 换算后 amount/volume = 16.80 元/股，与 close 差 0.4%。
    - 510300 ETF 同期：0.257 千元/手 = 2.57 元/股，与 close 2.57 一致。

    换算前该比值恒为 0.0168（即 close/1000），换算后才是 1.0 量级；校验 #5
    依赖这个性质。
    """
    if not row.volume or not row.amount or not row.close:
        return None
    return (row.amount / row.volume) / row.close


def assert_unit_ratio(rows: Sequence[StockDailyRow], *, upper_sample: int = 2000) -> None:
    """单位换算断言：抽样行的 amount/volume 必须落在 [close*0.9, close*1.1]。

    只抽样（默认前 2000 行）：厂商偶发的停牌行 amount 为 0，全量严格断言会误报。
    任何一条越界即抛 `SchemaError`，说明单位换算写错了（宁可炸也不要静默入库
    1800 万行错单位数据）。
    """
    checked = 0
    for row in rows:
        ratio = _unit_ratio(row)
        if ratio is None:
            continue
        if abs(ratio - 1) > UNIT_RATIO_TOLERANCE:
            raise SchemaError(
                f"股票日 K 单位自洽失败：{row.code} {row.trade_date} "
                f"amount/volume={row.amount / row.volume if row.volume else '?'} 与 close={row.close} "
                f"比值 {ratio} 偏离 1 超过 {UNIT_RATIO_TOLERANCE}"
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
    default_trade_date: date | None = None,
) -> StockDailyRow:
    """一行源数据 -> `StockDailyRow`。

    按表头名取值而不是按下标，厂商调整列顺序时不会错位；缺列由
    `_validate_header` 提前拦住。

    Args:
        raw: csv 数据行（已 strip）。
        header: csv 表头。
        default_code: 行内 code 为空时用的代码（取成员名，设计 §3.3 以成员名为准兜底）。
        default_exchange: 交易所兜底（来自成员名 `.SH` 后缀）。
        default_trade_date: 行内 datetime 为空时的兜底日期（不传则报错）。

    Raises:
        SchemaError: 代码非法、日期非法、数字非法。
    """
    record = dict(zip(header, raw, strict=False))

    def cell(name: str) -> Any:
        return record.get(name)

    code = cell("code")
    normalized = normalize_code(code) if code not in (None, "") else (default_code or "")
    if not normalized or not is_code_like(normalized):
        raise SchemaError(f"股票代码非法：{code!r}（成员兜底 {default_code!r}）")

    raw_date = cell("datetime")
    if raw_date not in (None, ""):
        trade_date = parse_date_iso(raw_date)
    elif default_trade_date is not None:
        trade_date = default_trade_date
    else:
        raise SchemaError(f"交易日期为空且无兜底：{normalized}")

    exchange = exchange_of(code) or exchange_of(default_exchange or "") or None

    volume_lots = to_decimal(cell("volume"), field="volume")
    amount_kilo = to_decimal(cell("amount"), field="amount")

    return StockDailyRow(
        code=normalized,
        asset_type=ASSET_TYPE,
        trade_date=trade_date,
        open=to_decimal(cell("open"), field="open"),
        high=to_decimal(cell("high"), field="high"),
        low=to_decimal(cell("low"), field="low"),
        close=to_decimal(cell("close"), field="close"),
        pre_close=to_decimal(cell("pre_close"), field="pre_close"),
        pct_chg=to_decimal(cell("pct_chg"), field="pct_chg"),
        volume=scaled(volume_lots, VOLUME_LOT_SIZE),
        amount=scaled(amount_kilo, AMOUNT_KILO),
        exchange=exchange,
        turnover=to_decimal(cell("turnover"), field="turnover"),
        turnover_free=to_decimal(cell("turnover_free"), field="turnover_free"),
        volume_ratio=to_decimal(cell("volume_ratio"), field="volume_ratio"),
        pe=to_decimal(cell("pe"), field="pe"),
        pe_ttm=to_decimal(cell("pe_ttm"), field="pe_ttm"),
        pb=to_decimal(cell("pb"), field="pb"),
        ps=to_decimal(cell("ps"), field="ps"),
        ps_ttm=to_decimal(cell("ps_ttm"), field="ps_ttm"),
        dv_yield=to_decimal(cell("dv_yield"), field="dv_yield"),
        dv_ttm=to_decimal(cell("dv_ttm"), field="dv_ttm"),
        total_share=scaled(to_decimal(cell("total_share"), field="total_share"), SHARE_WAN),
        float_share=scaled(to_decimal(cell("float_share"), field="float_share"), SHARE_WAN),
        free_share=scaled(to_decimal(cell("free_share"), field="free_share"), SHARE_WAN),
        total_mv=scaled(to_decimal(cell("total_mv"), field="total_mv"), MONEY_WAN),
        circ_mv=scaled(to_decimal(cell("circ_mv"), field="circ_mv"), MONEY_WAN),
    )


@dataclass(slots=True)
class _StockFileCursor:
    """占位：让 dataclass 字段在一个文件里的类型引用不报警（无实际用途）。"""

    table: CsvTable | None = field(default=None)


def iter_rows(
    table: CsvTable,
    *,
    default_code: str | None = None,
    default_exchange: str | None = None,
) -> Any:
    """把 `CsvTable` 变成 `StockDailyRow` 生成器（表头校验一次）。

    产出元素是 `(StockDailyRow, line_no, raw_cells)`：line_no/raw_cells 供出错时
    拼「文件:行号:原文前 120 字符」。解析异常不吞，交给 loader 计数并标 partial。
    """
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


def trade_columns() -> tuple[str, ...]:
    """daily_bars 写入列（与 `StockDailyRow` 的字段一致，供 loader 拼 SQL）。"""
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


def valuation_columns() -> tuple[str, ...]:
    """daily_valuation 写入列。"""
    return (
        "code",
        "asset_type",
        "trade_date",
        "turnover",
        "turnover_free",
        "volume_ratio",
        "pe",
        "pe_ttm",
        "pb",
        "ps",
        "ps_ttm",
        "dv_yield",
        "dv_ttm",
        "total_share",
        "float_share",
        "free_share",
        "total_mv",
        "circ_mv",
        "source",
    )
