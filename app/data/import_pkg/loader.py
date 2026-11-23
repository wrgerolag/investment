"""导入器：解析 -> COPY 暂存 -> 幂等写入 -> import_run 台账。

流程（对应设计 §6）
-------------------
1. 定位数据包：股票 `全A日K/*.zip`（按年）、ETF `ETF日线/*/*.csv`、
   因子 `复权因子/后复权.zip` / `基金_复权因子/*.zip`。
2. 每个 zip（或每个目录）一个事务：`CREATE TEMP TABLE ... ON COMMIT DROP` 建暂存表，
   逐成员 COPY 进暂存表（每 5 万行一批），再 `INSERT ... SELECT ... ON CONFLICT DO UPDATE`。
3. 解析异常不中断整包：记入 `ImportResult.errors`（「文件:行号:原文前 120 字符」），
   该包整体标 `partial`；数据库异常则整 zip 回滚并标 `failed`。
4. 每个已完成的数据源写一行 `import_run`（UNIQUE(kind, source_path)），下次运行
   默认跳过 `status='done'` 的源（设计 §9 幂等）。

与设计文档的两处差异（已按需求实现，报告点名）：

- 设计说「COPY 需在 app/db.py 加 copy_into() 单一出口」，但本轮禁止修改 db.py，
  因此这里直接用 `app.db.writer()` 拿底层 psycopg3 连接做 COPY（writer 本就是
  db.py 暴露的「长任务写入口」，不算绕过访问层）。
- 设计 §2.1 让 volume/amount 按原值（手/千元）入库，但需求明确要求换算成股/元；
  换算在 schema 层完成，写入时已是库内契约单位。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any

from loguru import logger
from sqlalchemy import text

from app.config import AppSettings
from app.data.import_pkg import schema_etf, schema_factor, schema_stock
from app.data.import_pkg.reader import (
    CsvTable,
    ForwardAdjustRejected,
    PackageError,
    ReaderError,
    SchemaError,
    member_asset_raw,
    member_code,
    year_zip_paths,
    find_subdir,
    iter_dir_tables,
    iter_zip_tables,
    list_zip_members,
)
from app.db import fetch_all, get_engine, transaction, writer

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 导入种类（与 CLI --kind 一致）
KIND_STOCK_DAILY = "stock-daily"
KIND_ETF_DAILY = "etf-daily"
KIND_STOCK_FACTOR = "stock-factor"
KIND_ETF_FACTOR = "etf-factor"
KINDS: tuple[str, ...] = (KIND_STOCK_DAILY, KIND_ETF_DAILY, KIND_STOCK_FACTOR, KIND_ETF_FACTOR)

#: COPY 每批行数（设计 §6：批 5 万行）
COPY_BATCH_ROWS = 50_000

#: 预览行数（dry_run 时塞进 detail，供 CLI 打印）
PREVIEW_ROWS = 3

#: ImportResult.status 取值
STATUS_DRY_RUN = "dry_run"
STATUS_DONE = "done"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"

#: daily_bars 写入列（设计 §5：新增 pre_close、src）
DAILY_COLUMNS: tuple[str, ...] = (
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
    "src",
)
#: 冲突时覆盖的列（主键列不覆盖）
DAILY_UPDATE_COLUMNS: tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "pre_close",
    "pct_chg",
    "volume",
    "amount",
    "src",
)

#: 估值表写入列
VALUATION_COLUMNS: tuple[str, ...] = (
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
    "src",
)
VALUATION_UPDATE_COLUMNS: tuple[str, ...] = tuple(
    column for column in VALUATION_COLUMNS if column not in ("code", "asset_type", "trade_date")
)

#: ETF 扩展表写入列
ETF_EXT_COLUMNS: tuple[str, ...] = (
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
ETF_EXT_UPDATE_COLUMNS: tuple[str, ...] = tuple(column for column in ETF_EXT_COLUMNS if column not in ("code", "trade_date"))

#: 因子表写入列
FACTOR_COLUMNS: tuple[str, ...] = ("code", "asset_type", "trade_date", "hfq_factor", "src")

#: 暂存表列类型（NUMERIC 不收窄，落库时由目标列裁剪，避免 COPY 阶段精度报错）
_STAGE_TYPES: dict[str, str] = {
    "code": "TEXT",
    "asset_type": "TEXT",
    "trade_date": "DATE",
    "adjust": "TEXT",
    "src": "TEXT",
}


# ---------------------------------------------------------------------------
# 结果对象
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ImportResult:
    """一次导入（或一次 dry_run）的结果。"""

    kind: str
    rows_read: int = 0
    rows_written: int = 0
    #: 解析失败/跨资产冲突而跳过的行数
    skipped: int = 0
    #: 解析错误明细（文件:行号:原因 | 原文前 120 字符），最多保留 MAX_ERRORS 条
    errors: list[str] = field(default_factory=list)
    started_at: datetime = field(default_factory=datetime.now)
    finished_at: datetime | None = None
    status: str = STATUS_DRY_RUN
    detail: dict[str, Any] = field(default_factory=dict)

    #: errors 列表上限：40 个年份包 × 若干坏行不至于把内存和报告撑爆
    MAX_ERRORS: int = 200

    def add_error(self, message: str) -> None:
        """记录一条错误；超过上限时只累加计数，不再追加文本。"""
        if len(self.errors) < self.MAX_ERRORS:
            self.errors.append(message)
        else:
            self.detail["errors_truncated"] = int(self.detail.get("errors_truncated", 0)) + 1

    def finish(self) -> ImportResult:
        """收尾：填 finished_at，并按有无错误推导状态（dry_run 保持原状）。"""
        self.finished_at = datetime.now()
        if self.status not in (STATUS_DRY_RUN, STATUS_FAILED):
            self.status = STATUS_PARTIAL if (self.errors or self.skipped) else STATUS_DONE
        return self

    @property
    def elapsed_seconds(self) -> float:
        end = self.finished_at or datetime.now()
        return (end - self.started_at).total_seconds()

    def as_dict(self) -> dict[str, Any]:
        """报告用 dict（不包含逐行数据）。"""
        return {
            "kind": self.kind,
            "status": self.status,
            "rows_read": self.rows_read,
            "rows_written": self.rows_written,
            "skipped": self.skipped,
            "errors": len(self.errors),
            "elapsed_seconds": round(self.elapsed_seconds, 1),
            "detail": self.detail,
            "error_samples": self.errors[:5],
        }


@dataclass(slots=True)
class ImportReport:
    """多种子导入的汇总（设计 §6：`run() -> ImportReport`）。"""

    kind: str
    results: list[ImportResult] = field(default_factory=list)

    @property
    def rows_read(self) -> int:
        return sum(item.rows_read for item in self.results)

    @property
    def rows_written(self) -> int:
        return sum(item.rows_written for item in self.results)

    @property
    def skipped(self) -> int:
        return sum(item.skipped for item in self.results)

    @property
    def errors(self) -> list[str]:
        return [message for item in self.results for message in item.errors]

    @property
    def status(self) -> str:
        statuses = {item.status for item in self.results}
        if not statuses:
            return STATUS_DRY_RUN
        if statuses == {STATUS_DONE}:
            return STATUS_DONE
        if statuses == {STATUS_DRY_RUN}:
            return STATUS_DRY_RUN
        if STATUS_FAILED in statuses and len(statuses) == 1:
            return STATUS_FAILED
        return STATUS_PARTIAL

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "status": self.status,
            "rows_read": self.rows_read,
            "rows_written": self.rows_written,
            "skipped": self.skipped,
            "errors": self.errors[:5],
            "parts": [item.as_dict() for item in self.results],
        }


# ---------------------------------------------------------------------------
# 行 -> DB 元组（列顺序与 *_COLUMNS 一致）
# ---------------------------------------------------------------------------


def _daily_tuple_stock(row: schema_stock.StockDailyRow) -> tuple[Any, ...]:
    return (
        row.code,
        row.asset_type,
        row.trade_date,
        row.open,
        row.high,
        row.low,
        row.close,
        row.pre_close,
        row.pct_chg,
        row.volume,
        row.amount,
        row.adjust,
        row.src,
    )


def _valuation_tuple_stock(row: schema_stock.StockDailyRow) -> tuple[Any, ...]:
    return (
        row.code,
        row.asset_type,
        row.trade_date,
        row.turnover,
        row.turnover_free,
        row.volume_ratio,
        row.pe,
        row.pe_ttm,
        row.pb,
        row.ps,
        row.ps_ttm,
        row.dv_yield,
        row.dv_ttm,
        row.total_share,
        row.float_share,
        row.free_share,
        row.total_mv,
        row.circ_mv,
        row.src,
    )


def _daily_tuple_etf(row: schema_etf.EtfDailyRow) -> tuple[Any, ...]:
    return (
        row.code,
        row.asset_type,
        row.trade_date,
        row.open,
        row.high,
        row.low,
        row.close,
        row.pre_close,
        row.pct_chg,
        row.volume,
        row.amount,
        row.adjust,
        row.src,
    )


def _etf_ext_tuple(row: schema_etf.EtfDailyRow) -> tuple[Any, ...]:
    return (
        row.code,
        row.trade_date,
        row.limit_up,
        row.limit_down,
        row.nav,
        row.acc_nav,
        row.discount_rate,
        row.total_assets,
        row.total_shares,
    )


def _factor_tuple(row: schema_factor.FactorRow) -> tuple[Any, ...]:
    return (row.code, row.asset_type, row.trade_date, row.hfq_factor, row.src)


#: 列名 -> 类型（暂存表定义）
def _stage_ddl(stage: str, columns: Sequence[str], *, extra: str = "") -> str:
    """拼 `CREATE TEMP TABLE ... ON COMMIT DROP`。

    用 `ON COMMIT DROP`：每个 zip 的 writer 块结束时自动清理暂存表，
    不会在长连接里留下同名残表；同一 zip 内的多个成员通过 TRUNCATE 复用。
    """
    defs = []
    for column in columns:
        column_type = _STAGE_TYPES.get(column, "NUMERIC")
        defs.append(f"{column} {column_type}")
    return f"CREATE TEMP TABLE {stage} ({', '.join(defs)}{extra}) ON COMMIT DROP"


def _tsv_value(value: Any) -> str:
    """COPY text 格式的单字段编码：None -> \\N，反斜杠/制表符/换行转义。"""
    if value is None:
        return "\\N"
    if isinstance(value, Decimal):
        text_value = format(value, "f")
    elif isinstance(value, date):
        text_value = value.isoformat()
    elif isinstance(value, datetime):
        text_value = value.isoformat(sep=" ")
    else:
        text_value = str(value)
    return (
        text_value.replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def _copy_rows(cursor: Any, stage: str, columns: Sequence[str], rows: Iterable[tuple[Any, ...]]) -> int:
    """把行批量 COPY 进暂存表（每 COPY_BATCH_ROWS 行 flush 一次）。返回行数。"""
    column_list = ", ".join(columns)
    total = 0
    buffer: list[str] = []
    with cursor.copy(f"COPY {stage} ({column_list}) FROM STDIN") as copy:
        for row in rows:
            buffer.append("\t".join(_tsv_value(value) for value in row))
            total += 1
            if len(buffer) >= COPY_BATCH_ROWS:
                copy.write("\n".join(buffer) + "\n")
                buffer.clear()
        if buffer:
            copy.write("\n".join(buffer) + "\n")
    return total


def _insert_from_stage(
    cursor: Any,
    stage: str,
    target: str,
    columns: Sequence[str],
    conflict_columns: Sequence[str],
    update_columns: Sequence[str],
    *,
    where: str = "",
    extra_columns: Sequence[str] = (),
) -> int:
    """暂存表 -> 目标表的幂等写入，返回受影响行数。

    Args:
        cursor: psycopg3 游标。
        stage: 暂存表名。
        target: 目标表名。
        columns: 写入列（暂存表列同名）。
        conflict_columns: ON CONFLICT 冲突键。
        update_columns: 冲突时覆盖的列。
        where: 追加过滤（如「估值列全空的行不写估值表」）。
        extra_columns: 追加到列清单尾部的表名列（如常量列），由调用方负责 SELECT 里给值。
    """
    selected = [column for column in columns if column in extra_columns] or list(columns)
    select_list = ", ".join(selected)
    insert_columns = list(columns)
    assignments = ", ".join(f"{column} = EXCLUDED.{column}" for column in update_columns)
    sql = (
        f"INSERT INTO {target} ({', '.join(insert_columns)}) "
        f"SELECT {select_list} FROM {stage} {where} "
        f"ON CONFLICT ({', '.join(conflict_columns)}) DO UPDATE SET {assignments}, updated_at = now()"
    )
    cursor.execute(sql)
    return int(cursor.rowcount or 0)


def _stage_columns(columns: Sequence[str]) -> list[str]:
    return list(columns)


# ---------------------------------------------------------------------------
# 跨资产冲突探测（design §5 注：036 落地前 index/stock 会撞码）
# ---------------------------------------------------------------------------


def _unique_key_columns(cursor: Any, table: str) -> tuple[str, ...] | None:
    """读取目标表唯一索引的列组合（用于兼容 036 前后的 PK 变化）。"""
    cursor.execute(
        """
        SELECT array_agg(a.attname::text ORDER BY k.ord) AS cols
        FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
        JOIN unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON k.attnum = a.attnum
        WHERE i.indrelid = 'daily_bars'::regclass
          AND i.indisunique
          AND NOT i.indisprimary
          AND i.indpred IS NULL
        GROUP BY i.indexrelid
        """
    )
    rows = cursor.fetchall()
    candidates = {tuple(row[0]) for row in rows if row and row[0]}
    for preferred in (
        ("code", "trade_date", "adjust", "asset_type"),
        ("code", "trade_date", "adjust"),
        ("code", "asset_type", "trade_date"),
    ):
        if preferred in candidates:
            return preferred
    return None


def _drop_cross_asset_rows(
    cursor: Any,
    stage: str,
    *,
    asset_type: str,
    conflict_columns: Sequence[str],
    result: ImportResult,
) -> int:
    """删除暂存表里与「别的 asset_type」同键的行，返回删除数（设计 §5：不静默覆盖）。

    只在 daily_bars 的冲突键不含 asset_type 时需要：此时 ON CONFLICT 会把指数行
    覆盖成股票行（000905 等重码标的）。删掉并计数，写进 `detail['cross_asset_conflicts']`。
    """
    if "asset_type" in conflict_columns:
        return 0
    cursor.execute(
        f"""
        SELECT count(*) FROM {stage} s
        JOIN daily_bars d ON d.code = s.code AND d.trade_date = s.trade_date AND d.adjust = s.adjust
        WHERE d.asset_type <> s.asset_type
        """
    )
    hit = int((cursor.fetchone() or [0])[0] or 0)
    if hit:
        cursor.execute(
            f"""
            DELETE FROM {stage} s
            USING daily_bars d
            WHERE d.code = s.code AND d.trade_date = s.trade_date AND d.adjust = s.adjust
              AND d.asset_type <> s.asset_type
            """
        )
        removed = int(cursor.rowcount or 0)
        result.detail["cross_asset_conflicts"] = int(result.detail.get("cross_asset_conflicts", 0)) + removed
        logger.warning(f"跳过 {removed} 行跨资产同键数据（{asset_type} 不覆盖其它 asset_type 的行情）")
        return removed
    return 0


# ---------------------------------------------------------------------------
# import_run 台账
# ---------------------------------------------------------------------------


def _finished_sources(settings: AppSettings | None, kind: str) -> set[str]:
    """已完成的源（status='done'），用于幂等跳过（设计 §9）。"""
    try:
        rows = fetch_all(
            text("SELECT source_path FROM import_run WHERE kind = :kind AND status = 'done'"),
            {"kind": kind},
            engine=get_engine(settings),
        )
    except Exception as exc:  # 037 未执行 / 表不存在时降级为「不跳过」
        logger.warning(f"读取 import_run 失败，本次不做幂等跳过：{exc}")
        return set()
    return {str(row["source_path"]) for row in rows}


def _record_run(
    settings: AppSettings | None,
    *,
    kind: str,
    source_path: str,
    rows_read: int,
    rows_written: int,
    status: str,
    detail: dict[str, Any],
    started_at: datetime,
    finished_at: datetime | None,
) -> None:
    """写 import_run 一行（UNIQUE(kind, source_path) 冲突则更新）。失败只告警。"""
    sql = text(
        """
        INSERT INTO import_run
            (kind, source_path, started_at, finished_at, rows_read, rows_written, status, detail)
        VALUES
            (:kind, :source_path, :started_at, :finished_at, :rows_read, :rows_written, :status,
             CAST(:detail AS JSONB))
        ON CONFLICT (kind, source_path) DO UPDATE SET
            started_at = EXCLUDED.started_at,
            finished_at = EXCLUDED.finished_at,
            rows_read = EXCLUDED.rows_read,
            rows_written = EXCLUDED.rows_written,
            status = EXCLUDED.status,
            detail = EXCLUDED.detail
        """
    )
    params = {
        "kind": kind,
        "source_path": source_path,
        "started_at": started_at,
        "finished_at": finished_at or datetime.now(),
        "rows_read": rows_read,
        "rows_written": rows_written,
        "status": status,
        "detail": json.dumps(detail, ensure_ascii=False, default=str),
    }
    try:
        with transaction(settings=settings) as conn:
            conn.execute(sql, params)
    except Exception as exc:
        logger.warning(f"写 import_run 失败（不影响数据）：{source_path} {exc}")


# ---------------------------------------------------------------------------
# 股票日 K
# ---------------------------------------------------------------------------


def _stock_member_rows(
    table: CsvTable,
    *,
    member: str,
    result: ImportResult,
    preview: list[dict[str, Any]],
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], int]:
    """把一个成员的日 K 行解析成 (daily 元组, 估值元组, 行数)。

    解析失败抛 SchemaError；调用方记一条错误并整成员跳过（不会写半截数据）。
    """
    daily: list[tuple[Any, ...]] = []
    valuation: list[tuple[Any, ...]] = []
    default_code = member_code(member)
    for row, _line_no, _cells in schema_stock.iter_rows(
        table, default_code=default_code, default_exchange=member_asset_raw(member)
    ):
        daily.append(_daily_tuple_stock(row))
        valuation.append(_valuation_tuple_stock(row))
        if len(preview) < PREVIEW_ROWS:
            preview.append(_preview_row(row))
    return daily, valuation, len(daily)


def _preview_row(row: Any) -> dict[str, Any]:
    """归一化行 -> 可打印的 dict（Decimal 变字符串、date 变 ISO）。"""
    from dataclasses import asdict

    raw = asdict(row)
    return {key: value.isoformat() if isinstance(value, date) else (format(value, "f") if isinstance(value, Decimal) else value) for key, value in raw.items() if key != "src"}


def load_stock_daily(
    settings: AppSettings | None,
    root: Path,
    years: list[int] | None = None,
    dry_run: bool = True,
    limit: int | None = None,
    force: bool = False,
    jobs: int = 1,
) -> ImportResult:
    """导入股票日 K（全A日K 按年 zip）。

    Args:
        settings: 应用配置（可 None，走默认配置）。
        root: 数据包根目录（含 `全A日K/`）。
        years: 只导入这些年份；None 表示全部年份。
        dry_run: True 只解析不写库（仍会真读真解析，limit 控制条数）。
        limit: 最多解析/写入多少行；None 不限。
        force: True 忽略 import_run 的已完成记录，重跑全部源。
        jobs: 并发处理多少个年 zip（写库时每线程独立连接）。

    Returns:
        `ImportResult`；dry_run 时 detail['samples'] 带前三行归一化结果。
    """
    started = datetime.now()
    result = ImportResult(kind=KIND_STOCK_DAILY, started_at=started)
    zips = year_zip_paths(Path(root), years)
    result.detail["sources"] = [path.name for _year, path in zips]

    done_sources = set() if (dry_run or force) else _finished_sources(settings, KIND_STOCK_DAILY)
    pending = [(year, path) for year, path in zips if path.name not in done_sources]
    if done_sources:
        result.detail["skipped_sources"] = sorted(path.name for _year, path in zips if path.name in done_sources)
        logger.info(f"跳过 {len(done_sources)} 个已完成年份包（--force 可重跑）")

    budget = {"remaining": limit}  # 全局行预算，线程间共享
    budget_lock = Lock()
    preview: list[dict[str, Any]] = []

    def run_one(year: int, path: Path) -> ImportResult:
        local = ImportResult(kind=KIND_STOCK_DAILY)
        if dry_run:
            _dry_run_stock_zip(path, local, budget=budget, budget_lock=budget_lock, limit=limit, preview=preview)
        else:
            _write_stock_zip(settings, path, local, budget=budget, budget_lock=budget_lock, limit=limit)
        _record_if_needed(settings, local, source_path=path.name, dry_run=dry_run, detail={"year": year})
        return local

    _merge_results(result, pending, run_one, jobs=jobs, label="股票日 K")
    result.detail["samples"] = preview[:PREVIEW_ROWS]
    result.status = STATUS_DRY_RUN if dry_run else STATUS_DONE
    return result.finish()


def _dry_run_stock_zip(
    path: Path,
    result: ImportResult,
    *,
    budget: dict[str, int | None],
    budget_lock: Lock,
    limit: int | None,
    preview: list[dict[str, Any]],
) -> None:
    """dry_run：真读真解析，不写库。"""
    for table in iter_zip_tables(path):
        member = _member_name(table)
        try:
            daily, _valuation, count = _stock_member_rows(table, member=member, result=result, preview=preview)
        except SchemaError as exc:
            result.add_error(f"{path.name}: {exc}")
            continue
        result.rows_read += count
        if _consume_budget(budget, budget_lock, count, limit):
            return


def _write_stock_zip(
    settings: AppSettings | None,
    path: Path,
    result: ImportResult,
    *,
    budget: dict[str, int | None],
    budget_lock: Lock,
    limit: int | None,
) -> None:
    """写库：每个 zip 一个事务，失败整包回滚。"""
    stage = "stg_daily_bars"
    with writer(settings=settings) as raw:
        with raw.cursor() as cursor:
            conflict_columns = _unique_key_columns(cursor, "daily_bars") or ("code", "trade_date", "adjust")
            cursor.execute(_stage_ddl(stage, DAILY_COLUMNS))
            valuation_stage = "stg_daily_valuation"
            cursor.execute(_stage_ddl(valuation_stage, VALUATION_COLUMNS))
            for table in iter_zip_tables(path):
                member = _member_name(table)
                try:
                    daily, valuation, _count = _stock_member_rows(
                        table, member=member, result=result, preview=[]
                    )
                except SchemaError as exc:
                    result.add_error(f"{path.name}: {exc}")
                    continue
                cursor.execute(f"TRUNCATE {stage}")
                cursor.execute(f"TRUNCATE {valuation_stage}")
                _copy_rows(cursor, stage, DAILY_COLUMNS, daily)
                _copy_rows(cursor, valuation_stage, VALUATION_COLUMNS, valuation)
                removed = _drop_cross_asset_rows(
                    cursor, stage, asset_type=schema_stock.ASSET_TYPE,
                    conflict_columns=conflict_columns, result=result,
                )
                result.skipped += removed
                result.rows_read += len(daily)
                result.rows_written += _insert_from_stage(
                    cursor, stage, "daily_bars", DAILY_COLUMNS, conflict_columns, DAILY_UPDATE_COLUMNS
                )
                # 估值列全空的行不写，避免给停牌/缺数据日造一行空估值
                where = (
                    "WHERE turnover IS NOT NULL OR turnover_free IS NOT NULL OR volume_ratio IS NOT NULL "
                    "OR pe IS NOT NULL OR pe_ttm IS NOT NULL OR pb IS NOT NULL OR ps IS NOT NULL "
                    "OR ps_ttm IS NOT NULL OR dv_yield IS NOT NULL OR dv_ttm IS NOT NULL "
                    "OR total_share IS NOT NULL OR float_share IS NOT NULL OR free_share IS NOT NULL "
                    "OR total_mv IS NOT NULL OR circ_mv IS NOT NULL"
                )
                _insert_from_stage(
                    cursor, valuation_stage, "daily_valuation", VALUATION_COLUMNS,
                    ("code", "asset_type", "trade_date"), VALUATION_UPDATE_COLUMNS, where=where,
                )
                if _consume_budget(budget, budget_lock, len(daily), limit):
                    break


def _record_if_needed(
    settings: AppSettings | None,
    result: ImportResult,
    *,
    source_path: str,
    dry_run: bool,
    detail: dict[str, Any],
) -> None:
    """dry_run 不写台账；非 dry_run 记录 import_run。"""
    if dry_run:
        return
    payload = {**detail, **result.detail}
    payload.pop("samples", None)
    if result.errors:
        payload["errors"] = result.errors[:20]
    _record_run(
        settings,
        kind=result.kind if result.kind else "",
        source_path=source_path,
        rows_read=result.rows_read,
        rows_written=result.rows_written,
        status=result.status,
        detail=payload,
        started_at=result.started_at,
        finished_at=result.finished_at or datetime.now(),
    )


def _member_name(table: CsvTable) -> str:
    """从 CsvTable.name（`zip名:成员名`）里取成员名。"""
    name = table.name or ""
    return name.split(":", 1)[1] if ":" in name else name


def _consume_budget(budget: dict[str, int | None], lock: Lock, rows: int, limit: int | None) -> bool:
    """扣减全局行预算；返回 True 表示已到达 limit、应停止。"""
    if limit is None:
        return False
    with lock:
        remaining = budget["remaining"]
        if remaining is None:
            return False
        budget["remaining"] = max(0, remaining - rows)
        return budget["remaining"] <= 0


def _merge_results(
    result: ImportResult,
    items: Sequence[tuple[int, Path]],
    worker: Callable[[int, Path], ImportResult],
    *,
    jobs: int,
    label: str,
) -> None:
    """并发/串行处理每个源，并把每个源的结果合并进总结果。"""
    total = len(items)
    if not items:
        return
    workers = max(1, min(jobs, total))

    def done(index: int, year: int, path: Path, local: ImportResult, elapsed: float) -> None:
        result.rows_read += local.rows_read
        result.rows_written += local.rows_written
        result.skipped += local.skipped
        for message in local.errors:
            result.add_error(message)
        if local.status == STATUS_FAILED:
            result.status = STATUS_FAILED
        logger.info(
            f"[{index}/{total}] {path.name} rows={local.rows_read} written={local.rows_written} "
            f"{elapsed:.0f}s"
        )

    if workers == 1:
        for index, (year, path) in enumerate(items, 1):
            started = time.monotonic()
            try:
                local = worker(year, path)
            except (PackageError, OSError) as exc:
                logger.error(f"{label} {path.name} 失败：{exc}")
                result.add_error(f"{path.name}: {exc}")
                result.status = STATUS_FAILED
                continue
            done(index, year, path, local, time.monotonic() - started)
        return

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=label) as pool:
        futures = {pool.submit(worker, year, path): (index, year, path) for index, (year, path) in enumerate(items, 1)}
        for future in as_completed(futures):
            index, year, path = futures[future]
            started = time.monotonic()
            try:
                local = future.result()
            except (PackageError, OSError) as exc:
                logger.error(f"{label} {path.name} 失败：{exc}")
                result.add_error(f"{path.name}: {exc}")
                result.status = STATUS_FAILED
                continue
            done(index, year, path.index if False else year, path, local, time.monotonic() - started)
