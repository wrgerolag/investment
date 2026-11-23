"""基金资料核查与**执行可行性闸门**（L2）。

它回答的问题
------------
"这条建议**今天能不能执行**"——而不是"这只基金好不好"。
具体就四件事：能不能买（申购状态）、能买多少（日限额）、会不会清盘（规模）、
买了多久不能卖（最短持有期）。

为什么这块**不用大模型**（与 PRD 初稿的差异，已登记）
----------------------------------------------------
大模型对"这只基金**今天**是不是暂停申购"没有可靠知识：它的答案来自训练语料，
不是今天的公告。凭记忆回答等于编造，而这条结论会直接决定"要不要下单"。
事实必须来自数据源（akshare 全市场申购状态快照 + 基金基本概况）。

**判决口径（很重要）**：
* 只有 `source='akshare'` 的**事实**才允许判 `blocked`（真的买不进）；
* 推断、缺失、过期、人工录入一律只给 `warn`——不阻断，只要求人确认。

宁可少拦一条，也不能因为一条过期数据让你错过可执行的机会；
但"暂停申购还让你去买"这种错误，一次就够亏掉信任。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from loguru import logger

# ---------------------------------------------------------------------------
# 常量（阈值都在这里，别散落在业务代码里）
# ---------------------------------------------------------------------------

#: 申购状态取值
PURCHASE_STATUSES: tuple[str, ...] = ("open", "limited", "suspended", "unknown")

#: 5000 万：行业通行的清盘警戒线（连续 60 个工作日低于此值可能触发清盘）
MIN_SCALE_CNY = 50_000_000.0

#: 成立不足一年：夏普/回撤没有统计意义（与基金筛选门槛一致）
MIN_AGE_DAYS = 365

#: akshare 用 1e11 表示"日累计不限额"；>=10 亿对个人账户等价于不限
UNLIMITED_THRESHOLD = 1e9

#: 资料超过这么多天就提示刷新（申购状态是会变的）
MAX_PROFILE_AGE_DAYS = 7

#: 风险等级
LEVEL_BLOCKED = "blocked"
LEVEL_WARN = "warn"


# ---------------------------------------------------------------------------
# 解析（纯函数，可单测）
# ---------------------------------------------------------------------------

_SCALE_PATTERN = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*(万亿|亿|万)?$")
_SCALE_UNITS = {"万亿": 1e12, "亿": 1e8, "万": 1e4}


def parse_scale_cny(value: Any) -> float | None:
    """把 "195.55亿" / "5000万" / 1.2e9 解析成元。

    解析不了返回 None——**不要猜**：一个错误的规模会直接改变清盘判断。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        amount = float(value)
        return amount if math.isfinite(amount) and amount > 0 else None

    text = str(value).strip().replace(",", "").replace(" ", "")
    if not text or text in {"-", "--", "暂无", "None", "nan"}:
        return None
    match = _SCALE_PATTERN.match(text)
    if not match:
        # 少数接口直接给 "1.2e9" 这种科学计数法；能解析就用，解析不了才返回 None
        try:
            amount = float(text)
        except ValueError:
            return None
        return amount if math.isfinite(amount) and amount > 0 else None
    amount = float(match.group(1)) * _SCALE_UNITS.get(match.group(2) or "", 1.0)
    return amount if amount > 0 else None


def parse_daily_limit(value: Any) -> float | None:
    """日累计限定金额：返回 None 表示**不限**。

    akshare 用 1e11（1000 亿）表示"无限制"，1e7（1000 万）表示限购 1000 万。
    对个人账户而言 >= 10 亿等价于不限，统一归一成 None，避免把 1000 亿
    当成一条"限额"显示出来吓人。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(amount) or amount <= 0 or amount >= UNLIMITED_THRESHOLD:
        return None
    return round(amount, 2)


def normalize_status(value: Any) -> str:
    """把中文申购状态归一成 4 个值。

    顺序很重要："暂停申购"里也含"申购"，"限大额"里也含"额"——
    按"暂停 > 限 > 开放"的优先级判断，否则会把暂停申购误判成开放。
    """
    text = str(value or "").strip()
    if not text:
        return "unknown"
    if "暂停" in text or "封闭" in text:
        return "suspended"
    if "限" in text:
        return "limited"
    if "开放" in text:
        return "open"
    return "unknown"


def parse_akshare_date(value: Any) -> date | None:
    """解析 "2023-09-07" / "20230907" / Timestamp；失败返回 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text in {"NaT", "None", "nan", "-"}:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text[:8], fmt).date()
        except ValueError:
            continue
    return None


def fmt_money(amount: float | None) -> str:
    """金额的中文可读形式（用于风险提示）。"""
    if amount is None:
        return "未知"
    value = float(amount)
    if abs(value) >= 1e8:
        return f"{value / 1e8:.2f} 亿"
    if abs(value) >= 1e4:
        return f"{value / 1e4:.2f} 万"
    return f"{value:,.2f} 元"


# ---------------------------------------------------------------------------
# 数据对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FundProfile:
    """一只基金的资料快照（只含数据源事实）。"""

    code: str
    name: str = ""
    fund_type: str = ""
    company: str = ""
    manager: str = ""
    scale_cny: float | None = None
    inception_date: date | None = None
    purchase_status: str = "unknown"
    redeem_status: str = "unknown"
    daily_limit_cny: float | None = None
    min_purchase_cny: float | None = None
    fee_rate: float | None = None
    lock_days: int = 0
    source: str = "akshare"
    fetched_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name[:128] or None,
            "fund_type": self.fund_type[:64] or None,
            "company": self.company[:128] or None,
            "manager": self.manager[:128] or None,
            "scale_cny": self.scale_cny,
            "inception_date": self.inception_date,
            "purchase_status": self.purchase_status,
            "redeem_status": self.redeem_status[:16] or None,
            "daily_limit_cny": self.daily_limit_cny,
            "min_purchase_cny": self.min_purchase_cny,
            "fee_rate": self.fee_rate,
            "lock_days": int(self.lock_days),
            "source": self.source,
            "raw_json": json.dumps(self.raw, ensure_ascii=False, default=str)[:4000] if self.raw else None,
        }


@dataclass(frozen=True)
class ExecutionRisk:
    """一条执行风险。`blocked` 表示**这条建议今天做不了**。"""

    code: str
    level: str
    reason: str

    @property
    def blocked(self) -> bool:
        return self.level == LEVEL_BLOCKED

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "level": self.level, "reason": self.reason}


# ---------------------------------------------------------------------------
# 执行可行性判定（纯函数）
# ---------------------------------------------------------------------------


def assess_execution_risk(
    profile: FundProfile,
    *,
    planned_amount: float | None = None,
    today: date | None = None,
    max_age_days: int = MAX_PROFILE_AGE_DAYS,
) -> list[ExecutionRisk]:
    """评估一条建议能不能执行。

    Args:
        profile: 基金资料快照。
        planned_amount: 本次计划买入金额（用于判断是否超过日限额）。
        today: 评估日（测试注入用）。
        max_age_days: 资料超过多少天算过期。

    Returns:
        风险列表；空列表表示"没发现可执行性问题"（**不等于推荐**）。
    """
    today = today or date.today()
    risks: list[ExecutionRisk] = []
    trusted = profile.source == "akshare"  # 只有数据源事实允许判 blocked

    def add(level: str, reason: str) -> None:
        # 不可信来源的"拦截"降级成提醒——绝不让推断阻断真实机会
        risks.append(ExecutionRisk(profile.code, level if trusted else LEVEL_WARN, reason))

    if profile.purchase_status == "suspended":
        add(LEVEL_BLOCKED, "暂停申购：当前买不进（可换同类开放申购的份额）")

    elif profile.purchase_status == "limited":
        if planned_amount and profile.daily_limit_cny and planned_amount > profile.daily_limit_cny:
            add(
                LEVEL_BLOCKED,
                f"单日限购 {fmt_money(profile.daily_limit_cny)}，"
                f"本笔 {fmt_money(planned_amount)} 买不进（需拆成多日）",
            )
        else:
            add(LEVEL_WARN, f"限大额申购（日限 {fmt_money(profile.daily_limit_cny)}），下单前确认额度")

    elif profile.purchase_status == "unknown":
        add(LEVEL_WARN, "申购状态未知（数据源没给），下单前自行确认")

    if profile.scale_cny is not None and profile.scale_cny < MIN_SCALE_CNY:
        add(LEVEL_WARN, f"规模 {fmt_money(profile.scale_cny)}，低于 5000 万清盘警戒线")

    if profile.inception_date is not None:
        age = (today - profile.inception_date).days
        if age < MIN_AGE_DAYS:
            add(LEVEL_WARN, f"成立仅 {age} 天（不足一年），夏普/回撤没有统计意义")

    if profile.lock_days > 0:
        add(LEVEL_WARN, f"有 {profile.lock_days} 天最短持有期，买入后 {profile.lock_days} 天内不能赎回")

    if profile.fetched_at is not None:
        fetched = profile.fetched_at.date() if isinstance(profile.fetched_at, datetime) else profile.fetched_at
        age_days = (today - fetched).days
        if age_days > max_age_days:
            add(LEVEL_WARN, f"资料已过期 {age_days} 天（申购状态会变，先 refresh）")

    return risks


def blocked_codes(risks: Iterable[ExecutionRisk]) -> list[str]:
    """从风险列表里挑出"真的做不了"的代码（去重、保序）。"""
    out: list[str] = []
    for risk in risks:
        if risk.blocked and risk.code not in out:
            out.append(risk.code)
    return out


# ---------------------------------------------------------------------------
# 数据源（akshare）
# ---------------------------------------------------------------------------

#: 申购状态快照的列名（akshare `fund_purchase_em`）
_PURCHASE_COLUMNS = {
    "code": "基金代码",
    "name": "基金简称",
    "type": "基金类型",
    "status": "申购状态",
    "redeem": "赎回状态",
    "min": "购买起点",
    "limit": "日累计限定金额",
    "fee": "手续费",
}


def _ak_fund_purchase() -> Any:
    import akshare as ak

    return ak.fund_purchase_em()


def _ak_fund_basic(code: str) -> Any:
    import akshare as ak

    return ak.fund_individual_basic_info_xq(symbol=code)


def fetch_purchase_snapshot() -> dict[str, dict[str, Any]]:
    """拉一次全市场申购状态快照（约 2.8 万行，一次调用覆盖整个自选池）。

    Raises:
        Exception: 数据源不可用时向上抛，由调用方决定怎么报告。
    """
    from app.utils.retry import GLOBAL_LIMITER, retry_call

    frame = retry_call(_ak_fund_purchase, max_retries=2, limiter=GLOBAL_LIMITER, what="基金申购状态快照")
    if frame is None or frame.empty:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in frame.to_dict("records"):
        code = str(row.get(_PURCHASE_COLUMNS["code"]) or "").strip()
        if not code:
            continue
        out[code] = {key: row.get(column) for key, column in _PURCHASE_COLUMNS.items() if key != "code"}
    return out


def fetch_basic_info(code: str) -> dict[str, Any]:
    """拉单只基金的基本概况（item/value 两列转成 dict）。"""
    from app.utils.retry import GLOBAL_LIMITER, retry_call

    frame = retry_call(_ak_fund_basic, code, max_retries=2, limiter=GLOBAL_LIMITER, what=f"基金基本概况 {code}")
    if frame is None or frame.empty:
        return {}
    if "item" not in frame.columns or "value" not in frame.columns:
        return {}
    out: dict[str, Any] = {}
    for row in frame.to_dict("records"):
        key = str(row.get("item") or "").strip()
        if key:
            out[key] = row.get("value")
    return out


def build_profile(code: str, purchase: Mapping[str, Any], basic: Mapping[str, Any] | None = None) -> FundProfile:
    """把两个数据源的原始行拼成资料快照（纯函数，便于用固定样本测试）。"""
    from app.analysis.holding_period import parse_holding_period

    basic = dict(basic or {})
    name = str(basic.get("基金名称") or purchase.get("name") or "").strip()
    full_name = str(basic.get("基金全称") or name)
    return FundProfile(
        code=str(code),
        name=name,
        fund_type=str(basic.get("基金类型") or purchase.get("type") or "").strip(),
        company=str(basic.get("基金公司") or "").strip(),
        manager=str(basic.get("基金经理") or "").strip(),
        scale_cny=parse_scale_cny(basic.get("最新规模")),
        inception_date=parse_akshare_date(basic.get("成立时间")),
        purchase_status=normalize_status(purchase.get("status")),
        redeem_status=normalize_status(purchase.get("redeem")),
        daily_limit_cny=parse_daily_limit(purchase.get("limit")),
        min_purchase_cny=_as_float(purchase.get("min")),
        fee_rate=_as_float(purchase.get("fee")),
        lock_days=parse_holding_period(full_name or name),
        source="akshare",
        fetched_at=datetime.now(),
        raw={"purchase": dict(purchase), "basic": basic},
    )


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def collect_profiles(codes: Iterable[str]) -> tuple[list[FundProfile], dict[str, str]]:
    """抓取一批基金的资料。

    Returns:
        (成功列表, 失败原因)。单只失败不影响其它——与行情多源降级同一原则。
    """
    wanted = [str(code).strip() for code in codes if str(code).strip()]
    if not wanted:
        return [], {}

    failures: dict[str, str] = {}
    try:
        snapshot = fetch_purchase_snapshot()
    except Exception as exc:  # noqa: BLE001 - 数据源故障要如实报告，但不能中断整批
        logger.warning(f"[基金资料] 申购状态快照失败（改用逐只基本概况）：{type(exc).__name__}: {exc}")
        snapshot = {}
        failures["__snapshot__"] = f"{type(exc).__name__}: {exc}"

    profiles: list[FundProfile] = []
    for code in wanted:
        basic: dict[str, Any] = {}
        try:
            basic = fetch_basic_info(code)
        except Exception as exc:  # noqa: BLE001
            failures[code] = f"基本概况失败：{type(exc).__name__}"
        purchase = snapshot.get(code, {})
        if not purchase and not basic:
            failures.setdefault(code, "数据源查不到这只基金（代码是否有误？）")
            continue
        if not purchase:
            failures.setdefault(code, "没有申购状态（只能用基本概况）")
        profiles.append(build_profile(code, purchase, basic))
    return profiles, failures


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------


def _count_profiles(settings: Any, codes: list[str]) -> int:
    from sqlalchemy import text

    from app.db import fetch_scalar

    if not codes:
        return 0
    placeholders = ", ".join(f":code{i}" for i in range(len(codes)))
    value = fetch_scalar(
        text(f"SELECT COUNT(*) FROM fund_profile WHERE code IN ({placeholders})"),
        {f"code{i}": code for i, code in enumerate(codes)},
    )
    return int(value or 0)


def save_profiles(settings: Any, profiles: list[FundProfile]) -> int:
    """按 code 覆盖写（资料会变，保留最新一份即可）。

    Returns:
        **新增**的只数。已有记录被更新时返回 0——这不是失败，是覆盖。
        不能直接用 upsert 的返回值：它算的是受影响行数（含更新），不是新增。
    """
    if not profiles:
        return 0
    from app.db import get_engine, transaction, upsert
    from app.models import fund_profile

    codes = [profile.code for profile in profiles]
    before = _count_profiles(settings, codes)
    rows = [profile.to_row() for profile in profiles]
    with transaction(get_engine(settings)) as conn:
        upsert(fund_profile, rows, ["code"], conn=conn)
    return max(0, _count_profiles(settings, codes) - before)


def load_profiles(settings: Any, codes: Iterable[str] | None = None) -> dict[str, FundProfile]:
    """从库里读资料快照（`codes=None` 读全部）。"""
    from sqlalchemy import text

    from app.db import read_df

    sql = (
        "SELECT code, name, fund_type, company, manager, scale_cny, inception_date,"
        " purchase_status, redeem_status, daily_limit_cny, min_purchase_cny, fee_rate,"
        " lock_days, source, fetched_at FROM fund_profile"
    )
    params: dict[str, Any] = {}
    wanted = [str(code) for code in codes] if codes is not None else []
    if wanted:
        # 手写占位符而不是 ANY(:codes)：不同驱动对列表参数的适配不一致，
        # 这里只要保证"一定跑得起来"（资料查询失败会让闸门静默失效）。
        placeholders = ", ".join(f":code{i}" for i in range(len(wanted)))
        sql += f" WHERE code IN ({placeholders})"
        params.update({f"code{i}": code for i, code in enumerate(wanted)})
    frame = read_df(text(sql), params)
    if frame.empty:
        return {}

    out: dict[str, FundProfile] = {}
    for row in frame.to_dict("records"):
        out[str(row["code"])] = FundProfile(
            code=str(row["code"]),
            name=str(row.get("name") or ""),
            fund_type=str(row.get("fund_type") or ""),
            company=str(row.get("company") or ""),
            manager=str(row.get("manager") or ""),
            scale_cny=_as_float(row.get("scale_cny")),
            inception_date=parse_akshare_date(row.get("inception_date")),
            purchase_status=str(row.get("purchase_status") or "unknown"),
            redeem_status=str(row.get("redeem_status") or "unknown"),
            daily_limit_cny=_as_float(row.get("daily_limit_cny")),
            min_purchase_cny=_as_float(row.get("min_purchase_cny")),
            fee_rate=_as_float(row.get("fee_rate")),
            lock_days=int(row.get("lock_days") or 0),
            source=str(row.get("source") or "akshare"),
            fetched_at=row.get("fetched_at"),
        )
    return out


__all__ = [
    "PURCHASE_STATUSES",
    "MIN_SCALE_CNY",
    "MIN_AGE_DAYS",
    "LEVEL_BLOCKED",
    "LEVEL_WARN",
    "MAX_PROFILE_AGE_DAYS",
    "FundProfile",
    "ExecutionRisk",
    "parse_scale_cny",
    "parse_daily_limit",
    "normalize_status",
    "parse_akshare_date",
    "fmt_money",
    "assess_execution_risk",
    "blocked_codes",
    "fetch_purchase_snapshot",
    "fetch_basic_info",
    "build_profile",
    "collect_profiles",
    "save_profiles",
    "load_profiles",
]
