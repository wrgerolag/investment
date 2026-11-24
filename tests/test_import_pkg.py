"""导入器纯单测（不连库）：单位换算、表头契约、复权模式判定。

设计依据：docs/design/data-package-import.md §2 字段契约、§4 复权口径、§7 校验。
这些用例只碰 CsvTable 与 schema_* 的纯函数，不读数据包、不连数据库，可在 CI 里跑。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import StringIO

import pytest

from app.data.import_pkg import reader, schema_etf, schema_factor, schema_stock
from app.data.import_pkg.reader import ForwardAdjustRejected, SchemaError

# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _table(header: tuple[str, ...] | list[str], rows: list[dict[str, str]], name: str = "sample.csv"):
    """按表头顺序拼 csv 文本 -> CsvTable（模拟厂商文件的真实读法）。"""
    lines = [",".join(header)]
    for row in rows:
        lines.append(",".join(str(row.get(column, "")) for column in header))
    return reader.read_csv_table(StringIO("\n".join(lines) + "\n"), name=name)


def _stock_row(**overrides: str) -> dict[str, str]:
    row = {
        "code": "000001.SZ",
        "datetime": "2020-01-02",
        "open": "16.65",
        "high": "16.90",
        "low": "16.42",
        "close": "16.87",
        "pre_close": "16.45",
        "change": "0.42",
        "pct_chg": "2.5532",
        "volume": "1530231.87",
        "amount": "2571196.482",
        "turnover": "0.7885",
        "turnover_free": "0.9001",
        "volume_ratio": "0.85",
        "pe": "13.1911",
        "pe_ttm": "12.5",
        "pb": "1.2",
        "ps": "3.1",
        "ps_ttm": "3.0",
        "dv_yield": "2.2",
        "dv_ttm": "2.1",
        "total_share": "194059181",
        "float_share": "194059181",
        "free_share": "150000000",
        "total_mv": "327377840",
        "circ_mv": "300000000",
    }
    row.update(overrides)
    return row


def _etf_row(**overrides: str) -> dict[str, str]:
    row = {
        "datetime": "2012-05-28",
        "code": "510300.SH",
        "name": "沪深300ETF",
        "open": "2.611",
        "close": "2.604",
        "high": "2.640",
        "low": "2.590",
        "volume": "12775187.69",
        "amount": "3285755.32",
        "pct_chg": "-0.16",
        "amplitude": "1.92",
        "pre_close": "2.608",
        "limit_up": "2.869",
        "limit_down": "2.347",
        "nav": "2.6001",
        "acc_nav": "2.6001",
        "discount_rate": "0.15",
        "total_assets": "123456789.0",
        "total_shares": "4765432100.0",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# 股票日线
# ---------------------------------------------------------------------------


def test_stock_row_units_and_markers():
    table = _table(schema_stock.STOCK_HEADER, [_stock_row()])
    rows = [(row, line) for row, line, _cells in schema_stock.iter_rows(table)]

    assert len(rows) == 1
    row, line = rows[0]
    assert line == 2
    assert row.code == "000001"
    assert row.asset_type == schema_stock.ASSET_TYPE == "stock"
    # 入库口径：只存不复权价（设计 §4）
    assert row.adjust == "none"
    assert row.src == "pkg:stock-daily"
    assert row.trade_date == date(2020, 1, 2)
    assert row.pre_close == Decimal("16.45")
    # 手 -> 股，千元 -> 元
    assert row.volume == Decimal("153023187.00")
    assert row.amount == Decimal("2571196482.000")
    # 万股 -> 股，万元 -> 元
    assert row.total_share == Decimal("1940591810000")
    assert row.total_mv == Decimal("3273778400000")
    assert row.pct_chg == Decimal("2.5532")


def test_stock_header_contract_is_strict():
    header = tuple(column for column in schema_stock.STOCK_HEADER if column != "pre_close")
    table = _table(header, [{"code": "000001.SZ"}])

    with pytest.raises(SchemaError, match="pre_close"):
        list(schema_stock.iter_rows(table))


def test_stock_row_rejects_bad_code_and_date():
    bad_code = _table(schema_stock.STOCK_HEADER, [_stock_row(code="abc")])
    with pytest.raises(SchemaError):
        list(schema_stock.iter_rows(bad_code))

    bad_date = _table(schema_stock.STOCK_HEADER, [_stock_row(datetime="2020/01/02")])
    with pytest.raises(SchemaError):
        list(schema_stock.iter_rows(bad_date))


def test_stock_blank_rows_are_skipped():
    table = _table(schema_stock.STOCK_HEADER, [_stock_row(), {}, _stock_row(datetime="2020-01-03")])
    rows = list(schema_stock.iter_rows(table))

    assert [row.trade_date for row, _line, _cells in rows] == [date(2020, 1, 2), date(2020, 1, 3)]


# ---------------------------------------------------------------------------
# ETF 日线
# ---------------------------------------------------------------------------


def test_etf_row_units_and_ext_fields():
    table = _table(schema_etf.ETF_HEADER, [_etf_row()])
    rows = list(schema_etf.iter_rows(table))

    assert len(rows) == 1
    row, _line, _cells = rows[0]
    assert row.code == "510300"
    assert row.asset_type == "etf"
    assert row.adjust == "none"
    assert row.src == "pkg:etf-daily"
    assert row.trade_date == date(2012, 5, 28)
    assert row.pre_close == Decimal("2.608")
    assert row.volume == Decimal("1277518769.00")
    assert row.amount == Decimal("3285755320.000")
    # etf_daily_ext 的净值/涨跌停/规模
    assert row.limit_up == Decimal("2.869")
    assert row.limit_down == Decimal("2.347")
    assert row.nav == Decimal("2.6001")
    assert row.total_shares == Decimal("4765432100.0")
    assert row.name == "沪深300ETF"


def test_etf_unit_ratio_guard():
    rows = [row for row, _line, _cells in schema_etf.iter_rows(_table(schema_etf.ETF_HEADER, [_etf_row()]))]
    schema_etf.assert_unit_ratio(rows)

    broken = _table(schema_etf.ETF_HEADER, [_etf_row(amount="328575.532")])
    broken_rows = [row for row, _line, _cells in schema_etf.iter_rows(broken)]
    with pytest.raises(SchemaError, match="单位自洽"):
        schema_etf.assert_unit_ratio(broken_rows)


def test_etf_date_order_guard():
    rows = [
        row
        for row, _line, _cells in schema_etf.iter_rows(
            _table(schema_etf.ETF_HEADER, [_etf_row(datetime="2012-05-29"), _etf_row(datetime="2012-05-28")])
        )
    ]
    with pytest.raises(SchemaError, match="递增"):
        schema_etf.verify_date_order(rows)


# ---------------------------------------------------------------------------
# 复权因子
# ---------------------------------------------------------------------------


def test_factor_mode_detection_refuses_forward_adjust():
    assert schema_factor.detect_mode("后复权.zip", first_factor=Decimal("1.0")) == schema_factor.MODE_HFQ
    assert schema_factor.detect_mode("前复权.zip") == schema_factor.MODE_QFQ
    assert schema_factor.detect_mode("x.zip", first_factor=Decimal("-0.0679")) == schema_factor.MODE_QFQ
    with pytest.raises(SchemaError):
        schema_factor.detect_mode("x.zip", first_factor=Decimal("0.77"))

    schema_factor.assert_backward(schema_factor.MODE_HFQ, "后复权.zip")
    with pytest.raises(ForwardAdjustRejected):
        schema_factor.assert_backward(schema_factor.MODE_QFQ, "前复权.zip")


def test_factor_row_parsing_stock_and_etf_dates():
    stock_table = _table(
        ("股票代码", "交易日期", "复权因子"),
        [{"股票代码": "000001.SZ", "交易日期": "1991-04-03", "复权因子": "1.0"}],
    )
    stock_rows = list(
        schema_factor.iter_rows(
            stock_table, asset_type="stock", src=schema_factor.SRC_STOCK, kind="stock"
        )
    )
    assert stock_rows[0][0].trade_date == date(1991, 4, 3)
    assert stock_rows[0][0].hfq_factor == Decimal("1.0")
    assert stock_rows[0][0].src == "pkg:stock-factor"

    etf_table = _table(
        ("基金代码", "交易日期", "复权因子"),
        [{"基金代码": "510300.SH", "交易日期": "20120528", "复权因子": "1.0"}],
    )
    etf_rows = list(schema_factor.iter_rows(etf_table, asset_type="etf", src=schema_factor.SRC_ETF, kind="etf"))
    assert etf_rows[0][0].trade_date == date(2012, 5, 28)
    assert etf_rows[0][0].code == "510300"


def test_factor_rejects_non_positive_value_and_missing_code_column():
    bad = _table(
        ("股票代码", "交易日期", "复权因子"),
        [{"股票代码": "000001.SZ", "交易日期": "1991-04-03", "复权因子": "-0.0679"}],
    )
    # 2026-11-24 改口径：非正因子是「该成员的数据缺陷」，抛成员级 SchemaError
    # 让 loader 跳过这个成员；ForwardAdjustRejected 只留给「整份文件是前复权」。
    with pytest.raises(SchemaError) as excinfo:
        list(schema_factor.iter_rows(bad, asset_type="stock", src="pkg:stock-factor", kind="stock"))
    assert not isinstance(excinfo.value, ForwardAdjustRejected)

    missing = _table(("交易日期", "复权因子"), [{"交易日期": "1991-04-03", "复权因子": "1.0"}])
    with pytest.raises(SchemaError, match="代码列"):
        list(schema_factor.iter_rows(missing, asset_type="stock", src="pkg:stock-factor", kind="stock"))


# ---------------------------------------------------------------------------
# reader：成员名 -> 代码，日期格式
# ---------------------------------------------------------------------------


def test_reader_member_and_exchange_helpers():
    assert reader.member_code("2020/600866.SH.csv") == "600866"
    assert reader.member_code("sh600099.csv") == "600099"
    assert reader.member_asset_raw("2020/600866.SH.csv") == "600866.SH"
    assert reader.exchange_of("600866.SH") == "SH"
    assert reader.exchange_of("sh600099") == "SH"
    assert reader.exchange_of("000001") is None
    # __MACOSX 与隐藏文件必须跳过（数据包里真实存在）
    assert reader.is_ignored_member("__MACOSX/._000001.SZ.csv")
    assert reader.is_ignored_member("2020/._000001.SZ.csv")
    assert not reader.is_ignored_member("2020/000001.SZ.csv")


# ---------------------------------------------------------------------------
# 结果状态推导：dry_run / done / partial（2026-11-23 实测踩坑后加的回归）
# ---------------------------------------------------------------------------


def test_import_result_status_dry_run():
    from app.data.import_pkg.loader import STATUS_DRY_RUN, ImportResult

    result = ImportResult(kind="stock-daily", dry_run=True)
    result.finish()
    assert result.status == STATUS_DRY_RUN


def test_import_result_status_done_for_write():
    from app.data.import_pkg.loader import STATUS_DONE, ImportResult

    result = ImportResult(kind="stock-daily", dry_run=False)
    result.rows_written = 2186
    result.finish()
    assert result.status == STATUS_DONE


def test_import_result_status_partial_on_errors_or_skips():
    from app.data.import_pkg.loader import STATUS_PARTIAL, ImportResult

    errored = ImportResult(kind="stock-daily", dry_run=False)
    errored.add_error("2020.zip:000001.SZ.csv: 坏行")
    errored.finish()
    assert errored.status == STATUS_PARTIAL

    skipped = ImportResult(kind="stock-daily", dry_run=False)
    skipped.skipped = 3
    skipped.finish()
    assert skipped.status == STATUS_PARTIAL

# ---------------------------------------------------------------------------
# 暂存表去重：同一年的多个成员可能带来重复 (code, trade_date)
# （2026-11-23 全量导入末尾 CardinalityViolation 的回归）
# ---------------------------------------------------------------------------


class _RecordingCursor:
    def __init__(self) -> None:
        self.sql = ""

    def execute(self, sql: str) -> None:
        self.sql = sql

    @property
    def rowcount(self) -> int:
        return 7


def test_insert_from_stage_dedupes_before_upsert():
    from app.data.import_pkg.loader import _insert_from_stage

    cursor = _RecordingCursor()
    written = _insert_from_stage(
        cursor,
        "stg_daily_bars",
        "daily_bars",
        ["code", "trade_date", "close"],
        ["code", "trade_date"],
        ["close"],
    )

    assert written == 7
    assert "DISTINCT ON (code, trade_date)" in cursor.sql, "必须先去重再 upsert"
    assert "ORDER BY code, trade_date, ctid DESC" in cursor.sql, "重复行要取最后进暂存表的那条"
    assert "ON CONFLICT (code, trade_date) DO UPDATE SET close = EXCLUDED.close" in cursor.sql


# ---------------------------------------------------------------------------
# 后复权文件里的个别负因子：只跳成员，不整包拒绝
# （2026-11-24 实测：厂商后复权 zip 里 000004.SZ 从 2026-06-23 起因子变负）
# ---------------------------------------------------------------------------


def test_negative_hfq_factor_is_member_level_schema_error():
    from app.data.import_pkg import schema_factor

    header = ["股票代码", "交易日期", "复权因子"]
    with pytest.raises(SchemaError) as excinfo:
        schema_factor.normalize_row(
            ["000004.SZ", "2026-06-23", "-11.612903225806452"],
            header,
            asset_type="stock",
            src=schema_factor.SRC_STOCK,
            kind="stock",
        )
    assert not isinstance(excinfo.value, ForwardAdjustRejected), (
        "负因子是成员级数据缺陷，抛 ForwardAdjustRejected 会让整包回滚"
    )


def test_reader_date_formats():
    assert reader.parse_date_iso("2020-01-02") == date(2020, 1, 2)
    assert reader.parse_date_compact("20260918") == date(2026, 9, 18)
    with pytest.raises(SchemaError):
        reader.parse_date_iso("20200102")
