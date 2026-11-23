"""数据包导入器：把离线行情数据包（全A日K / 复权因子 / ETF 日线）导入 PostgreSQL。

职责分层（设计 §6）：

- `reader`       ：zip/csv 枚举与流式解码，产出 `(path, CsvTable)`；
- `schema_*`     ：各数据包的表头映射、日期解析、单位换算；
- `loader`       ：COPY 进临时表再 INSERT ... ON CONFLICT，事务按源文件隔离；
- `verify`       ：入库后的十条校验（设计 §7）。

复权口径（设计 §4，写死）：canonical 只存「不复权价 + 后复权累计因子」；前复权因子
一律拒绝（`ForwardAdjustRejected`），前复权价由查询侧现算。

CLI 接线方式（app/cli.py 只需调用，不要改本模块签名）：

    from app.data.import_pkg import load_stock_daily, verify_stock_daily

    result = load_stock_daily(settings, root, years=[2020], dry_run=True, limit=1000)
    for check in verify_stock_daily(settings):
        print(check.format())
"""

from __future__ import annotations

from app.data.import_pkg.loader import (
    KIND_ETF_DAILY,
    KIND_ETF_FACTOR,
    KIND_STOCK_DAILY,
    KIND_STOCK_FACTOR,
    KINDS,
    ImportReport,
    ImportResult,
    load_etf_daily,
    load_etf_factor,
    load_stock_daily,
    load_stock_factor,
    run,
)
from app.data.import_pkg.reader import (
    ForwardAdjustRejected,
    PackageError,
    ReaderError,
    SchemaError,
)
from app.data.import_pkg.schema_etf import EtfDailyRow
from app.data.import_pkg.schema_factor import FactorRow
from app.data.import_pkg.schema_stock import StockDailyRow
from app.data.import_pkg.verify import (
    CheckResult,
    verify_all,
    verify_etf_daily,
    verify_stock_daily,
)

__all__ = [
    # 导入入口（CLI 用）
    "load_stock_daily",
    "load_etf_daily",
    "load_stock_factor",
    "load_etf_factor",
    "run",
    # 结果与校验
    "ImportResult",
    "ImportReport",
    "CheckResult",
    "verify_stock_daily",
    "verify_etf_daily",
    "verify_all",
    # 常量与异常
    "KIND_STOCK_DAILY",
    "KIND_ETF_DAILY",
    "KIND_STOCK_FACTOR",
    "KIND_ETF_FACTOR",
    "KINDS",
    "PackageError",
    "ReaderError",
    "SchemaError",
    "ForwardAdjustRejected",
    "StockDailyRow",
    "EtfDailyRow",
    "FactorRow",
]
