"""消息面：每日新闻抓取、打分、入库与简报。

设计取舍（诚实说明）
--------------------
* **不使用大模型做语义判断**。本项目完全本地运行，没有 LLM 调用。
  因此"重要度"是**关键词规则打分**（0-100），不是"AI 理解"。
  它能把"降准""证监会""印花税"这类硬消息顶上来，但无法区分反讽、传闻与确认消息。
  在日报里会明确标注这是规则打分。
* **多源自动降级**：与行情一致，任一新闻源失败自动尝试下一个，
  全部失败时返回空并如实报告，不假装有消息面。
* **不重复入库**：唯一键 (news_date, source, title)，重复抓取不会产生脏数据。

为什么新闻只作为"参考"而不直接驱动交易
----------------------------------------
新闻驱动的策略需要语义理解与毫秒级反应，个人本地程序两个条件都不具备。
所以本项目把新闻用于**日报的风险提示与人工判断辅助**，
策略里只在 `MarketContext.news` 暴露出来，默认不参与仓位计算
（要看新闻的策略可以自行读取，但本项目三个策略都没用，这是刻意的）。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import text

from app.config import AppSettings
from app.db import get_engine, read_df, transaction, upsert
from app.models import news_items

#: 新闻源注册表：(key, 中文名, 分类倾向)
NEWS_SOURCES: list[tuple[str, str, str]] = [
    ("cls", "财联社电报", "市场"),
    ("eastmoney", "东财全球快讯", "市场"),
    ("ths", "同花顺财经", "市场"),
    ("sina", "新浪财经全球", "宏观"),
    ("futu", "富途牛牛快讯", "海外"),
    ("cjzc", "东财财经早餐", "宏观"),
    ("cctv", "新闻联播", "政策"),
]

#: 页面/设计稿的六个大类 → 入库细分分类（`classify()` 的取值）的一对多映射。
#:
#: 每个细分只归一个组，各 Tab 的条数相加等于「全部」；
#: `其他` 没有更细的语义，归入「市场」这个大盘消息的兜底桶。
CATEGORY_GROUPS: dict[str, tuple[str, ...]] = {
    "宏观": ("宏观经济",),
    "市场": ("资金面", "其他"),
    "政策": ("货币政策", "财政政策", "监管政策"),
    "行业": ("行业动态",),
    "公司": ("公司公告",),
    "海外": ("海外市场",),
}

#: 分类关键词：命中即归入该类别（按顺序优先）
CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("货币政策", ("降准", "降息", "加息", "LPR", "MLF", "逆回购", "央行", "流动性", "公开市场")),
    ("财政政策", ("财政", "国债", "专项债", "减税", "补贴", "国常会", "政治局")),
    ("监管政策", ("证监会", "交易所", "IPO", "退市", "印花税", "减持", "问询", "处罚", "立案")),
    ("宏观经济", ("CPI", "PPI", "PMI", "GDP", "社融", "信贷", "出口", "进口", "外汇储备", "工业增加值")),
    ("海外市场", ("美联储", "鲍威尔", "美股", "纳斯达克", "道琼斯", "欧洲央行", "日本央行", "关税", "制裁")),
    ("行业动态", ("新能源", "半导体", "芯片", "人工智能", "房地产", "医药", "白酒", "军工", "光伏", "锂电")),
    ("资金面", ("北向", "外资", "融资余额", "ETF", "基金", "回购", "增持")),
    ("公司公告", ("公告", "业绩", "预增", "预亏", "重组", "并购", "分红")),
]


@dataclass
class NewsItem:
    """一条归一化后的新闻。"""

    news_date: date
    source: str
    title: str
    url: str | None = None
    summary: str | None = None
    published_at: datetime | None = None
    category: str = "其他"
    importance: int = 0
    keywords: str = ""

    def to_row(self) -> dict[str, Any]:
        return {
            "news_date": self.news_date,
            "source": self.source,
            "category": self.category,
            "title": self.title[:500],
            "url": (self.url or "")[:1000] or None,
            "summary": self.summary,
            "published_at": self.published_at,
            "importance": self.importance,
            "keywords": self.keywords[:250] or None,
        }


@dataclass
class NewsReport:
    """一次抓取的结果汇总。"""

    trade_date: date
    fetched: int = 0
    written: int = 0
    sources_ok: list[str] = field(default_factory=list)
    sources_failed: dict[str, str] = field(default_factory=dict)
    top: list[NewsItem] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "日期": self.trade_date.isoformat(),
            "抓到条数": self.fetched,
            "入库条数": self.written,
            "成功源": self.sources_ok,
            "失败源": {k: v[:60] for k, v in self.sources_failed.items()},
            "重要消息": len([i for i in self.top if i.importance >= 50]),
        }


# ---------------------------------------------------------------------------
# 分类与打分（规则，不是模型）
# ---------------------------------------------------------------------------


def classify(title: str, summary: str = "") -> str:
    """按关键词归类。"""
    text = f"{title} {summary}"
    for category, words in CATEGORY_RULES:
        if any(w in text for w in words):
            return category
    return "其他"


def score_importance(title: str, summary: str, keywords: list[str]) -> tuple[int, str]:
    """关键词规则打分（0-100）。

    打分构成：
        * 命中配置关键词：每个 +12 分，最多 60 分
        * 标题（而非摘要）命中：额外 +8 分 —— 标题级别的消息通常更硬
        * 出现强信号词（"宣布""决定""正式""落地"）：+15 分
        * 出现弱信号词（"传闻""据称""或将""有望"）：-20 分（传闻降权）

    再次强调：这是**规则打分**，不是语义理解。
    """
    text = f"{title} {summary}"
    hits = [w for w in keywords if w in text]
    score = min(60, len(hits) * 12)

    title_hits = [w for w in keywords if w in title]
    if title_hits:
        score += 8

    strong = ("宣布", "决定", "正式", "落地", "批准", "下调", "上调", "暂停", "启动")
    if any(w in text for w in strong):
        score += 15

    weak = ("传闻", "据称", "或将", "有望", "预计将", "消息人士", "网传")
    if any(w in text for w in weak):
        score -= 20

    score = max(0, min(100, score))
    return score, ",".join(hits[:8])


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------

#: 各源的字段映射：(标题列, 摘要列, 时间列, 链接列)
_FIELD_MAP: dict[str, tuple[str, str, str, str]] = {
    "cls": ("标题", "内容", "发布时间", "链接"),
    "eastmoney": ("标题", "摘要", "发布时间", "链接"),
    "ths": ("标题", "内容", "发布时间", "链接"),
    "sina": ("内容", "内容", "时间", ""),
    "futu": ("标题", "内容", "发布时间", "链接"),
    "cjzc": ("标题", "摘要", "发布时间", "链接"),
    "cctv": ("title", "content", "date", ""),
}

_AK_FUNC: dict[str, str] = {
    "cls": "stock_info_global_cls",
    "eastmoney": "stock_info_global_em",
    "ths": "stock_info_global_ths",
    "sina": "stock_info_global_sina",
    "futu": "stock_info_global_futu",
    "cjzc": "stock_info_cjzc_em",
    "cctv": "news_cctv",
}


#: 只有时分秒、没有日期的时间串（东财 / 新浪的部分快讯列就是这样）
_TIME_ONLY = re.compile(r"^\s*\d{1,2}:\d{2}(?::\d{2})?\s*$")


def _anchor_time_only(
    published: datetime | None,
    raw: Any,
    target: date,
    *,
    now: datetime | None = None,
) -> datetime | None:
    """把「只有时分秒」的发布时间锚定到目标交易日，并保证不落在未来。

    为什么需要它（真实缺陷）
    ------------------------
    源只给 `23:11:16` 时，`pd.to_datetime` 会补成**今天**。凌晨 00:02 抓取时，
    昨晚 23:11 的新闻就变成「今天 23:11」——比当前时间晚 23 小时。
    消息面页的「最新一条」按 `max(published_at)` 取，于是一直显示未来时间。

    规则：
      * 纯时间串 -> 拼到 `target` 那天；若仍晚于 now，往前退一天；
      * 带日期的串原样返回（源自己给了日期，不替它猜）。
    """
    if published is None:
        return None
    if not _TIME_ONLY.match(str(raw or "")):
        return published
    moment = now or datetime.now()
    anchored = datetime.combine(target, published.time())
    if anchored > moment:
        anchored -= timedelta(days=1)
    return anchored


def _to_datetime(value: Any) -> datetime | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    text_value = str(value).strip()
    if not text_value:
        return None
    if re.fullmatch(r"\d{8}", text_value):  # cctv 的 20240424
        return datetime.strptime(text_value, "%Y%m%d")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(text_value, fmt)
        except ValueError:
            continue
    try:
        parsed = pd.to_datetime(text_value, errors="coerce")
        return None if pd.isna(parsed) else parsed.to_pydatetime()
    except Exception:  # noqa: BLE001
        return None


class NewsFetcher:
    """多源新闻抓取器（任一源失败自动降级）。"""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.keywords: list[str] = list(settings.news.keywords)

    def _fetch_one(self, source_key: str) -> pd.DataFrame:
        import akshare as ak

        func_name = _AK_FUNC[source_key]
        func: Callable[[], pd.DataFrame] = getattr(ak, func_name)
        return func()

    def fetch(
        self,
        *,
        trade_date: date | None = None,
        max_items: int | None = None,
        sources: Iterable[str] | None = None,
    ) -> NewsReport:
        """抓取新闻并归一化（不写库）。"""
        target = trade_date or date.today()
        limit = max_items or self.settings.news.max_items
        report = NewsReport(trade_date=target)
        wanted = list(sources) if sources else [key for key, _, _ in NEWS_SOURCES]

        collected: list[NewsItem] = []
        for key in wanted:
            label = next((n for k, n, _ in NEWS_SOURCES if k == key), key)
            try:
                frame = self._fetch_one(key)
            except Exception as exc:  # noqa: BLE001 - 降级：记录并继续下一个源
                report.sources_failed[key] = f"{type(exc).__name__}: {exc}"
                logger.warning(f"[消息面] {label} 抓取失败，尝试下一个源：{type(exc).__name__}")
                continue
            if frame is None or frame.empty:
                report.sources_failed[key] = "返回 0 行"
                continue
            report.sources_ok.append(key)
            collected.extend(self._normalize(key, frame, target))
            if len(collected) >= limit * 3:
                break

        if not report.sources_ok:
            logger.warning("[消息面] 所有新闻源都失败，本次不更新消息面")
            report.fetched = 0
            return report

        # 去重（同标题保留重要度高的）
        deduped: dict[str, NewsItem] = {}
        for item in collected:
            existing = deduped.get(item.title)
            if existing is None or item.importance > existing.importance:
                deduped[item.title] = item

        ranked = sorted(deduped.values(), key=lambda i: (-i.importance, i.title))
        report.fetched = len(ranked)
        report.top = ranked[:limit]
        return report

    def _normalize(self, source_key: str, frame: pd.DataFrame, target: date) -> list[NewsItem]:
        title_col, summary_col, time_col, url_col = _FIELD_MAP.get(source_key, ("标题", "内容", "发布时间", "链接"))
        out: list[NewsItem] = []
        for row in frame.to_dict("records"):
            raw_title = str(row.get(title_col) or "").strip()
            summary = str(row.get(summary_col) or "").strip()
            # 有的源（财联社/新浪/富途）标题为空，用内容前 60 字作为标题
            title = raw_title or (summary[:60] if summary else "")
            if not title:
                continue
            url = str(row.get(url_col) or "").strip() if url_col else ""
            raw_time = row.get(time_col)
            published = _anchor_time_only(_to_datetime(raw_time), raw_time, target)
            category = classify(title, summary)
            importance, hits = score_importance(title, summary, self.keywords)
            out.append(
                NewsItem(
                    news_date=target,
                    source=source_key,
                    title=title,
                    url=url or None,
                    summary=summary or None,
                    published_at=published,
                    category=category,
                    importance=importance,
                    keywords=hits,
                )
            )
        return out


# ---------------------------------------------------------------------------
# 入库与读取
# ---------------------------------------------------------------------------


def save_news(settings: AppSettings, report: NewsReport) -> int:
    """把抓取结果写库（幂等：唯一键 (news_date, source, title)）。

    Returns:
        **真正新增**的行数。

    为什么不能直接返回 `upsert()` 的返回值：`upsert` 按 `RETURNING` 计的是
    **受影响行数**（`DO UPDATE` 下新增和更新都算，见 `app/db.py::upsert`），
    而这里要的是「真正新增了几条」——两者不是一回事：内容变了但主键没变的行
    会被算进受影响数，用户看到的却是「新增 N 条」。
    所以改用「写前 / 写后的行数求差」，与 `backfill_archive` 同一个办法。
    差值只统计**新增**；重复抓取内容一致时才是真的 0。
    """
    if not report.top:
        return 0
    rows = [item.to_row() for item in report.top]
    engine = get_engine(settings)
    with transaction(engine) as conn:
        before = int(conn.execute(text("SELECT COUNT(*) FROM news_items")).scalar() or 0)
        upsert(
            news_items,
            rows,
            ["news_date", "source", "title"],
            ["summary", "url", "category", "importance", "keywords", "published_at"],
            conn=conn,
        )
        after = int(conn.execute(text("SELECT COUNT(*) FROM news_items")).scalar() or 0)
    written = max(0, after - before)
    report.written = written
    if written:
        logger.info(f"[消息面] {report.trade_date} 抓到 {report.fetched} 条，新增 {written} 条（保留 {len(rows)} 条）")
    else:
        logger.info(
            f"[消息面] {report.trade_date} 抓到 {report.fetched} 条，保留 {len(rows)} 条，"
            "全部已在库且内容一致（幂等：重复抓取不产生重复数据）"
        )
    return written


def fetch_and_save(
    settings: AppSettings, *, trade_date: date | None = None, max_items: int | None = None
) -> NewsReport:
    """抓取并入库（每日调用一次即可，重复调用不产生重复数据）。"""
    fetcher = NewsFetcher(settings)
    report = fetcher.fetch(trade_date=trade_date, max_items=max_items)
    if report.top:
        save_news(settings, report)
    return report


#: 支持按发布日期回溯的归档源（其它源只给"最新 N 条"，没有历史）
#:
#: `cctv`（新闻联播）也能按日期抓，但它是**逐日一次请求**（约 12 秒/天），
#: 回溯 400 天要一个多小时，暂不内置；需要时可以用 `news_cctv(date=...)` 单独补。
ARCHIVE_SOURCES: dict[str, str] = {
    "cjzc": "东财财经早餐（每个交易日 06:00 一条，适合做隔夜信息的历史序列）",
}


def backfill_archive(
    settings: AppSettings,
    *,
    days: int = 400,
    source: str = "cjzc",
) -> dict[str, Any]:
    """回溯历史新闻并入库（**按发布时间归属日期**，而不是按运行日期）。

    为什么要单独写一个函数：`fetch()` 把所有条目记成"今天"，
    这对当日抓取是对的，对回溯是灾难——400 天的新闻会全挤在一天里。

    为什么需要它：真实日志源（财联社/东财快讯/同花顺）只返回"最新 N 条"，
    没有历史存档；能按日期回溯的是 `cjzc`（财经早餐，每个交易日一条）
    与 `cctv`（新闻联播，按日期抓取）。前者正好是一条**开盘前**的隔夜信息流，
    比盘中快讯更干净（不会被当天的行情解释）。
    """
    from datetime import timedelta

    if source not in ARCHIVE_SOURCES:
        raise ValueError(f"不支持的归档源 {source!r}，可用：{sorted(ARCHIVE_SOURCES)}")

    cutoff = date.today() - timedelta(days=max(1, int(days)))
    fetcher = NewsFetcher(settings)
    frame = fetcher._fetch_one(source)
    if frame is None or frame.empty:
        return {"source": source, "fetched": 0, "written": 0, "dates": 0, "reason": "空返回"}

    title_col, summary_col, time_col, url_col = _FIELD_MAP.get(source, ("标题", "内容", "发布时间", "链接"))
    items: list[NewsItem] = []
    for row in frame.to_dict("records"):
        published = _to_datetime(row.get(time_col))
        if published is None:
            continue
        day = published.date()
        if day < cutoff or day > date.today():
            continue
        title = str(row.get(title_col) or "").strip()
        summary = str(row.get(summary_col) or "").strip()
        if not title and summary:
            title = summary[:60]
        if not title:
            continue
        importance, hits = score_importance(title, summary, fetcher.keywords)
        items.append(
            NewsItem(
                news_date=day,
                source=source,
                title=title,
                url=(str(row.get(url_col) or "").strip() or None),
                summary=summary or None,
                published_at=published,
                category=classify(title, summary),
                importance=importance,
                keywords=hits,
            )
        )

    # 同一天同一标题只留一条（归档源一般已唯一，这里防止重复运行叠加）
    deduped = {item.title: item for item in items}
    report = NewsReport(trade_date=date.today(), fetched=len(items))
    report.top = list(deduped.values())

    # 不能用 upsert 的返回值判断新增：它算的是受影响行数（含更新），不是新增。
    # 这里用"写前/写后该源的行数"求差，重复运行会得到 0（幂等生效的正常表现）。
    from sqlalchemy import text as _text

    from app.db import fetch_scalar

    def _count() -> int:
        return int(
            fetch_scalar(
                _text("SELECT COUNT(*) FROM news_items WHERE source = :source"),
                {"source": source},
            )
            or 0
        )

    before = _count()
    save_news(settings, report) if report.top else 0
    written = max(0, _count() - before)
    return {
        "source": source,
        "fetched": len(items),
        "written": written,
        "dates": len({item.news_date for item in report.top}),
        "first": min((item.news_date for item in report.top), default=None),
        "last": max((item.news_date for item in report.top), default=None),
    }


def load_news(
    settings: AppSettings,
    *,
    day: date | None = None,
    days: int = 1,
    min_importance: int = 0,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """读取已存档的新闻。"""
    engine = get_engine(settings)
    if day is not None:
        frame = read_df(
            text(
                """
                SELECT news_date, source, category, title, url, summary, importance, keywords
                FROM news_items
                WHERE news_date = :day AND importance >= :min_importance
                ORDER BY importance DESC, id DESC LIMIT :limit
                """
            ),
            {"day": day, "min_importance": min_importance, "limit": limit},
            engine=engine,
        )
    else:
        frame = read_df(
            text(
                """
                SELECT news_date, source, category, title, url, summary, importance, keywords
                FROM news_items
                WHERE importance >= :min_importance
                ORDER BY news_date DESC, importance DESC LIMIT :limit
                """
            ),
            {"min_importance": min_importance, "limit": limit},
            engine=engine,
        )
    return frame.to_dict("records") if not frame.empty else []


def news_digest(settings: AppSettings, *, day: date | None = None, limit: int = 8) -> str:
    """生成一段可放进日报的消息面摘要（Markdown）。"""
    items = load_news(settings, day=day, limit=limit)
    if not items:
        return "> 消息面：本地暂无存档。运行 `python -m app.cli news` 抓取当日新闻。\n"
    lines = [f"> 消息面（{items[0]['news_date']}，按关键词规则打分排序，非语义理解）", ""]
    for item in items:
        star = "★" * min(3, item["importance"] // 35) or "·"
        title = item["title"]
        if item.get("url"):
            lines.append(f"- {star} [{item['category']}] [{title}]({item['url']})")
        else:
            lines.append(f"- {star} [{item['category']}] {title}")
    return "\n".join(lines) + "\n"


__all__ = [
    "NEWS_SOURCES",
    "CATEGORY_GROUPS",
    "NewsItem",
    "NewsReport",
    "NewsFetcher",
    "classify",
    "score_importance",
    "save_news",
    "fetch_and_save",
    "load_news",
    "news_digest",
]
