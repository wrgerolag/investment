"""导入器：解析 -> COPY 暂存 -> 幂等写入 -> import_run 台账。

流程（对应设计 §6）
-------------------
1. 定位数据包：股票 `全A日K/*.zip`（按年）、ETF `ETF日线/*/*.csv`、
   因子 `复权因子/后复权.zip` / `基金_复权因子/*.zip`。
2. 每个 zip（或目录）一个事务：`CREATE TEMP TABLE ... ON COMMIT DROP` 建暂存表，
   逐成员 COPY 进暂存表（每 5 万行一批），再 `INSERT ... SELECT ... ON CONFLICT DO UPDATE`。
3. 解析异常不中断整包：记入 `ImportResult.errors`（「文件:行号:原文前 120 字符」），
   该源标 `partial`；数据库异常整 zip 回滚并标 `failed`。
4. 每个完成的源写一行 `import_run`（UNIQUE(kind, source_path)）；下次运行默认跳过
   `status='done'` 的源（设计 §9 幂等），`force=True` 时全部重跑。

与设计文档的已知差异（已按需求实现，报告点名）：

- 设计要求「COPY 在 app/db.py 加 copy_into() 单一出口」，但本轮禁止改 db.py，故直接用
  `app.db.writer()`（db.py 自带的长任务写入口，返回底层 psycopg3 连接）做 COPY。
- 设计 §2.1 让 volume/amount 按原值（手/千元）入库；需求要求换算成股/元，换算在 schema
  层完成，因此写库时已是库内契约单位（与 migrations/022 一致）。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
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
    SchemaError,
    find_subdir,
    iter_dir_tables,
    iter_zip_tables,
    member_asset_raw,
    member_code,
    year_zip_paths,
)
from app.data.import_pkg.schema_factor import detect_mode
from app.db import fetch_all, get_engine, transaction, writer
from app.models import CONFLICT_KEYS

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

#: dry_run 预览行数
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
#: 冲突时覆盖的列（键列不覆盖）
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

#: daily_valuation 写入列（设计 §5）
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

#: 估值列全空则不写（避免给缺数据的交易日造空行）
VALUATION_WHERE = (
    "WHERE turnover IS NOT NULL OR turnover_free IS NOT NULL OR volume_ratio IS NOT NULL "
    "OR pe IS NOT NULL OR pe_ttm IS NOT NULL OR pb IS NOT NULL OR ps IS NOT NULL "
    "OR ps_ttm IS NOT NULL OR dv_yield IS NOT NULL OR dv_ttm IS NOT NULL "
    "OR total_share IS NOT NULL OR float_share IS NOT NULL OR free_share IS NOT NULL "
    "OR total_mv IS NOT NULL OR circ_mv IS NOT NULL"
)

#: ETF 扩展表写入列（设计 §5）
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
ETF_EXT_UPDATE_COLUMNS: tuple[str, ...] = tuple(
    column for column in ETF_EXT_COLUMNS if column not in ("code", "trade_date")
)

#: ETF 暂存表 = 日线列 + 扩展列
ETF_STAGE_COLUMNS: tuple[str, ...] = DAILY_COLUMNS + tuple(
    column for column in ETF_EXT_COLUMNS if column not in ("code", "trade_date")
)

#: 因子表写入列
FACTOR_COLUMNS: tuple[str, ...] = ("code", "asset_type", "trade_date", "hfq_factor", "src")

#: 暂存表列类型（其余列一律 NUMERIC，落库时由目标列裁剪精度）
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
    """一个数据源（一个 zip / 一个 csv）或一次整体 dry_run 的结果。"""

    kind: str
    rows_read: int = 0
    rows_written: int = 0
    #: 解析失败 / 跨资产冲突而跳过的行数
    skipped: int = 0
    #: 解析错误明细，最多保留 MAX_ERRORS 条
    errors: list[str] = field(default_factory=list)
    started_at: datetime = field(default_factory=datetime.now)
    finished_at: datetime | None = None
    status: str = ""
    #: True 表示只解析不写库；finish() 据此推导 dry_run / done / partial
    dry_run: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    #: errors 上限：防止极端脏包把报告撑爆
    MAX_ERRORS: int = 200

    def add_error(self, message: str) -> None:
        """记录一条错误；超限后只累加计数。"""
        if len(self.errors) < self.MAX_ERRORS:
            self.errors.append(message)
        else:
            self.detail["errors_truncated"] = int(self.detail.get("errors_truncated", 0)) + 1

    def finish(self) -> ImportResult:
        """收尾：填 finished_at 并按错误/跳过推导状态。"""
        self.finished_at = datetime.now()
        if self.status == STATUS_FAILED:
            return self
        if self.dry_run:
            self.status = STATUS_DRY_RUN
        else:
            # 解析有错或跨资产跳过都算 partial：写进去的行可能不完整，必须让台账可见
            self.status = STATUS_PARTIAL if (self.errors or self.skipped) else STATUS_DONE
        return self

    @property
    def elapsed_seconds(self) -> float:
        end = self.finished_at or datetime.now()
        return (end - self.started_at).total_seconds()

    def as_dict(self) -> dict[str, Any]:
        """报告用 dict（不含逐行数据）。"""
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
    """多源汇总（设计 §6：`run() -> ImportReport`）。"""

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
        if statuses == {STATUS_FAILED}:
            return STATUS_FAILED
        return STATUS_PARTIAL

    @property
    def started_at(self) -> datetime | None:
        return min((item.started_at for item in self.results), default=None)

    @property
    def finished_at(self) -> datetime | None:
        ends = [item.finished_at for item in self.results if item.finished_at]
        return max(ends) if ends else None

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
# 行 -> DB 元组（顺序必须与对应 *_COLUMNS 一致）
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
        row.limit_up,
        row.limit_down,
        row.nav,
        row.acc_nav,
        row.discount_rate,
        row.total_assets,
        row.total_shares,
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


# ---------------------------------------------------------------------------
# COPY / INSERT 工具
# ---------------------------------------------------------------------------


def _stage_ddl(stage: str, columns: Sequence[str]) -> str:
    """拼 `CREATE TEMP TABLE ... ON COMMIT DROP`。

    `ON COMMIT DROP` 让暂存表随所在事务结束自动消失：每个 zip 一个事务，
    同一 zip 内的多个成员用 TRUNCATE 复用同一张表，连接池里不会留同名残表。
    """
    defs = ", ".join(f"{column} {_STAGE_TYPES.get(column, 'NUMERIC')}" for column in columns)
    return f"CREATE TEMP TABLE {stage} ({defs}) ON COMMIT DROP"


def _tsv_value(value: Any) -> str:
    r"""COPY text 格式编码：None -> \N，反斜杠/制表符/换行转义。"""
    if value is None:
        return "\\N"
    if isinstance(value, Decimal):
        item = format(value, "f")
    elif isinstance(value, datetime):
        item = value.isoformat(sep=" ")
    elif isinstance(value, date):
        item = value.isoformat()
    else:
        item = str(value)
    return item.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def _copy_rows(cursor: Any, stage: str, columns: Sequence[str], rows: Iterable[tuple[Any, ...]]) -> int:
    """把行 COPY 进暂存表（每 COPY_BATCH_ROWS 行 flush 一次），返回行数。"""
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
    touch_updated_at: bool = False,
) -> int:
    """暂存表 -> 目标表幂等写入，返回受影响行数（插入 + 更新）。

    必须先在暂存表内按冲突键去重：数据包是同一年份里多个成员各导一份，
    同一个 (code, trade_date) 可能在两个成员里各出现一次（如 SH/SZ 两侧都
    带了同一只），而 PostgreSQL 的 INSERT ... ON CONFLICT DO UPDATE 不允许
    同一条命令里两次命中同一行（CardinalityViolation: ON CONFLICT DO UPDATE
    command cannot affect row a second time）。用 DISTINCT ON 取最后进入暂存表
    的那条（ctid 大者），保证一年一次 upsert 仍然是一条命令。
    """
    assignments = ", ".join(f"{column} = EXCLUDED.{column}" for column in update_columns)
    if touch_updated_at:
        assignments = f"{assignments}, updated_at = now()"
    column_list = ", ".join(columns)
    key_list = ", ".join(conflict_columns)
    sql = (
        f"INSERT INTO {target} ({column_list}) "
        f"SELECT DISTINCT ON ({key_list}) {column_list} FROM {stage} {where} "
        f"ORDER BY {key_list}, ctid DESC "
        f"ON CONFLICT ({key_list}) DO UPDATE SET {assignments}"
    )
    cursor.execute(sql)
    return int(cursor.rowcount or 0)


def _unique_key_columns(cursor: Any) -> tuple[str, ...]:
    """探测 daily_bars 当前唯一键（兼容 036 落地前后的两种约束）。"""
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
    candidates = {tuple(row[0]) for row in cursor.fetchall() if row and row[0]}
    # 按集合比较：ON CONFLICT 的列顺序无关，只要与索引列一致即可。
    # 036 之后索引是 (asset_type, code, trade_date, adjust)，这里必须认得出来，
    # 否则会退化到 036 前的老键而报「没有匹配的唯一约束」。
    for preferred in (
        frozenset(CONFLICT_KEYS["daily_bars"]),
        frozenset({"code", "trade_date", "adjust"}),
        frozenset({"asset_type", "code", "trade_date"}),
    ):
        for candidate in candidates:
            if frozenset(candidate) == preferred:
                return candidate
    raise PackageError(
        "daily_bars 上没有可用的唯一索引（需要 (asset_type, code, trade_date, adjust)）；"
        "先确认迁移 036 已应用"
    )


def _drop_cross_asset_rows(
    cursor: Any,
    stage: str,
    *,
    asset_type: str,
    conflict_columns: Sequence[str],
    result: ImportResult,
) -> int:
    """清掉暂存表里与「别的 asset_type」同键的行（设计 §5 注：不静默覆盖）。

    只在冲突键不含 asset_type 时需要：否则 ON CONFLICT 会把 000905 这类重码的
    指数行覆盖成股票行。返回删除行数并累计到 `detail['cross_asset_conflicts']`。
    """
    if "asset_type" in conflict_columns:
        return 0
    cursor.execute(
        f"""
        DELETE FROM {stage} s
        USING daily_bars d
        WHERE d.code = s.code AND d.trade_date = s.trade_date AND d.adjust = s.adjust
          AND d.asset_type <> s.asset_type
        """
    )
    removed = int(cursor.rowcount or 0)
    if removed:
        result.detail["cross_asset_conflicts"] = int(
            result.detail.get("cross_asset_conflicts", 0)
        ) + removed
        logger.warning(f"跳过 {removed} 行跨资产同键数据（{asset_type} 不覆盖其它 asset_type 的行情）")
    return removed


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
    except Exception as exc:  # 037 未执行时降级为「不跳过」
        logger.warning(f"读取 import_run 失败，本次不做幂等跳过：{exc}")
        return set()
    return {str(row["source_path"]) for row in rows}


def _record_run(
    settings: AppSettings | None,
    *,
    kind: str,
    source_path: str,
    result: ImportResult,
) -> None:
    """写 import_run（UNIQUE(kind, source_path) 冲突即更新）。失败只告警，不影响数据。"""
    detail = {key: value for key, value in result.detail.items() if key != "samples"}
    if result.errors:
        detail["errors"] = result.errors[:20]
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
        "started_at": result.started_at,
        "finished_at": result.finished_at or datetime.now(),
        "rows_read": result.rows_read,
        "rows_written": result.rows_written,
        "status": result.status,
        "detail": json.dumps(detail, ensure_ascii=False, default=str),
    }
    try:
        with transaction(settings=settings) as conn:
            conn.execute(sql, params)
    except Exception as exc:
        logger.warning(f"写 import_run 失败（不影响数据）：{source_path} {exc}")


# ---------------------------------------------------------------------------
# 通用：预览、预算、并发合并
# ---------------------------------------------------------------------------


def _preview_row(row: Any) -> dict[str, Any]:
    """归一化行 -> 可打印 dict（Decimal 转字符串、date 转 ISO，去掉 src 噪音）。"""
    output: dict[str, Any] = {}
    for key, value in asdict(row).items():
        if key == "src":
            continue
        if isinstance(value, Decimal):
            output[key] = format(value, "f")
        elif isinstance(value, date):
            output[key] = value.isoformat()
        else:
            output[key] = value
    return output


def _member_name(table: CsvTable) -> str:
    """从 `CsvTable.name`（`zip名:成员名`）里取成员名。"""
    name = table.name or ""
    return name.split(":", 1)[1] if ":" in name else name


def _consume_budget(budget: dict[str, int | None], lock: Lock, rows: int, limit: int | None) -> bool:
    """扣减全局行预算；返回 True 表示已到 limit、应停止继续读。"""
    if limit is None:
        return False
    with lock:
        remaining = budget.get("remaining")
        if remaining is None:
            return False
        budget["remaining"] = max(0, remaining - rows)
        return budget["remaining"] <= 0


def _budget_exhausted(budget: dict[str, int | None], lock: Lock, limit: int | None) -> bool:
    """行预算是否已耗尽（limit 为 None 时永不耗尽）。"""
    if limit is None:
        return False
    with lock:
        remaining = budget.get("remaining")
        return remaining is not None and remaining <= 0


def _merge_results(
    result: ImportResult,
    paths: Sequence[Path],
    worker: Callable[[Path], ImportResult],
    *,
    jobs: int,
    label: str,
    done_sources: set[str] = frozenset(),
    should_stop: Callable[[], bool] | None = None,
) -> None:
    """串行/并发处理每个源，逐源打一行进度并合并结果。

    should_stop 用于 --limit：预算耗尽后不再提交后续源（已提交的跑完即止）。
    """
    items = [path for path in paths if path.name not in done_sources]
    if done_sources:
        skipped = [path.name for path in paths if path.name in done_sources]
        result.detail["skipped_sources"] = skipped
        logger.info(f"{label}：跳过 {len(skipped)} 个已完成源（force 可重跑）")
    total = len(items)
    if not total:
        return
    workers = max(1, min(jobs, total))

    def merge(index: int, path: Path, local: ImportResult, elapsed: float) -> None:
        result.rows_read += local.rows_read
        result.rows_written += local.rows_written
        result.skipped += local.skipped
        result.detail.update({k: v for k, v in local.detail.items() if k not in result.detail})
        for message in local.errors:
            result.add_error(message)
        if local.status == STATUS_FAILED:
            result.status = STATUS_FAILED
        logger.info(
            f"[{index}/{total}] {path.name} rows={local.rows_read} written={local.rows_written} {elapsed:.0f}s"
        )

    def run(index: int, path: Path) -> None:
        started = time.monotonic()
        try:
            local = worker(path)
        except (PackageError, OSError) as exc:
            logger.error(f"{label} {path.name} 失败：{exc}")
            result.add_error(f"{path.name}: {exc}")
            result.status = STATUS_FAILED
            return
        except Exception as exc:  # noqa: BLE001 - 单个源写库失败不能拖垮整轮
            # 数据库异常（唯一键冲突、超时、连接断开）以前会从 future.result()
            # 直接抛出去，把已经跑完的年份一起打断；这里按「该源失败」处理，
            # 其余源继续，import_run 里不写 done，下次重跑只会补这个源。
            logger.error(f"{label} {path.name} 写库失败：{type(exc).__name__}: {exc}")
            result.add_error(f"{path.name}: {type(exc).__name__}: {exc}")
            result.status = STATUS_FAILED
            return
        merge(index, path, local, time.monotonic() - started)

    if workers == 1:
        for index, path in enumerate(items, 1):
            if should_stop is not None and should_stop():
                logger.info(f"{label}：行预算已用尽（--limit），停止处理后续 {total - index + 1} 个源")
                result.detail["truncated_by_limit"] = True
                break
            run(index, path)
        return
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="import-pkg") as pool:
        futures: dict[Any, Path] = {}
        for index, path in enumerate(items, 1):
            if should_stop is not None and should_stop():
                logger.info(f"{label}：行预算已用尽（--limit），剩余源不再提交")
                result.detail["truncated_by_limit"] = True
                break
            futures[pool.submit(run, index, path)] = path
        for future in as_completed(futures):
            # run() 内部已捕获异常；这里等它结束只为提前释放引用
            future.result()


# ---------------------------------------------------------------------------
# 股票日 K
# ---------------------------------------------------------------------------


def _stock_member_rows(
    table: CsvTable,
    *,
    member: str,
    preview: list[dict[str, Any]],
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """一个成员 -> (日线元组, 估值元组)。解析失败抛 SchemaError（调用方整成员跳过）。"""
    daily: list[tuple[Any, ...]] = []
    valuation: list[tuple[Any, ...]] = []
    default_code = member_code(member)
    exchange = member_asset_raw(member)
    for row, _line_no, _cells in schema_stock.iter_rows(
        table, default_code=default_code, default_exchange=exchange
    ):
        daily.append(_daily_tuple_stock(row))
        valuation.append(_valuation_tuple_stock(row))
        if len(preview) < PREVIEW_ROWS:
            preview.append(_preview_row(row))
    return daily, valuation


def _stock_worker_factory(settings, *, dry_run, budget, budget_lock, limit, preview):
    """构造「处理一个年份 zip」的 worker（闭包持有共享预算/预览）。"""

    def worker(path: Path) -> ImportResult:
        local = ImportResult(kind=KIND_STOCK_DAILY, dry_run=dry_run)
        if dry_run:
            _dry_run_stock_zip(path, local, budget=budget, budget_lock=budget_lock, limit=limit, preview=preview)
        else:
            _write_stock_zip(settings, path, local, budget=budget, budget_lock=budget_lock, limit=limit)
            local.finish()
            _record_run(settings, kind=KIND_STOCK_DAILY, source_path=path.name, result=local)
        local.finish()
        return local

    return worker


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
    if _budget_exhausted(budget, budget_lock, limit):
        return
    result.detail["members"] = 0
    for table in iter_zip_tables(path):
        member = _member_name(table)
        try:
            daily, _valuation = _stock_member_rows(table, member=member, preview=preview)
        except SchemaError as exc:
            result.add_error(f"{path.name}:{member}: {exc}")
            continue
        result.detail["members"] = int(result.detail.get("members", 0)) + 1
        result.rows_read += len(daily)
        if _consume_budget(budget, budget_lock, len(daily), limit):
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
    """写库：单个 zip 一个事务，数据库异常整包回滚（设计 §6）。"""
    if _budget_exhausted(budget, budget_lock, limit):
        return
    daily_stage = "stg_daily_bars"
    valuation_stage = "stg_daily_valuation"
    with writer(settings=settings) as raw:
        with raw.cursor() as cursor:
            conflict_columns = _unique_key_columns(cursor)
            result.detail["conflict_columns"] = ",".join(conflict_columns)
            cursor.execute(_stage_ddl(daily_stage, DAILY_COLUMNS))
            cursor.execute(_stage_ddl(valuation_stage, VALUATION_COLUMNS))
            # 整年只写一次：逐成员 INSERT 会让每条语句都重新探测 1,900 万行索引，
            # 实测 2000.zip（131k 行 / 873 成员）要 90s。改成「整包 COPY 进暂存表 + 一条
            # INSERT ... SELECT ... ON CONFLICT」后同样的数据是秒级。
            cursor.execute("SET LOCAL synchronous_commit = off")
            for table in iter_zip_tables(path):
                member = _member_name(table)
                try:
                    daily, valuation = _stock_member_rows(table, member=member, preview=[])
                except SchemaError as exc:
                    result.add_error(f"{path.name}:{member}: {exc}")
                    continue
                _copy_rows(cursor, daily_stage, DAILY_COLUMNS, daily)
                _copy_rows(cursor, valuation_stage, VALUATION_COLUMNS, valuation)
                result.rows_read += len(daily)
                if _consume_budget(budget, budget_lock, len(daily), limit):
                    break
            result.skipped += _drop_cross_asset_rows(
                cursor,
                daily_stage,
                asset_type=schema_stock.ASSET_TYPE,
                conflict_columns=conflict_columns,
                result=result,
            )
            result.rows_written += _insert_from_stage(
                cursor,
                daily_stage,
                "daily_bars",
                DAILY_COLUMNS,
                conflict_columns,
                DAILY_UPDATE_COLUMNS,
                touch_updated_at=True,
            )
            _insert_from_stage(
                cursor,
                valuation_stage,
                "daily_valuation",
                VALUATION_COLUMNS,
                ("code", "asset_type", "trade_date"),
                VALUATION_UPDATE_COLUMNS,
                where=VALUATION_WHERE,
            )


def load_stock_daily(
    settings: AppSettings | None,
    root: Path,
    years: list[int] | None = None,
    dry_run: bool = True,
    limit: int | None = None,
    force: bool = False,
    jobs: int = 1,
) -> ImportResult:
    """导入股票日 K（`全A日K` 下按年切分的 zip）。

    Args:
        settings: 应用配置（None 走默认配置）。
        root: 数据包根目录（内含 `全A日K/`）。
        years: 只导入这些年份；None 表示全部。
        dry_run: True 只解析不写库（仍真读真解析，用 limit 控条数）。
        limit: 最多解析/写入多少行；None 不限。
        force: True 忽略 import_run 已完成记录。
        jobs: 并发处理多少个年 zip；写库时每线程独立连接。

    Returns:
        `ImportResult`；dry_run 时 detail['samples'] 带前三行归一化结果。
    """
    result = ImportResult(kind=KIND_STOCK_DAILY, dry_run=dry_run)
    zips = year_zip_paths(Path(root), years)
    done_sources: set[str] = set() if (dry_run or force) else _finished_sources(settings, KIND_STOCK_DAILY)
    budget: dict[str, int | None] = {"remaining": limit}
    budget_lock = Lock()
    preview: list[dict[str, Any]] = []
    worker = _stock_worker_factory(
        settings, dry_run=dry_run, budget=budget, budget_lock=budget_lock, limit=limit, preview=preview
    )
    _merge_results(
        result,
        [path for _year, path in zips],
        worker,
        jobs=jobs,
        label="股票日 K",
        done_sources=done_sources,
        should_stop=lambda: _budget_exhausted(budget, budget_lock, limit),
    )
    result.detail["samples"] = preview[:PREVIEW_ROWS]
    result.finish()
    if dry_run:
        logger.info(f"dry_run 完成：{len(zips)} 个 zip，共解析 {result.rows_read} 行，未写库")
    return result


# ---------------------------------------------------------------------------
# ETF 日线
# ---------------------------------------------------------------------------


def _etf_daily_dirs(root: Path) -> list[Path]:
    """ETF 日线目录：`ETF日线/` 下的两个年份区间子目录（可扩展）。"""
    base = find_subdir(Path(root), "ETF日线")
    dirs = sorted(path for path in base.iterdir() if path.is_dir())
    return dirs or [base]


def _etf_member_rows(table: CsvTable, *, preview: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    """一个 ETF csv -> 暂存行元组（列顺序 = ETF_STAGE_COLUMNS）。"""
    rows: list[tuple[Any, ...]] = []
    code = member_code(table.name or "")
    for row, _line_no, _cells in schema_etf.iter_rows(table, default_code=code):
        rows.append(_daily_tuple_etf(row))
        if len(preview) < PREVIEW_ROWS:
            preview.append(_preview_row(row))
    return rows


def load_etf_daily(
    settings: AppSettings | None,
    root: Path,
    dry_run: bool = True,
    limit: int | None = None,
    force: bool = False,
    jobs: int = 1,
) -> ImportResult:
    """导入 ETF 日线（`ETF日线/ETF_Daily_2005_2025/*.csv` + `ETF_Daily_2026/*.csv`）。"""
    result = ImportResult(kind=KIND_ETF_DAILY, dry_run=dry_run)
    directories = _etf_daily_dirs(Path(root))
    files = [path for directory in directories for path in sorted(directory.glob("*.csv"))]
    if not files:
        raise PackageError(f"ETF 日线目录下没有 csv：{[str(item) for item in directories]}")
    done_sources: set[str] = set() if (dry_run or force) else _finished_sources(settings, KIND_ETF_DAILY)
    budget: dict[str, int | None] = {"remaining": limit}
    budget_lock = Lock()
    preview: list[dict[str, Any]] = []

    def worker(path: Path) -> ImportResult:
        local = ImportResult(kind=KIND_ETF_DAILY, dry_run=dry_run)
        if dry_run:
            _dry_run_etf_file(path, local, budget=budget, budget_lock=budget_lock, limit=limit, preview=preview)
        else:
            _write_etf_file(settings, path, local, budget=budget, budget_lock=budget_lock, limit=limit)
            local.finish()
            _record_run(settings, kind=KIND_ETF_DAILY, source_path=path.name, result=local)
        local.finish()
        return local

    _merge_results(
        result,
        files,
        worker,
        jobs=jobs,
        label="ETF 日线",
        done_sources=done_sources,
        should_stop=lambda: _budget_exhausted(budget, budget_lock, limit),
    )
    result.detail["dirs"] = [str(item) for item in directories]
    result.detail["samples"] = preview[:PREVIEW_ROWS]
    result.finish()
    if dry_run:
        logger.info(f"dry_run 完成：{len(files)} 个 ETF csv，共解析 {result.rows_read} 行，未写库")
    return result


def _dry_run_etf_file(
    path: Path,
    result: ImportResult,
    *,
    budget: dict[str, int | None],
    budget_lock: Lock,
    limit: int | None,
    preview: list[dict[str, Any]],
) -> None:
    """ETF dry_run：逐文件解析计数。"""
    if _budget_exhausted(budget, budget_lock, limit):
        return
    for table in iter_dir_tables(path.parent, pattern=path.name):
        try:
            rows = _etf_member_rows(table, preview=preview)
        except SchemaError as exc:
            result.add_error(f"{path.name}: {exc}")
            continue
        result.rows_read += len(rows)
        if _consume_budget(budget, budget_lock, len(rows), limit):
            return


def _write_etf_file(
    settings: AppSettings | None,
    path: Path,
    result: ImportResult,
    *,
    budget: dict[str, int | None],
    budget_lock: Lock,
    limit: int | None,
) -> None:
    """ETF 写库：单文件一个事务，同时写 daily_bars 与 etf_daily_ext。"""
    if _budget_exhausted(budget, budget_lock, limit):
        return
    stage = "stg_etf_daily"
    with writer(settings=settings) as raw:
        with raw.cursor() as cursor:
            conflict_columns = _unique_key_columns(cursor)
            result.detail["conflict_columns"] = ",".join(conflict_columns)
            cursor.execute(_stage_ddl(stage, ETF_STAGE_COLUMNS))
            for table in iter_dir_tables(path.parent, pattern=path.name):
                try:
                    rows = _etf_member_rows(table, preview=[])
                except SchemaError as exc:
                    result.add_error(f"{path.name}: {exc}")
                    continue
                if not rows:
                    continue
                cursor.execute(f"TRUNCATE {stage}")
                _copy_rows(cursor, stage, ETF_STAGE_COLUMNS, rows)
                result.skipped += _drop_cross_asset_rows(
                    cursor,
                    stage,
                    asset_type=schema_etf.ASSET_TYPE,
                    conflict_columns=conflict_columns,
                    result=result,
                )
                result.rows_read += len(rows)
                result.rows_written += _insert_from_stage(
                    cursor,
                    stage,
                    "daily_bars",
                    DAILY_COLUMNS,
                    conflict_columns,
                    DAILY_UPDATE_COLUMNS,
                    touch_updated_at=True,
                )
                _insert_from_stage(
                    cursor,
                    stage,
                    "etf_daily_ext",
                    ETF_EXT_COLUMNS,
                    ("code", "trade_date"),
                    ETF_EXT_UPDATE_COLUMNS,
                )
                if _consume_budget(budget, budget_lock, len(rows), limit):
                    break


# ---------------------------------------------------------------------------
# 复权因子
# ---------------------------------------------------------------------------


def _factor_zip(root: Path, kind: str) -> Path:
    """定位后复权因子 zip（股票 `复权因子/`，ETF `基金_复权因子/`）。"""
    directory = find_subdir(Path(root), "复权因子" if kind == KIND_STOCK_FACTOR else "基金_复权因子")
    return schema_factor.find_factor_zip(directory)


def _factor_asset(kind: str) -> tuple[str, str]:
    """(asset_type, src) 映射。"""
    if kind == KIND_STOCK_FACTOR:
        return schema_stock.ASSET_TYPE, schema_factor.SRC_STOCK
    return schema_etf.ASSET_TYPE, schema_factor.SRC_ETF


def _factor_member_rows(
    table: CsvTable,
    *,
    kind: str,
    source_name: str,
    preview: list[dict[str, Any]],
    member: str,
) -> list[tuple[Any, ...]]:
    """一个因子成员 -> 行元组。

    整份文件是前复权 → ForwardAdjustRejected（文件级，调用方直接放弃整包）；
    单个成员里有非正因子 → SchemaError（成员级，记进 errors 后跳过该成员）。
    """
    asset_type, src = _factor_asset(kind)
    date_kind = "etf" if kind == KIND_ETF_FACTOR else "stock"
    rows: list[tuple[Any, ...]] = []
    default_code = member_code(member)
    for row, _line_no, _cells in schema_factor.iter_rows(
        table,
        asset_type=asset_type,
        src=src,
        kind=date_kind,
        default_code=default_code,
    ):
        rows.append(_factor_tuple(row))
        if len(preview) < PREVIEW_ROWS:
            preview.append(_preview_row(row))
    if not rows:
        raise SchemaError(f"{source_name}:{member}: 因子文件没有数据行")
    first = Decimal(str(rows[0][3]))
    mode = detect_mode(source_name, first_factor=first)
    schema_factor.assert_backward(mode, f"{source_name}:{member}")
    return rows


def _load_factor(
    settings: AppSettings | None,
    root: Path,
    *,
    kind: str,
    dry_run: bool,
    limit: int | None,
    force: bool,
) -> ImportResult:
    """复权因子导入（股票/ETF 共用）。"""
    result = ImportResult(kind=kind, dry_run=dry_run)
    zip_path = _factor_zip(Path(root), kind)
    asset_type, _src = _factor_asset(kind)
    done_sources: set[str] = set() if (dry_run or force) else _finished_sources(settings, kind)
    if zip_path.name in done_sources:
        result.detail["skipped_sources"] = [zip_path.name]
        return result.finish()

    preview: list[dict[str, Any]] = []
    members = 0
    if dry_run:
        for table in iter_zip_tables(zip_path):
            member = _member_name(table)
            try:
                rows = _factor_member_rows(
                    table, kind=kind, source_name=zip_path.name, preview=preview, member=member
                )
            except ForwardAdjustRejected:
                raise
            except SchemaError as exc:
                result.add_error(f"{zip_path.name}:{member}: {exc}")
                continue
            members += 1
            result.rows_read += len(rows)
            if limit is not None and result.rows_read >= limit:
                break
        result.detail["samples"] = preview[:PREVIEW_ROWS]
        result.detail["members"] = members
        result.finish()
        logger.info(f"dry_run 完成：{zip_path.name} {members} 个成员，共解析 {result.rows_read} 行，未写库")
        return result

    stage = "stg_adj_factor"
    with writer(settings=settings) as raw:
        with raw.cursor() as cursor:
            cursor.execute(_stage_ddl(stage, FACTOR_COLUMNS))
            cursor.execute("SET LOCAL synchronous_commit = off")
            for table in iter_zip_tables(zip_path):
                member = _member_name(table)
                try:
                    rows = _factor_member_rows(
                        table, kind=kind, source_name=zip_path.name, preview=[], member=member
                    )
                except ForwardAdjustRejected:
                    raise
                except SchemaError as exc:
                    result.add_error(f"{zip_path.name}:{member}: {exc}")
                    continue
                members += 1
                _copy_rows(cursor, stage, FACTOR_COLUMNS, rows)
                result.rows_read += len(rows)
                if limit is not None and result.rows_read >= limit:
                    break
            result.rows_written += _insert_from_stage(
                cursor,
                stage,
                "adj_factor",
                FACTOR_COLUMNS,
                ("code", "asset_type", "trade_date"),
                ("hfq_factor", "src"),
                touch_updated_at=True,
            )
    result.detail["members"] = members
    result.status = STATUS_DONE
    result.finish()
    _record_run(settings, kind=kind, source_path=zip_path.name, result=result)
    logger.info(f"{zip_path.name} 完成：{members} 个成员 rows={result.rows_read} written={result.rows_written}")
    return result


def load_stock_factor(
    settings: AppSettings | None,
    root: Path,
    dry_run: bool = True,
    limit: int | None = None,
    force: bool = False,
    jobs: int = 1,
) -> ImportResult:
    """导入股票后复权累计因子（`复权因子/后复权.zip`）。前复权文件直接拒绝。"""
    del jobs  # 单个 zip 内多成员顺序写，jobs 暂不并行（避免多连接争抢同一暂存表命名空间）
    return _load_factor(settings, root, kind=KIND_STOCK_FACTOR, dry_run=dry_run, limit=limit, force=force)


def load_etf_factor(
    settings: AppSettings | None,
    root: Path,
    dry_run: bool = True,
    limit: int | None = None,
    force: bool = False,
    jobs: int = 1,
) -> ImportResult:
    """导入 ETF 后复权累计因子（`基金_复权因子/...后复权.zip`）。"""
    del jobs
    return _load_factor(settings, root, kind=KIND_ETF_FACTOR, dry_run=dry_run, limit=limit, force=force)


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------


def run(
    kind: str,
    root: Path,
    *,
    years: list[int] | None = None,
    dry_run: bool = True,
    limit: int | None = None,
    force: bool = False,
    jobs: int = 1,
    settings: AppSettings | None = None,
) -> ImportReport:
    """按 kind 导入（设计 §6 的 `run()` 统一入口，CLI 用）。

    Raises:
        ValueError: kind 未知。
    """
    if kind not in KINDS:
        raise ValueError(f"未知导入种类 {kind!r}，可选：{', '.join(KINDS)}")
    if kind == KIND_STOCK_DAILY:
        result = load_stock_daily(
            settings, root, years=years, dry_run=dry_run, limit=limit, force=force, jobs=jobs
        )
    elif kind == KIND_ETF_DAILY:
        result = load_etf_daily(settings, root, dry_run=dry_run, limit=limit, force=force, jobs=jobs)
    elif kind == KIND_STOCK_FACTOR:
        result = load_stock_factor(settings, root, dry_run=dry_run, limit=limit, force=force, jobs=jobs)
    else:
        result = load_etf_factor(settings, root, dry_run=dry_run, limit=limit, force=force, jobs=jobs)
    return ImportReport(kind=kind, results=[result])
