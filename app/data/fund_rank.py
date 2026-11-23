"""基金「全市场同类排名」——4433 法则唯一缺的那块数据。

问题是什么
==========
4433 法则判的是**同类排名**：近 1 年前 40%、近 2/3 年与近半年前 33%。
`app/analysis/fund.py` 早先在**自选池内**排名，于是「同类」= 「我买的那 8 只」。
池子 8 只时分母才 7，分位只有 8 个可能取值；代码里因此加了
`MIN_POOL_SIZE = 10` 兜底 —— 结果是 **4433 在这个项目里长期恒为 False**。
诚实，但没用。

免费源（akshare / baostock）给不出全市场同类排名：它们只有净值和分类，
没有"这只基金在同类型几百只里排第几"。同花顺的
`GET /api/fund/performance/returns` 直接返回 `rank_*`（排名）与
`rank_total_*`（参与排名的基金总数），分子分母都给全 —— 这才是 4433 的原意。

为什么不做成 BaseSource 子类
===========================
`BaseSource` 的契约是「按代码取日线 / 净值 / 标的表」，返回值会被
`SourceRegistry` 的降级链消费。同类排名完全不是这个形状：一次请求返回
一只基金的十来个窗口排名，没有时间序列，也不该参与「哪个源供日线」的竞争。
硬塞进去会让 `fetch_daily_bars` 的语义变得含混。
所以这里是一个**独立的数据能力**，只被 4433 判定调用。

设计上的三条硬约束
==================
1. **可选**：`settings.data_sources.hithink.enabled` 为假（没配密钥）时，
   所有函数立即返回"不可用"，调用方走原来的池内口径，行为与接入前一致。
2. **可降级**：网络失败 / 限流 / 缓存过期都只是"这次拿不到"，
   绝不抛出到筛选主流程 —— 一次外部服务抖动不该让整个日报崩掉。
3. **不冒充**：拿不到就是拿不到。调用方必须把"同类排名不可用（原因）"
   写进 `reasons`，不能把池内分位当同类分位展示。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import inspect, text

from app.config import AppSettings, normalize_code
from app.db import get_engine, read_df, transaction, upsert
from app.models import fund_peer_rank
from app.utils.retry import GLOBAL_LIMITER, retry_call

#: 4433 窗口 -> (数据库列后缀, 同花顺收益字段, 同花顺排名字段前缀)。
#:
#: **key 必须与 `app/analysis/fund.py::WINDOWS_4433` 的 key 完全一致**
#: （`return_6m` / `return_1y` / `return_2y` / `return_3y`）。
#: 早先这里用 `6m/1y/2y/3y` 当 key，调用方按 `return_1y` 去取，
#: `windows.get()` 永远返回 None —— 排名全部"缺失"，4433 全部不通过，
#: 而且**不报错**。两套名字之间必须有且只有一张映射表。
#:
#: 数据库列名用短后缀（`ret_1y` / `rank_1y`），同花顺字段用它的原始命名
#: （`return_year` / `rank_year`，`hyear` 是拼音 half-year，别猜成"小时"）。
WINDOW_FIELDS: dict[str, tuple[str, str, str]] = {
    "return_6m": ("6m", "return_hyear", "hyear"),
    "return_1y": ("1y", "return_year", "year"),
    "return_2y": ("2y", "return_twoyear", "twoyear"),
    "return_3y": ("3y", "return_tyear", "tyear"),
}

#: 请求路径（相对 base_url）。
RETURNS_PATH = "/api/fund/performance/returns"

#: 同花顺业务错误码 -> 给人看的原因。
#:
#: ⚠️ 实测与文档不一致：文档写「缺密钥 = 2001」，但 2026-11 实测
#: 缺密钥与无效密钥**都返回 2003**。所以这里按 message 兜底判断，
#: 不把 HTTP 状态码或单一 code 当成唯一依据。
_ERR_HINTS: dict[int, str] = {
    2001: "未认证（密钥缺失或无效）",
    2003: "无权访问或密钥无效",
    4001: "触发限流",
}


class HithinkError(RuntimeError):
    """同花顺接口调用失败（业务码非 0）。"""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        hint = _ERR_HINTS.get(code)
        super().__init__(f"同花顺接口返回 code={code}" + (f"（{hint}）" if hint else "") + f"：{message}")


class HithinkAuthError(HithinkError):
    """密钥缺失/无效——这类错误不该重试，也不该被当成"网络抖动"。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WindowRank:
    """单个窗口的同类排名。"""

    window: str  # 6m / 1y / 2y / 3y
    ret: float | None = None  # 区间收益率（小数，0.1966 = 19.66%）
    rank: int | None = None  # 同类排名，1 最好
    total: int | None = None  # 参与排名的基金总数
    peer_avg: float | None = None  # 同类平均收益（小数）

    @property
    def percentile(self) -> float | None:
        """分位 = 排名 / 总数。缺任一则为 None（**不要用 0 冒充**）。"""
        if self.rank and self.total and self.total > 0:
            return self.rank / self.total
        return None

    def describe(self) -> str:
        if self.rank is None or self.total is None:
            return "同类排名缺失"
        pct = self.percentile or 0.0
        # 860 只里排第 1 时 1/860 = 0.12%，四舍五入成 "前 0%" 会让人以为算错了
        shown = "<1%" if 0 < pct < 0.01 else f"{pct * 100:.0f}%"
        return f"第 {self.rank}/{self.total} 名（同类前 {shown}）"


@dataclass
class FundPeerRank:
    """一只基金的全市场同类排名快照。

    `as_of` 是**抓取日**（刷新缓存的时间），`data_as_of` 是上游排名数据的
    **统计截止日**（019 迁移新增列）。两者可能差好几天：保鲜期必须按后者判定，
    否则"昨天抓的、但用的是一个月前数据"会伪装成新鲜结论（M-12）。
    上游不给数据日时 `data_as_of` 回退成 `as_of`（保守，与迁移回填一致）。
    """

    code: str
    as_of: date
    thscode: str
    data_as_of: date | None = None
    windows: dict[str, WindowRank] = field(default_factory=dict)
    fetched_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def window(self, name: str) -> WindowRank | None:
        return self.windows.get(name)

    def to_row(self) -> dict[str, Any]:
        """展平成 `fund_peer_rank` 表的一行。"""
        row: dict[str, Any] = {
            "code": self.code,
            "as_of": self.as_of,
            "data_as_of": self.data_as_of,
            "source": "hithink",
            "fetched_at": self.fetched_at or datetime.now(),
            "raw_json": json.dumps(self.raw, ensure_ascii=False)[:20000] if self.raw else None,
        }
        for name, (suffix, _ret_field, _rank_prefix) in WINDOW_FIELDS.items():
            w = self.windows.get(name)
            row[f"ret_{suffix}"] = w.ret if w else None
            row[f"rank_{suffix}"] = w.rank if w else None
            row[f"total_{suffix}"] = w.total if w else None
            row[f"peer_avg_{suffix}"] = w.peer_avg if w else None
        return row

    @classmethod
    def from_row(cls, row: dict[str, Any] | Any) -> FundPeerRank:
        get = row.get if isinstance(row, dict) else lambda k, d=None: row[k] if k in row else d
        windows: dict[str, WindowRank] = {}
        for name, (suffix, _ret_field, _rank_prefix) in WINDOW_FIELDS.items():
            windows[name] = WindowRank(
                window=name,
                ret=_as_float(get(f"ret_{suffix}")),
                rank=_as_int(get(f"rank_{suffix}")),
                total=_as_int(get(f"total_{suffix}")),
                peer_avg=_as_float(get(f"peer_avg_{suffix}")),
            )
        raw_json = get("raw_json")
        raw: dict[str, Any] = {}
        if raw_json:
            try:
                raw = json.loads(raw_json)
            except (TypeError, ValueError):
                raw = {}
        thscode = str(get("thscode") or "") or ""
        return cls(
            code=str(get("code") or ""),
            as_of=_as_optional_date(get("as_of")) or date.today(),
            thscode=thscode,
            data_as_of=_as_optional_date(get("data_as_of")),
            windows=windows,
            fetched_at=get("fetched_at"),
            raw=raw,
        )


@dataclass
class RankRefreshReport:
    """一次批量刷新的结果，用来给 CLI 输出人话。"""

    ok: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def total(self) -> int:
        return len(self.ok) + len(self.failed) + len(self.skipped)

    def summary(self) -> str:
        """只描述数量。失败/中止的**原因**由调用方单独展示，避免同一句话打印两遍。"""
        parts = [f"成功 {len(self.ok)} 只"]
        if self.failed:
            parts.append(f"失败 {len(self.failed)} 只")
        if self.skipped:
            parts.append(f"跳过 {len(self.skipped)} 只")
        return "，".join(parts)


# ---------------------------------------------------------------------------
# thscode 推导
# ---------------------------------------------------------------------------


def _looks_like_listed(code: str) -> bool:
    """代码看起来是否像**场内**品种（ETF / LOF）。

    行业惯例，不是精确规则，所以调用方永远保留"换后缀再试"的余地：
      * 5 开头（50/51/52/56/58）→ 上海 ETF
      * 15/16/18 开头 → 深圳 ETF / LOF
    其余（110022、009267 …）都是场外基金。
    """
    if not code or len(code) != 6 or not code.isdigit():
        return False
    if code[0] == "5":
        return True
    return code[:2] in {"15", "16", "18"}


def thscode_candidates(code: str, *, asset_type: str = "fund") -> list[str]:
    """给出该基金可能的 thscode，**按可能性排序**。

    为什么要候选而不是唯一值：同花顺要求带市场后缀，而场外基金是 `.OF`、
    场内 ETF/LOF 是 `.SH` / `.SZ`。161725（招商中证白酒）既能在场外申购、
    又有场内份额，官方示例用的是 `161725.SZ`；而 110022 只能用 `.OF`。
    光看 6 位代码判不出唯一答案，硬猜会得到一片空数据 —— 空数据比报错更危险，
    因为它看起来像"这只基金没有排名"。

    所以这里返回候选，调用方逐个试，第一个有数据的即为答案。
    """
    code = str(code or "").strip()
    if not code:
        return []
    # 已经是带后缀的完整代码，直接用
    if "." in code:
        return [code.upper()]

    kind = str(asset_type or "").strip().lower()
    if kind == "etf" or _looks_like_listed(code):
        if code[0] == "5":
            return [f"{code}.SH", f"{code}.OF", f"{code}.SZ"]
        return [f"{code}.SZ", f"{code}.OF", f"{code}.SH"]
    # 场外基金：.OF 优先，但 16 开头的 LOF 只有 .SZ 才有行情
    if code[:2] == "16":
        return [f"{code}.OF", f"{code}.SZ"]
    return [f"{code}.OF"]


# ---------------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------------


def is_available(settings: AppSettings) -> bool:
    """是否可用：只看有没有配密钥。"""
    return bool(settings.data_sources.hithink.enabled)


def unavailable_reason(settings: AppSettings) -> str:
    """给人看的"为什么不可用"，直接进 `reasons`。"""
    if not is_available(settings):
        return (
            "未配置同花顺密钥，无法获取全市场同类排名"
            "（设置 AFC_DATA_SOURCES__HITHINK__API_KEY 或 config.yaml 的 "
            "data_sources.hithink.api_key）"
        )
    return ""


def _http_get_json(url: str, *, api_key: str, timeout: int) -> dict[str, Any]:
    """发一次 GET 并解析 JSON。抽成独立函数是为了测试能替换掉它。"""
    import requests  # 延迟导入：没装依赖时也不该让整个 app 起不来

    resp = requests.get(
        url,
        headers={"X-api-key": api_key, "Accept": "application/json"},
        timeout=timeout,
    )
    # 该服务**所有业务响应（含错误）都包在 HTTP 200 里**，用信封 code 分发。
    # 所以这里不按 HTTP 状态码判成败，避免把限流的 429 误当成功、把 200+错误码误当成功。
    try:
        payload = resp.json()
    except ValueError as exc:
        raise HithinkError(-1, f"响应不是 JSON（HTTP {resp.status_code}）") from exc
    if not isinstance(payload, dict):
        raise HithinkError(-1, "响应不是 JSON 对象")
    return payload


def _parse_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """拆信封：成功返回 `data.item[0]`，无数据返回 None，失败抛异常。"""
    code = payload.get("code")
    try:
        code_int = int(code)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise HithinkError(-1, f"响应缺少有效 code：{payload!r}"[:200]) from None

    if code_int != 0:
        message = str(payload.get("message") or "")
        # 缺密钥/无效密钥：文档写 2001，实测两种都回 2003，所以按 message 兜一层
        if code_int in {2001, 2003} or "api-key" in message.lower() or "api key" in message.lower():
            raise HithinkAuthError(code_int, message)
        raise HithinkError(code_int, message)

    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    items = data.get("item")
    if not isinstance(items, list) or not items:
        return None
    first = items[0]
    return first if isinstance(first, dict) else None


def _to_decimal(value: Any) -> float | None:
    """同花顺返回**百分数原值**（19.66 表示 19.66%），项目内部统一用小数。"""
    num = _as_float(value)
    return None if num is None else num / 100.0


#: 上游 item 里可能带「排名数据统计截止日」的字段名（M-12）。
#: 同花顺不同批次返回的字段名不完全一致，逐个试；都取不到就回退抓取日 `as_of`，
#: 绝不用 `date.today()` 冒充数据日（那正是缓存"看起来新鲜、结论已过期"的根因）。
_RANK_DATE_FIELDS: tuple[str, ...] = (
    "rank_as_of", "data_as_of", "data_date", "end_date", "stat_date",
    "rank_date", "trade_date", "nav_date", "update_date", "date",
)


def _parse_item_rank_date(item: dict[str, Any]) -> date | None:
    """从上游 item 解析排名数据日；取不到返回 None（由调用方回退 as_of）。"""
    for key in _RANK_DATE_FIELDS:
        parsed = _as_optional_date(item.get(key))
        if parsed is not None:
            return parsed
    return None


def _item_matches_code(item: dict[str, Any], code: str) -> bool:
    """上游 item 若带基金代码，必须与请求的 6 位 code 一致。

    thscode 后缀逐个回退（.OF/.SZ/.SH）本意是找到"同一只基金"的排名，
    但偶尔会命中另一只品种。返回一个漂亮却属于别人的排名，比"没有数据"
    危险得多——所以这里 fail-closed：对不上就当无数据。
    上游没带代码字段时无法校验，按"无冲突"放行（不因此丢掉正常数据）。
    """
    wanted = normalize_code(code)
    for key in ("thscode", "code", "fund_code", "symbol"):
        raw = item.get(key)
        if raw is None:
            continue
        upstream = normalize_code(raw)
        if len(upstream) == 6 and upstream.isdigit():
            return upstream == wanted
    return True


def parse_item(
    code: str,
    item: dict[str, Any],
    *,
    thscode: str,
    as_of: date,
    data_as_of: date | None = None,
) -> FundPeerRank:
    """把同花顺的 `item` 解析成 `FundPeerRank`。

    缺失字段一律留 None。**绝不用 0 填充**：0% 收益和"没有这个数据"
    在 4433 判定里是完全不同的含义，混同会让"新基金没有 3 年记录"
    被当成"3 年收益 0%"，反而更容易通过。

    `data_as_of` 优先级：显式入参 > 上游 item 的日期字段 > 抓取日 `as_of`。
    """
    windows: dict[str, WindowRank] = {}
    for name, (_suffix, ret_field, rank_prefix) in WINDOW_FIELDS.items():
        windows[name] = WindowRank(
            window=name,
            ret=_to_decimal(item.get(ret_field)),
            rank=_as_int(item.get(f"rank_{rank_prefix}")),
            total=_as_int(item.get(f"rank_total_{rank_prefix}")),
            peer_avg=_to_decimal(item.get(f"peer_average_{rank_prefix}")),
        )
    return FundPeerRank(
        code=code,
        as_of=as_of,
        thscode=thscode,
        data_as_of=data_as_of or _parse_item_rank_date(item) or as_of,
        windows=windows,
        fetched_at=datetime.now(),
        raw=item,
    )


def fetch_peer_rank(
    settings: AppSettings,
    code: str,
    *,
    asset_type: str = "fund",
) -> FundPeerRank | None:
    """取一只基金的全市场同类排名。

    Returns:
        `FundPeerRank`；该基金查不到排名时返回 None（**不是异常**——
        "没有排名"是正常结果，常见于新基金）。密钥问题抛 `HithinkAuthError`。

    Raises:
        HithinkAuthError: 密钥缺失/无效（不重试）。
        HithinkError: 其他业务错误（重试后仍失败才抛）。
    """
    if not is_available(settings):
        return None

    cfg = settings.data_sources.hithink
    ds = settings.data_sources
    last_error: Exception | None = None

    for thscode in thscode_candidates(code, asset_type=asset_type):
        url = f"{cfg.base_url.rstrip('/')}{RETURNS_PATH}?thscode={thscode}"

        def _call(target_url: str = url) -> dict[str, Any] | None:
            """一次完整调用：发请求 + 拆信封。

            把解析放进重试函数内部，是为了让**限流（code=4001）也走退避重试**
            —— 该服务"不限累计次数、但按负载动态限流"，429/4001 是常态而非故障，
            直接换后缀重打只会立刻再撞一次。
            """
            payload = _http_get_json(target_url, api_key=cfg.api_key, timeout=ds.timeout_seconds)
            return _parse_payload(payload)

        try:
            # 密钥类错误用 swallow 直接抛出：重试只会白耗配额
            item = retry_call(
                _call,
                max_retries=ds.max_retries,
                limiter=GLOBAL_LIMITER,
                swallow=(HithinkAuthError,),
                what=f"同花顺同类排名 {code}({thscode})",
            )
        except HithinkAuthError:
            raise
        except Exception as exc:  # 网络/限流/业务错误：换下一个后缀再试
            last_error = exc
            logger.debug(f"同花顺 {code} 用 {thscode} 取数失败：{type(exc).__name__}: {exc}")
            continue

        if item is None:
            logger.debug(f"同花顺 {code} 用 {thscode} 无排名数据")
            continue  # 换后缀再试
        if not _item_matches_code(item, code):
            # 后缀回退偶尔会取到另一只基金的排名：绝不张冠李戴，视为无数据。
            logger.warning(f"同花顺 {code} 用 {thscode} 返回的基金代码与请求不一致，已丢弃")
            continue
        return parse_item(code, item, thscode=thscode, as_of=date.today())

    if last_error is not None:
        # 实在拿不到：只记 debug，不抛。筛选主流程不该因为外部源抖动而中断。
        logger.debug(f"同花顺 {code} 全部后缀均失败，最后错误：{last_error}")
    return None


# ---------------------------------------------------------------------------
# 落库与读取
# ---------------------------------------------------------------------------


def save_peer_ranks(settings: AppSettings, ranks: list[FundPeerRank]) -> int:
    """写入缓存表（按 code 覆盖，只留最新快照）。

    Returns:
        **实际提交的行数**（= len(ranks)）。

        不用 `upsert` 的返回值：它算的是**受影响行数**（含更新），
        而这里要报的是「本次提交了多少条快照」，两者口径不同，
        直接用 `len(ranks)` 最不会让人误读。
    """
    if not ranks:
        return 0
    rows = [r.to_row() for r in ranks]
    with transaction(settings=settings) as conn:
        # 019 迁移前的旧库 / SQLite 测试镜像可能没有 data_as_of 列：
        # 按实际列裁剪，避免"新增一列就把整条刷新链路写崩"。
        try:
            columns = {c["name"] for c in inspect(conn).get_columns("fund_peer_rank")}
        except Exception:  # 探测不到列信息时按缺列兜底，至少不因新列失败
            columns = set()
        if "data_as_of" not in columns:
            rows = [{k: v for k, v in row.items() if k != "data_as_of"} for row in rows]
        upsert(
            fund_peer_rank,
            rows,
            conflict_cols=["code"],
            conn=conn,
        )
    return len(rows)


def refresh_fund_ranks(
    settings: AppSettings,
    codes: list[str] | None = None,
    *,
    candidate_pool: Iterable[str] | None = None,
    persist: bool = True,
) -> RankRefreshReport:
    """批量刷新同类排名。这是 `afc fund rank` 的实现。

    Args:
        codes: 显式指定的代码列表（最高优先级，向后兼容 CLI 的位置参数用法）。
        candidate_pool: 选基链路的候选池代码；`codes` 为空时用它，
            避免 `codes=None` 时只能刷 `settings.watchlist.funds`。
        persist: 是否落库。

    单只失败不影响其余；没有任何密钥时立刻返回，**不发起任何网络请求**。
    上游返回的基金代码与请求不一致时视为无数据（后缀回退可能张冠李戴）。
    """
    report = RankRefreshReport()
    if not is_available(settings):
        report.reason = unavailable_reason(settings)
        return report

    if codes:
        source: Iterable[str] = codes
    elif candidate_pool is not None:
        source = candidate_pool
    else:
        source = settings.watchlist.funds
    targets: list[str] = []
    for raw in source:
        code = normalize_code(raw)
        if code and code not in targets:
            targets.append(code)
    if not targets:
        report.reason = "候选基金列表为空"
        return report

    ranks: list[FundPeerRank] = []
    for code in targets:
        try:
            rank = fetch_peer_rank(settings, code)
        except HithinkAuthError as exc:
            # 密钥问题对**所有**基金都一样，继续循环只会重复失败 → 立刻整体中止
            report.reason = f"同花顺密钥无效或缺失，已中止：{exc}"
            report.skipped.extend(targets[targets.index(code) :])
            break
        except Exception as exc:  # pragma: no cover - fetch 内部已吞掉大部分
            report.failed[code] = f"{type(exc).__name__}: {exc}"
            continue

        if rank is None:
            report.failed[code] = "未取到同类排名（可能是指数/新基金，或代码后缀不匹配）"
            continue
        if normalize_code(rank.code) != code:
            # 双保险：`fetch_peer_rank` 已在取数层校验过一次，这里防止解析层
            # 未来改动 code 来源后，把别基金的排名静默写进缓存。
            report.failed[code] = "上游返回的基金代码与请求不一致，已丢弃"
            continue
        ranks.append(rank)
        report.ok.append(code)

    if persist and ranks:
        try:
            save_peer_ranks(settings, ranks)
        except Exception as exc:
            logger.warning(f"同类排名落库失败：{type(exc).__name__}: {exc}")
            report.reason = f"取数成功但落库失败：{exc}"
    return report


def load_peer_ranks(
    settings: AppSettings,
    codes: list[str] | None = None,
    *,
    max_age_days: int | None = None,
) -> dict[str, FundPeerRank]:
    """读取**仍在保鲜期内**的同类排名。

    过期的行不返回：拿一份三个月前的排名当今天的依据，比没有更糟
    —— 它会让 4433 看起来"有数据"，而实际早已失效。

    保鲜期优先按 `data_as_of`（排名数据统计截止日）判定，缺失时回退 `as_of`
    （抓取日）。用 `SELECT *` + Python 侧按列是否存在决定用哪套口径，
    兼容 019 迁移前的旧库 / 没有新列的 SQLite 测试镜像（SQL 里不硬写列名）。

    Args:
        max_age_days: 保鲜期，缺省取配置值；传大值可把过期行一并读回，
            供调用方区分"缓存已过期"与"从没有数据"。
    """
    if not is_available(settings):
        return {}

    cfg = settings.data_sources.hithink
    days = cfg.fund_rank_max_age_days if max_age_days is None else max_age_days
    cutoff = date.today() - timedelta(days=max(0, days))

    params: dict[str, Any] = {}
    sql = "SELECT * FROM fund_peer_rank"
    if codes:
        keys = [normalize_code(c) for c in codes]
        keys = [k for k in keys if k]
        if not keys:
            return {}
        # 用参数化 IN，避免拼字符串
        placeholders = ", ".join(f":c{i}" for i in range(len(keys)))
        params.update({f"c{i}": k for i, k in enumerate(keys)})
        sql += f" WHERE code IN ({placeholders})"

    try:
        frame = read_df(text(sql), params, engine=get_engine(settings))
    except Exception as exc:
        logger.warning(f"读取同类排名缓存失败：{type(exc).__name__}: {exc}")
        return {}

    if frame is None or frame.empty:
        return {}

    result: dict[str, FundPeerRank] = {}
    for _, row in frame.iterrows():
        # 缺列（旧库 / SQLite 镜像）时 row.get 返回 None，自动回退 as_of
        as_of = _as_optional_date(row.get("as_of"))
        data_as_of = _as_optional_date(row.get("data_as_of"))
        effective = data_as_of or as_of
        if effective is None or effective < cutoff:
            continue  # 没有可用日期，或已过保鲜期：绝不拿旧排名冒充今天的依据
        result[str(row["code"])] = FundPeerRank.from_row(row)
    return result


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    # NaN 是"算不出来"的伪装，必须还原成 None
    return None if out != out else out


def _as_int(value: Any) -> int | None:
    num = _as_float(value)
    return None if num is None else int(num)


def _as_optional_date(value: Any) -> date | None:
    """宽松解析日期；缺失 / NaT / NaN / 非法值一律返回 None（**不用今天冒充**）。

    用于 `data_as_of` / `as_of` 这类可空日期：把空值解析成 `date.today()`
    会让一份没有数据日的旧排名看起来新鲜，正是 M-12 要防的错。
    `str(pd.NaT)[:10] == "NaT"`、NaN 的字符串也不是 ISO，都会落到 except 返回 None。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None
