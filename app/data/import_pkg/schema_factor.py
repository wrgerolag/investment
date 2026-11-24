"""复权因子（3 列）字段映射：只接受后复权累计因子。

契约见 `docs/design/data-package-import.md` §4（决策 1/3）：

- canonical 库**只存不复权价 + 后复权累计因子** `adj_factor.hfq_factor`，锚点 = 上市首日 1.0；
- 前复权现算 `qfq(t) = raw(t) * hfq(t) / hfq(last_trade_date)`，不落库；
- **禁止把厂商前复权因子导入任何表**；一旦检测到前复权文件立即抛
  `ForwardAdjustRejected`，不做「自动取倒数」之类的隐式修复（厂商前复权因子
  与自算 qfq 口径不同，见 §4 实测：000001@2020-01-02 前复权 0.817427、后复权归一
  0.795553、现有库 0.768422，三者互不相等）。

源文件实测：

- 股票：zip 成员 `000001.SZ.csv` 无目录前缀，表头「股票代码,交易日期,复权因子」，
  日期带横线 `1991-04-03`，后复权首值 1.0000；
- ETF：zip 成员同名，表头「基金代码,交易日期,复权因子」，日期紧凑 `20260918`；
- **前复权 zip 的表头是「基金代码」而后复权是「股票代码」**（实测），所以资产类型
  不能靠表头判断，只能由调用方传入、并靠因子形态校验。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.config import normalize_code
from app.data.import_pkg.reader import (
    CsvTable,
    ForwardAdjustRejected,
    SchemaError,
    is_code_like,
    parse_date_compact,
    parse_date_iso,
    to_decimal,
)

#: 三种可能的代码列表头（股票/ETF/泛用）
CODE_COLUMNS: tuple[str, ...] = ("股票代码", "基金代码", "代码")
#: 日期列与因子列
DATE_COLUMN = "交易日期"
FACTOR_COLUMN = "复权因子"

#: 后复权锚点容差：设计 §7#7 要求首行 = 1.0（容差 1e-9）
ANCHOR_TOLERANCE = Decimal("1e-9")

#: 复权模式
MODE_HFQ = "hfq"
MODE_QFQ = "qfq"

#: 来源标记（写入 adj_factor.src，VARCHAR(24)）
SRC_STOCK = "pkg:stock-factor"
SRC_ETF = "pkg:etf-factor"


@dataclass(frozen=True, slots=True)
class FactorRow:
    """一行复权因子归一化结果。"""

    code: str
    asset_type: str
    trade_date: date
    #: 后复权累计因子，上市首日 1.0
    hfq_factor: Decimal
    src: str


def resolve_code_column(header: Sequence[str]) -> str:
    """找出代码列（股票版「股票代码」/ ETF 版「基金代码」），找不到谈何导入。"""
    for column in CODE_COLUMNS:
        if column in header:
            return column
    raise SchemaError(f"复权因子表头缺少代码列（期望 {'/'.join(CODE_COLUMNS)}）：{list(header)}")


def validate_header(header: Sequence[str]) -> None:
    """列齐校验：代码列 + 交易日期 + 复权因子。"""
    resolve_code_column(header)
    missing = [column for column in (DATE_COLUMN, FACTOR_COLUMN) if column not in header]
    if missing:
        raise SchemaError(f"复权因子表头缺列：{missing}；实际表头：{list(header)}")


def detect_mode(source_name: str = "", *, first_factor: Decimal | None = None) -> str:
    """判定文件是后复权还是前复权，判不出就抛错（绝不默认当后复权）。

    判据（按优先级）：

    1. 文件名含「前复权」-> qfq；
    2. 首个因子 <= 0 -> qfq（实测厂商前复权首值 -0.0679，负值只可能来自前复权）；
    3. 首个因子 ≈ 1.0 -> hfq（后复权锚点上市首日 1.0）；
    4. 其余情况 -> 抛 `SchemaError`，让调用方显式声明模式，不猜。

    Args:
        source_name: zip 文件名或成员名，用于文件名判据与错误信息。
        first_factor: 第一行的原始因子值（流式场景先读一行再判定）。
    """
    name = source_name or ""
    if "前复权" in name or "qfq" in name.lower():
        return MODE_QFQ
    if first_factor is None:
        raise SchemaError(f"无法判定复权模式：{name or '<stream>'} 未提供首个因子值")
    if first_factor <= 0:
        return MODE_QFQ
    if abs(first_factor - Decimal(1)) <= ANCHOR_TOLERANCE:
        return MODE_HFQ
    raise SchemaError(
        f"无法判定复权模式：{name or '<stream>'} 首个因子 {first_factor} 既非负值也非 1.0；"
        "请显式指定后复权文件"
    )


def assert_backward(found_mode: str, source_name: str = "") -> None:
    """前复权文件直接拒绝（设计 §4 决策 3：禁止入前复权）。"""
    if found_mode == MODE_HFQ:
        return
    raise ForwardAdjustRejected(
        f"拒绝导入前复权因子：{source_name or '<stream>'}。"
        "设计 §4：canonical 只存不复权价 + 后复权累计因子，前复权由 qfq(t)=raw*hfq(t)/hfq(last) 现算；"
        "请改用复权因子/后复权.zip 或 基金_复权因子 下的后复权文件"
    )


def parse_trade_date(raw: Any, *, kind: str) -> date:
    """按资产类型选日期解析器：股票因子带横线，ETF 因子紧凑格式。"""
    return parse_date_compact(raw) if kind == "etf" else parse_date_iso(raw)


def normalize_row(
    raw: Sequence[str],
    header: Sequence[str],
    *,
    asset_type: str,
    src: str,
    kind: str,
    default_code: str | None = None,
) -> FactorRow:
    """一行因子 -> `FactorRow`。"""
    record = dict(zip(header, raw, strict=False))
    code_column = resolve_code_column(header)
    raw_code = record.get(code_column)
    normalized = normalize_code(raw_code) if raw_code not in (None, "") else (default_code or "")
    if not normalized or not is_code_like(normalized):
        raise SchemaError(f"复权因子代码非法：{raw_code!r}（成员兜底 {default_code!r}）")

    trade_date = parse_trade_date(record.get(DATE_COLUMN), kind=kind)
    factor = to_decimal(record.get(FACTOR_COLUMN), field=FACTOR_COLUMN)
    if factor is None:
        raise SchemaError(f"复权因子为空：{normalized} {trade_date}")
    if factor <= 0:
        # 注意：这里抛 SchemaError 而不是 ForwardAdjustRejected。
        # ForwardAdjustRejected 是「整份文件是前复权」的文件级拒绝；而厂商的
        # 后复权文件里也可能出现个别成员的负值（实测 000004.SZ 从 2026-06-23
        # 起因子变负，是数据包缺陷）。那种情况只应跳过该成员、写进 errors，
        # 不能让一个坏成员把整包 5,961 个成员全部回滚。
        raise SchemaError(
            f"因子非正（{normalized} {trade_date} = {factor}）：后复权因子应恒正，"
            "该成员数据缺陷，跳过（不猜测修正）"
        )
    return FactorRow(
        code=normalized,
        asset_type=asset_type,
        trade_date=trade_date,
        hfq_factor=factor,
        src=src,
    )


def iter_rows(
    table: CsvTable,
    *,
    asset_type: str,
    src: str,
    kind: str,
    default_code: str | None = None,
) -> Any:
    """`CsvTable` -> `FactorRow` 生成器，产出 `(row, line_no, cells)`。"""
    validate_header(table.header)
    for cells in table:
        if not any(cell for cell in cells):
            continue
        yield normalize_row(
            cells,
            table.header,
            asset_type=asset_type,
            src=src,
            kind=kind,
            default_code=default_code,
        ), table.line_no, cells


def assert_monotonic(rows: Sequence[FactorRow], *, sample: int = 500) -> None:
    """后复权因子按日期非降、首行锚点 1.0（设计 §7#7）。

    只抽样头部：厂商文件按代码拆分，单文件内行数有限；全量校验交给数据库
    侧 verify（校验 #7），这里做「入库前的地基自检」，防止把前复权或倒序文件写进去。
    """
    previous: Decimal | None = None
    previous_date: date | None = None
    for index, row in enumerate(rows):
        if index >= sample:
            return
        if index == 0:
            if abs(row.hfq_factor - Decimal(1)) > ANCHOR_TOLERANCE:
                raise SchemaError(
                    f"后复权锚点不是 1.0：{row.code} {row.trade_date} = {row.hfq_factor}"
                )
        elif previous is not None and row.hfq_factor < previous:
            raise SchemaError(
                f"后复权因子出现下降：{row.code} {previous_date} {previous} -> "
                f"{row.trade_date} {row.hfq_factor}"
            )
        previous = row.hfq_factor
        previous_date = row.trade_date


def find_factor_zip(directory: Path, *, mode: str = MODE_HFQ) -> Path:
    """在因子目录里挑出后复权 zip（跳过前复权 zip，拒绝其实是防御性的双保险）。"""
    if not directory.is_dir():
        raise SchemaError(f"因子目录不存在：{directory}")
    candidates = []
    for path in sorted(directory.glob("*.zip")):
        name = path.name
        if "前复权" in name or "qfq" in name.lower():
            continue
        if "后复权" in name or "hfq" in name.lower():
            candidates.append(path)
    if not candidates:
        raise SchemaError(f"{directory} 下没有后复权因子 zip（禁止改用前复权，设计 §4）")
    return candidates[0]


def row_columns() -> tuple[str, ...]:
    """adj_factor 写入列（设计 §5）。"""
    return ("code", "asset_type", "trade_date", "hfq_factor", "src")
