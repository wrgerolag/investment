"""新闻事件抽取（L1，docs/LLM_PRD.md §7）：把一条新闻变成可复核的结构化事实。

它回答的问题
------------
"这条新闻**说了什么**"——类型、方向、量级、确定性、时间尺度、涉及实体。
它**不回答**"这意味着什么"：没有目标价、没有买卖建议、没有仓位。

三道闸门（缺一不可）
--------------------
1. **结构校验**（`coerce_event_payload`）：枚举必须合法，数值必须可解释。
   不合法 → 网关判为坏响应，**降级且不写缓存**。
2. **引用校验**（`evidence_ok`）：`evidence_span` 必须是原文的**连续子串**
   （只做空白与全半角归一化）。引用对不上 → 整条丢弃。
   这是防"模型编造一句没说过的话"的最后一道闸——比任何提示词技巧都可靠。
3. **版本与模型写进主键**：同一新闻、同一 `prompt_version` 只抽一次；
   换提示词 = 新的一行。历史结论永远不会被悄悄覆盖。

为什么只做**精确**实体映射
---------------------------
新闻写"华能国际"，库里的 `instruments.name` 也是"华能国际"→ 映射成功。
但新闻写"华能"、"华能国际电力股份"就映射不上。这里**不做模糊匹配**：
错映射比不映射危险得多（会把利空记到另一只股票头上）。
映射不上就留空数组，`entities_json` 里仍保留原名，供人工与后续版本处理。
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from loguru import logger

from app.llm.prompts import PromptSpec, register_prompt
from app.llm.types import sha256_hex

# ---------------------------------------------------------------------------
# 词表（模型输出必须落在这些集合里）
# ---------------------------------------------------------------------------

#: 事件类型：与 `app/data/news.py` 的关键词分类对齐，便于新旧两套口径对比
EVENT_TYPES: tuple[str, ...] = (
    "货币政策",
    "财政政策",
    "监管政策",
    "宏观经济",
    "海外市场",
    "行业动态",
    "资金面",
    "公司公告",
    "其他",
)

#: 确定性——这是关键词打分**做不到**的那件事
CERTAINTIES: tuple[str, ...] = ("confirmed", "rumor", "analyst", "unknown")

#: 对 A 股整体的方向（不是个股方向）
DIRECTIONS: tuple[int, ...] = (-1, 0, 1)

#: 影响量级
MAGNITUDES: tuple[int, ...] = (1, 2, 3)

#: 预期影响的时间尺度（天）
HORIZONS: tuple[int, ...] = (1, 5, 20, 60)

#: 确定性权重：传闻不该和"已宣布"同权
#: （confirmed 1.0 / analyst 0.6 / unknown 0.5 / rumor 0.3）
CERTAINTY_WEIGHT: dict[str, float] = {
    "confirmed": 1.0,
    "analyst": 0.6,
    "unknown": 0.5,
    "rumor": 0.3,
}

#: 引用最短长度（太短的"引用"没有校验意义，比如一个逗号）
MIN_EVIDENCE_CHARS = 4

#: 任务名（与 `PROMPTS` 注册表、缓存键、审计表共用）
TASK_NAME = "news_event"


class EventValidationError(ValueError):
    """事件结构不合法或引用对不上原文（**这条事件不采纳**）。"""


# ---------------------------------------------------------------------------
# 提示词（L1 v1，docs/LLM_PRD.md 附录 A）
# ---------------------------------------------------------------------------

_SYSTEM = """你是 A 股新闻事实抽取器。只输出一个 JSON 对象，不要解释、不要建议、不要预测点位。

判断分两步（只在心里做，不要输出过程）：
1) 相关性：这条新闻会不会影响 A 股（上市公司 / 行业 / 整体市场）？
   纯海外、纯回顾、纯科普、信息不足 → 无关，direction=0。
2) 方向：若相关，它让 A 股投资者更乐观还是更悲观？
   - 放松、支持、超预期增长、回购增持、成本下降 → +1
   - 收紧、处罚、下调、违约、大额减持、不及预期 → -1
   - 只有"说不清利弊"或"确实无关"才填 0。**全部填 0 等于没有信息，是错误答案。**
   方向是对 A 股整体的，不是对新闻主体的：美国 PPI 超预期对 A 股是利空；韩国电池厂被下调，
   要看 A 股电池链有没有传导，没有传导就填 0。

magnitude：3=全局或制度性（降准降息、印花税、监管重大转向）；2=行业级或明确增量（行业政策、
龙头业绩大幅超预期）；1=单公司常规事项、观点评论、影响有限。
certainty：confirmed=已发生/已宣布；analyst=机构预测或研报观点；rumor=据称/或将/有望/传闻；
unknown=无法判断。
horizon_days：1=次日情绪；5=一周；20=一个月；60=季度以上。
entities：只写公司简称或行业名（如"新洁能""券商"），不写人名、不写媒体或券商名称；没有就 []。
evidence_span：必须从当前这条新闻的标题或摘要里**原文连续摘抄**，一字不改，≤60 字。

两条校准规则（这两类最容易判错）：
A. 看的是**盈利预期的变化**，不是"这事办成了"：定增获批、项目投产、合资设立、IPO 过会——
   本身不改变盈利预期，direction=0、magnitude=1；只有给了明确的增量数据（净利预增 xx%、
   产能翻倍、订单金额）才按利好/利空判。
B. 汇总类新闻（"晚间新闻精选""早报""盘中大事"）含多条消息：只按其中最具体、对 A 股影响
   最大的那一条判断；如果每条都不具体，direction=0、event_type=其他。

示例（输入 → 输出；示例里的 evidence_span 只是展示格式，必须从**当前**新闻里摘抄）：

1) 标题：央行宣布下调存款准备金率0.5个百分点
{"event_type":"货币政策","direction":1,"magnitude":3,"certainty":"confirmed","horizon_days":20,"entities":[],"evidence_span":"央行宣布下调存款准备金率0.5个百分点"}

2) 标题：某公司实控人因涉嫌内幕交易被立案调查
{"event_type":"公司公告","direction":-1,"magnitude":2,"certainty":"confirmed","horizon_days":5,"entities":["某公司"],"evidence_span":"某公司实控人因涉嫌内幕交易被立案调查"}

3) 标题：机构研报：券商板块PB处于近十年5%分位，看好估值修复
{"event_type":"行业动态","direction":1,"magnitude":1,"certainty":"analyst","horizon_days":20,"entities":["券商"],"evidence_span":"券商板块PB处于近十年5%分位"}

4) 标题：美国9月PPI同比增长6.3%，远超市场预期
{"event_type":"海外市场","direction":-1,"magnitude":1,"certainty":"confirmed","horizon_days":5,"entities":[],"evidence_span":"美国9月PPI同比增长6.3%，远超市场预期"}

5) 标题：美元指数小幅上涨0.1%
{"event_type":"海外市场","direction":0,"magnitude":1,"certainty":"confirmed","horizon_days":1,"entities":[],"evidence_span":"美元指数小幅上涨0.1%"}

6) 标题：某公司向特定对象发行股票获证监会同意注册批复
{"event_type":"公司公告","direction":0,"magnitude":1,"certainty":"confirmed","horizon_days":5,"entities":["某公司"],"evidence_span":"某公司向特定对象发行股票获证监会同意注册批复"}"""

_USER_TEMPLATE = """请从下面这条新闻中抽取事实。

标题：{title}
摘要：{summary}

只输出这个 JSON（不要加任何其它文字）：
{{"event_type": "其他", "direction": 0, "magnitude": 1, "certainty": "unknown", "horizon_days": 5, "entities": [], "evidence_span": "原文中的一句话"}}

字段取值（所有字段都必须给值，不能为 null）：
- event_type ∈ 货币政策|财政政策|监管政策|宏观经济|海外市场|行业动态|资金面|公司公告|其他
- direction ∈ -1|0|1        magnitude ∈ 1|2|3
- certainty ∈ confirmed|analyst|rumor|unknown
- horizon_days ∈ 1|5|20|60
- entities ∈ 字符串数组（没有就 []）
- evidence_span：从上面标题或摘要里原样摘抄的一句（≤60 字）"""


def _get_int(value: Any, field_name: str) -> int:
    """把数字或数字字符串转成 int（模型常把 1 写成 "1"）。"""
    if isinstance(value, bool):
        raise EventValidationError(f"{field_name} 不能是布尔值：{value!r}")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    try:
        return int(text)
    except ValueError:
        try:
            return int(float(text))
        except ValueError as exc:
            raise EventValidationError(f"{field_name} 不是整数：{value!r}") from exc


def _get_span(value: Any) -> str:
    if not isinstance(value, str):
        raise EventValidationError(f"evidence_span 必须是字符串：{value!r}")
    span = value.strip().strip("「」\"'“”")
    if not span:
        raise EventValidationError("evidence_span 为空")
    return span


def coerce_event_payload(payload: Any) -> dict[str, Any]:
    """校验并把模型返回的 JSON 归一化成**事件字段**。

    只做"表示形式"的宽容（`"1"` → `1`、`" 银行 "` → `"银行"`），
    不做"语义"的宽容：不在词表里的值一律拒绝。

    Returns:
        ``{event_type, direction, magnitude, certainty, horizon_days, entities, evidence_span}``

    Raises:
        EventValidationError: 任一字段不合法。
    """
    if not isinstance(payload, Mapping):
        raise EventValidationError(f"返回的不是 JSON 对象：{type(payload).__name__}")

    event_type = str(payload.get("event_type") or "").strip()
    if event_type not in EVENT_TYPES:
        raise EventValidationError(f"event_type 不在词表里：{event_type!r}")

    direction = _get_int(payload.get("direction", 0), "direction")
    if direction not in DIRECTIONS:
        raise EventValidationError(f"direction 必须是 -1/0/1，收到 {direction}")

    magnitude = _get_int(payload.get("magnitude", 1), "magnitude")
    if magnitude not in MAGNITUDES:
        raise EventValidationError(f"magnitude 必须是 1/2/3，收到 {magnitude}")

    certainty = str(payload.get("certainty") or "unknown").strip().lower()
    if certainty not in CERTAINTIES:
        raise EventValidationError(f"certainty 不在词表里：{certainty!r}")

    horizon = _get_int(payload.get("horizon_days", 5), "horizon_days")
    if horizon not in HORIZONS:
        raise EventValidationError(f"horizon_days 必须是 1/5/20/60，收到 {horizon}")

    return {
        "event_type": event_type,
        "direction": direction,
        "magnitude": magnitude,
        "certainty": certainty,
        "horizon_days": horizon,
        "entities": _coerce_entities(payload.get("entities")),
        "evidence_span": _get_span(payload.get("evidence_span")),
    }


def _coerce_entities(value: Any) -> list[str]:
    """实体列表归一化：接受数组，也接受"银行,地产"这种逗号串。"""
    if value is None:
        return []
    if isinstance(value, str):
        items: Iterable[Any] = re.split(r"[,，、;；/|]+", value)
    elif isinstance(value, (list, tuple, set)):
        items = value
    else:
        raise EventValidationError(f"entities 必须是数组或字符串：{type(value).__name__}")

    out: list[str] = []
    for item in items:
        name = str(item).strip().strip("「」\"'“”")
        if not name or name in out:
            continue
        out.append(name[:32])
        if len(out) >= 10:  # 一条新闻涉及几十个实体是不可能的，超了就是模型在乱写
            break
    return out


# ---------------------------------------------------------------------------
# 引用校验
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """归一化后再比对：NFKC（全角→半角）、去所有空白、英文小写。

    为什么不做更激进的归一化：中文标点差异（，vs ,）在 NFKC 里已经处理；
    再往下做同义词替换，就等于允许"改写"，那引用校验也就失去意义了。
    """
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = re.sub(r"\s+", "", value)
    return value.casefold()


def evidence_ok(span: str, source_text: str) -> bool:
    """引用是否真的来自原文（归一化后的连续子串）。

    Args:
        span: 模型声称的原文摘抄。
        source_text: 标题 + 摘要的原文。
    """
    normalized_span = normalize_text(span)
    if len(normalized_span) < MIN_EVIDENCE_CHARS:
        return False
    return normalized_span in normalize_text(source_text)


# ---------------------------------------------------------------------------
# 实体映射（只做精确匹配）
# ---------------------------------------------------------------------------


def map_entities(entities: Iterable[str], name_to_code: Mapping[str, str]) -> list[str]:
    """把实体名映射到代码：**只认精确匹配**，不做模糊匹配。

    错映射比不映射危险：把"华能"错配到另一家公司，等于把利空记到别人头上。
    """
    codes: list[str] = []
    for raw in entities:
        name = str(raw).strip()
        if not name:
            continue
        code = name_to_code.get(name)
        if code and code not in codes:
            codes.append(str(code))
    return codes


# ---------------------------------------------------------------------------
# 事件对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NewsEvent:
    """一条被采纳的事件（结构已校验、引用已验证）。"""

    news_id: int | None
    news_date: date
    source: str
    title: str
    title_hash: str
    event_type: str
    direction: int
    magnitude: int
    certainty: str
    horizon_days: int
    entities: list[str]
    codes: list[str]
    evidence_span: str
    model: str
    prompt_version: str

    def to_row(self) -> dict[str, Any]:
        return {
            "news_id": self.news_id,
            "news_date": self.news_date,
            "source": self.source,
            "title_hash": self.title_hash,
            "title": self.title[:512],
            "event_type": self.event_type,
            "direction": self.direction,
            "magnitude": self.magnitude,
            "certainty": self.certainty,
            "horizon_days": self.horizon_days,
            "entities_json": json.dumps(self.entities, ensure_ascii=False),
            "codes_json": json.dumps(self.codes, ensure_ascii=False),
            "evidence_span": self.evidence_span[:200],
            "model": self.model[:64],
            "prompt_version": self.prompt_version[:32],
        }


def build_event(
    item: Mapping[str, Any],
    payload: Any,
    *,
    model: str,
    prompt_version: str,
    name_to_code: Mapping[str, str] | None = None,
) -> NewsEvent:
    """把"一条新闻 + 模型 JSON"拼成事件；引用对不上就抛错。

    Raises:
        EventValidationError: 结构不合法，或 `evidence_span` 不是原文子串。
    """
    data = coerce_event_payload(payload)
    source_text = f"{item.get('title') or ''}\n{item.get('summary') or ''}"
    if not evidence_ok(data["evidence_span"], source_text):
        raise EventValidationError(f"引用不在原文里：{data['evidence_span'][:30]}")

    title = str(item.get("title") or "")
    raw_id = item.get("id")
    return NewsEvent(
        news_id=int(raw_id) if raw_id is not None else None,
        news_date=_as_date(item.get("news_date")),
        source=str(item.get("source") or "")[:48],
        title=title,
        title_hash=sha256_hex(title),
        event_type=data["event_type"],
        direction=int(data["direction"]),
        magnitude=int(data["magnitude"]),
        certainty=str(data["certainty"]),
        horizon_days=int(data["horizon_days"]),
        entities=list(data["entities"]),
        codes=map_entities(data["entities"], name_to_code or {}),
        evidence_span=data["evidence_span"],
        model=str(model),
        prompt_version=str(prompt_version),
    )


def _as_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    text = str(value)
    return date.fromisoformat(text[:10])


# ---------------------------------------------------------------------------
# 因子聚合（确定性，可单测）
# ---------------------------------------------------------------------------


def event_strength(magnitude: int, certainty: str) -> float:
    """事件强度 = 量级 × 确定性权重（不算方向）。"""
    level = max(1, min(3, int(magnitude)))
    return level * CERTAINTY_WEIGHT.get(str(certainty), 0.5)


def market_factor(events: Iterable[Any]) -> float | None:
    """把一天的事件聚合成 **-1 到 1** 的市场级方向因子。

    * 分子 = Σ 方向 × 强度
    * 分母 = Σ 强度

    中性事件（direction=0）仍然进分母：**一堆中性新闻本身就说明"没什么事"**，
    如果把它们排除，只剩一条"降准"就会得出 +1.0 的极端值。

    没有任何事件时返回 None（"没有数据"不是"中性"，两者不能混）。
    """
    numerator = 0.0
    denominator = 0.0
    for event in events:
        strength = event_strength(_field(event, "magnitude", 1), _field(event, "certainty", "unknown"))
        numerator += float(_field(event, "direction", 0)) * strength
        denominator += strength
    if denominator <= 0:
        return None
    return max(-1.0, min(1.0, numerator / denominator))


def _field(event: Any, name: str, default: Any = None) -> Any:
    if isinstance(event, Mapping):
        return event.get(name, default)
    return getattr(event, name, default)


# ---------------------------------------------------------------------------
# 提示词注册
# ---------------------------------------------------------------------------

NEWS_EVENT_PROMPT = PromptSpec(
    name=TASK_NAME,
    # v4：补两条校准规则（常规资本运作不算利好；汇总类新闻如何取一条）。
    #     依据是 v3 实测：11 正 vs 2 负的系统性偏多，主要来自"定增获批/项目投产"被当成利好。
    version="v4",
    system=_SYSTEM,
    user_template=_USER_TEMPLATE,
    description="新闻事件抽取（类型/方向/量级/确定性/时间尺度/实体 + 原文引用）",
    expects_json=True,
    cacheable=True,
    validator=coerce_event_payload,
)

register_prompt(NEWS_EVENT_PROMPT)


# ---------------------------------------------------------------------------
# 数据库读写
# ---------------------------------------------------------------------------


def load_news_items(settings: Any, day: date) -> list[dict[str, Any]]:
    """取某天的新闻（按重要度降序）。"""
    from sqlalchemy import text

    from app.db import read_df

    frame = read_df(
        text(
            """
            SELECT id, news_date, source, title, summary, importance
            FROM news_items WHERE news_date = :day
            ORDER BY importance DESC, id
            """
        ),
        {"day": day},
    )
    return frame.to_dict("records") if not frame.empty else []


def load_extracted_keys(settings: Any, day: date, prompt_version: str) -> set[tuple[str, str]]:
    """某天已经被当前提示词版本抽取过的 (source, title_hash)。"""
    from sqlalchemy import text

    from app.db import read_df

    frame = read_df(
        text(
            """
            SELECT source, title_hash FROM news_event
            WHERE news_date = :day AND prompt_version = :version
            """
        ),
        {"day": day, "version": prompt_version},
    )
    if frame.empty:
        return set()
    return {(str(row["source"]), str(row["title_hash"])) for row in frame.to_dict("records")}


def load_instrument_names(settings: Any) -> dict[str, str]:
    """实体名 -> 代码（只用于精确匹配）。

    同名时**优先股票**：同一个 name 可能同时出现在股票与基金里，
    新闻语境下几乎总是指股票。
    """
    from sqlalchemy import text

    from app.db import read_df

    frame = read_df(
        text(
            """
            SELECT code, name FROM instruments
            WHERE COALESCE(name, '') <> ''
            ORDER BY CASE asset_type WHEN 'stock' THEN 0 WHEN 'etf' THEN 1 ELSE 2 END, code
            """
        )
    )
    if frame.empty:
        return {}
    mapping: dict[str, str] = {}
    for row in frame.to_dict("records"):
        name = str(row["name"]).strip()
        if name and name not in mapping:
            mapping[name] = str(row["code"])
    return mapping


def pending_news_items(
    settings: Any, day: date, prompt_version: str, *, limit: int = 40
) -> list[dict[str, Any]]:
    """还没被当前提示词版本抽过、且按重要度排在前面的新闻。"""
    items = load_news_items(settings, day)
    if not items:
        return []
    done = load_extracted_keys(settings, day, prompt_version)
    out: list[dict[str, Any]] = []
    for item in items:
        key = (str(item["source"]), sha256_hex(str(item["title"])))
        if key in done:
            continue
        out.append(item)
        if len(out) >= max(1, int(limit)):
            break
    return out


def count_events(settings: Any, *, day: date, prompt_version: str) -> int:
    """某天、某提示词版本已有多少条事件（用于算"真正新增了几条"）。"""
    from sqlalchemy import text

    from app.db import fetch_scalar

    value = fetch_scalar(
        text(
            """
            SELECT COUNT(*) FROM news_event
            WHERE news_date = :day AND prompt_version = :version
            """
        ),
        {"day": day, "version": prompt_version},
    )
    return int(value or 0)


def save_events(settings: Any, events: list[NewsEvent]) -> int:
    """写入事件（幂等：同 (日期, 来源, 标题哈希, 提示词版本) 只写一次）。

    Returns:
        **真正新增**的条数。

        注意：`upsert()` 返回的是**受影响行数**（`DO UPDATE` 下含更新，见
        `app/db.py::upsert`），口径与「真正新增」不同，所以不拿它当新增数——
        这里与 `save_news` 一致，用「写之前有多少条 / 写之后有多少条」的差值，
        重复运行会得到 0，这正是幂等生效的正常表现。
    """
    if not events:
        return 0
    from app.db import get_engine, transaction, upsert
    from app.models import CONFLICT_KEYS, news_event

    days = {event.news_date for event in events}
    versions = {event.prompt_version for event in events}
    before = sum(count_events(settings, day=day, prompt_version=v) for day in days for v in versions)

    rows = [event.to_row() for event in events]
    with transaction(get_engine(settings)) as conn:
        upsert(news_event, rows, CONFLICT_KEYS["news_event"], conn=conn, do_nothing=True)

    after = sum(count_events(settings, day=day, prompt_version=v) for day in days for v in versions)
    return max(0, after - before)


def news_dates(settings: Any, *, start: date, end: date) -> list[date]:
    """区间内有新闻的日期（只抽有新闻的天，不空跑）。"""
    from sqlalchemy import text

    from app.db import read_df

    frame = read_df(
        text(
            """
            SELECT DISTINCT news_date FROM news_items
            WHERE news_date BETWEEN :start AND :end
            ORDER BY news_date
            """
        ),
        {"start": start, "end": end},
    )
    if frame.empty:
        return []
    return [_as_date(value) for value in frame["news_date"].tolist()]


# ---------------------------------------------------------------------------
# 抽取流程
# ---------------------------------------------------------------------------


@dataclass
class ExtractReport:
    """一次抽取的结果（诚实记账：采纳了多少、拒了多少、为什么）。"""

    trade_date: date
    candidates: int = 0
    accepted: int = 0
    rejected: int = 0
    fallback: int = 0
    written: int = 0
    codes_mapped: int = 0
    reject_reasons: Counter[str] = field(default_factory=Counter)
    fallback_reasons: Counter[str] = field(default_factory=Counter)

    def summary(self) -> dict[str, Any]:
        return {
            "日期": self.trade_date.isoformat(),
            "候选": self.candidates,
            "采纳": self.accepted,
            "丢弃（引用对不上）": self.rejected,
            "降级（模型不可用）": self.fallback,
            "入库": self.written,
            "映射到代码": self.codes_mapped,
            "丢弃原因": dict(self.reject_reasons),
            "降级原因": dict(self.fallback_reasons),
        }


def _reason_key(text: str) -> str:
    """把错误信息压成短原因（便于聚类统计）。"""
    return (str(text).split("：")[0] or str(text))[:30]


def extract_day(
    settings: Any,
    *,
    day: date,
    limit: int = 40,
    dry_run: bool = False,
    gateway: Any = None,
) -> ExtractReport:
    """抽取某一天尚未处理过的新闻。

    Args:
        settings: 应用配置。
        day: 归属交易日。
        limit: 当天最多处理多少条（成本保护；按重要度从高到低）。
        dry_run: 只算不写库（用于先看效果与成本）。
        gateway: 测试注入的网关门面。

    Returns:
        `ExtractReport`。**任何单条失败都不会中断整批**——这是旁路原则。
    """
    from app.llm.gateway import LLMGateway

    items = pending_news_items(settings, day, NEWS_EVENT_PROMPT.version, limit=limit)
    report = ExtractReport(trade_date=day, candidates=len(items))
    if not items:
        return report

    gateway = gateway or LLMGateway(settings)
    name_to_code = load_instrument_names(settings)
    events: list[NewsEvent] = []

    for item in items:
        payload = {
            "title": str(item.get("title") or ""),
            "summary": str(item.get("summary") or "（无摘要）"),
        }
        result = gateway.complete(TASK_NAME, payload, trade_date=day)
        if not result.ok:
            report.fallback += 1
            report.fallback_reasons[_reason_key(result.error)] += 1
            continue
        try:
            event = build_event(
                item,
                result.payload,
                model=result.model or "",
                prompt_version=NEWS_EVENT_PROMPT.version,
                name_to_code=name_to_code,
            )
        except EventValidationError as exc:
            report.rejected += 1
            report.reject_reasons[_reason_key(str(exc))] += 1
            continue
        events.append(event)

    report.accepted = len(events)
    report.codes_mapped = sum(1 for event in events if event.codes)
    if events and not dry_run:
        report.written = save_events(settings, events)
    logger.info(
        f"[事件抽取] {day} 候选 {report.candidates}，采纳 {report.accepted}，"
        f"丢弃 {report.rejected}，降级 {report.fallback}，入库 {report.written}"
    )
    return report


def extract_range(
    settings: Any,
    *,
    start: date,
    end: date,
    limit: int = 40,
    dry_run: bool = False,
    gateway: Any = None,
) -> list[ExtractReport]:
    """按天抽取区间内的新闻（只处理有新闻的日期）。"""
    reports: list[ExtractReport] = []
    for day in news_dates(settings, start=start, end=end):
        reports.append(extract_day(settings, day=day, limit=limit, dry_run=dry_run, gateway=gateway))
    return reports


def aggregate_reports(reports: Iterable[ExtractReport]) -> dict[str, int]:
    """把多天的报告汇总成一行（CLI 用）。"""
    total = {"candidates": 0, "accepted": 0, "rejected": 0, "fallback": 0, "written": 0}
    for report in reports:
        total["candidates"] += report.candidates
        total["accepted"] += report.accepted
        total["rejected"] += report.rejected
        total["fallback"] += report.fallback
        total["written"] += report.written
    return total


__all__ = [
    "EVENT_TYPES",
    "CERTAINTIES",
    "DIRECTIONS",
    "MAGNITUDES",
    "HORIZONS",
    "CERTAINTY_WEIGHT",
    "TASK_NAME",
    "EventValidationError",
    "NewsEvent",
    "ExtractReport",
    "NEWS_EVENT_PROMPT",
    "coerce_event_payload",
    "normalize_text",
    "evidence_ok",
    "map_entities",
    "build_event",
    "event_strength",
    "market_factor",
    "load_news_items",
    "load_extracted_keys",
    "load_instrument_names",
    "pending_news_items",
    "save_events",
    "count_events",
    "news_dates",
    "extract_day",
    "extract_range",
    "aggregate_reports",
]
