"""可投标的池（universe）：自主选股选基的筛选原料。

为什么需要它
------------
用户要求「不要只看着我的持仓，要有自主选股选基的能力」。
要做到"自主"，程序必须知道**全市场有什么**，而不是只知道自选池里那几只。
本项目已有 `instruments` 表，但它是"我已关注的标的"（语义不同、数量小），
所以另建 `universe` 表放全市场可投池。

三层数据，成本从低到高（**漏斗式筛选的关键**）
--------------------------------------------
1. `fund_name_em`：**28,000+ 只基金**的名录与类型 —— 一次请求，极便宜
2. `fund_open_fund_rank_em`：**20,000+ 只基金**的多窗口收益
   （近1周/1月/3月/6月/1年/3年/今年）—— 一次请求
3. 逐只拉 NAV 历史 —— **昂贵**，只对最终入围的少数标的做

有了第 2 层，就能在**不逐只拉净值**的前提下做全市场筛选，
这是"自主选基"在个人电脑上可行的前提。

诚实说明
--------
* 排行接口给的是**区间收益率**，没有波动率/回撤，所以粗筛只能按收益与类型；
  夏普、最大回撤这些必须在第 3 层用 NAV 历史精算。
* 区间收益**天然偏向近期涨得多的品种**（追涨）。所以粗筛之后必须用
  风险指标精算，并用"多窗口一致性"（4433 思路）来抑制追涨。
* 部分数据源依赖东财，本机网络下 `push2his` 类接口不通；
  这里用的 `fund_name_em` / `fund_open_fund_rank_em` **实测可用**。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from loguru import logger
from sqlalchemy import text

from app.config import AppSettings, normalize_code
from app.db import get_engine, read_df, transaction, upsert
from app.models import universe

#: 归一化大类
CATEGORIES = ("固收", "权益指数", "权益主动", "商品", "货币", "QDII", "其他")

#: 分类关键词（按顺序命中，越靠前优先级越高）
_CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("货币", ("货币", "理财")),
    ("QDII", ("QDII", "海外", "全球", "美元", "港股", "纳斯达克", "标普")),
    ("商品", ("黄金", "白银", "商品", "原油", "豆粕", "有色")),
    ("固收", ("债券", "纯债", "转债", "双债", "信用债", "利率债", "同业存单", "短债", "中短债", "固收")),
]

#: 被动指数型的关键词（用于区分指数基金与主动基金）
_INDEX_KEYWORDS = ("指数", "ETF", "联接", "LOF")

#: 排行接口列名 -> 内部字段（收益率按百分数处理，入库转小数）
_RANK_COLUMNS: dict[str, str] = {
    "近1周": "ret_1w",
    "近1月": "ret_1m",
    "近3月": "ret_3m",
    "近6月": "ret_6m",
    "近1年": "ret_1y",
    "近3年": "ret_3y",
    "今年来": "ret_ytd",
}

#: 收益率的合理上限（**数据质量闸门，不是策略参数**）
#:
#: 为什么必须有：排行接口存在明显的脏数据。实测有纯债基金
#: （中加优享纯债债券C）给出「近1周 +221.78%、近1年 +226.66%」——
#: 债券基金不可能有这个收益，几乎肯定是净值重置/份额折算造成的假象。
#: 另实测 436 只基金「近3年 > 100%」、1 只 > 300%。
#: 不拦掉这些，筛选器会把第一名让给数据错误的品种，用户照着买就是踩坑。
_RETURN_SANITY: dict[str, float] = {
    "ret_1w": 0.30,  # 单周 30%
    "ret_1m": 0.60,  # 单月 60%
    "ret_3m": 1.20,
    "ret_6m": 2.00,
    "ret_1y": 3.00,
    "ret_3y": 6.00,
    "ret_ytd": 3.00,
}


def sanitize_return(field_name: str, value: float | None) -> tuple[float | None, str]:
    """收益率的合理性闸门。

    Returns:
        (可用的收益率或 None, 被拦下时的原因说明)。

    超限值一律置 **None 而不是截断**——截断会把脏数据伪装成"极高收益"，
    置 None 则让该基金在按收益排序时自然沉底，并且能被统计出来、
    在报告里如实说明"拦掉了多少条异常数据"。
    """
    if value is None:
        return None, ""
    limit = _RETURN_SANITY.get(field_name)
    if limit is None:
        return value, ""
    if abs(value) > limit:
        return None, f"{field_name}={value:+.2%} 超过合理上限 {limit:.0%}"
    return value, ""


@dataclass
class UniverseReport:
    """一次标的池刷新的结果。"""

    fetched: dict[str, int] = field(default_factory=dict)
    written: int = 0
    by_category: dict[str, int] = field(default_factory=dict)
    by_asset: dict[str, int] = field(default_factory=dict)
    #: 被数据质量闸门拦下的异常收益条数（如实报告，不隐藏）
    rejected_returns: int = 0
    rejected_examples: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "抓取": self.fetched,
            "入库": self.written,
            "按大类": self.by_category,
            "按资产类型": self.by_asset,
            "拦下的异常收益": self.rejected_returns,
            "异常样例": self.rejected_examples[:5],
            "说明": self.notes,
        }


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------


#: 明确的商品类名称词（**权威**，优先于类型字段）
#:
#: 为什么商品要放在类型字段之前判断：
#:   ETF 快照（东财 fund_etf_fund_daily_em）给黄金 ETF 的「类型」是泛泛的
#:   "指数型"，不含"商品"字样。若先看类型字段，黄金 ETF 会被归到权益指数，
#:   于是「商品」类永远筛不出候选，10% 的分散预算被迫空置。
#:   实测：518880/518800/159934 三只黄金 ETF 都踩了这个坑。
#: 这些词是**排他性**的——基金名字里出现"黄金ETF"就不可能是权益基金。
_COMMODITY_NAME_WORDS = (
    "黄金", "白银", "豆粕", "原油", "能源化工", "有色金属期货",
    "商品期货", "饲料", "铜期货", "铝期货",
)

#: 明确的货币类名称词（同样优先于类型字段）
_MONEY_NAME_WORDS = ("货币", "保证金", "现金增利", "活期")


def classify(fund_type: str, name: str = "", asset_type: str = "") -> str:
    """把数据源的原始分类归一化成大类。

    Args:
        fund_type: 数据源给的"基金类型"，如 "债券型-混合一级"、"指数型-股票"。
            这是**权威字段**，但并非总是足够具体（见下）。
        name: 基金简称 / 证券名称。
        asset_type: 资产类型。**个股与 ETF 走单独分支**——它们的名字里
            可能出现"黄金""有色"这类词（如「山东黄金」「中国有色」），
            若不先排除，个股会被错分到商品类。

    Returns:
        `CATEGORIES` 中的一个。

    判定顺序（每一步都是踩坑后定的）
    --------------------------------
    0. **个股**直接归权益主动，**ETF** 看名字（ETF 是商品敞口的主要载体）。
    1. **名字里的排他性品类词**（黄金/白银/豆粕…、货币/保证金…）——
       出现就不可能是别的类别，但必须先排除"商品主题权益基金"
       （如「招**商品**质成长混合」，它是权益基金）。
    2. **类型字段**（权威）：债券/货币/QDII/指数/股票/混合。
    3. 名字兜底。
    """
    ftype = str(fund_type or "").strip()
    label = str(name or "").strip()
    kind = str(asset_type or "").strip()

    # ---- 0) 个股与 ETF 的特殊处理 ---------------------------------------
    if kind == "stock":
        # 个股一律是权益；不做品类词匹配（「山东黄金」是黄金股，不是商品基金）
        return "权益主动"
    if kind == "etf":
        # ETF 是商品敞口的主要载体：先看名字里有没有明确商品词，
        # 没有才按类型字段走（ETF 的类型字段常常只是泛泛的"指数型"）
        if any(w in label for w in _COMMODITY_NAME_WORDS):
            return "商品"
        if any(w in label for w in ("债", "国债", "政金债")):
            return "固收"
        if any(w in label for w in ("货币", "保证金")):
            return "货币"

    #: 权益词：出现则说明这是权益基金，即使名字里有品类词也不该按品类归类
    equity_words = (
        "混合", "股票", "成长", "价值", "精选", "优选", "回报", "灵活配置",
        "量化", "多策略", "轮动", "主题",
    )
    looks_equity = any(w in label for w in equity_words)

    # ---- 1) 排他性品类词（优先于类型字段）-------------------------------
    if any(w in label for w in _COMMODITY_NAME_WORDS) and not looks_equity:
        return "商品"
    if any(w in label for w in _MONEY_NAME_WORDS) and not looks_equity:
        return "货币"

    # ---- 2) 类型字段（权威）---------------------------------------------
    if ftype:
        if "货币" in ftype:
            return "货币"
        if "QDII" in ftype.upper() or "海外" in ftype:
            return "QDII"
        if "商品" in ftype:
            return "商品"
        if "债券" in ftype or "固收" in ftype or "存单" in ftype:
            return "固收"
        if "指数" in ftype or "ETF" in ftype.upper():
            return "权益指数"
        if "股票" in ftype:
            return "权益主动"
        if "混合" in ftype or "FOF" in ftype.upper():
            return "权益主动"

    # ---- 3) 名字兜底 ----------------------------------------------------
    if any(w in label for w in ("理财", "存单", "债")):
        # 理财型/存单型/债券型基金绝大多数是固收或货币替代品
        return "固收"
    if any(w in label for w in ("QDII", "海外", "全球", "纳斯达克", "标普", "美元")):
        return "QDII"
    if any(w in label for w in ("指数", "ETF", "联接", "LOF")):
        return "权益指数"
    if looks_equity or "基金" in label:
        return "权益主动"
    return "其他"


def is_index_fund(fund_type: str, name: str = "") -> bool:
    """是否被动指数型（指数基金费率低、透明度高，优先推荐）。"""
    text = f"{fund_type or ''} {name or ''}"
    return any(word in text for word in _INDEX_KEYWORDS)


def to_decimal(value: Any) -> float | None:
    """把排行接口的百分数字符串/数值转成小数。

    排行接口返回的是百分数（如 ``"221.78"`` 表示 221.78%），
    也可能返回 ``"---"`` / ``"暂无数据"`` 这类占位符，一律转 None。
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if pd.isna(value):
            return None
        return float(value) / 100.0
    text = str(value).strip().replace("%", "").replace(",", "")
    if not text or text in {"---", "--", "-", "暂无数据", "nan", "None"}:
        return None
    try:
        return float(text) / 100.0
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 主题标签（F07：迁移 018 的 instruments.theme / theme_source）
# ---------------------------------------------------------------------------

#: 主题关键词表（**启发式**，非权威分类）。
#:
#: 判定原则（与 F07「诚实标注」一致）：
#: * 按顺序命中，越靠前的规则越具体、优先级越高。
#: * 命中只代表"按名称推断"，调用方必须把 `theme_source` 记为 `'keyword'`，
#:   报表里要能区分"人工标注"与"猜出来的"。
#: * **无法命中一律返回 `(None, None)`**：让 `instruments.theme` 保持 NULL，
#:   报表显示"未标注 N 只"，绝不假装已分类、更不推断成"中性"。
#: * 关键词尽量取专属度高的词；刻意不放"指数""ETF""联接"这类宽泛词，
#:   否则几乎所有标的都会被塞进同一组，去重就失去意义。
#: * 宽基规则放在行业/资产规则**之后**：像"沪深300医药卫生""中证白酒"
#:   这类行业指数 ETF，应先被行业主题命中，而不是被宽基吞掉。
_THEME_KEYWORD_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("半导体", ("半导体", "芯片", "集成电路", "科创芯片", "存储芯片", "光刻", "中芯", "晶圆", "封测")),
    ("消费", ("白酒", "食品饮料", "消费", "酿酒", "茅台", "五粮液", "家电", "家居", "零售", "免税", "饮料", "乳业")),
    ("医药", ("医药", "创新药", "生物医药", "医疗", "疫苗", "中药", "CXO", "CRO", "医美", "器械")),
    ("新能源", ("新能源", "光伏", "锂电", "锂电池", "储能", "风电", "新能车", "新能源车", "电池", "碳中和", "绿色电力")),
    ("银行", ("银行",)),
    ("券商", ("证券", "券商", "非银金融")),
    ("军工", ("军工", "国防", "航空航天", "兵器", "中航")),
    ("红利低波", ("红利", "低波", "高股息", "股息", "央企红利", "深度价值")),
    ("债券", ("债券", "国债", "纯债", "转债", "信用债", "利率债", "政金债", "短债", "中短债", "同业存单", "固收")),
    ("货币", ("货币", "现金增利", "保证金", "活期", "理财")),
    ("黄金", ("黄金", "贵金属", "金价", "上海金")),
    ("港股", ("港股", "恒生", "恒指", "H股", "香港", "中概互联", "恒生科技")),
    ("海外", ("纳斯达克", "标普", "QDII", "海外", "美股", "全球", "日经", "东南亚")),
    ("地产", ("地产", "房地产", "房企", "REIT", "REITs")),
    ("煤炭", ("煤炭", "焦煤", "动力煤", "煤化工")),
    ("人工智能", ("人工智能", "AI", "算力", "机器人", "大模型", "云计算", "数字经济", "数据要素", "智能汽车")),
    ("宽基", (
        "沪深300", "沪深 300", "中证500", "中证 500", "上证50", "上证 50",
        "中证1000", "中证2000", "中证A500", "中证 A500", "A500", "A50",
        "创业板", "科创50", "科创板50", "深证100", "上证180", "基本面50",
        "MSCI", "富时", "宽基", "300ETF", "500ETF", "50ETF",
        "000300", "000905", "000016", "000852", "510300", "510500", "510050",
        "159919", "159915",
    )),
]

#: 少数"看代码就能确定"的场内品种（代码本身即主题）。
#: 名称关键词已能覆盖绝大多数，这里只是给名称缺失/极简时兜底。
_THEME_CODE_MAP: dict[str, str] = {
    "518880": "黄金", "159934": "黄金", "518800": "黄金",
    "511990": "货币", "511880": "货币",
    "511010": "债券", "511260": "债券", "511220": "债券",
    "512480": "半导体", "512760": "半导体",
    "512690": "消费", "159928": "消费",
    "512010": "医药", "512170": "医药",
    "515790": "新能源", "516160": "新能源",
    "512800": "银行", "512000": "券商",
    "512660": "军工", "510880": "红利低波",
    "159920": "港股", "510900": "港股",
    "513100": "海外", "513500": "海外",
    "515180": "红利低波", "159905": "红利低波",
    "515220": "煤炭", "159930": "地产",
    "159819": "人工智能", "515070": "人工智能",
}


def infer_theme(
    code: str,
    name: str,
    *,
    existing: str | None = None,
) -> tuple[str | None, str | None]:
    """推断标的的主题标签，返回 ``(theme, theme_source)``。

    Args:
        code: 标的代码（用于少数"看代码即确定"的场内品种兜底）。
        name: 证券/基金简称，关键词推断的主要依据。
        existing: **人工标注**的主题。非空时无条件优先，直接返回
            ``(existing, "manual")``，不做任何关键词覆盖。

    Returns:
        ``(theme, "manual"|"keyword")``；无法判断时返回 ``(None, None)``。
        调用方拿到 ``None`` 时应让 `instruments.theme` 保持 NULL，
        并在报表里计入"未标注"，**不得**把它当成已分类或"中性"标的。

    说明
    ----
    这是名称启发式，不是权威分类：结果一律标 `theme_source='keyword'`，
    供报表如实区分"人工标注 / 名称推断 / 未标注"三档。
    """
    manual = str(existing).strip() if existing is not None else ""
    if manual:
        return manual, "manual"

    label = f"{code or ''} {name or ''}"
    upper = label.upper()
    for theme, keywords in _THEME_KEYWORD_RULES:
        for word in keywords:
            if word.upper() in upper:
                return theme, "keyword"

    # 代码兜底（归一化后再查，兼容带后缀/空格的输入）
    normalized = str(code or "").strip()
    if normalized in _THEME_CODE_MAP:
        return _THEME_CODE_MAP[normalized], "keyword"

    return None, None


def backfill_instrument_themes(settings: AppSettings) -> int:
    """给 **存量** instruments 补打主题标签（F-TB3）。

    只处理「名称已知但 theme 仍为 NULL」的行——幂等，可安全地在每次
    `register_instruments`（含同步）后调用，不会覆盖人工标注（人工标注的
    theme 非空，本函数不会选中它们）。

    Returns:
        实际写入主题的行数（0 表示无需回填）。
    """
    from sqlalchemy import select

    from app.models import instruments

    engine = get_engine(settings)
    try:
        frame = read_df(
            select(
                instruments.c.code,
                instruments.c.asset_type,
                instruments.c.name,
            ).where(instruments.c.name.isnot(None), instruments.c.theme.is_(None)),
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 表可能还没建
        logger.debug(f"读取 instruments 失败（忽略）：{exc}")
        return 0
    if frame.empty:
        return 0

    rows: list[dict[str, Any]] = []
    for _, r in frame.iterrows():
        code = normalize_code(str(r["code"]))
        theme, theme_source = infer_theme(code, str(r["name"]))
        if theme:
            rows.append(
                {
                    "code": code,
                    "asset_type": str(r["asset_type"]),
                    "theme": theme,
                    "theme_source": theme_source,
                }
            )
    if not rows:
        return 0
    with transaction(engine) as conn:
        upsert(instruments, rows, ["code", "asset_type"], conn=conn)
    logger.info(f"已回填 {len(rows)} 个标的的主题标签（instruments.theme）")
    return len(rows)


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------


def fetch_fund_catalog() -> pd.DataFrame:
    """全市场基金名录（代码、简称、类型）。"""
    import akshare as ak

    frame = ak.fund_name_em()
    frame = frame.rename(
        columns={"基金代码": "code", "基金简称": "name", "基金类型": "fund_type"}
    )
    return frame[["code", "name", "fund_type"]]


def fetch_fund_rank() -> pd.DataFrame:
    """开放式基金排行：一次拿到全市场多窗口收益。

    Returns:
        列已统一为内部名（code / name / nav / nav_date / ret_1w / ret_1m /
        ret_3m / ret_6m / ret_1y / ret_3y / ret_ytd），值是**百分数原样**
        （由 `to_decimal` 负责转小数）。

    注意：本函数**已经改过列名**。调用方不要再按中文列名取值——
    早先版本的 bug 就是这里改了名、调用方仍找中文名，导致 ret_* 全为 None。
    """
    import akshare as ak

    frame = ak.fund_open_fund_rank_em()
    wanted: dict[str, str] = {
        "基金代码": "code",
        "基金简称": "name",
        "单位净值": "nav",
        "日期": "nav_date",
        **_RANK_COLUMNS,
    }
    keep = {k: v for k, v in wanted.items() if k in frame.columns}
    return frame[list(keep)].rename(columns=keep)


def fetch_etf_nav_snapshot() -> pd.DataFrame:
    """ETF 每日净值快照（含债券 ETF，可用于给策略补防守腿）。"""
    import akshare as ak

    frame = ak.fund_etf_fund_daily_em()
    # 列名形如 "2026-10-15-单位净值"，取最新一列
    nav_cols = [c for c in frame.columns if str(c).endswith("单位净值")]
    if not nav_cols:
        return pd.DataFrame(columns=["code", "name", "fund_type", "nav"])
    latest = nav_cols[0]
    out = frame.rename(columns={"基金代码": "code", "基金简称": "name", "类型": "fund_type"})
    out["nav"] = pd.to_numeric(out[latest], errors="coerce")
    return out[["code", "name", "fund_type", "nav"]]


def fetch_index_constituents(index_code: str = "000300", limit: int = 300) -> pd.DataFrame:
    """指数成分股（自主选股的股票池来源）。"""
    import akshare as ak

    frame = ak.index_stock_cons_csindex(symbol=index_code)
    out = frame.rename(columns={"成分券代码": "code", "成分券名称": "name"})
    if "code" not in out.columns:
        return pd.DataFrame(columns=["code", "name"])
    out = out[["code", "name"]].head(limit)
    out["code"] = out["code"].astype(str).str.zfill(6)
    return out


# ---------------------------------------------------------------------------
# 构建与落库
# ---------------------------------------------------------------------------


def build_universe(
    settings: AppSettings,
    *,
    include_stocks: bool = True,
    include_etf: bool = True,
    index_code: str = "000300",
    stock_limit: int = 300,
    persist: bool = True,
) -> UniverseReport:
    """抓取全市场可投池并落库。

    幂等：唯一键 (code, asset_type)，重复运行只更新指标不产生重复行。
    """
    report = UniverseReport()
    rows: list[dict[str, Any]] = []
    #: 记录"同一 code+asset_type 出现了哪几种 (fund_type, name)"。
    #: 若不同来源给出互相矛盾的类型/名称，说明分类可能不稳，需要如实报告——
    #: 静默取其中一个会让用户拿到一个不知道从哪来的类别。
    conflicts: dict[tuple[str, str], set[tuple[str, str]]] = {}

    # ---- 1) 基金名录（决定有哪些基金、属于什么大类）----------------------
    catalog: dict[str, dict[str, Any]] = {}
    try:
        frame = fetch_fund_catalog()
        report.fetched["基金名录"] = len(frame)
        for item in frame.to_dict("records"):
            code = str(item.get("code") or "").strip()
            if not code:
                continue
            name = str(item.get("name") or "")
            ftype = str(item.get("fund_type") or "")
            catalog[code] = {
                "code": code,
                "name": name,
                "asset_type": "fund",
                "fund_type": ftype,
                "category": classify(ftype, name, "fund"),
                "is_index_fund": is_fund_index(ftype, name),
                "source": "fund_name_em",
            }
    except Exception as exc:  # noqa: BLE001 - 降级：没有名录也能用排行
        logger.warning(f"[标的池] 基金名录抓取失败：{type(exc).__name__}: {exc}")
        report.notes.append(f"基金名录抓取失败（{type(exc).__name__}），仅用排行数据")

    # ---- 2) 排行（提供多窗口收益，是粗筛的主力）--------------------------
    try:
        rank = fetch_fund_rank()
        report.fetched["基金排行"] = len(rank)
        for item in rank.to_dict("records"):
            code = str(item.get("code") or "").strip()
            if not code:
                continue
            base = catalog.get(code)
            if base is not None:
                # 从名录复制一份再叠加排名数据。
                # **这里必须是复制**：若直接改 catalog 里的同一个 dict 对象，
                # 后面的合并逻辑会把它当成"名录行"而丢掉排名收益
                # （早先的 bug：ret_* 全空）。
                base = dict(base)
            else:
                name = str(item.get("name") or "")
                base = {
                    "code": code,
                    "name": name,
                    "asset_type": "fund",
                    "fund_type": "",
                    "category": classify("", name, "fund"),
                    "is_index_fund": is_fund_index("", name),
                    "source": "fund_open_fund_rank_em",
                }

            base["nav"] = _float(item.get("nav"))
            # 收益快照日期：排行接口自带「日期」列（fetch_fund_rank 已归一为
            # nav_date）。不写回的话 returns_as_of 会永远停在旧日期，闸门
            # 会误判基金池陈旧——这是「新鲜度本身」，不能用 updated_at 冒充。
            nav_date = item.get("nav_date")
            if nav_date is not None and not pd.isna(nav_date):
                try:
                    base["returns_as_of"] = pd.to_datetime(nav_date).date()
                except (TypeError, ValueError):
                    pass
            # fetch_fund_rank 已把列名统一成内部名，所以这里直接按内部名取值。
            # （早先的 bug：这里仍按中文列名取值，得到全 None。）
            for field_name in _RANK_COLUMNS.values():
                value, why = sanitize_return(field_name, to_decimal(item.get(field_name)))
                if why:
                    report.rejected_returns += 1
                    if len(report.rejected_examples) < 5:
                        report.rejected_examples.append(f"{code} {base.get('name', '')}：{why}")
                base[field_name] = value
            # 有排名数据的行一定要进 rows —— 它们携带粗筛所需的收益指标
            rows.append(base)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[标的池] 基金排行抓取失败：{type(exc).__name__}: {exc}")
        report.notes.append(f"基金排行抓取失败（{type(exc).__name__}），本次无法做收益粗筛")

    # 名录里有、排行里没有的基金，也放进来（无收益数据，粗筛时会排在后面）
    seen = {row["code"] for row in rows}
    for code, base in catalog.items():
        if code not in seen:
            rows.append(dict(base))

    if report.rejected_returns:
        logger.warning(
            f"[标的池] 数据质量闸门拦下 {report.rejected_returns} 条异常收益"
            f"（如 {report.rejected_examples[0] if report.rejected_examples else '—'}）"
        )
        report.notes.append(
            f"拦下 {report.rejected_returns} 条超出合理上限的收益率——"
            "排行接口存在净值重置等脏数据，不拦会把第一名让给错误品种"
        )

    # ---- 3) ETF 净值快照（补债券/商品类可投品种）------------------------
    if include_etf:
        try:
            etf = fetch_etf_nav_snapshot()
            report.fetched["ETF 快照"] = len(etf)
            for item in etf.to_dict("records"):
                code = str(item.get("code") or "").strip()
                if not code:
                    continue
                name = str(item.get("name") or "")
                ftype = str(item.get("fund_type") or "")
                rows.append(
                    {
                        "code": code,
                        "name": name,
                        "asset_type": "etf",
                        "fund_type": ftype,
                        "category": classify(ftype, name, "etf"),
                        "is_index_fund": True,  # ETF 都是被动
                        "source": "fund_etf_fund_daily_em",
                        "nav": _float(item.get("nav")),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[标的池] ETF 快照抓取失败：{type(exc).__name__}: {exc}")
            report.notes.append(f"ETF 快照抓取失败（{type(exc).__name__}）")

    # ---- 4) 指数成分股（自主选股的股票池）--------------------------------
    if include_stocks:
        try:
            cons = fetch_index_constituents(index_code, limit=stock_limit)
            report.fetched[f"成分股({index_code})"] = len(cons)
            for item in cons.to_dict("records"):
                code = str(item.get("code") or "").strip()
                if not code:
                    continue
                rows.append(
                    {
                        "code": code,
                        "name": str(item.get("name") or ""),
                        "asset_type": "stock",
                        "fund_type": f"{index_code} 成分股",
                        "category": classify("", str(item.get("name") or ""), "stock"),
                        "is_index_fund": False,
                        "source": f"index_stock_cons_csindex:{index_code}",
                    }
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[标的池] 指数成分股抓取失败：{type(exc).__name__}: {exc}")
            report.notes.append(f"成分股抓取失败（{type(exc).__name__}）")

    # ---- 去重（同 code + asset_type 合并；非空值覆盖空值）----------------
    # 注意顺序无关性：名录行在前、排行行在后，若只"先到先得"，
    # 名录行会把排行的收益数据挡掉。所以按字段逐个取非空值。
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["code"], row["asset_type"])
        existing = merged.get(key)
        if existing is None:
            merged[key] = dict(row)
        else:
            for field_name, value in row.items():
                if value is None or value == "":
                    continue
                if existing.get(field_name) in (None, ""):
                    existing[field_name] = value
            # source 记录所有来源，便于追溯
            srcs = {s for s in str(existing.get("source", "")).split("+") if s}
            srcs.add(str(row.get("source") or ""))
            existing["source"] = "+".join(sorted(s for s in srcs if s))

        # 记录同一标的在不同来源下的 (fund_type, name) 组合
        bucket = conflicts.setdefault(key, set())
        bucket.add((str(row.get("fund_type") or ""), str(row.get("name") or "")))

    # **类别是派生字段，必须按合并后的最终 (fund_type, name) 重算**。
    # 否则"先到先得"会让类别取决于抓取顺序——实测黄金 ETF 因此被归到
    # 权益指数（ETF 快照给的类型是泛泛的"指数型"），商品腿直接消失。
    mismatch = 0
    for key, variants in conflicts.items():
        row = merged.get(key)
        if row is None:
            continue
        asset_kind = str(row.get("asset_type") or "")
        final = classify(
            str(row.get("fund_type") or ""), str(row.get("name") or ""), asset_kind
        )
        if len(variants) > 1:
            per_source = {classify(ft, nm, asset_kind) for ft, nm in variants}
            if len(per_source) > 1:
                mismatch += 1
                report.notes.append(
                    f"{key[0]}({key[1]}) 不同来源给出不同分类 {sorted(per_source)}，"
                    f"按合并后的类型/名称判定为「{final}」"
                )
        row["category"] = final
        row["is_index_fund"] = is_index_fund(
            str(row.get("fund_type") or ""), str(row.get("name") or "")
        )
    if mismatch:
        logger.warning(f"[标的池] {mismatch} 个标的的来源间分类不一致，已按合并结果重算并留痕")

    payload = list(merged.values())

    # **保护已补数的区间收益**：重建标的池时，若本次抓取没带来收益数据，
    # 就保留库里已有的值，而不是写 NULL 覆盖掉。
    #
    # 为什么必须这么做（真实踩坑）：
    #   ETF 的区间收益靠 `etf_backfill` 单独补（基金排行接口不覆盖 ETF）。
    #   而 ETF 快照（fund_etf_fund_daily_em）**不带收益字段**，
    #   于是每重建一次标的池，13 只 ETF 的收益就被覆盖成空一次，
    #   商品腿跟着消失——而且没有任何报错，静默退化。
    #   修法是"没新数据就别覆盖旧的"，这样重建多少次都不会丢。
    if persist:
        preserved = _preserve_existing_returns(settings, payload)
        if preserved:
            report.notes.append(
                f"保留了 {preserved} 个标的的已有区间收益"
                "（本次抓取未提供，避免用空值覆盖已补好的数据）"
            )

    for row in payload:
        category = str(row.get("category") or "其他")
        report.by_category[category] = report.by_category.get(category, 0) + 1
        asset = str(row.get("asset_type") or "?")
        report.by_asset[asset] = report.by_asset.get(asset, 0) + 1

    logger.info(
        f"[标的池] 抓到 {len(payload)} 个标的"
        f"（基金 {report.by_asset.get('fund', 0)} / ETF {report.by_asset.get('etf', 0)} "
        f"/ 股票 {report.by_asset.get('stock', 0)}）"
    )

    if persist and payload:
        report.written = save_universe(settings, payload)
        # 标的池变了，筛选缓存必须失效，否则页面还会用旧池子筛。
        from app.utils.cache import clear

        clear("标的池已更新")
    return report


def is_fund_index(fund_type: str, name: str = "") -> bool:
    """基金是否被动指数型（独立函数名，避免与 `is_index_fund` 参数混淆）。"""
    return is_index_fund(fund_type, name)


#: 需要跨重建保留的收益字段
_RETURN_FIELDS: tuple[str, ...] = (
    "ret_1w", "ret_1m", "ret_3m", "ret_6m", "ret_1y", "ret_3y", "ret_ytd",
)

#: 计算「周期位置」时回看的年数。
#:
#: 为什么是 5 年：A 股主要周期行业（钢铁、煤炭、有色、化工、航运）
#: 的完整库存/产能周期约 **5-8 年**。5 年能覆盖一轮完整周期，
#: 又不至于因为太老的数据（股权分置改革前、注册制前）失真。
CYCLE_LOOKBACK_YEARS: int = 5

#: 参与计算的最少日线根数。太少时算出的"位置"没有意义
#: （上市 3 个月的股票，它的"5 年区间"其实就是最近 3 个月）。
CYCLE_MIN_BARS: int = 240  # 约 1 年

#: **做周期判断所需的最少日线根数**（约 4 年 ≈ 976 根，取 980）。
#:
#: 为什么「算位置」和「下判断」用两个门槛：
#:   算位置 -> 240 根就够（"近 1 年位置"本身也是信息）
#:   下判断 -> 必须 4 年以上，否则不能声称"它在完整周期中的位置"
#:
#: 实测背景：全 A 股第一遍只拉了 2 年（~492 根），于是每只股票都能算出
#: "近 2 年位置"。把 2 年新高标成"5 年顶部"是**误导**——中国神华
#: （煤炭周期股）正是典型：**2 年新高不等于周期顶部**。
#: 所以不足 4 年时只记录、不惩罚，并提示先跑 `app.cli deepen`。
CYCLE_MIN_BARS_FOR_SIGNAL: int = 980


def compute_cycle_position(
    dates: Any,
    closes: Any,
    *,
    lookback_years: int = CYCLE_LOOKBACK_YEARS,
    min_bars: int = CYCLE_MIN_BARS,
) -> dict[str, Any]:
    """算**周期位置**：现价在近 N 年价格区间中的相对位置（0=底部，1=顶部）。

    为什么这个指标重要
    ------------------
    用户的原话是「有些股票是周期性的，时间越长胜率越高」。这是对的，
    但**只把历史拉长并不自动改善选股**——必须有指标去用它。

    周期股最典型的亏钱方式，是**在周期顶部买入**：

        近 1 年涨 60%、近 3 月还在涨 -> 动量类因子会给高分
        但它同时处在 5 年区间的 95% 位置 -> 周期很可能已经见顶

    短样本看不出这个区别（整个 2 年样本可能都处在周期上行段），
    这正是"时间越长胜率越高"的机制所在。

    Args:
        dates: 日期序列（可与 closes 等长）。
        closes: 收盘价序列。
        lookback_years: 回看年数。
        min_bars: 窗口内最少根数；不足则 `pos_5y=None`（**不猜**）。

    Returns:
        `{"high_5y": ..., "low_5y": ..., "pos_5y": ..., "bars_5y": ...}`
        数据不足时后三项为 None —— **宁可留空，不要给一个编出来的位置**。
    """
    empty: dict[str, Any] = {
        "high_5y": None,
        "low_5y": None,
        "pos_5y": None,
        "bars_5y": 0,
    }
    try:
        frame = pd.DataFrame(
            {"date": pd.to_datetime(list(dates)), "close": list(closes)}
        ).dropna()
    except Exception:  # noqa: BLE001 - 脏数据不该让整批失败
        return empty
    if frame.empty:
        return empty

    frame = frame.sort_values("date")
    end_day = frame["date"].iloc[-1]
    start_day = end_day - pd.DateOffset(years=lookback_years)
    window = frame[frame["date"] >= start_day]
    if len(window) < min_bars:
        # 样本不够就**不给位置**。用 3 个月算出来的"5年位置"是误导。
        return {**empty, "bars_5y": int(len(window))}

    high = float(window["close"].max())
    low = float(window["close"].min())
    last = float(frame["close"].iloc[-1])
    span = high - low
    if span <= 0:
        # 价格完全不动（停牌/数据异常）——位置无意义
        return {**empty, "high_5y": high, "low_5y": low, "bars_5y": int(len(window))}

    pos = (last - low) / span
    return {
        "high_5y": round(high, 6),
        "low_5y": round(low, 6),
        "pos_5y": round(max(0.0, min(1.0, pos)), 4),
        "bars_5y": int(len(window)),
    }


def _preserve_existing_returns(
    settings: AppSettings,
    payload: list[dict[str, Any]],
    *,
    read_frame: Any = None,
) -> int:
    """把库里已有的区间收益回填到本次 payload 的空位里。

    只在"本次没抓到该字段"时回填；本次抓到了就用本次的（新数据优先）。

    Args:
        settings: 应用配置。
        payload: 本次要写入的行（**原地修改**）。
        read_frame: 可注入的读库函数，默认用模块级的 `read_df`。
            **做成参数是为了可测**：测试里 monkeypatch 模块属性时，
            若 pytest 以不同方式导入了模块，桩可能打在另一个模块实例上，
            出现"打了桩却仍在读真库"、结果随执行顺序时好时坏的情况
            （实测：单文件跑通过，与 test_config_cli 一起跑就失败）。
            显式传参让测试与模块身份无关。

    Returns:
        被回填过的标的数量。
    """
    reader = read_frame or read_df

    # 本次完全没带收益的标的才需要查库，避免无谓的大查询
    need = [
        row
        for row in payload
        if any(row.get(f) is None for f in _RETURN_FIELDS)
    ]
    if not need:
        return 0

    # 注意：engine 只在**真正用默认 reader** 时才取。
    # 早先写成 `reader(sql, engine=get_engine(settings))`，Python 会先求值参数，
    # 于是即使注入了假 reader，仍会去连库；连不上就抛 DatabaseUnavailable，
    # 再被下面的 except 吞成"没有可保留的值"——一个基础设施故障被伪装成
    # "无事可做"，而且不报错。测试里表现为"单跑通过、与别的测试一起跑失败"。
    kwargs: dict[str, Any] = {}
    if read_frame is None:
        kwargs["engine"] = get_engine(settings)

    try:
        engine = kwargs.get("engine")
        has_as_of = bool(engine is not None and _db_has_column(engine, "universe", "returns_as_of"))
        cols = [*_RETURN_FIELDS, *(["returns_as_of"] if has_as_of else [])]
        existing = reader(
            text(
                f"SELECT code, asset_type, {', '.join(cols)} FROM universe"
            ),
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001 - 保留收益失败不该拖垮重建
        # 用 warning：这条曾经被静默吞掉，表现为"保留了 0 个标的"却看不出原因。
        logger.warning(
            f"[标的池] 读取已有区间收益失败，本次不做保留"
            f"（重建仍会继续）：{type(exc).__name__}: {exc}"
        )
        return 0
    if existing.empty:
        return 0

    lookup: dict[tuple[str, str], dict[str, Any]] = {
        (str(r["code"]), str(r["asset_type"])): r for r in existing.to_dict("records")
    }
    import os as _os

    if _os.environ.get("AFC_DEBUG_PRESERVE"):
        print(f"[探针] need={[(r['code'], r['asset_type']) for r in need]}")
        print(f"[探针] lookup keys={list(lookup)}")
        print(f"[探针] existing.empty={existing.empty}")
    preserved = 0
    for row in need:
        old = lookup.get((str(row["code"]), str(row["asset_type"])))
        if _os.environ.get("AFC_DEBUG_PRESERVE"):
            print(f"[探针] {row['code']} old is None? {old is None}")
        if not old:
            continue
        touched = False
        for field_name in _RETURN_FIELDS:
            if row.get(field_name) is None and old.get(field_name) is not None:
                # pandas 把 NULL 读成 NaN，NaN 写回库里会变成 NULL，
                # 但这里只回填"非 None"的值，所以顺便挡掉 NaN。
                value = old[field_name]
                if isinstance(value, float) and value != value:  # NaN
                    continue
                row[field_name] = float(value)
                touched = True
        # 本次没带来收益、回填了旧收益时，快照日期也必须跟着旧收益走，
        # 不能保留一个看起来更新的日期（那会把陈旧收益伪装成新鲜）。
        if touched and row.get("returns_as_of") is None and "returns_as_of" in old:
            old_as_of = old.get("returns_as_of")
            if old_as_of is not None and not (
                isinstance(old_as_of, float) and old_as_of != old_as_of
            ):
                row["returns_as_of"] = old_as_of
        if touched:
            preserved += 1
    return preserved


def _db_has_column(engine: Any, table_name: str, column_name: str) -> bool:
    """检查**实际数据库表**是否有某列。

    `app.models.universe` 是 Python 侧定义（含 019 迁移的新列），但内存
    SQLite 测试镜像可能是旧结构。写 SQL 前必须按真实表结构判断，否则
    拼出的 INSERT 会引用镜像里不存在的列而整批失败。
    """
    from sqlalchemy import inspect

    try:
        return column_name in {c["name"] for c in inspect(engine).get_columns(table_name)}
    except Exception as exc:  # noqa: BLE001 - 探测失败按「没有该列」降级
        logger.debug(f"[标的池] 读取 {table_name} 列信息失败：{exc}")
        return False


def mark_data_status(
    settings: AppSettings,
    items: Iterable[dict[str, Any]],
) -> int:
    """写入**源侧确认**的数据状态（unlisted / no_source）。

    为什么单独一个函数
    ------------------
    全集闸门要求池内每个标的有确定状态。`ok / insufficient / suspended` 能从
    本地日线现场推导，写库反而会过期；但「这个代码在数据源里根本没有行情」
    （未上市/已退市）是**探测出来的事实**，必须连同依据与时间落库，否则下次
    体检又会被当成未确认。

    只管两件事：写状态、留证据。不做任何推断——调用方必须确实探测过。

    Args:
        items: [{"code", "asset_type", "status", "reason"}]，
            status 只接受 unlisted / no_source / None（None = 清除旧判断）。

    Returns:
        实际更新的行数。
    """
    engine = get_engine(settings)
    if not _db_has_column(engine, "universe", "data_status"):
        logger.debug("[标的池] universe 没有 data_status 列，跳过状态写入")
        return 0
    payload = []
    for item in items:
        code = str(item.get("code") or "").strip()
        asset_type = str(item.get("asset_type") or "").strip()
        status = item.get("status")
        if not code or not asset_type:
            continue
        if status not in (None, "unlisted", "no_source"):
            raise ValueError(f"mark_data_status 只接受源侧状态，收到 {status!r}")
        payload.append(
            {
                "code": code,
                "asset_type": asset_type,
                "status": status,
                "reason": (str(item.get("reason") or "")[:255] or None),
            }
        )
    if not payload:
        return 0
    stmt = text(
        "UPDATE universe SET data_status = CAST(:status AS TEXT),"
        " data_status_reason = CAST(:reason AS TEXT),"
        " data_status_at = CASE WHEN CAST(:status AS TEXT) IS NULL THEN NULL ELSE now() END"
        " WHERE code = CAST(:code AS TEXT) AND asset_type = CAST(:asset_type AS TEXT)"
    )
    with transaction(engine) as conn:
        updated = sum(
            int(conn.execute(stmt, row).rowcount or 0) for row in payload
        )
    logger.info(f"[标的池] 写入源侧数据状态 {updated} 行")
    return updated


def save_universe(settings: AppSettings, rows: list[dict[str, Any]]) -> int:
    """把标的池写入数据库（分批，避免单条语句过大）。

    若调用方在行里带了 `returns_as_of`（`sync_stock_universe_from_bars` 会带），
    且库表确有该列，则把它一并写入/更新——这样收益快照有真实数据日期，
    而不是 `updated_at` 的写入日。旧库 / SQLite 镜像缺列时剥掉该键，
    完全退回原口径，绝不引用不存在的列。
    """
    engine = get_engine(settings)
    update_cols = [
        "name", "category", "fund_type", "is_index_fund", "source",
        "nav", "ret_1w", "ret_1m", "ret_3m", "ret_6m", "ret_1y", "ret_3y", "ret_ytd",
        "high_5y", "low_5y", "pos_5y", "bars_5y",
    ]
    want_returns_as_of = bool(rows) and any("returns_as_of" in r for r in rows)
    has_returns_as_of = (
        _db_has_column(engine, "universe", "returns_as_of") if want_returns_as_of else False
    )
    if has_returns_as_of:
        update_cols = [*update_cols, "returns_as_of"]
    total = 0
    with transaction(engine) as conn:
        for chunk in _chunks(rows, 500):
            effective = chunk
            if want_returns_as_of and not has_returns_as_of:
                effective = [
                    {k: v for k, v in r.items() if k != "returns_as_of"} for r in chunk
                ]
            total += upsert(
                universe,
                effective,
                ["code", "asset_type"],
                update_cols,
                conn=conn,
            )
    logger.info(f"[标的池] 入库 {total} 行")
    # 北交所股票正常上市但不参与交易：每次重建后统一打排除标记。
    try:
        from app.data.tradable import BSE_STOCK_PREFIXES, EXCLUDE_REASON

        pattern = "^(" + "|".join(BSE_STOCK_PREFIXES) + ")"
        with transaction(engine) as conn:
            conn.execute(
                text(
                    "UPDATE universe SET tradable=false, exclude_reason=:r "
                    "WHERE asset_type='stock' AND code ~ :p "
                    "AND tradable IS DISTINCT FROM false"
                ),
                {"r": EXCLUDE_REASON, "p": pattern},
            )
    except Exception as exc:  # noqa: BLE001 - 旧库缺列时不影响入库
        logger.warning(f"[标的池] 北交所排除标记失败（忽略）：{exc}")
    return total


def sync_stock_universe_from_bars(
    settings: AppSettings,
    *,
    codes: Iterable[str] | None = None,
    min_bars: int = 120,
) -> int:
    """把**本地已有日线**的股票补给 `universe`，收益从日线直接算。

    为什么需要这个函数
    ------------------
    `universe` 的股票池原先只来自 `fetch_index_constituents`（指数成分股），
    而那是**联网抓取**、很慢。于是出现一种割裂：

        `config.yaml` 加了 82 只股票 → `instruments` 有了 → `daily_bars` 也有了
        但 `universe` 里没有 → **筛选器看不到它们** → "每日股票推荐"永远是空的

    用户要的是"每天更新股票推荐"，而筛选必须经过 `universe`。
    既然本地已经有这些股票的完整日线，就没必要再联网抓一遍——
    直接用 `daily_bars` 算区间收益写进 `universe`。

    Args:
        codes: 要处理的代码；None = `daily_bars` 里所有 `adjust` 唯一的标的。
        min_bars: 日线少于这个数量就跳过（样本太短算出的区间收益不可信）。

    Returns:
        写入/更新的行数。
    """
    from app.data.etf_backfill import compute_interval_returns

    engine = get_engine(settings)
    wanted = {normalize_code(c) for c in codes} if codes else None

    params: dict[str, Any] = {"min_bars": int(min_bars)}
    code_clause = ""
    if wanted:
        code_clause = " AND b.code = ANY(:codes)"
        params["codes"] = sorted(wanted)

    # 生产 daily_bars 主键含 adjust（同一 code 可能并存 none/qfq 两套日线，
    # 混读会污染 ret_1y）；内存 SQLite 镜像可能没有 adjust 列，降级到原口径。
    # instruments.status 同理：有就排除 non_normal，没有就交给 screener 按名称兜底。
    has_adjust = _db_has_column(engine, "daily_bars", "adjust")
    has_status = _db_has_column(engine, "instruments", "status")
    # 生产库 031 起有 asset_type；000905 同码并存指数(none)与股票(qfq)两套行，
    # 只靠 adjust 过滤仍可能在口径缺失时混读，这里显式限定股票行。
    has_bar_asset = _db_has_column(engine, "daily_bars", "asset_type")
    adjust_clause = " AND b.adjust = :adjust" if has_adjust else ""
    bar_asset_clause = " AND b.asset_type = 'stock'" if has_bar_asset else ""
    if has_adjust:
        params["adjust"] = "qfq"
    else:
        logger.debug("[标的池] daily_bars 无 adjust 列，降级为不按复权过滤（兼容测试镜像）")
    status_clause = (
        " AND COALESCE(i.status, 'active') <> 'non_normal'" if has_status else ""
    )

    select_sql = (
        "SELECT b.code, b.trade_date AS date, b.close "
        "FROM daily_bars b "
        f"JOIN instruments i ON i.code = b.code AND i.asset_type = 'stock'{status_clause} "
        f"WHERE b.close IS NOT NULL{adjust_clause}{bar_asset_clause}{code_clause} "
        "ORDER BY b.code, b.trade_date"
    )
    try:
        frame = read_df(text(select_sql), params, engine=engine)  # noqa: S608 - 仅拼接固定字面量，值走参数
    except Exception as exc:  # noqa: BLE001 - 镜像结构不齐时降级到原始口径
        if not (has_adjust or has_status or has_bar_asset):
            raise
        logger.debug(f"[标的池] 按复权/状态过滤读取失败，降级原始口径：{exc}")
        params.pop("adjust", None)
        fallback_sql = (
            "SELECT b.code, b.trade_date AS date, b.close "
            "FROM daily_bars b "
            "JOIN instruments i ON i.code = b.code AND i.asset_type = 'stock' "
            f"WHERE b.close IS NOT NULL{code_clause} "
            "ORDER BY b.code, b.trade_date"
        )
        frame = read_df(text(fallback_sql), params, engine=engine)  # noqa: S608 - 仅拼接固定字面量
    if frame.empty:
        return 0

    # **名称只从 instruments 的 stock 行取**。
    # 不能用 `universe` 里同代码的名称——A 股与基金代码都是 6 位数字，
    # `000001` 在 universe 里同时存在"平安银行"（stock）与
    # "华夏成长混合"（fund）两行，取错就会把股票名写成基金名。
    names: dict[str, str] = {}
    try:
        name_frame = read_df(
            text(
                "SELECT code, name FROM instruments "
                "WHERE asset_type = 'stock' AND name IS NOT NULL AND name <> ''"
            ),
            engine=engine,
        )
        names = {str(r["code"]): str(r["name"]) for r in name_frame.to_dict("records")}
    except Exception as exc:  # noqa: BLE001 - 名称非必需
        logger.debug(f"[标的池] 取股票名称失败：{exc}")

    # 该批收益快照对应的真实数据日期（不是 updated_at）：取这组日线里的
    # 最新交易日。个别组没有有效日期时用整批最新日兜底。
    all_dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
    batch_latest = all_dates.max().date() if not all_dates.empty else None

    rows: list[dict[str, Any]] = []
    for code, group in frame.groupby("code"):
        code = normalize_code(str(code))
        if len(group) < min_bars:
            continue
        # compute_interval_returns 只吃归一化列名（trade_date/close）；
        # 这里的 SQL 把 trade_date 别名成 date，故在入口换回来。
        returns = compute_interval_returns(
            group[["date", "close"]].rename(columns={"date": "trade_date"})
        )
        closes = pd.to_numeric(group["close"], errors="coerce").dropna()
        if closes.empty:
            continue
        last_close = float(closes.iloc[-1])
        cycle = compute_cycle_position(group["date"], closes)
        group_dates = pd.to_datetime(group["date"], errors="coerce").dropna()
        as_of = group_dates.max().date() if not group_dates.empty else batch_latest
        row: dict[str, Any] = {
            "code": code,
            "name": names.get(code, ""),
            "asset_type": "stock",
            "fund_type": "自选股票池（本地日线）",
            "category": classify("", names.get(code, ""), "stock"),
            "is_index_fund": False,
            "source": "daily_bars_local",
            "nav": last_close,
            **{k: v for k, v in returns.items() if k in _RETURN_FIELDS},
            **cycle,
        }
        if as_of is not None:
            row["returns_as_of"] = as_of
        rows.append(row)
    if not rows:
        return 0
    saved = save_universe(settings, rows)
    logger.info(
        f"[标的池] 从本地日线补 {len(rows)} 只股票"
        f"（筛选器此前看不到它们，导致股票推荐为空）"
    )
    return saved


def sync_fund_universe_from_nav(settings: AppSettings, *, min_points: int = 5) -> int:
    """用本地 `fund_nav` 计算场外基金区间收益并写回 `universe`（不联网）。

    为什么需要它
    ------------
    基金收益快照原先只来自东财排行 `fund_open_fund_rank_em`。东财一限流，
    整个基金池的 `returns_as_of` 就停在旧日期，计划流水线报「基金池未就绪」。
    本地已有净值的基金不需要再等东财：用与股票/ETF 相同的
    `compute_interval_returns` 口径算出来即可。

    边界：
    * 只更新 `universe` 里**已存在**的 fund 行，并保留原名称/分类——
      不能凭净值表造出一行没有名字、没有类型的基金；
    * 净值点少于 `min_points` 的代码跳过并计数，不猜、不补；
    * 不覆盖 `high_5y/low_5y/pos_5y/bars_5y`（本次不计算这些字段）。

    Returns:
        实际写回的行数。
    """
    from app.data.etf_backfill import compute_interval_returns

    engine = get_engine(settings)
    try:
        frame = read_df(
            text(
                "SELECT code, nav_date AS date, unit_nav AS close FROM fund_nav "
                "WHERE unit_nav IS NOT NULL ORDER BY code, nav_date"
            ),
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 没有净值表/镜像缺列时安全退出
        logger.warning(f"[标的池] 读取本地基金净值失败：{type(exc).__name__}: {exc}")
        return 0
    if frame.empty:
        return 0

    try:
        existing_frame = read_df(
            text("SELECT * FROM universe WHERE asset_type = 'fund'"), engine=engine
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[标的池] 读取基金池失败：{type(exc).__name__}: {exc}")
        return 0
    existing = {str(r.get("code") or "").strip(): r for r in existing_frame.to_dict("records")}

    rows: list[dict[str, Any]] = []
    skipped = 0
    for code, group in frame.groupby("code"):
        code = normalize_code(str(code))
        old = existing.get(code)
        if old is None:
            skipped += 1
            continue
        valid = group.assign(close=pd.to_numeric(group["close"], errors="coerce")).dropna(
            subset=["close"]
        )
        if len(valid) < min_points:
            skipped += 1
            continue
        returns = compute_interval_returns(
            valid[["date", "close"]].rename(columns={"date": "trade_date"})
        )
        as_of = pd.to_datetime(valid["date"], errors="coerce").max()
        if pd.isna(as_of):
            skipped += 1
            continue
        row: dict[str, Any] = {
            "code": code,
            "asset_type": "fund",
            "name": old.get("name") or "",
            "category": old.get("category") or "其他",
            "fund_type": old.get("fund_type") or "",
            "is_index_fund": old.get("is_index_fund"),
            "source": "fund_nav_local",
            "nav": float(valid["close"].iloc[-1]),
            **{k: v for k, v in returns.items() if k in _RETURN_FIELDS},
            "returns_as_of": as_of.date(),
        }
        # 本次不计算周期位置，保留库里的旧值而不是写 NULL。
        for kept in ("high_5y", "low_5y", "pos_5y", "bars_5y"):
            if kept in old:
                row[kept] = old.get(kept)
        rows.append(row)

    if not rows:
        logger.info(f"[标的池] 本地净值无可用基金（跳过 {skipped} 只）")
        return 0
    saved = save_universe(settings, rows)
    logger.info(
        f"[标的池] 从本地净值补 {saved} 只基金收益"
        f"（跳过 {skipped} 只：池外或净值不足）"
    )
    return saved


def load_universe(
    settings: AppSettings,
    *,
    asset_type: str | None = None,    categories: Iterable[str] | None = None,
    limit: int | None = None,
    with_return: bool = False,
) -> pd.DataFrame:
    """从库里读标的池，供筛选器使用。"""
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if asset_type:
        clauses.append("asset_type = :asset_type")
        params["asset_type"] = asset_type
    if categories:
        clauses.append("category = ANY(:categories)")
        params["categories"] = list(categories)
    if with_return:
        clauses.append("ret_1y IS NOT NULL")
    from app.data.tradable import tradable_sql

    if tradable_sql(get_engine(settings)):
        clauses.append("COALESCE(tradable, TRUE)")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit_sql = f"LIMIT {int(limit)}" if limit else ""

    return read_df(
        text(
            f"""
            SELECT code, name, asset_type, category, fund_type, is_index_fund, source,
                   nav, ret_1w, ret_1m, ret_3m, ret_6m, ret_1y, ret_3y, ret_ytd
            FROM universe {where}
            ORDER BY COALESCE(ret_1y, -99) DESC, code
            {limit_sql}
            """
        ),
        params,
        engine=get_engine(settings),
    )


def universe_stats(settings: AppSettings) -> dict[str, Any]:
    """标的池概况（CLI/看板用）。"""
    frame = read_df(
        text(
            """
            SELECT asset_type, category, count(*) AS n
            FROM universe GROUP BY asset_type, category ORDER BY asset_type, n DESC
            """
        ),
        engine=get_engine(settings),
    )
    if frame.empty:
        return {"总数": 0, "明细": []}
    return {"总数": int(frame["n"].sum()), "明细": frame.to_dict("records")}


# ---------------------------------------------------------------------------
# 内部
# ---------------------------------------------------------------------------


def _float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if pd.notna(result) else None


def _chunks(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


__all__ = [
    "CATEGORIES",
    "UniverseReport",
    "classify",
    "is_index_fund",
    "to_decimal",
    "infer_theme",
    "fetch_fund_catalog",
    "fetch_fund_rank",
    "fetch_etf_nav_snapshot",
    "fetch_index_constituents",
    "build_universe",
    "save_universe",
    "load_universe",
    "universe_stats",
]
