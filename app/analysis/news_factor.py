"""事件因子物化与"过线"闸门（L4）。

两个职责，都很小心
------------------
1. **物化**：把 `news_event` 按天聚合成 -1~1 的市场级方向因子，写 `news_factor`。
   聚合是**确定性函数**（`market_factor`），模型只贡献"事件"，不贡献这个数字。
2. **闸门**：判断"这个因子是否已经通过否决线"。D 账户只能在通过之后才允许存在。

为什么闸门要读数据库而不是读配置
--------------------------------
配置是"我想不想开"，数据库是"**有没有证据**"。
如果只靠 `enabled: true`，任何人都能在没跑过评估的情况下把第四个账户打开，
然后拿它的收益率去说服自己。闸门必须回答的是后一个问题。

判定口径：
* `research_trial.subject = 'news_event'` 且 `verdict = 'pass'` → 过线；
* 没有 pass → 不允许。`fail` 与 `inconclusive` 都不算。

为什么一天少于两条事件就不物化
------------------------------
`market_factor` 是 Σ方向×强度 / Σ强度。**只有一条事件时这个比值恒等于 ±1.0**
——一天里无论那一条是"降准落地"还是"某公司回购"，因子都是满格的偏多或偏空。
实测正是这样被注水的：财经早餐（`cjzc`）每个交易日只有一条汇总帖，
逐日抽出恰好一条事件，于是 260 天里 204 天的因子等于 ±1.0，
样本闸门显示"260 / 30 天，已满"，而真实可用的盘中新闻样本只有 1 天。
孤零零一条不构成"当天消息面偏多/偏空"这个判断，所以它不是样本，是残缺。
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from loguru import logger

#: 市场级方向因子的名字（D 策略读的就是它）
FACTOR_MARKET_DIR = "market_dir"

#: 闸门看的试验对象
GATE_SUBJECT = "news_event"

#: 一天至少要这么多条事件才物化成因子（理由见模块文档：单条恒等于 ±1.0）
MIN_EVENTS_PER_DAY = 2

#: 一条 pass 记录的**最长有效期**（自然日，L-29）。
#: 事件因子的有效性依赖提示词版本与市场结构；一年后必须重新评估，
#: 不能拿历史 pass 永久打开 D 账户。
PASS_MAX_AGE_DAYS = 365


@dataclass(frozen=True)
class FactorBuildReport:
    days: int
    events: int
    source_version: str
    #: 因"当天事件数 < MIN_EVENTS_PER_DAY"被剔除的天数（如实报，不静默丢）
    skipped_days: int = 0
    #: 因新口径被删掉的历史因子行（派生表可重算，原始事件行一条不动）
    pruned_days: int = 0

    def summary(self) -> dict[str, object]:
        return {
            "物化天数": self.days,
            "参与事件": self.events,
            "来源版本": self.source_version,
            "剔除天数(事件不足2条)": self.skipped_days,
            "清理历史行": self.pruned_days,
        }


def group_events_by_day(rows: list[dict]) -> dict[date, list[dict]]:
    """把事件按归属日期分组（`news_date` 可能是 date 也可能是字符串）。"""
    grouped: dict[date, list[dict]] = defaultdict(list)
    for row in rows:
        day = row.get("news_date")
        if not isinstance(day, date):
            day = date.fromisoformat(str(day)[:10])
        grouped[day].append(row)
    return grouped


def factor_rows_from_days(
    grouped: dict[date, list[dict]],
    *,
    version: str,
    min_events: int = MIN_EVENTS_PER_DAY,
) -> tuple[list[dict], int]:
    """按"当天事件数达标"筛出要物化的因子行，返回 (行, 被剔除的天数)。"""
    from app.data.news_event import market_factor

    factor_rows: list[dict] = []
    skipped_days = 0
    for day in sorted(grouped):
        if len(grouped[day]) < min_events:
            skipped_days += 1
            continue
        value = market_factor(grouped[day])
        if value is None:
            continue
        factor_rows.append(
            {
                "trade_date": day,
                "factor": FACTOR_MARKET_DIR,
                "value": round(float(value), 6),
                "n_events": len(grouped[day]),
                "source_version": f"news_event@{version}",
            }
        )
    return factor_rows, skipped_days


def build_factors(
    settings: object,
    *,
    start: date | None = None,
    end: date | None = None,
    prompt_version: str | None = None,
) -> FactorBuildReport:
    """把事件聚合成每日因子并写入 `news_factor`（幂等：按主键覆盖）。

    因子为 None 的天（当天没有事件）**不写入**——"没有数据"不是"中性 0"，
    写 0 会让策略以为"今天新闻中性"，从而做出一笔没有依据的调仓。
    当天事件不足 `MIN_EVENTS_PER_DAY` 条的整天也**不写入**（见模块文档），
    并把上一版口径留下的这类行从派生表里清掉。
    """
    from sqlalchemy import text

    from app.analysis.event_eval import load_event_rows
    from app.data.news_event import NEWS_EVENT_PROMPT
    from app.db import get_engine, transaction, upsert
    from app.models import news_factor

    version = prompt_version or NEWS_EVENT_PROMPT.version
    rows = load_event_rows(settings, start=start, end=end, prompt_version=version)
    factor_rows, skipped_days = factor_rows_from_days(group_events_by_day(rows), version=version)

    written = 0
    pruned = 0
    source_version_label = f"news_event@{version}"
    with transaction(get_engine(settings)) as conn:
        if factor_rows:
            written = upsert(
                news_factor,
                factor_rows,
                ["trade_date", "factor", "source_version"],
                conn=conn,
            )
        # 口径收紧后，旧规里那些"一天一条事件 → 因子恒 ±1.0"的行不再算样本。
        # news_factor 是**派生表**（由 news_event 重算而来），删它不丢原始数据；
        # 留着的话闸门会继续把这批注水行计入样本天数。
        result = conn.execute(
            text(
                "DELETE FROM news_factor"
                " WHERE factor = :factor AND source_version = :version AND n_events < :minimum"
            ),
            {"factor": FACTOR_MARKET_DIR, "version": source_version_label, "minimum": MIN_EVENTS_PER_DAY},
        )
        pruned = int(getattr(result, "rowcount", 0) or 0)

    logger.info(
        f"[事件因子] 物化 {len(factor_rows)} 天（事件 {len(rows)} 条，写入受影响 {written} 行），"
        f"剔除 {skipped_days} 天（当天事件不足 {MIN_EVENTS_PER_DAY} 条），清理历史行 {pruned} 条"
    )
    return FactorBuildReport(
        days=len(factor_rows),
        events=len(rows),
        source_version=source_version_label,
        skipped_days=skipped_days,
        pruned_days=pruned,
    )


def sample_days(settings: object, *, source_version: str | None = None) -> int:
    """**唯一**的"有事件的天数"口径。

    闸门、消息面页 KPI、评估结论必须读同一个数，否则会出现
    "页面说样本已满、评估说样本不足"这种自相矛盾。
    过滤 `source_version` 是因为提示词迭代（v1..v4）在同一天的行会同时留在表里，
    不过滤就会把 10-15 数成两天、并把旧版本的作废结果算进样本。
    """
    from sqlalchemy import text

    from app.data.news_event import NEWS_EVENT_PROMPT
    from app.db import fetch_scalar, get_engine

    version = source_version or f"news_event@{NEWS_EVENT_PROMPT.version}"
    value = fetch_scalar(
        text(
            "SELECT COUNT(DISTINCT trade_date) FROM news_factor"
            " WHERE factor = :factor AND source_version = :version AND n_events >= :minimum"
        ),
        {"factor": FACTOR_MARKET_DIR, "version": version, "minimum": MIN_EVENTS_PER_DAY},
        engine=get_engine(settings),
    )
    return int(value or 0)


def latest_source_version(settings: object) -> str | None:
    """最近一次物化用的来源版本（D 策略默认读它，避免混用两个版本）。"""
    from sqlalchemy import text

    from app.db import fetch_scalar

    value = fetch_scalar(
        text(
            """
            SELECT source_version FROM news_factor
            WHERE factor = :factor
            ORDER BY computed_at DESC, trade_date DESC LIMIT 1
            """
        ),
        {"factor": FACTOR_MARKET_DIR},
    )
    return str(value) if value else None


def load_factor_series(
    settings: object,
    *,
    start: date,
    end: date,
    source_version: str | None = None,
) -> dict[date, float]:
    """读一段时间的因子序列（用于回测/补跑时一次性装进内存）。"""
    from sqlalchemy import text

    from app.db import read_df

    version = source_version or latest_source_version(settings)
    if not version:
        return {}
    frame = read_df(
        text(
            """
            SELECT trade_date, value FROM news_factor
            WHERE factor = :factor AND source_version = :version
              AND trade_date BETWEEN :start AND :end
            ORDER BY trade_date
            """
        ),
        {"factor": FACTOR_MARKET_DIR, "version": version, "start": start, "end": end},
    )
    if frame.empty:
        return {}
    out: dict[date, float] = {}
    for row in frame.to_dict("records"):
        day = row["trade_date"]
        if not isinstance(day, date):
            day = date.fromisoformat(str(day)[:10])
        out[day] = float(row["value"])
    return out


def _pass_record_status(
    row: object,
    *,
    expected_version: str,
    today: date | None = None,
    max_age_days: int = PASS_MAX_AGE_DAYS,
) -> tuple[bool, str]:
    """判断一条 pass 记录是否对**当前版本**仍然有效（L-29）。

    早先只看"有没有 verdict=pass"，历史 pass 会永久打开 D 账户——
    提示词换版、模型换版、市场结构变化后，旧结论都不再是证据。
    现在要求：config_json 里的 prompt_version 与当前版本一致，且未超过
    `PASS_MAX_AGE_DAYS`。缺版本/缺时间的旧记录一律按无效处理（fail-closed）。
    """
    if not row:
        return False, "没有 verdict=pass 的试验记录（先跑 afc llm eval --record）"
    data = dict(row) if not isinstance(row, dict) else row
    try:
        config = json.loads(str(data.get("config_json") or "{}"))
    except (TypeError, ValueError):
        config = {}
    version = str(config.get("prompt_version") or "")
    if version != expected_version:
        return False, (
            f"最新 pass 记录的 prompt 版本是 {version or '未记录'}，"
            f"当前版本 {expected_version}——需按当前版本重新评估"
        )
    created = data.get("created_at")
    if created is None:
        return False, "pass 记录缺少 created_at，无法判断时效"
    if hasattr(created, "date"):
        created_day = created.date()
    else:
        try:
            created_day = date.fromisoformat(str(created)[:10])
        except ValueError:
            return False, "pass 记录的 created_at 无法解析"
    age = ((today or date.today()) - created_day).days
    if age > max_age_days:
        return False, f"pass 记录已 {age} 天（上限 {max_age_days} 天），需重新评估"
    return True, f"当前版本 {expected_version} 的 pass 记录有效（{age} 天前）"


def _current_prompt_version() -> str:
    from app.data.news_event import NEWS_EVENT_PROMPT

    return NEWS_EVENT_PROMPT.version


def factor_approved(
    settings: object,
    *,
    subject: str = GATE_SUBJECT,
    current_version: str | None = None,
) -> bool:
    """事件因子是否**已通过当前版本的否决线**（L-29）。

    只认最新一条 pass 记录；版本不一致或超过一年，都按未过线处理。
    """
    from sqlalchemy import text

    from app.db import fetch_one

    expected = current_version or _current_prompt_version()
    try:
        row = fetch_one(
            text(
                """
                SELECT config_json, created_at FROM research_trial
                WHERE subject = :subject AND verdict = 'pass'
                ORDER BY id DESC LIMIT 1
                """
            ),
            {"subject": subject},
        )
    except Exception as exc:  # noqa: BLE001 - 表不存在时按"未过线"处理，绝不放行
        logger.warning(f"[事件因子] 读取试验记录失败，按未过线处理：{exc}")
        return False
    return _pass_record_status(row, expected_version=expected)[0]


def gate_status(settings: object, *, subject: str = GATE_SUBJECT) -> dict[str, object]:
    """给 CLI 用：过线了没有、依据是哪条试验、为什么无效。"""
    from sqlalchemy import text

    from app.db import fetch_all, fetch_one

    expected = _current_prompt_version()
    try:
        row = fetch_one(
            text(
                """
                SELECT id, created_at, verdict, hypothesis FROM research_trial
                WHERE subject = :subject ORDER BY id DESC LIMIT 1
                """
            ),
            {"subject": subject},
        )
        pass_row = fetch_one(
            text(
                """
                SELECT id, created_at, verdict, hypothesis, config_json
                FROM research_trial
                WHERE subject = :subject AND verdict = 'pass'
                ORDER BY id DESC LIMIT 1
                """
            ),
            {"subject": subject},
        )
        counts = {
            str(item["verdict"]): int(item["n"])
            for item in fetch_all(
                text(
                    "SELECT verdict, COUNT(*) AS n FROM research_trial"
                    " WHERE subject = :subject GROUP BY verdict"
                ),
                {"subject": subject},
            )
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "approved": False,
            "reason": f"读取试验记录失败：{exc}",
            "counts": {},
            "latest": None,
            "prompt_version": expected,
        }
    approved, reason = _pass_record_status(pass_row, expected_version=expected)
    return {
        "approved": approved,
        "reason": reason,
        "counts": counts,
        "latest": dict(row) if row else None,
        "latest_pass": dict(pass_row) if pass_row else None,
        "prompt_version": expected,
    }


__all__ = [
    "FACTOR_MARKET_DIR",
    "GATE_SUBJECT",
    "MIN_EVENTS_PER_DAY",
    "FactorBuildReport",
    "build_factors",
    "factor_rows_from_days",
    "group_events_by_day",
    "latest_source_version",
    "load_factor_series",
    "sample_days",
    "factor_approved",
    "gate_status",
]
