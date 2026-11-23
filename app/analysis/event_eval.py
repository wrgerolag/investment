"""事件因子评估：IC、命中率与否决线（docs/LLM_PRD.md §7.2）。

先说清楚这个模块**能**回答什么、**不能**回答什么
------------------------------------------------
* 能：把"事件因子"和"未来 N 日基准收益"对齐，算一个**时序**相关，
  并给出样本量、近似 t 值与 p 值；把模型输出与人工标注逐条对比，算命中率。
* 不能：证明因果、给出预期收益、替代样本外测试。

两个容易混的口径（本模块**分开报**，不合并）
--------------------------------------------
* **时序 IC**（本模块 `spearman` 的默认用法）：每天一个市场级因子 f_t，
  对上未来 N 日收益 r_t。n = 有事件的天数。
* **截面 Rank IC**（需要个股级因子）：某一天内跨股票排序，对上各自未来收益。
  当前新闻绝大多数是市场级、能精确映射到个股的很少，所以 L1 **不报**这个数，
  免得用"看起来更专业"的指标掩盖样本不足。

否决线是**事先写死**的（PRD §7.2）：
事件 precision < 0.70 → 砍；|IC| 不足 0.03 → 砍。
事后改阈值等于自欺，所以这些常量只在这里定义一次，并写进结论文本。
"""

from __future__ import annotations

import csv
import json
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

#: 少于这么多天，不谈结论（与 PRD 的"样本量物理限制"一致）
MIN_DAYS = 30
#: 人工标注达到这么多条才允许下判定；PRD 的目标是 200 条
MIN_LABELS = 30
#: PRD 要求的标注目标量
TARGET_LABELS = 200
#: 事件命中率否决线
MIN_PRECISION = 0.70
#: IC 否决线
MIN_IC = 0.03
#: IC 显著性（近似）门槛：过了否决线但不显著时，判"样本不足"而不是"通过"
MAX_P_FOR_PASS = 0.10

#: 标注文件列（人工只填后 5 列）
LABEL_FIELDS: tuple[str, ...] = (
    "news_date",
    "source",
    "title",
    "summary",
    "event_type",
    "direction",
    "magnitude",
    "certainty",
    "horizon_days",
)

#: 人工标注时必须填写的列
GOLD_FIELDS: tuple[str, ...] = ("event_type", "direction", "magnitude", "certainty", "horizon_days")

#: 试验结论的合法取值（与数据库 CHECK 约束一致）
VALID_VERDICTS: frozenset[str] = frozenset({"pending", "pass", "fail", "inconclusive"})


# ---------------------------------------------------------------------------
# 统计基础
# ---------------------------------------------------------------------------


def spearman(x: Sequence[float], y: Sequence[float]) -> float | None:
    """Spearman 秩相关（用平均秩处理并列）。

    Returns:
        相关系数；样本 < 3、有缺失、或任一侧方差为 0 时返回 None。
        **None 表示"算不出来"，不是 0**——这个区别会影响结论方向。
    """
    left = pd.Series(list(x), dtype="float64")
    right = pd.Series(list(y), dtype="float64")
    mask = left.notna() & right.notna()
    left, right = left[mask], right[mask]
    if len(left) < 3:
        return None
    rank_left = left.rank(method="average")
    rank_right = right.rank(method="average")
    if float(rank_left.std(ddof=0)) == 0.0 or float(rank_right.std(ddof=0)) == 0.0:
        return None
    value = float(np.corrcoef(rank_left.to_numpy(), rank_right.to_numpy())[0, 1])
    return value if np.isfinite(value) else None


def ic_significance(ic: float | None, n: int) -> dict[str, float | None]:
    """IC 的近似显著性（t 检验 + 正态近似 p）。

    这是**近似**：日收益不独立同分布（有自相关、波动聚集），
    所以 p 值只能当量级参考，不能当判决书。报告里始终同时给 n。
    """
    if ic is None or n < 3 or abs(ic) >= 1.0:
        return {"t": None, "p": None}
    t = ic * math.sqrt((n - 2) / (1.0 - ic * ic))
    p = math.erfc(abs(t) / math.sqrt(2.0))
    return {"t": round(t, 4), "p": round(min(1.0, max(0.0, p)), 4)}


def forward_returns(closes: pd.Series, horizon: int) -> pd.Series:
    """未来 N 个交易日的收益（T 收盘 → T+N 收盘）。

    只用于**因子检验**，不是收益承诺：不含滑点、不含 T+1 成交约束。
    """
    if horizon <= 0:
        raise ValueError("horizon 必须为正整数")
    return closes.shift(-horizon) / closes - 1.0


# ---------------------------------------------------------------------------
# 事件因子
# ---------------------------------------------------------------------------


def daily_factors(
    events: Iterable[Mapping[str, Any]],
) -> dict[date, float]:
    """把事件按日期聚合成市场级因子（复用 `news_event.market_factor` 的同一套口径）。

    与 `news_factor.build_factors` 用**同一个** `MIN_EVENTS_PER_DAY`：
    只有一条事件的天，`market_factor` 恒等于 ±1.0，那是样本残缺而不是信号。
    评估若不算这一步，就会拿财经早餐的逐日汇总帖当 260 天样本去下结论。
    """
    from app.analysis.news_factor import MIN_EVENTS_PER_DAY
    from app.data.news_event import market_factor

    grouped: dict[date, list[Mapping[str, Any]]] = defaultdict(list)
    for event in events:
        day = event.get("news_date")
        if isinstance(day, pd.Timestamp):
            day = day.date()
        elif not isinstance(day, date):
            day = date.fromisoformat(str(day)[:10])
        grouped[day].append(event)

    out: dict[date, float] = {}
    for day, rows in grouped.items():
        if len(rows) < MIN_EVENTS_PER_DAY:
            continue
        value = market_factor(rows)
        if value is not None:
            out[day] = value
    return out


def load_event_rows(
    settings: Any,
    *,
    start: date | None = None,
    end: date | None = None,
    prompt_version: str | None = None,
) -> list[dict[str, Any]]:
    """读事件（可选按日期与提示词版本过滤）。"""
    from sqlalchemy import text

    from app.db import read_df

    sql = (
        "SELECT news_date, source, title, event_type, direction, magnitude, certainty,"
        " horizon_days, codes_json, prompt_version, model FROM news_event WHERE 1 = 1"
    )
    params: dict[str, Any] = {}
    if start:
        sql += " AND news_date >= :start"
        params["start"] = start
    if end:
        sql += " AND news_date <= :end"
        params["end"] = end
    if prompt_version:
        sql += " AND prompt_version = :version"
        params["version"] = prompt_version
    sql += " ORDER BY news_date, id"

    frame = read_df(text(sql), params)
    if frame.empty:
        return []
    for column in ("direction", "magnitude", "horizon_days"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce").fillna(0).astype(int)
    return frame.to_dict("records")


@dataclass
class FactorEvaluation:
    """一次因子评估的完整结论（含"能不能信"的自我判定）。"""

    n_days: int
    n_events: int
    ic: float | None
    t: float | None
    p: float | None
    horizon: int
    verdict: str
    reasons: list[str]
    factor_mean: float | None = None
    #: 方向命中率：因子符号与未来收益符号一致的天数占比（中性日不计入分母）
    hit_rate: float | None = None
    hit_days: int = 0
    neutral_days: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "样本天数": self.n_days,
            "事件条数": self.n_events,
            "IC（时序）": None if self.ic is None else round(self.ic, 4),
            "t": self.t,
            "p（近似）": self.p,
            "前视窗口（天）": self.horizon,
            "判定": self.verdict,
            "说明": self.reasons,
            "因子均值": None if self.factor_mean is None else round(self.factor_mean, 4),
            "方向命中率": None if self.hit_rate is None else round(self.hit_rate, 4),
            "有方向天数": self.hit_days,
            "中性天数": self.neutral_days,
        }


def judge_ic(ic: float | None, n_days: int, p: float | None) -> tuple[str, list[str]]:
    """按 PRD 事先写死的阈值判定；返回 (verdict, 说明)。"""
    reasons: list[str] = []
    if ic is None:
        return "inconclusive", ["算不出 IC（样本不足或因子没有变化）"]
    if n_days < MIN_DAYS:
        reasons.append(f"样本只有 {n_days} 天（少于 {MIN_DAYS}），任何结论都不可当真")
        return "inconclusive", reasons
    if ic < MIN_IC:
        if ic <= -MIN_IC:
            # L-24：显著负 IC 不是"没有信息"，而是"方向相反的强信息"——
            # 说成"无信息"会误导用户以为样本没用，实际是因子在稳定地指错方向。
            reasons.append(
                f"IC={ic:.4f} ≤ -{MIN_IC}：**反向关系**——因子方向与后续收益系统性相反；"
                "本策略不做反向（拿它反做等于承认它是反指，那不如不用）"
            )
        else:
            reasons.append(f"IC={ic:.4f} < 否决线 {MIN_IC}：没有可利用的信息含量")
        return "fail", reasons
    if p is not None and p >= MAX_P_FOR_PASS:
        reasons.append(
            f"IC={ic:.4f} 过了否决线，但 p={p:.3f} ≥ {MAX_P_FOR_PASS}："
            "看起来有效，更可能是运气（样本量不足，不是结论）"
        )
        return "inconclusive", reasons
    reasons.append(f"IC={ic:.4f} ≥ {MIN_IC} 且 p={p if p is None else round(p, 4)} < {MAX_P_FOR_PASS}")
    return "pass", reasons


def directional_hit_rate(
    factors: Sequence[float], returns: Sequence[float]
) -> tuple[float | None, int, int]:
    """方向命中率：因子符号与未来收益符号一致的比例。

    中性日（因子恰好为 0）**不计入分母**——它没有给出方向，不该当成猜错。
    这与交易台账里"未成交不计入胜率"是同一条原则。

    Returns:
        (命中率, 有方向的天数, 中性天数)；没有有方向的天数时命中率为 None。
    """
    directional = [
        (factor, ret)
        for factor, ret in zip(factors, returns, strict=False)
        if factor != 0
    ]
    if not directional:
        return None, 0, len(list(factors))
    hits = sum(1 for factor, ret in directional if (factor > 0) == (ret > 0))
    return hits / len(directional), len(directional), len(list(factors)) - len(directional)


def evaluate_event_factor(
    settings: Any,
    *,
    start: date | None = None,
    end: date | None = None,
    horizon: int = 5,
    prompt_version: str | None = None,
    benchmark: str | None = None,
) -> FactorEvaluation:
    """评估事件因子：时序 IC + 显著性 + 否决线判定。

    因子定义：每日 `market_factor`（-1..1），且当天事件数 ≥ `MIN_EVENTS_PER_DAY`
    （与 `news_factor` 同一口径，见 `daily_factors`）。
    收益定义：基准指数 T 收盘 → T+horizon 收盘。
    只在**两侧都有值**的日期上计算，n 如实报告。

    提示词版本默认只取**当前版本**：同一天 v1/v2/v3/v4 的事件会同时躺在
    `news_event` 里，不过滤就是把三份作废结果一起喂进相关系数。
    """
    from app.analysis.news_factor import MIN_EVENTS_PER_DAY
    from app.analysis.prices import load_price_frame
    from app.data.news_event import NEWS_EVENT_PROMPT

    benchmark = benchmark or getattr(getattr(settings, "simulation", None), "benchmark", None) or "000300"
    events = load_event_rows(
        settings, start=start, end=end, prompt_version=prompt_version or NEWS_EVENT_PROMPT.version
    )
    factors = daily_factors(events)
    if not factors:
        return FactorEvaluation(
            0,
            0,
            None,
            None,
            None,
            horizon,
            "inconclusive",
            [f"提示词 {NEWS_EVENT_PROMPT.version} 下没有「当天 ≥ {MIN_EVENTS_PER_DAY} 条事件」的样本天"],
        )

    # 前视窗口需要看到 end 之后的价格，所以这里只给 start，不给 end
    frame = load_price_frame(settings, benchmark, start=start)
    if frame is None or frame.empty:
        return FactorEvaluation(
            len(factors), len(events), None, None, None, horizon, "inconclusive",
            [f"取不到基准 {benchmark} 的行情，先运行 sync"],
        )

    closes = frame.set_index("trade_date")["close"].sort_index()
    forward = forward_returns(closes, horizon)

    xs: list[float] = []
    ys: list[float] = []
    for day, factor in sorted(factors.items()):
        stamp = pd.Timestamp(day)
        if stamp not in forward.index:
            continue
        ret = forward.loc[stamp]
        if pd.isna(ret):
            continue
        if end is not None and day > end:
            continue
        xs.append(factor)
        ys.append(float(ret))

    ic = spearman(xs, ys)
    stats = ic_significance(ic, len(xs))
    verdict, reasons = judge_ic(ic, len(xs), stats["p"] if stats["p"] is None else float(stats["p"]))

    # 方向命中率：给非专业人士看的那句话（"看涨时后来涨了吗"）
    hit_rate, hit_days, neutral_days = directional_hit_rate(xs, ys)

    # **第二条否决线（M-26）**：README:1494 与本模块文档都承诺
    # "IC < 0.03 砍、命中率 < 0.70 砍"，但早先命中率只当展示字段，
    # 判定完全由 judge_ic 说了算——存在 IC≥0.03 但方向命中率 40% 的
    # 组合被判 pass，D 账户闸门因此放行一个"整体相关但方向老猜错"的因子。
    # 两条线是**并列必要条件**：IC 过线只说明"有关联"，命中率才说明
    # "方向对不对"，而 D 账户是拿方向去调仓的。
    if verdict == "pass":
        if hit_rate is None:
            # 算不出方向命中率（没有有方向的样本天）→ fail-closed 降级
            verdict = "inconclusive"
            reasons.append("方向命中率无法计算（没有有方向的样本天），按未过线处理")
        elif hit_rate < MIN_PRECISION:
            verdict = "fail"
            reasons.append(
                f"方向命中率 {hit_rate:.3f} < 否决线 {MIN_PRECISION}："
                "看涨说涨、看跌说跌的占比不够，方向不可用"
            )
        else:
            reasons.append(f"方向命中率 {hit_rate:.3f} ≥ {MIN_PRECISION}")
    elif verdict == "fail" and hit_rate is not None:
        reasons.append(f"（参考）方向命中率 {hit_rate:.3f}")

    return FactorEvaluation(
        n_days=len(xs),
        n_events=len(events),
        ic=ic,
        t=None if stats["t"] is None else float(stats["t"]),
        p=None if stats["p"] is None else float(stats["p"]),
        horizon=horizon,
        verdict=verdict,
        reasons=reasons,
        factor_mean=float(np.mean(xs)) if xs else None,
        hit_rate=hit_rate,
        hit_days=hit_days,
        neutral_days=neutral_days,
    )


# ---------------------------------------------------------------------------
# 人工标注：模板、读取、对比
# ---------------------------------------------------------------------------


def write_label_template(
    settings: Any,
    *,
    start: date,
    end: date,
    limit: int = 200,
    path: str | Path,
) -> int:
    """导出待标注 CSV（按重要度降序取前 N 条；标注列留空）。

    为什么要人工标注：模型的"命中率"只能靠**独立标注**衡量。
    用模型自己的输出当标准，等于让考生自己出卷子。
    """
    from sqlalchemy import text

    from app.db import read_df

    frame = read_df(
        text(
            """
            SELECT news_date, source, title, COALESCE(summary, '') AS summary
            FROM news_items
            WHERE news_date BETWEEN :start AND :end
            ORDER BY importance DESC, news_date DESC, id
            LIMIT :limit
            """
        ),
        {"start": start, "end": end, "limit": max(1, int(limit))},
    )
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = frame.to_dict("records") if not frame.empty else []
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(LABEL_FIELDS))
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in LABEL_FIELDS})
    return len(rows)


def read_labels(path: str | Path) -> list[dict[str, Any]]:
    """读标注文件。

    只接受**标注字段齐全**的行：类型填了但方向空着的行是"半成品"，
    混进分母会虚高命中率。宁可少算，不要算错。
    """
    rows: list[dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        for raw in csv.DictReader(handle):
            if not all(str(raw.get(key) or "").strip() for key in GOLD_FIELDS):
                continue
            rows.append({key: (raw.get(key) or "").strip() for key in LABEL_FIELDS})
    return rows


def compare_fields(gold: Mapping[str, Any], pred: Mapping[str, Any], source_text: str) -> dict[str, bool]:
    """逐字段比对（gold 是人工标注，pred 是模型输出）。"""
    from app.data.news_event import evidence_ok

    return {
        "type": str(gold.get("event_type")) == str(pred.get("event_type")),
        "direction": str(gold.get("direction")) == str(pred.get("direction")),
        "magnitude": str(gold.get("magnitude")) == str(pred.get("magnitude")),
        "certainty": str(gold.get("certainty")) == str(pred.get("certainty")),
        "evidence": evidence_ok(str(pred.get("evidence_span") or ""), source_text),
    }


def aggregate_comparisons(items: Iterable[Mapping[str, bool]]) -> dict[str, Any]:
    """汇总命中率；核心指标是 **type ∧ direction 都对的占比**（PRD 的定义）。"""
    rows = list(items)
    n = len(rows)
    if not n:
        return {
            "n": 0,
            "precision": None,
            "type_accuracy": None,
            "direction_accuracy": None,
            "magnitude_agreement": None,
            "certainty_agreement": None,
            "evidence_rate": None,
            "verdict": "inconclusive",
            "reasons": ["没有已标注的样本"],
        }

    def rate(key: str) -> float:
        return sum(1 for row in rows if row.get(key)) / n

    precision = sum(1 for row in rows if row.get("type") and row.get("direction")) / n
    reasons: list[str] = []
    if n < MIN_LABELS:
        verdict = "inconclusive"
        reasons.append(
            f"只有 {n} 条标注（少于 {MIN_LABELS}），达不到 PRD 要求的 {TARGET_LABELS} 条，先别下结论"
        )
    elif precision < MIN_PRECISION:
        verdict = "fail"
        reasons.append(f"命中率 {precision:.3f} < 否决线 {MIN_PRECISION}")
    else:
        verdict = "pass"
        if n < TARGET_LABELS:
            reasons.append(f"标注 {n} 条，未达 PRD 的 {TARGET_LABELS} 条（结论偏早）")
        reasons.append(f"命中率 {precision:.3f} ≥ {MIN_PRECISION}")

    return {
        "n": n,
        "precision": round(precision, 4),
        "type_accuracy": round(rate("type"), 4),
        "direction_accuracy": round(rate("direction"), 4),
        "magnitude_agreement": round(rate("magnitude"), 4),
        "certainty_agreement": round(rate("certainty"), 4),
        "evidence_rate": round(rate("evidence"), 4),
        "verdict": verdict,
        "reasons": reasons,
    }


def score_labels(
    settings: Any,
    rows: Sequence[Mapping[str, Any]],
    *,
    gateway: Any = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """对标注集跑一遍模型，算命中率（需要启用大模型；不写库）。"""
    from app.data.news_event import TASK_NAME, coerce_event_payload
    from app.llm.gateway import LLMGateway

    gateway = gateway or LLMGateway(settings)
    selected = list(rows)[: int(limit)] if limit else list(rows)
    comparisons: list[dict[str, bool]] = []
    fallbacks = 0
    invalid = 0
    details: list[dict[str, Any]] = []

    for row in selected:
        source_text = f"{row.get('title') or ''}\n{row.get('summary') or ''}"
        result = gateway.complete(
            TASK_NAME,
            {"title": str(row.get("title") or ""), "summary": str(row.get("summary") or "（无摘要）")},
        )
        if not result.ok:
            fallbacks += 1
            continue
        try:
            pred = coerce_event_payload(result.payload)
        except ValueError:
            invalid += 1
            continue
        comparison = compare_fields(row, pred, source_text)
        comparisons.append(comparison)
        details.append(
            {
                "title": str(row.get("title") or "")[:60],
                "gold": f"{row.get('event_type')}/{row.get('direction')}",
                "pred": f"{pred['event_type']}/{pred['direction']}",
                **{key: bool(value) for key, value in comparison.items()},
            }
        )

    metrics = aggregate_comparisons(comparisons)
    metrics["fallbacks"] = fallbacks
    metrics["invalid"] = invalid
    metrics["details"] = details
    return metrics


def record_trial(
    settings: Any,
    *,
    hypothesis: str,
    subject: str = "",
    config: Mapping[str, Any] | None = None,
    result: Mapping[str, Any] | None = None,
    verdict: str = "pending",
    notes: str = "",
) -> int:
    """把一次试验登记进 `research_trial`（只追加，不覆盖）。

    Args:
        subject: 试验对象（如 `news_event`）。闸门（`factor_approved`）只认
            `subject + verdict='pass'` 的组合——写在 hypothesis 里的自由文本不算数。

    为什么要强制登记：**不登记的试验等于没做过**。反复"随便试试"再挑最好那个，
    是个人投资里最隐蔽的过拟合来源——它让 p 值失去意义，而你完全感觉不到。
    """
    from sqlalchemy import insert

    from app.db import get_engine
    from app.models import research_trial

    verdict = str(verdict or "pending")
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"verdict 必须是 {sorted(VALID_VERDICTS)}，收到 {verdict!r}")
    row = {
        "hypothesis": str(hypothesis)[:4000],
        "subject": (str(subject)[:64] or None) if subject else None,
        "config_json": json.dumps(dict(config or {}), ensure_ascii=False, default=str),
        "result_json": json.dumps(dict(result or {}), ensure_ascii=False, default=str),
        "verdict": verdict,
        "notes": (str(notes)[:2000] or None) if notes else None,
    }
    # 用 RETURNING 拿真实 id：psycopg 对批量 INSERT 返回 rowcount=-1，
    # 直接用它当 id 会得到 -1，然后你就在库里找不到这条试验了。
    with get_engine(settings).begin() as conn:
        return int(conn.execute(insert(research_trial).values(**row).returning(research_trial.c.id)).scalar_one())


__all__ = [
    "MIN_DAYS",
    "MIN_LABELS",
    "TARGET_LABELS",
    "MIN_IC",
    "MIN_PRECISION",
    "VALID_VERDICTS",
    "LABEL_FIELDS",
    "GOLD_FIELDS",
    "FactorEvaluation",
    "spearman",
    "ic_significance",
    "forward_returns",
    "directional_hit_rate",
    "daily_factors",
    "load_event_rows",
    "judge_ic",
    "evaluate_event_factor",
    "write_label_template",
    "read_labels",
    "compare_fields",
    "aggregate_comparisons",
    "score_labels",
    "record_trial",
]
