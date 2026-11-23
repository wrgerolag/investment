"""数据包读取：zip 内遍历、utf-8-sig 流式解码、__MACOSX 过滤、代码归一化。

契约见 `docs/design/data-package-import.md` §3：

1. **编码**：数据包实测全部 `utf-8-sig`（带 BOM）。必须整文件或流式增量解码，
   **不能对 16 KB 截断块 decode**——早期正是因为截断块解码失败，把正常的
   utf-8-sig 文件误判成 GBK（159001 的 2005_2025 文件整文件解码 2,727 行成功）。
2. **流式**：逐 csv 逐行 `csv.reader`，不要 `read().splitlines()`：单个年份 zip
   解压后可达数 GB，一次性读出会把内存打满。
3. **代码归一化**：`600866.SH` -> `600866`，复用 `app/config.py normalize_code`，
   禁止第二套实现。
4. **过滤**：跳过 `__MACOSX/`、`._*`、目录项、空行、重复表头行。
5. **失败不静默**：解析异常由调用方按「文件:行号:原文前 120 字符」记录（本模块
   提供 `CsvTable.error_text()` 统一拼装）。

异常基类放在本模块（包内最底层、不依赖其它子模块），避免 `__init__` 与子模块
互相导入。
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections.abc import Iterator, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import IO, Any

from app.config import normalize_code

#: 数据包实测统一 utf-8-sig（设计 §3.1）
ENCODING = "utf-8-sig"

#: 单个 csv 字段长度上限：脏文件出现超长「单元格」时给明确报错，而不是吃满内存
MAX_FIELD_CHARS = 1 << 20

#: 解析错误里保留的原文长度（设计 §3.5「原文前 120 字符」）
ERROR_TEXT_CHARS = 120

#: A 股三个交易所后缀
EXCHANGES: tuple[str, ...] = ("SH", "SZ", "BJ")

#: 厂商导出里出现过的空值占位
NULL_TOKENS: frozenset[str] = frozenset({"", "-", "--", "nan", "none", "null", "n/a"})

_CODE_PATTERN = re.compile(r"^\d{6}$")


def _raise_csv_field_limit() -> None:
    """放大 csv 字段上限（默认 128 KB，个别长文本行会踩到）。"""
    try:
        csv.field_size_limit(MAX_FIELD_CHARS)
    except OverflowError:  # 少数平台的 C long 更窄，退回 64 KiB
        csv.field_size_limit(1 << 16)


_raise_csv_field_limit()


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class PackageError(RuntimeError):
    """数据包相关的全部错误的基类。"""


class ReaderError(PackageError):
    """读取阶段错误：文件缺失、zip 损坏、成员为空、编码错误。"""


class SchemaError(PackageError):
    """字段契约不符：缺列、类型非法、单位断言失败。"""


class ForwardAdjustRejected(SchemaError):
    """拒绝导入厂商的**前复权**因子（设计 §4 决策 3）。"""


# ---------------------------------------------------------------------------
# 代码与交易所
# ---------------------------------------------------------------------------


def is_ignored_member(name: str) -> bool:
    """zip 成员名是否跳过：目录项、`__MACOSX/`、`._*`、非 csv。"""
    if not name or name.endswith("/"):
        return True
    parts = [part for part in name.replace("\\", "/").split("/") if part]
    if not parts or "__MACOSX" in parts:
        return True
    base = parts[-1]
    if base.startswith("."):
        # macOS 的资源分支文件：._000001.SZ.csv
        return True
    return not base.lower().endswith(".csv")


def member_code(member: str) -> str:
    """从成员名取 6 位代码：`2020/600866.SH.csv` -> `600866`。

    归一化统一委托 `app.config.normalize_code`（设计 §3.3，禁止第二套）。
    """
    base = Path(member.replace("\\", "/")).name
    stem = base[:-4] if base.lower().endswith(".csv") else base
    return normalize_code(stem)


def member_asset_raw(member: str) -> str:
    """成员名去掉目录与扩展名，保留原始写法（`600866.SH`）。"""
    base = Path(member.replace("\\", "/")).name
    return base[:-4] if base.lower().endswith(".csv") else base


def exchange_of(raw: Any) -> str | None:
    """从 `600866.SH` / `sh600099` / `sh.600519` 里取交易所，取不到返回 None。

    入库只需要 6 位代码（设计 §2.1「去后缀存 6 位；exchange 另存」），交易所只用于
    诊断输出，因此这里**只识别、不猜测**：识别不出就返回 None，绝不按代码段瞎猜。
    """
    text = str(raw).strip().upper()
    if not text:
        return None
    for suffix in EXCHANGES:
        if text.endswith("." + suffix):
            return suffix
    head = text.split(".", 1)[0]
    if head in EXCHANGES and len(text) > len(head):
        return head
    # 前缀式（分钟线文件名 sh600099）：两字母交易所 + 6 位数字
    for prefix in EXCHANGES:
        if text.startswith(prefix) and len(text) == len(prefix) + 6 and text[len(prefix) :].isdigit():
            return prefix
    return None


def is_code_like(raw: Any) -> bool:
    """判断一个字段像不像 6 位证券代码（用于识别「文件没有表头」的情况）。"""
    return bool(_CODE_PATTERN.match(normalize_code(raw)))


# ---------------------------------------------------------------------------
# 数值与日期
# ---------------------------------------------------------------------------


def to_decimal(raw: Any, *, field: str = "") -> Decimal | None:
    """源字段 -> `Decimal`；空值占位返回 None；非法数字抛 `SchemaError`。

    统一用 `Decimal` 而不是 float：目标表是 NUMERIC，float 的二进制误差在
    19M 行级别会累积成对账差额（设计 §6.3「行数对账」要求差额 0）。
    """
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw
    if isinstance(raw, (int, float)):
        return Decimal(str(raw))
    text = str(raw).strip()
    if text.lower() in NULL_TOKENS:
        return None
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation as exc:
        raise SchemaError(f"字段 {field or '?'} 不是数字：{text[:ERROR_TEXT_CHARS]!r}") from exc


def scaled(value: Decimal | None, factor: int | Decimal) -> Decimal | None:
    """按单位系数缩放；None 透传（不填 0、不猜，设计 §3.5）。"""
    if value is None:
        return None
    return value * Decimal(factor)


def parse_date_iso(raw: Any, *, field: str = "datetime") -> date:
    """严格解析 `YYYY-MM-DD`（股票日 K、ETF 日线、股票复权因子）。

    只认带横线格式：ETF 复权因子用 `20260918` 不给横线，设计 §2.3 明确要求
    「两套解析器，不要写成一套正则硬吃」，所以这里**故意不接受**紧凑格式。
    """
    text = str(raw).strip()
    parts = text.split("-")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise SchemaError(f"字段 {field} 不是 YYYY-MM-DD：{text[:ERROR_TEXT_CHARS]!r}")
    try:
        return date(int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError as exc:
        raise SchemaError(f"字段 {field} 日期非法：{text[:ERROR_TEXT_CHARS]!r}") from exc


def parse_date_compact(raw: Any, *, field: str = "交易日期") -> date:
    """严格解析紧凑日期 `YYYYMMDD`（ETF 复权因子实测写法 `20260918`）。

    设计 §2.3 要求「两套解析器，不要写成一套正则硬吃」：股票因子是 `1991-04-03`，
    ETF 因子是 `20260918`，混用会让 `date(20260918)` 之外的错误难定位。
    """
    text = str(raw).strip()
    if len(text) != 8 or not text.isdigit():
        raise SchemaError(f"字段 {field} 不是 YYYYMMDD：{text[:ERROR_TEXT_CHARS]!r}")
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    except ValueError as exc:
        raise SchemaError(f"字段 {field} 日期非法：{text[:ERROR_TEXT_CHARS]!r}") from exc


def format_decimal(value: Decimal | None) -> str:
    """预览用：Decimal 去尾零输出，None 输出空串。"""
    if value is None:
        return ""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


# ---------------------------------------------------------------------------
# csv 流式视图
# ---------------------------------------------------------------------------


def _clean(cells: Sequence[str]) -> list[str]:
    """去掉单元格首尾空白（厂商导出的数字常带空格，`Decimal(' 1.2 ')` 会失败）。"""
    return [cell.strip() for cell in cells]


class CsvTable:
    """一个 csv 的流式视图：表头已读出，数据行按需解析。

    为什么是类而不是 `(header, iterator)` 元组：解析失败时要拿到
    「文件:行号:原文前 120 字符」这条诊断（设计 §3.5），行号由本类在迭代时维护，
    失败当下读 `table.line_no` 就是**出错那一行**的物理行号。

    注意：数据行与底层文件句柄绑定，**必须消费完再取下一个 csv**；提前 break 会
    关闭当前句柄（zip 场景由生成器负责）。
    """

    __slots__ = ("name", "header", "line_no", "_rows")

    def __init__(self, name: str, header: list[str], rows: Iterator[tuple[list[str], int]]) -> None:
        self.name = name
        self.header = header
        #: 最近一次产出的数据行的物理行号（迭代前为表头行号）
        self.line_no = 1
        self._rows = rows

    def __iter__(self) -> Iterator[list[str]]:
        for cells, line_no in self._rows:
            self.line_no = line_no
            yield cells

    def cells_of(self, row: Sequence[str], column: str) -> str:
        """按表头名取单元格（供诊断信息使用，取不到返回空串）。"""
        try:
            index = self.header.index(column)
        except ValueError:
            return ""
        return row[index] if index < len(row) else ""

    def error_text(self, exc: BaseException, row: Sequence[str] | None = None) -> str:
        """拼一条设计 §3.5 要求的错误行：`文件:行号:原因:原文前 120 字符`。"""
        head = f"{self.name}:{self.line_no}"
        reason = str(exc).strip() or exc.__class__.__name__
        if row is None:
            return f"{head}: {reason}"
        raw = ",".join(row)
        return f"{head}: {reason} | {raw[:ERROR_TEXT_CHARS]}"


def _next_non_empty(reader: Iterator[list[str]]) -> tuple[list[str] | None, int]:
    """读到第一行非空内容（作为表头），返回 (表头, 物理行号)。"""
    for row in reader:
        if row and any(cell.strip() for cell in row):
            return _clean(row), reader.line_num  # type: ignore[attr-defined]
    return None, 0


def read_csv_table(handle: IO[str], *, name: str = "") -> CsvTable:
    """把已解码的文本流包成 `CsvTable`（流式，不缓存整表）。

    跳过：空行、全空白行、与表头完全相同的重复表头行（分年 zip 拼接时会出现）。
    """
    reader = csv.reader(handle)
    header, header_line = _next_non_empty(reader)
    if header is None:
        raise ReaderError(f"{name or '<stream>'}: 文件为空，读不到表头")
    header_lower = [cell.lower() for cell in header]

    def _rows() -> Iterator[tuple[list[str], int]]:
        for row in reader:
            line_no = reader.line_num
            if not row or not any(cell.strip() for cell in row):
                continue
            cells = _clean(row)
            if [cell.lower() for cell in cells] == header_lower:
                continue
            yield cells, line_no

    return CsvTable(name=name, header=header, rows=_rows())


# ---------------------------------------------------------------------------
# zip / 目录枚举
# ---------------------------------------------------------------------------


def list_zip_members(zip_path: Path) -> list[str]:
    """列出 zip 内可导入的 csv 成员（已过滤噪音，按名称排序保证可复现）。"""
    if not zip_path.is_file():
        raise ReaderError(f"数据包文件不存在：{zip_path}")
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = [name for name in archive.namelist() if not is_ignored_member(name)]
    except zipfile.BadZipFile as exc:
        raise ReaderError(f"zip 损坏或不是合法 zip：{zip_path}") from exc
    return sorted(names)


def iter_zip_tables(zip_path: Path) -> Iterator[CsvTable]:
    """逐成员流式产出 `CsvTable`。

    生成器在 `with zf.open()` 内部 yield，因此**调用方必须把当前成员的
    行消费完再取下一个**；只解压当前成员，不会把整个 zip 读进内存。
    """
    if not zip_path.is_file():
        raise ReaderError(f"数据包文件不存在：{zip_path}")
    try:
        archive = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise ReaderError(f"zip 损坏或不是合法 zip：{zip_path}") from exc
    with archive:
        for member in sorted(archive.namelist()):
            if is_ignored_member(member):
                continue
            with archive.open(member) as raw:
                text = io.TextIOWrapper(raw, encoding=ENCODING, newline="")
                try:
                    table = read_csv_table(text, name=f"{zip_path.name}:{member}")
                    yield table
                finally:
                    # 消费方可能提前 break：关掉句柄，避免 zip 句柄泄漏
                    text.close()


def iter_dir_tables(directory: Path, *, pattern: str = "*.csv") -> Iterator[CsvTable]:
    """逐文件流式产出目录下的 `CsvTable`（ETF 日线是每代码一个 csv）。"""
    if not directory.is_dir():
        raise ReaderError(f"目录不存在：{directory}")
    for path in sorted(directory.glob(pattern)):
        if not path.is_file() or path.name.startswith("."):
            continue
        with path.open("r", encoding=ENCODING, newline="") as handle:
            yield read_csv_table(handle, name=path.name)


def year_of_zip(path: Path) -> int | None:
    """从文件名取年份：`2020.zip` -> 2020；取不到返回 None。"""
    stem = path.stem.strip()
    return int(stem) if stem.isdigit() and len(stem) == 4 else None


def year_zip_paths(root: Path, years: Sequence[int] | None = None) -> list[tuple[int, Path]]:
    """枚举「全A日K」下按年切分的 zip，按年份升序返回 `[(year, path)]`。"""
    directory = find_subdir(root, "全A日K")
    wanted = sorted({int(year) for year in years}) if years else None
    found: list[tuple[int, Path]] = []
    for path in sorted(directory.glob("*.zip")):
        year = year_of_zip(path)
        if year is None:
            continue
        if wanted is not None and year not in wanted:
            continue
        found.append((year, path))
    if not found:
        raise ReaderError(f"{directory} 下没有可导入的年份 zip（筛选条件：{wanted or '全部'}）")
    return found


def find_subdir(root: Path, *candidates: str) -> Path:
    """在数据包根目录下定位子目录（允许根目录本身就等于目标目录）。

    Args:
        root: 数据包根目录，如 `D:/BaiduNetdiskDownload/股票历史数据`。
        candidates: 依次尝试的子目录名。

    Raises:
        ReaderError: 根目录不存在，或所有候选子目录都不存在（把实际找过的路径列出来）。
    """
    base = Path(root)
    if not base.is_dir():
        raise ReaderError(f"数据包根目录不存在：{base}")
    tried: list[str] = []
    for name in candidates:
        candidate = base / name
        tried.append(str(candidate))
        if candidate.is_dir():
            return candidate
    if len(candidates) == 1 and base.name == candidates[0]:
        return base
    raise ReaderError(f"在 {base} 下找不到子目录：{' / '.join(tried)}")


def count_rows(table: CsvTable) -> int:
    """把表消费一遍并返回数据行数（仅诊断/测试用；大量数据不要走这里）。"""
    return sum(1 for _ in table)
