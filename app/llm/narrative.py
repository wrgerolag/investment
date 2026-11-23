"""表述层：把结构化事实写成中文，并**用数字守卫兜住幻觉**（L3）。

定位
----
大模型只做**连接词**：把 JSON 里的数字串成人话。它不许引入新事实、新数字、
新判断。生成完之后，`number_violations()` 会把输出里出现、但输入里没有的数字
全部挑出来——一条不过，整段拒收。

为什么这条守卫比提示词重要
--------------------------
"请勿编造数字"是一句请求；`输出数字 ⊆ 输入数字` 是一条**可执行的检查**。
前者靠自觉，后者靠代码。财务文本里一个错的数字（把 13.8% 写成 18.3%）
足以让人做出相反的决定，而读者几乎不会去核对。

守卫的边界（诚实说明）
----------------------
* 只校验**阿拉伯数字**。中文数字（"三只""两天"）不参与，因为它们在行文里
  通常不是数据；模型被要求只写阿拉伯数字。
* **符号必须一致**：输入 `-13.8`、输出 `13.8` 会被拒。负号是结论的一部分，
  漏写负号的"回撤 13.8%"意思并不相同。
* 允许百分比换算：输入 `0.138` 与输出 `13.8%` 视为同一个事实。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from app.llm.prompts import PromptSpec, register_prompt

TASK_NAME = "narrative"

#: 匹配阿拉伯数字（含千分位、小数、负号）
_NUMBER_RE = re.compile(r"-?\d[\d,，\s]*(?:\.\d+)?")

#: 数字比较精度（避免 0.1+0.2 这类浮点噪声）
_PRECISION = 6


# ---------------------------------------------------------------------------
# 数字守卫（纯函数）
# ---------------------------------------------------------------------------


def _canonical(token: str) -> float | None:
    text = token.replace(",", "").replace("，", "").replace(" ", "").replace("\u3000", "")
    if not text or text in {"-", "."}:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return round(value, _PRECISION)


def extract_numbers(text: str) -> set[float]:
    """抽出文本里的全部数值（用于集合比较）。"""
    values: set[float] = set()
    for match in _NUMBER_RE.finditer(str(text or "")):
        value = _canonical(match.group(0))
        if value is not None:
            values.add(value)
    return values


def _with_percent_forms(values: set[float]) -> set[float]:
    """允许 0.138 与 13.8 互相换算（同一事实的两种写法）。"""
    expanded = set(values)
    for value in values:
        if 0 < abs(value) <= 1:
            expanded.add(round(value * 100, _PRECISION))
        if abs(value) >= 100:
            expanded.add(round(value / 100, _PRECISION))
    return expanded


def number_violations(output: str, source: str) -> list[str]:
    """返回**输出里有、输入里没有**的数字 token（空的 list 表示通过）。

    Args:
        output: 模型写的正文。
        source: 事实原文（通常是结构化 JSON 序列化后的字符串）。

    Returns:
        违规数字的原始写法（按出现顺序、去重）。
    """
    allowed = _with_percent_forms(extract_numbers(source))
    bad: list[str] = []
    seen: set[str] = set()
    for match in _NUMBER_RE.finditer(str(output or "")):
        raw = match.group(0).strip()
        value = _canonical(raw)
        if value is None:
            continue
        if value in allowed:
            continue
        if raw not in seen:
            seen.add(raw)
            bad.append(raw)
    return bad


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------

_SYSTEM = (
    "你是中文财经编辑，只负责把给定的结构化事实写成通顺的说明文字。"
    "硬规则：\n"
    "1. 只能使用事实 JSON 里出现过的数字，并且必须**原样照抄**（含正负号、小数位）；"
    "不确定就不要写数字。\n"
    "2. 不得引入 JSON 之外的事实（公司、政策、新闻、传闻都不许编）。\n"
    "3. 不预测涨跌，不给买卖建议，不评价「好/坏/该买/该卖」。\n"
    "4. 只输出正文，不要标题、不要列表、不要解释你是怎么写的。\n"
    "5. 长度 3-5 句。"
)

_USER_TEMPLATE = """事实 JSON：
{facts}

请写 3-5 句中文说明，只使用上面的数字。"""

NARRATIVE_PROMPT = PromptSpec(
    name=TASK_NAME,
    version="v1",
    system=_SYSTEM,
    user_template=_USER_TEMPLATE,
    description="把台账/日报的结构化事实写成中文（数字守卫：输出数字必须是输入的子集）",
    expects_json=False,
    cacheable=True,
)

register_prompt(NARRATIVE_PROMPT)


# ---------------------------------------------------------------------------
# 事实来源与生成
# ---------------------------------------------------------------------------


@dataclass
class NarrativeResult:
    ok: bool
    text: str = ""
    reason: str = ""
    violations: list[str] = field(default_factory=list)
    fallback: bool = False
    #: 生成这条叙述的模型与提示词版本（进库，事后可回放 / 可追责）
    model: str = ""
    prompt_version: str = ""
    cached: bool = False
    cost_cny: float = 0.0
    #: 输入事实的指纹：事实变了，旧叙述就不再是"对这批数据"的描述
    facts_sha: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "reason": self.reason,
            "violations": self.violations,
            "fallback": self.fallback,
            "model": self.model,
            "prompt_version": self.prompt_version,
            "cached": self.cached,
            "cost_cny": self.cost_cny,
            "facts_sha": self.facts_sha,
        }


def _round_facts(value: Any) -> Any:
    """把事实里的浮点噪声压掉（**发给模型之前**做，守卫也用它）。

    为什么必须做：日报 JSON 里存的是 `0.733317790373243` 这种原始浮点，
    而守卫要求"输出数字必须来自输入"，模型只能照抄 15 位小数——
    于是正文里出现 `0.733317790373243`、`10191.25804600399`，读起来像 dump。

    规则：|v| >= 10 保留 2 位（金额/点位），否则保留 4 位（比率/权重）。
    先把数字收敛，再让模型引用——**先修数据源，不要靠提示词求它"写得好看点"**。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        number = float(value)
        digits = 2 if abs(number) >= 10 else 4
        return round(number, digits)
    if isinstance(value, dict):
        return {key: _round_facts(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_round_facts(item) for item in value]
    return value


#: 发给模型的列表最多保留多少条（超出的只给条数）
_MAX_LIST_ITEMS = 12


def _compact_facts(value: Any) -> Any:
    """压缩事实：列表截断 + 浮点收敛。

    实测：某天的日报 JSON 有 15 万字符，其中 `signals` 一条就占 13 万（约 87%），
    一次叙述因此要花 **0.13 元**，而抽取 25 条新闻才 0.06 元。
    截断超长列表后，同样的调用降到几厘钱，正文质量不受影响——
    模型本来也不需要看几百条信号才能写三句话。
    """
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(item, list):
                kept = [_compact_facts(entry) for entry in item[:_MAX_LIST_ITEMS]]
                if len(item) > _MAX_LIST_ITEMS:
                    out[key] = {
                        "count": len(item),
                        "items": kept,
                        "note": f"只保留前 {_MAX_LIST_ITEMS} 条，共 {len(item)} 条",
                    }
                else:
                    out[key] = kept
            else:
                out[key] = _compact_facts(item)
        return out
    if isinstance(value, list):
        return [_compact_facts(item) for item in value[:_MAX_LIST_ITEMS]]
    return _round_facts(value)


def load_facts(settings: Any, day: date, *, engine: Any = None) -> dict[str, Any] | None:
    """取某天的结构化日报（`daily_reports.content_json`）。"""
    from sqlalchemy import text

    from app.db import fetch_one

    row = fetch_one(
        text("SELECT content_json FROM daily_reports WHERE trade_date = :day"),
        {"day": day},
        engine=engine,
    )
    if not row or not row.get("content_json"):
        return None
    try:
        payload = json.loads(row["content_json"])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def latest_report_day(settings: Any, *, engine: Any = None) -> date | None:
    """最近一份结构化日报的日期（`--date` 没给时用它当默认值）。"""
    from sqlalchemy import text

    from app.db import fetch_scalar

    value = fetch_scalar(text("SELECT MAX(trade_date) FROM daily_reports"), engine=engine)
    return value if isinstance(value, date) else None


def facts_payload(facts: dict[str, Any]) -> str:
    """事实的**规范序列化**：提示词、数字守卫、指纹三处共用同一个字符串。

    三处必须同源，否则会出现"守卫按 A 校验、指纹按 B 记录"的错位。
    """
    return json.dumps(_compact_facts(facts), ensure_ascii=False, sort_keys=True)


def facts_signature(payload: str) -> str:
    """事实指纹（前 16 位十六进制）。

    用途：日报数据被重算（补深后评分变了、信号变了）时，旧叙述描述的是**旧事实**。
    留着不说明来源等于让读者拿旧结论对新数据——指纹不一致就重新生成。
    """
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def narrate(
    settings: Any,
    day: date,
    *,
    gateway: Any = None,
    facts: dict[str, Any] | None = None,
) -> NarrativeResult:
    """生成一段说明；**数字守卫不通过就整段作废**。

    Args:
        settings: 应用配置。
        day: 归属交易日。
        gateway: 测试注入的网关门面。
        facts: 直接给事实（不传则从 daily_reports 读）。

    Returns:
        `NarrativeResult`。`ok=False` 时调用方应展示模板文本，**不要**展示 `text`。
    """
    from app.llm.gateway import LLMGateway

    facts = facts if facts is not None else load_facts(settings, day)
    if not facts:
        return NarrativeResult(ok=False, reason=f"{day} 没有结构化日报（先运行 python -m app.cli report）")

    facts_json = facts_payload(facts)
    gateway = gateway or LLMGateway(settings)
    result = gateway.complete(TASK_NAME, {"facts": facts_json}, trade_date=day)
    meta = {
        "model": getattr(result, "model", "") or "",
        "prompt_version": getattr(result, "prompt_version", "") or "",
        "cached": bool(getattr(result, "cached", False)),
        "cost_cny": float(getattr(result, "cost_cny", 0.0) or 0.0),
        "facts_sha": facts_signature(facts_json),
    }
    if not result.ok:
        return NarrativeResult(ok=False, reason=result.error, fallback=True, **meta)

    text = str(result.text or "").strip()
    if not text:
        return NarrativeResult(ok=False, reason="模型返回空文本", fallback=True, **meta)

    violations = number_violations(text, facts_json)
    if violations:
        return NarrativeResult(
            ok=False,
            text=text,
            reason=f"数字守卫拒绝：输出里出现了输入中没有的数字 {violations[:5]}",
            violations=violations,
            **meta,
        )
    return NarrativeResult(ok=True, text=text, **meta)


# ---------------------------------------------------------------------------
# 落库：让叙述和日报存在一起（L3 收尾）
# ---------------------------------------------------------------------------

#: 叙述在日报正文里的标题位置：**放在最前面**——它的作用就是替代读原始台账
NARRATIVE_HEADING = "今日要点"

_NARRATIVE_FOOTNOTE = (
    "> 这一段由大模型把本报告的数字串成中文，**不产生任何新事实**："
    "输出里的每个数字都必须在上面的结构化数据里出现过，否则整段拒收（不会写进日报）。"
)


def render_narrative_section(text: str) -> str:
    """渲染叙述段落（空文本 → 空字符串，调用方据此决定要不要插入）。"""
    body = str(text or "").strip()
    if not body:
        return ""
    return f"## {NARRATIVE_HEADING}（机器叙述 · 数字守卫已校验）\n\n{body}\n\n{_NARRATIVE_FOOTNOTE}\n"


def splice_narrative(content_md: str, section: str) -> str:
    """把叙述段落拼进日报正文：**替换旧的、插到最前面**。

    为什么要先删旧的：重算一次就多一段，日报会变成"同一天的三种说法"。
    为什么放在最前面：这一段的作用就是让人不必逐节往下读原始台账。
    """
    kept: list[str] = []
    skipping = False
    for line in (content_md or "").splitlines():
        if line.startswith("## "):
            skipping = line.startswith(f"## {NARRATIVE_HEADING}")
            if skipping:
                continue
        if skipping:
            continue
        kept.append(line)

    if not (section or "").strip():
        return "\n".join(kept).rstrip() + ("\n" if kept else "")

    index = next((i for i, line in enumerate(kept) if line.startswith("## ")), len(kept))
    merged = kept[:index] + section.rstrip().splitlines() + [""] + kept[index:]
    return "\n".join(merged).rstrip() + "\n"


def load_narrative(settings: Any, day: date, *, engine: Any = None) -> dict[str, Any] | None:
    """读回某天已入库的叙述记录。"""
    from sqlalchemy import text

    from app.db import fetch_one

    row = fetch_one(
        text("SELECT narrative_md, narrative_json, narrative_at FROM daily_reports WHERE trade_date = :day"),
        {"day": day},
        engine=engine,
    )
    if not row or not row.get("narrative_json"):
        return None
    try:
        record = json.loads(row["narrative_json"])
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    record["narrative_md"] = row.get("narrative_md") or ""
    record["narrative_at"] = row.get("narrative_at")
    return record


def save_narrative(
    settings: Any,
    day: date,
    record: dict[str, Any],
    *,
    engine: Any = None,
) -> dict[str, Any]:
    """把叙述写回日报所在的那一行，并**同步拼进正文**。

    只改叙述三列 + content_md，**不动 content_json**：正文里的叙述是给人看的，
    结构化事实是给下一次叙述当输入的——写回去守卫就失真了。

    用 `ON CONFLICT ... DO UPDATE`（而不是先 SELECT 再 UPDATE）：
    并发重算日报时不会出现"读到的行已被删除"的空转。
    """
    from sqlalchemy import text

    from app.db import get_engine, transaction

    eng = engine or get_engine(settings)
    payload = json.dumps(record, ensure_ascii=False, default=str)
    with transaction(eng) as conn:
        current_md = conn.execute(
            text("SELECT content_md FROM daily_reports WHERE trade_date = :day"), {"day": day}
        ).scalar()
        conn.execute(
            text(
                """
                INSERT INTO daily_reports (trade_date, content_md, narrative_md, narrative_json, narrative_at)
                VALUES (:day, :content, :md, :js, :at)
                ON CONFLICT (trade_date) DO UPDATE SET
                    content_md     = excluded.content_md,
                    narrative_md   = excluded.narrative_md,
                    narrative_json = excluded.narrative_json,
                    narrative_at   = excluded.narrative_at
                """
            ),
            {
                "day": day,
                "content": splice_narrative(current_md or "", record.get("narrative_md") or ""),
                "md": record.get("narrative_md") or "",
                "js": payload,
                "at": datetime.now(),
            },
        )
    return record


def narrate_and_save(
    settings: Any,
    day: date,
    *,
    force: bool = False,
    engine: Any = None,
    gateway: Any = None,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成叙述并写回日报；**已经有且事实没变就不重复花钱**。

    Returns:
        `{"status": ..., "record": {...}, "narrative_md": str}`。
        status 取值：

        * `saved`    新生成并通过守卫，已入库
        * `unchanged`已有一条通过守卫的叙述，且事实指纹一致 —— 直接复用，**不调用模型**
        * `rejected` 数字守卫拒收（整段作废）；库里若已有通过的叙述**保留不动**
        * `unavailable` 模型不可用 / 未启用（fallback）
        * `no_report`  这一天没有结构化日报
        * `error`      其他异常
    """
    try:
        facts = facts if facts is not None else load_facts(settings, day, engine=engine)
        if not facts:
            return {"status": "no_report", "record": None, "narrative_md": ""}

        signature = facts_signature(facts_payload(facts))
        existing = load_narrative(settings, day, engine=engine)
        if (
            existing
            and not force
            and existing.get("ok")
            and existing.get("facts_sha") == signature
            and (existing.get("narrative_md") or "").strip()
        ):
            existing["status"] = "unchanged"
            return {
                "status": "unchanged",
                "record": existing,
                "narrative_md": existing.get("narrative_md") or "",
            }

        result = narrate(settings, day, gateway=gateway, facts=facts)
        now = datetime.now().isoformat(timespec="seconds")

        if result.ok:
            record = result.to_dict()
            record["generated_at"] = now
            record["narrative_md"] = render_narrative_section(result.text)
            save_narrative(settings, day, record, engine=engine)
            return {"status": "saved", "record": record, "narrative_md": record["narrative_md"]}

        status = "unavailable" if result.fallback else "rejected"
        previous_md = (existing or {}).get("narrative_md") or ""
        if previous_md.strip():
            # 这次没成，但上一次通过的叙述仍然是对**当时那批事实**的有效描述。
            # 覆写成空会让"昨天还能看到的一段话"凭空消失——留着，并记下这次为什么没成。
            record = dict(existing or {})
            record["last_error"] = result.reason
            record["last_error_at"] = now
            record["last_attempt_at"] = now
            record["status"] = "kept_previous"
            save_narrative(settings, day, record, engine=engine)
            return {"status": "kept_previous", "record": record, "narrative_md": previous_md}

        # 没有可留的旧叙述：失败也落库（可审计：那天试过、为什么没成），正文里不留段落
        record = result.to_dict()
        record["generated_at"] = now
        record["narrative_md"] = ""
        save_narrative(settings, day, record, engine=engine)
        return {"status": status, "record": record, "narrative_md": ""}
    except Exception as exc:  # noqa: BLE001 - 叙述是增益，绝不能拖垮日报
        return {"status": "error", "record": None, "narrative_md": "", "reason": str(exc)}


__all__ = [
    "TASK_NAME",
    "NARRATIVE_PROMPT",
    "NARRATIVE_HEADING",
    "NarrativeResult",
    "extract_numbers",
    "number_violations",
    "facts_payload",
    "facts_signature",
    "load_facts",
    "latest_report_day",
    "load_narrative",
    "save_narrative",
    "render_narrative_section",
    "splice_narrative",
    "narrate",
    "narrate_and_save",
]
