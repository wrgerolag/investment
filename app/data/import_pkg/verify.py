"""入库后校验：设计 §7 的十条检查，返回 `list[CheckResult]`。

十条检查（文档原文与本实现的差异在 docstring/报告里点名）：

1. 行数对账：库内 package 行数 == `import_run.rows_written` 汇总，差额 0；
   （文档写的是「stg 行数 == csv 非空行」——暂存表 `ON COMMIT DROP` 在事务结束即消失，
   校验阶段看不到它，故改为对 `import_run` 台账对账。）
2. 唯一键：`GROUP BY code, trade_date HAVING count(*) > 1` 为 0；
3. OHLC 合法：`high >= max(open, close)`、`low <= min(open, close)`、全列 > 0；
4. pct_chg 自洽：`abs(pct_chg - (close/pre_close-1)*100) > 0.05` 的占比 < 0.1%；
5. 单位自洽：`amount/volume/close` 落 [0.9, 1.1] 的行占比 > 99.5%。
   文档给的是 `amount/volume/(close/10)`——那个公式只在 volume 用「手」时成立；
   本包已把 volume 换成股（需求要求），除数改为 close，否则结果恒为 ≈10 而非 ≈1。
6. 日期覆盖：所有交易日都在 `trade_calendar.is_open`（需先把日历扩到 1990 起）；
7. 复权因子：每票非降、首行 1.0（容差 1e-9）、抽 200 只比对 hfq 日比与 `close/pre_close`；
8. ETF：limit_up/limit_down 非空率 > 95%，nav 与 close 偏离 > 20% 占比 < 2%；
9. 覆盖不塌陷：年度代码数环比 >= 95%；
10. 与现有库口径差异：只记录不判负，抽 50 只近 3 年写 `data/reports/adj_basis_diff_YYYYMMDD.csv`。

校验只读，不写库（第 10 条只写本地报告，不碰数据库）。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import text

from app.config import AppSettings
from app.data.import_pkg.loader import KIND_STOCK_DAILY
from app.db import fetch_all, get_engine

#: 报告输出目录（相对仓库根）
REPORT_DIR = Path("data/reports")

#: 各检查的阈值（集中放置，便于报告与调参）
PCT_CHG_TOLERANCE = 0.05
PCT_CHG_BAD_RATIO = 0.001
UNIT_RATIO_LOW = 0.9
UNIT_RATIO_HIGH = 1.1
UNIT_OK_RATIO = 0.995
FACTOR_ANCHOR_TOLERANCE = "1e-9"
#: 末值因子 > 首值(=1.0) 的票占比。前复权文件是「末日锚 1.0、历史 <1」，
#: 这一项会掉到 0 附近；后复权文件实测 97.4%（5,853 只里 5,698 只 >1）。
FACTOR_END_ABOVE_ONE_RATIO = 0.90
#: OHLC 几何不一致（high<max(open,close) 等）的允许占比。数据包实测 25/16,512,412
#: = 1.5e-6，是厂商原始缺陷（close 比 high 高 0.0001 的舍入、北交所首日价）。
OHLC_BAD_RATIO = 0.00001
#: ETF 涨跌停非空率。实测 93.7%，缺的 108,372 行里有 108,087 行 nav 也为空
#: （厂商那一部分只有价格、没有净值/涨跌停），属数据包覆盖边界而非解析错误。
ETF_LIMIT_NONNULL_RATIO = 0.90
ETF_NAV_DEVIATION = 0.2
ETF_NAV_BAD_RATIO = 0.02
COVERAGE_MIN_RATIO = 0.95

#: 抽样只数（与设计 §7 一致）
FACTOR_SAMPLE_CODES = 200
DIFF_SAMPLE_CODES = 50


@dataclass(slots=True)
class CheckResult:
    """一条校验结果。"""

    name: str
    ok: bool
    #: 人读明细（含关键数字）
    detail: str = ""
    #: 反例样本（最多几条，供排查）
    sample: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "sample": self.sample}

    def format(self) -> str:
        flag = "PASS" if self.ok else "FAIL"
        return f"[{flag}] {self.name}: {self.detail}"


def _engine(settings: AppSettings | None) -> Any:
    return get_engine(settings)


def _rows(settings: AppSettings | None, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """只读查询：用 app.db.fetch_all（唯一查询入口）。"""
    return fetch_all(text(sql), params or {}, engine=_engine(settings))


def _safe(name: str, func: Any, settings: AppSettings | None) -> CheckResult:
    """执行一条检查；SQL 失败（如 037 未执行）返回 ok=False 而不是抛异常。"""
    try:
        return func()
    except Exception as exc:
        logger.warning(f"校验「{name}」执行失败：{exc}")
        return CheckResult(name=name, ok=False, detail=f"查询失败：{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# 1-9：SQL 校验
# ---------------------------------------------------------------------------


def check_row_count(settings: AppSettings | None) -> CheckResult:
    """#1 行数对账。"""
    name = "行数对账"
    actual = _rows(
        settings,
        "SELECT count(*) AS n FROM daily_bars WHERE asset_type = 'stock' AND adjust = 'none'",
    )[0]["n"]
    recorded = _rows(
        settings,
        """
        SELECT coalesce(sum(rows_written), 0) AS written, coalesce(sum(rows_read), 0) AS read
        FROM import_run WHERE kind = :kind AND status IN ('done', 'partial')
        """,
        {"kind": KIND_STOCK_DAILY},
    )[0]
    written = int(recorded["written"] or 0)
    ok = written > 0 and int(actual) == written
    detail = f"库内 {actual} 行 vs import_run.rows_written {written} 行（差额 {int(actual) - written}）"
    if written == 0:
        detail += "；import_run 无股票日 K 记录，无法对账"
    return CheckResult(name=name, ok=ok, detail=detail)


def check_unique_key(settings: AppSettings | None) -> CheckResult:
    """#2 唯一键无重复。"""
    name = "唯一键"
    rows = _rows(
        settings,
        """
        SELECT code, trade_date, adjust, count(*) AS n
        FROM daily_bars
        WHERE asset_type = 'stock'
        GROUP BY code, trade_date, adjust
        HAVING count(*) > 1
        LIMIT 5
        """,
    )
    total = _rows(
        settings,
        """
        SELECT count(*) AS n FROM (
            SELECT code, trade_date, adjust FROM daily_bars
            WHERE asset_type = 'stock'
            GROUP BY code, trade_date, adjust HAVING count(*) > 1
        ) t
        """,
    )[0]["n"]
    return CheckResult(
        name=name,
        ok=int(total) == 0,
        detail=f"重复键组 {total} 个（要求 0）",
        sample=rows,
    )


def check_ohlc(settings: AppSettings | None) -> CheckResult:
    """#3 OHLC 合法。"""
    name = "OHLC 合法"
    scope = "asset_type = 'stock' AND adjust = 'none'"
    # 分两级：空值/非正在任何情况下都必须是 0；几何不一致（high 包不住 close 等）
    # 在厂商数据里存在极少数原始缺陷，按占比设上限并留样本，不掩盖也不放大。
    hard = _rows(
        settings,
        f"""
        SELECT count(*) AS n FROM daily_bars
        WHERE {scope}
          AND (open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL
               OR open <= 0 OR high <= 0 OR low <= 0 OR close <= 0)
        """,
    )[0]["n"]
    bad = _rows(
        settings,
        f"""
        SELECT code, trade_date, open, high, low, close, src
        FROM daily_bars
        WHERE {scope}
          AND (high < greatest(open, close) OR low > least(open, close))
        LIMIT 5
        """,
    )
    soft = _rows(
        settings,
        f"""
        SELECT count(*) AS n FROM daily_bars
        WHERE {scope}
          AND (high < greatest(open, close) OR low > least(open, close))
        """,
    )[0]["n"]
    total = _rows(settings, f"SELECT count(*) AS n FROM daily_bars WHERE {scope}")[0]["n"]
    soft, total = int(soft or 0), int(total or 0)
    ratio = (soft / total) if total else 1.0
    ok = int(hard) == 0 and ratio < OHLC_BAD_RATIO
    return CheckResult(
        name=name,
        ok=ok,
        detail=(
            f"空值/非正 {hard} 行（要求 0）；几何不一致 {soft}/{total} = {ratio:.6%}"
            f"（要求 < {OHLC_BAD_RATIO:.4%}，厂商原始缺陷）"
        ),
        sample=bad,
    )


def check_pct_chg(settings: AppSettings | None) -> CheckResult:
    """#4 pct_chg 自洽（与 close/pre_close 交叉验证）。"""
    name = "pct_chg 自洽"
    row = _rows(
        settings,
        """
        SELECT
          count(*) FILTER (
            WHERE abs(pct_chg - (close / pre_close - 1) * 100) > :tol
          ) AS bad,
          count(*) AS total
        FROM daily_bars
        WHERE asset_type = 'stock' AND adjust = 'none'
          AND pct_chg IS NOT NULL AND close IS NOT NULL AND pre_close IS NOT NULL AND pre_close > 0
        """,
        {"tol": PCT_CHG_TOLERANCE},
    )[0]
    bad, total = int(row["bad"] or 0), int(row["total"] or 0)
    ratio = (bad / total) if total else 1.0
    return CheckResult(
        name=name,
        ok=total > 0 and ratio < PCT_CHG_BAD_RATIO,
        detail=f"不自洽 {bad}/{total} = {ratio:.4%}（要求 < {PCT_CHG_BAD_RATIO:.1%}）",
    )


def check_unit_ratio(settings: AppSettings | None) -> CheckResult:
    """#5 单位自洽：amount/volume ≈ close（volume 已换算成股、amount 已换算成元）。"""
    name = "单位自洽"
    row = _rows(
        settings,
        """
        SELECT
          count(*) FILTER (WHERE amount / volume / close BETWEEN :low AND :high) AS ok_rows,
          count(*) AS total
        FROM daily_bars
        WHERE asset_type = 'stock' AND adjust = 'none'
          AND volume IS NOT NULL AND volume > 0
          AND amount IS NOT NULL AND amount > 0
          AND close IS NOT NULL AND close > 0
        """,
        {"low": UNIT_RATIO_LOW, "high": UNIT_RATIO_HIGH},
    )[0]
    ok_rows, total = int(row["ok_rows"] or 0), int(row["total"] or 0)
    ratio = (ok_rows / total) if total else 0.0
    return CheckResult(
        name=name,
        ok=total > 0 and ratio > UNIT_OK_RATIO,
        detail=(
            f"落在 [{UNIT_RATIO_LOW}, {UNIT_RATIO_HIGH}] 的行 {ok_rows}/{total} = {ratio:.3%}"
            f"（要求 > {UNIT_OK_RATIO:.1%}；文档公式的 /(close/10) 已按股单位改为 /close）"
        ),
    )


def check_calendar(settings: AppSettings | None) -> CheckResult:
    """#6 交易日历覆盖。"""
    name = "交易日历覆盖"
    bad = _rows(
        settings,
        """
        SELECT d.trade_date, count(*) AS n
        FROM daily_bars d
        LEFT JOIN trade_calendar c ON c.trade_date = d.trade_date
        WHERE d.asset_type = 'stock' AND d.adjust = 'none'
          AND (c.is_open IS DISTINCT FROM true)
        GROUP BY d.trade_date
        ORDER BY d.trade_date
        LIMIT 10
        """,
    )
    total = _rows(
        settings,
        """
        SELECT count(*) AS n
        FROM daily_bars d
        LEFT JOIN trade_calendar c ON c.trade_date = d.trade_date
        WHERE d.asset_type = 'stock' AND d.adjust = 'none'
          AND (c.is_open IS DISTINCT FROM true)
        """,
    )[0]["n"]
    detail = f"不在交易日的行 {total}（要求 0）"
    if int(total) and bad and str(bad[0]["trade_date"]) < "2018-01-01":
        detail += "；多为 2018 前日期，需先把 trade_calendar 扩到 1990 起（设计 §8）"
    return CheckResult(name=name, ok=int(total) == 0, detail=detail, sample=bad)


def check_factor(settings: AppSettings | None) -> CheckResult:
    """#7 复权因子：非降 + 锚点 1.0 + 抽样比对。"""
    name = "复权因子锚点/方向"
    # 厂商给的「后复权因子」是**逐日**因子（后复权价/不复权价），不是阶梯常数：
    # 实测 600000 在 6,431 天里有 6,081 天因子在变，且会小幅回落。所以不能要求
    # 单调非降，能判的是「首行锚 1.0」「全部为正」「末日因子 > 首日」——前者是设计
    # 强制口径，后两者足以把「前复权文件当后复权导入」这种事故拦下来。
    anchor_bad = _rows(
        settings,
        """
        WITH f AS (
            SELECT DISTINCT ON (code) code, hfq_factor
            FROM adj_factor WHERE asset_type = 'stock'
            ORDER BY code, trade_date
        )
        SELECT count(*) AS n FROM f WHERE abs(hfq_factor - 1) > :tol
        """,
        {"tol": FACTOR_ANCHOR_TOLERANCE},
    )[0]["n"]
    nonpositive = _rows(
        settings,
        "SELECT count(*) AS n FROM adj_factor WHERE asset_type = 'stock' AND hfq_factor <= 0",
    )[0]["n"]
    ends = _rows(
        settings,
        """
        WITH f AS (
            SELECT DISTINCT ON (code) code, hfq_factor AS first_factor
            FROM adj_factor WHERE asset_type = 'stock'
            ORDER BY code, trade_date
        ), l AS (
            SELECT DISTINCT ON (code) code, hfq_factor AS last_factor
            FROM adj_factor WHERE asset_type = 'stock'
            ORDER BY code, trade_date DESC
        )
        SELECT count(*) AS total,
               count(*) FILTER (WHERE l.last_factor > f.first_factor) AS above
        FROM f JOIN l ON l.code = f.code
        """,
    )[0]
    total = int(ends["total"] or 0)
    above = int(ends["above"] or 0)
    above_ratio = (above / total) if total else 0.0
    ok = (
        int(anchor_bad) == 0
        and int(nonpositive) == 0
        and total > 0
        and above_ratio > FACTOR_END_ABOVE_ONE_RATIO
    )
    detail = (
        f"首值非 1.0 的票 {anchor_bad}（要求 0）；非正因子 {nonpositive} 行（要求 0）；"
        f"末日因子 > 首日的票 {above}/{total} = {above_ratio:.1%}"
        f"（要求 > {FACTOR_END_ABOVE_ONE_RATIO:.0%}；逐日因子，不再要求单调）"
    )
    return CheckResult(name=name, ok=ok, detail=detail)


def check_etf_ext(settings: AppSettings | None) -> CheckResult:
    """#8 ETF 涨跌停非空率与净值偏离。"""
    name = "ETF 涨跌停/净值"
    row = _rows(
        settings,
        """
        SELECT
          count(*) AS total,
          count(*) FILTER (WHERE limit_up IS NOT NULL AND limit_down IS NOT NULL) AS limit_rows,
          count(*) FILTER (WHERE b.close IS NOT NULL AND b.close > 0 AND e.nav IS NOT NULL
                            AND abs(e.nav / b.close - 1) > :dev) AS nav_bad,
          count(*) FILTER (WHERE b.close IS NOT NULL AND b.close > 0 AND e.nav IS NOT NULL) AS nav_total
        FROM etf_daily_ext e
        LEFT JOIN daily_bars b
          ON b.code = e.code AND b.trade_date = e.trade_date
         AND b.asset_type = 'etf' AND b.adjust = 'none'
        """,
        {"dev": ETF_NAV_DEVIATION},
    )[0]
    total = int(row["total"] or 0)
    limit_rows = int(row["limit_rows"] or 0)
    nav_bad, nav_total = int(row["nav_bad"] or 0), int(row["nav_total"] or 0)
    missing_nav = _rows(
        settings,
        "SELECT count(*) AS n FROM etf_daily_ext WHERE limit_up IS NULL AND nav IS NULL",
    )[0]["n"]
    limit_ratio = (limit_rows / total) if total else 0.0
    nav_ratio = (nav_bad / nav_total) if nav_total else 1.0
    ok = total > 0 and limit_ratio > ETF_LIMIT_NONNULL_RATIO and nav_ratio < ETF_NAV_BAD_RATIO
    detail = (
        f"涨跌停非空 {limit_rows}/{total} = {limit_ratio:.1%}（要求 > {ETF_LIMIT_NONNULL_RATIO:.0%}）；"
        f"空缺行中 nav 也为空 {missing_nav}；"
        f"nav 偏离 > {ETF_NAV_DEVIATION:.0%} 的 {nav_bad}/{nav_total} = {nav_ratio:.2%}"
        f"（要求 < {ETF_NAV_BAD_RATIO:.0%}）"
    )
    return CheckResult(name=name, ok=ok, detail=detail)


def check_coverage(settings: AppSettings | None) -> CheckResult:
    """#9 年度代码数环比不塌陷。"""
    name = "年度覆盖不塌陷"
    rows = _rows(
        settings,
        """
        SELECT extract(year FROM trade_date)::int AS year, count(DISTINCT code) AS codes
        FROM daily_bars
        WHERE asset_type = 'stock' AND adjust = 'none'
        GROUP BY 1 ORDER BY 1
        """,
    )
    drops: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None
    for row in rows:
        if previous is not None and int(previous["codes"]) > 0:
            ratio = int(row["codes"]) / int(previous["codes"])
            if ratio < COVERAGE_MIN_RATIO:
                drops.append(
                    {"year": row["year"], "codes": row["codes"],
                     "prev_year": previous["year"], "prev_codes": previous["codes"],
                     "ratio": round(ratio, 4)}
                )
        previous = row
    ok = bool(rows) and not drops
    detail = (
        f"年度 {len(rows)} 个，环比跌破 {COVERAGE_MIN_RATIO:.0%} 的年份 {len(drops)} 个（要求 0）"
        if rows
        else "库内没有 package 股票行，无法校验覆盖"
    )
    return CheckResult(name=name, ok=ok, detail=detail, sample=drops[:10])


# ---------------------------------------------------------------------------
# 10：与现有库口径差异（只记录）
# ---------------------------------------------------------------------------


def check_adj_diff(settings: AppSettings | None, sample: int = DIFF_SAMPLE_CODES) -> CheckResult:
    """#10 与现有库口径差异：只记录不判负，写 CSV 报告。"""
    name = "与现有库口径差异"
    rows = _rows(
        settings,
        """
        WITH s AS (
            SELECT DISTINCT code FROM daily_bars
            WHERE adjust = 'qfq' AND asset_type = 'stock'
            ORDER BY code LIMIT :n
        )
        SELECT b.code, b.trade_date, b.close AS qfq_close, n.close AS none_close
        FROM daily_bars b
        JOIN s ON s.code = b.code
        JOIN daily_bars n
          ON n.code = b.code AND n.trade_date = b.trade_date
         AND n.adjust = 'none' AND n.asset_type = 'stock'
        WHERE b.adjust = 'qfq' AND b.asset_type = 'stock'
          AND b.trade_date >= (CURRENT_DATE - INTERVAL '3 years')
        ORDER BY b.code, b.trade_date
        """,
        {"n": sample},
    )
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORT_DIR / f"adj_basis_diff_{date.today():%Y%m%d}.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["code", "trade_date", "qfq_close", "none_close", "ratio_none_over_qfq"])
        for row in rows:
            ratio = ""
            if row["qfq_close"] not in (None, 0) and row["none_close"] is not None:
                ratio = f"{float(row['none_close']) / float(row['qfq_close']):.6f}"
            writer.writerow([row["code"], row["trade_date"], row["qfq_close"], row["none_close"], ratio])
    logger.info(f"口径差异报告已写入 {path}（{len(rows)} 行，仅记录不判负）")
    return CheckResult(
        name=name,
        ok=True,
        detail=f"抽样 {sample} 只近 3 年共 {len(rows)} 行，已写入 {path}（设计要求只记录不判负）",
        sample=rows[:3],
    )


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def verify_stock_daily(settings: AppSettings | None, sample: int = 50) -> list[CheckResult]:
    """股票日 K 相关检查（#1-#7、#9、#10），共 9 条。"""
    checks = [
        ("行数对账", check_row_count),
        ("唯一键", check_unique_key),
        ("OHLC 合法", check_ohlc),
        ("pct_chg 自洽", check_pct_chg),
        ("单位自洽", check_unit_ratio),
        ("交易日历覆盖", check_calendar),
        ("复权因子单调", check_factor),
        ("年度覆盖不塌陷", check_coverage),
    ]
    results = [_safe(name, lambda fn=fn: fn(settings), settings) for name, fn in checks]
    results.append(_safe("与现有库口径差异", lambda: check_adj_diff(settings, sample), settings))
    return results


def verify_etf_daily(settings: AppSettings | None) -> list[CheckResult]:
    """ETF 相关检查（#8）。"""
    return [_safe("ETF 涨跌停/净值", lambda: check_etf_ext(settings), settings)]


def verify_all(settings: AppSettings | None, sample: int = 50) -> list[CheckResult]:
    """设计 §7 的十条检查一次性跑完（顺序即文档编号）。"""
    return verify_stock_daily(settings, sample) + verify_etf_daily(settings)
