"""配置加载：YAML + 环境变量覆盖 + 连接串拼接。

优先级（后面的覆盖前面的）
--------------------------
1. 代码内置默认值
2. `config.yaml`（或 `--config` 指定的文件）
3. 环境变量：`AFC_` 前缀，嵌套用 `__` 分隔
   例：`AFC_DATABASE__PASSWORD=xxx`、`AFC_DATA_SOURCES__PRIORITY='["baostock"]'`

为什么不把口令写进 config.yaml：
    PostgreSQL 本机默认 scram-sha-256 认证，必须有口令。
    口令写在文件里有泄露风险，因此支持 `.env` / 环境变量覆盖：
    把 `AFC_DATABASE__PASSWORD` 放进 `.env`（已加入 .gitignore）。
"""

from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

# ----------------------------------------------------------------------------
# 默认值与常量
# ----------------------------------------------------------------------------

#: 仓库根目录（app/config.py -> app/ -> 仓库根）
PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 默认配置文件候选（按顺序查找）
DEFAULT_CONFIG_NAMES = ("config.yaml", "config.local.yaml")

AssetType = Literal["stock", "etf", "fund", "index"]

#: 沪深300 / 中证500 等指数的标准代码（带交易所后缀）
DEFAULT_BENCHMARK_INDICES: list[str] = ["000300", "000905"]

#: 指数代码 -> 中文名（用于报告与看板展示）
INDEX_NAMES: dict[str, str] = {
    "000001": "上证指数",
    "000300": "沪深300",
    "000905": "中证500",
    "000852": "中证1000",
    "399001": "深证成指",
    "399006": "创业板指",
}


class ConfigError(RuntimeError):
    """配置文件不存在 / 格式错误 / 字段非法。"""


# ----------------------------------------------------------------------------
# 子配置
# ----------------------------------------------------------------------------


class DatabaseSettings(BaseModel):
    """PostgreSQL 连接与连接池设置。"""

    host: str = "localhost"
    port: int = 5432
    user: str = "postgres"
    password: str = ""
    database: str = "ashare_fund"

    # 连接池：池内常驻 5 条，忙时可临时溢出 10 条
    pool_size: int = 5
    max_overflow: int = 10
    pool_timeout: int = 30
    pool_recycle: int = 1800  # 30 分钟回收，避免被防火墙/服务端断开的长连接
    echo: bool = False

    #: 建库时连接的维护库
    maintenance_db: str = "postgres"
    #: 连接超时（秒），连不上要快速报错而不是挂住
    connect_timeout: int = 10

    def dsn(self, *, database: str | None = None) -> str:
        """拼接业务连接串：`postgresql+psycopg://user:pass@host:port/db`。"""
        return self._build_dsn(database or self.database, "postgresql+psycopg")

    def maintenance_dsn(self, *, mask_password: bool = False) -> str:
        """拼接维护连接串：连到 `postgres` 库，用于 `CREATE DATABASE`。

        Args:
            mask_password: True 时用 `***` 替换口令——**任何面向用户的输出都必须用它**，
                因为 psycopg 的连接错误信息会原样回显连接串，从而泄露口令。
        """
        if mask_password:
            auth = quote(self.user, safe="")
            if self.password:
                auth = f"{auth}:***"
            return (
                f"postgresql://{auth}@{self.host}:{self.port}/{self.maintenance_db}"
                f"?connect_timeout={self.connect_timeout}"
            )
        return self._build_dsn(self.maintenance_db, "postgresql")

    def psycopg_dsn(self, *, database: str | None = None) -> str:
        """拼接 psycopg3 原生连接串（建库时先用它探测/创建数据库）。"""
        return self._build_dsn(database or self.database, "postgresql")

    def _build_dsn(self, database: str, scheme: str) -> str:
        if not self.user:
            raise ConfigError("database.user 不能为空")
        # 口令可能含 @ : / 等特殊字符，必须 URL 编码
        auth = quote(self.user, safe="")
        if self.password:
            auth = f"{auth}:{quote(self.password, safe='')}"
        return (
            f"{scheme}://{auth}@{self.host}:{self.port}/{database}"
            f"?connect_timeout={self.connect_timeout}"
        )

    def safe_dsn(self) -> str:
        """脱敏连接串（日志/报错用，口令替换为 ***）。"""
        auth = quote(self.user, safe="")
        if self.password:
            auth = f"{auth}:***"
        return f"postgresql+psycopg://{auth}@{self.host}:{self.port}/{self.database}"


class WatchlistSettings(BaseModel):
    """自选池：股票 / ETF / 场外基金 / 指数。"""

    stocks: list[str] = Field(default_factory=list)
    etfs: list[str] = Field(default_factory=list)
    funds: list[str] = Field(default_factory=list)
    indices: list[str] = Field(default_factory=lambda: list(DEFAULT_BENCHMARK_INDICES))

    @field_validator("stocks", "etfs", "funds", "indices", mode="before")
    @classmethod
    def _normalize_codes(cls, value: Any) -> Any:
        """统一成 6 位字符串代码：去空格、去交易所后缀、补前导 0。

        用户可能写 `000001`、`1`、`sz000001`、`600519.SH`，都归一化成 6 位。
        """
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        out: list[str] = []
        for raw in value:
            code = normalize_code(raw)
            if code and code not in out:
                out.append(code)
        return out

    def all_codes(self) -> list[str]:
        """去重后的全部标的代码。"""
        seen: list[str] = []
        for group in (self.stocks, self.etfs, self.funds, self.indices):
            for code in group:
                if code not in seen:
                    seen.append(code)
        return seen

    def asset_type_of(self, code: str) -> str:
        """按自选池分组推断资产类型。"""
        code = normalize_code(code)
        if code in self.funds:
            return "fund"
        if code in self.etfs:
            return "etf"
        if code in self.indices:
            return "index"
        return "stock"


class ScheduleSettings(BaseModel):
    """定时任务时间（Asia/Shanghai）。

    五个任务有**先后依赖**，顺序错了会用到旧数据：

        行情同步 -> 消息面 -> 市场评分 -> 模拟仓推进 -> 日报

    详见 `_check_order`。
    """

    enabled: bool = True
    update_time: str = "15:30"  # 收盘后增量更新行情/净值
    news_time: str = "16:05"  # 抓取当日消息面（主时点，参与顺序校验）
    #: 消息面的**补充采集时点**（主时点之外）。
    #:
    #: 为什么需要：快讯源（财联社/东财/同花顺/新浪/富途）只返回"当前最新 N 条"，
    #: **没有按日期回溯的能力**。服务当天没开机 → 那一次没跑 → 这一整天永久空洞，
    #: 而且不报错。实测 2026-10 有 4 个交易日 `news_items` 完全为 0 条，
    #: 另有 9 天只剩「东财财经早餐」1 条（早餐源是每日单篇，与时点无关，
    #: 所以它恰好证明了"任务跑了、但快讯源没采到/或任务没跑"两种情况都存在）。
    #:
    #: 同花顺 `GET /api/news/flash/list` 是游标式（seq）翻页，同样没有日期参数，
    #: **补不了历史**。所以唯一可靠的解法是把采集窗口打散：
    #: 只要当天开过几小时机，就能采到其中几个时点，而不是赌 16:05 那一刻。
    news_extra_times: list[str] = Field(
        default_factory=lambda: ["10:05", "12:05", "14:05", "20:05"]
    )
    score_time: str = "16:00"  # 计算市场温度 + 生成信号
    sim_time: str = "16:15"  # 把模拟仓推进到最新交易日
    plan_time: str = "16:20"  # 生成可执行交易计划（股票每日/基金每周）
    report_time: str = "18:10"  # 生成每日报告（18 点后，排在谷时事件抽取之后）
    llm_time: str = "18:05"  # 谷时抽取新闻事件并物化因子（避开 14:00-18:00 高峰）
    run_on_start: bool = True  # 启动时立即做一次补全检查
    account_restore_weekday: Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"] | None = None
    account_restore_time: str = "03:30"
    account_restore_pg_bin: Path | None = None
    account_restore_batches: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list)

    @field_validator(
        "update_time", "news_time", "score_time", "sim_time", "plan_time", "report_time", "llm_time", "account_restore_time"
    )
    @classmethod
    def _check_hhmm(cls, value: str) -> str:
        return _parse_hhmm(value)[2]

    @field_validator("news_extra_times", mode="before")
    @classmethod
    def _normalize_extra_times(cls, value: Any) -> Any:
        """允许省略、单值或列表，并统一成 HH:MM 字符串列表。

        YAML 里 `10:05` 不加引号会被当成六十进制整数（=605），
        所以这里同时接受 int 并还原成时间，避免模板被复制错就整条链路坏掉。
        """
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        out: list[str] = []
        for item in value:
            if isinstance(item, int) and not isinstance(item, bool):
                # YAML 1.1 把 `10:05` 当六十进制整数：10*60+5 = 605。
                # 还原必须按 /60、%60，按 /100、%100 会得到 06:05（错 4 小时）。
                if not 0 <= item <= 1439:  # 最大 23:59
                    raise ValueError(f"news_extra_times 里的 {item} 不是合法时间")
                out.append(f"{item // 60:02d}:{item % 60:02d}")
            else:
                out.append(str(item).strip())
        return out

    @field_validator("news_extra_times")
    @classmethod
    def _check_extra_times(cls, value: list[str]) -> list[str]:
        return [_parse_hhmm(item)[2] for item in value]

    def news_times_all(self) -> list[tuple[int, int]]:
        """所有消息面采集时点（主时点 + 补充时点），**去重保序**。

        去重是必要的：用户完全可能把 16:05 又写进补充时点，
        那会注册两个同 id 的 cron，`replace_existing` 会悄悄吞掉一个。
        """
        out: list[tuple[int, int]] = []
        for raw in [self.news_time, *self.news_extra_times]:
            hour, minute, _ = _parse_hhmm(raw)
            if (hour, minute) not in out:
                out.append((hour, minute))
        return out

    @model_validator(mode="after")
    def _check_order(self) -> ScheduleSettings:
        """校验任务顺序。

        为什么必须校验：这些任务**不是各自独立**的。
        模拟仓推进要用当天的行情和刚算出的市场状态；如果 `sim_time`
        早于 `update_time`，模拟仓每天都在用昨天的数据做决策，
        而且**不会报错**——只是结果悄悄变错。这种错最难发现，所以直接拦住。

        交易计划同理：它要用当天的行情算 ATR 与价格，还要用当天的市场温度
        决定仓位预算。排在评分/模拟仓之前会**整天用昨天的价格给条件单价**。
        """
        order = [
            ("update_time", "行情同步"),
            ("score_time", "市场评分"),
            ("sim_time", "模拟仓推进"),
            ("plan_time", "交易计划"),
            ("report_time", "日报"),
        ]
        parsed = [(name, label, _parse_hhmm(getattr(self, name))) for name, label in order]
        for (_, prev_label, prev), (_, cur_label, cur) in zip(parsed, parsed[1:], strict=False):
            if (cur[0], cur[1]) < (prev[0], prev[1]):
                raise ValueError(
                    f"任务顺序不对：{cur_label}（{cur[0]:02d}:{cur[1]:02d}）"
                    f"早于 {prev_label}（{prev[0]:02d}:{prev[1]:02d}）。"
                    f"模拟仓推进必须排在行情同步与市场评分之后，否则会用旧数据做决策"
                )
        # news 只要不晚于日报即可（它喂的是日报的消息面）
        news = _parse_hhmm(self.news_time)
        report = _parse_hhmm(self.report_time)
        if (news[0], news[1]) > (report[0], report[1]):
            raise ValueError(
                f"消息面抓取（{self.news_time}）晚于日报（{self.report_time}），"
                "日报将拿不到当日消息面"
            )
        # 事件抽取要在消息面之后（没新闻就没什么可抽的）
        llm = _parse_hhmm(self.llm_time)
        if (llm[0], llm[1]) < (news[0], news[1]):
            raise ValueError(
                f"事件抽取（{self.llm_time}）早于消息面抓取（{self.news_time}）——"
                "那时当天的新闻还没入库"
            )
        return self

    def at(
        self, which: Literal["update", "news", "score", "sim", "plan", "report", "llm"]
    ) -> tuple[int, int]:
        """取 (hour, minute)。"""
        raw = {
            "update": self.update_time,
            "news": self.news_time,
            "score": self.score_time,
            "sim": self.sim_time,
            "plan": self.plan_time,
            "report": self.report_time,
            "llm": self.llm_time,
        }[which]
        hour, minute, _ = _parse_hhmm(raw)
        return hour, minute


class RiskBudgetSettings(BaseModel):
    """风险预算：把「我能承受多少回撤」翻译成「每笔能亏多少、总共能亏多少」。

    为什么单独成节
    --------------
    用户的原话是「**可接受 15-17 个点的回撤**」。这是一句**约束**，
    不是一个可以直接下单的数字。它必须被翻译两遍才能用：

        1. 整个组合同时被打掉时最多亏多少  -> `max_drawdown_tolerance`
        2. 分摊到单笔                        -> `risk_per_trade`

    翻译链条::

        单笔风险 = 可接受回撤 ÷ 计划持仓数
        组合上限 = 可接受回撤（同时被打掉的最坏情况）

    之前这两个数字是**写死在模块常量里的**（`DEFAULT_RISK_PER_TRADE = 0.02`），
    只在注释里说明了推导过程。那样用户改了容忍度，程序不会跟着变——
    约束与实现脱节。现在它是显式配置，且下面会校验一致性。

    2% 这个值也正好等于海龟法则的 2% 规则，但**不是抄来的**：
    16%（容忍度中值）÷ 8（持仓数）= 2%。
    """

    #: 可接受的**最大回撤**（0.16 = 16%）。用户口径是 15%-17%，取中值 16%。
    max_drawdown_tolerance: float = 0.16
    #: 计划同时持有的标的数（用于把总回撤摊到单笔）
    planned_positions: int = 8
    #: 覆盖：显式指定单笔风险（None = 由上面两项推导）
    risk_per_trade_override: float | None = None
    #: 单一标的最大权重（避免集中度风险）
    max_weight_per_position: float = 0.20
    #: 组合层持仓上限（F04/F07）。与 `planned_positions` 的区别：
    #: 后者只用于把总回撤摊到单笔，前者是**硬闸门**——实际持仓数 +
    #: 新开仓数超过它就按评分截断。默认 12 略宽于 8，允许过渡期。
    max_positions: int = 12

    @property
    def risk_per_trade(self) -> float:
        """单笔风险占权益比例。"""
        if self.risk_per_trade_override is not None:
            return float(self.risk_per_trade_override)
        if self.planned_positions <= 0:
            return 0.02
        return self.max_drawdown_tolerance / self.planned_positions

    @property
    def portfolio_risk_limit(self) -> float:
        """组合风险上限 = 可接受回撤本身。

        同时被打掉就是最坏情况；超过它说明这套建议本身就超出了用户的约束。
        """
        return float(self.max_drawdown_tolerance)

    @model_validator(mode="after")
    def _check(self) -> RiskBudgetSettings:
        if not 0 < self.max_drawdown_tolerance < 1:
            raise ValueError("max_drawdown_tolerance 必须在 0 与 1 之间（如 0.16 表示 16%）")
        if self.planned_positions < 1:
            raise ValueError("planned_positions 至少为 1")
        risk = self.risk_per_trade
        if not 0 < risk <= 0.10:
            raise ValueError(
                f"推导出的单笔风险 {risk:.2%} 不合理。"
                f"按「可接受回撤 {self.max_drawdown_tolerance:.0%} ÷ "
                f"{self.planned_positions} 个持仓」应为 "
                f"{self.max_drawdown_tolerance / max(1, self.planned_positions):.2%}；"
                "若确实要用更激进/保守的值，请显式设置 risk_per_trade_override"
            )
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "可接受回撤": self.max_drawdown_tolerance,
            "计划持仓数": self.planned_positions,
            "推导单笔风险": self.risk_per_trade,
            "组合风险上限": self.portfolio_risk_limit,
            "单一标的权重上限": self.max_weight_per_position,
        }


class HithinkSettings(BaseModel):
    """同花顺金融数据（可选增强源）。

    定位：**只补免费源拿不到的数据**，不参与日线主链路。
    行情/K 线仍然走 baostock/akshare —— "离线可用、零外部依赖"是这个项目的
    硬约束，把主数据链路押在一个需要 API Key 的托管服务上，等于把
    "断网就废"写进架构。

    目前只用到它一件事：**基金同类排名真值**（4433 法则需要）。
    免费源给不出"全市场同类前 X%"，只能给"我这 8 只里的前 X%"，
    后者统计意义接近零 —— 这正是 `fund.py` 里 `MIN_POOL_SIZE=10`
    导致 4433 长期恒为 False 的根因。

    `api_key` 为空时整条链路自动跳过，行为与接入前**完全一致**。
    密钥来源（优先级从低到高）：
      1. `config.yaml` 的 `data_sources.hithink.api_key`
      2. 环境变量 `AFC_DATA_SOURCES__HITHINK__API_KEY`
    密钥只用于请求头 `X-api-key`，**不写日志、不进数据库**。
    """

    #: 同花顺开放平台签发的密钥（sk-fuyao 开头）。留空 = 停用该数据源。
    api_key: str = ""
    base_url: str = "https://fuyao.aicubes.cn"
    #: 同类排名缓存的保鲜期（自然日）。排名按周更新，5 天足够且能避开限流。
    fund_rank_max_age_days: int = 5
    #: 同类排名的分母下限。低于此值视为"同类样本不足"，不据此判定 4433。
    #: 全市场同类通常数百只；设 30 是防止"某个细分品类只有十几只"时
    #: 用一个漂亮的分位骗过筛选器。
    min_peer_total: int = 30

    @property
    def enabled(self) -> bool:
        """是否启用：只看密钥是否为空，不看别的开关。

        刻意不提供 `enabled: bool` 配置项——那种开关会造出
        "配了 key 却忘了打开开关"的沉默失败，排查成本远高于收益。
        """
        return bool(self.api_key.strip())

    @field_validator("api_key", mode="before")
    @classmethod
    def _clean_key(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("fund_rank_max_age_days")
    @classmethod
    def _positive_days(cls, value: int) -> int:
        if value < 1:
            raise ValueError("fund_rank_max_age_days 至少为 1 天")
        return value

    @field_validator("min_peer_total")
    @classmethod
    def _positive_total(cls, value: int) -> int:
        if value < 3:
            raise ValueError("min_peer_total 至少为 3")
        return value


#: 按资产类型的默认源顺序（东财系一律置底）。
#:
#: 为什么不能只用一个全局顺序：四类资产能用的源本来就不同——
#: 雪球没有场外基金净值，新浪 ETF 只有不复权，efinance 不支持指数。
#: 一套顺序硬套会让 ETF qfq 直接落到东财，或者让指数走 efinance 取错标的。
#:
#: 东财系（akshare 内的东财接口、efinance）在每一类里都是最后一档：
#: 前面的独立源/非东财链路都拿不到时才兜底。
DEFAULT_PRIORITY_BY_ASSET: dict[str, list[str]] = {
    "stock": ["baostock", "xueqiu", "akshare", "efinance"],
    "etf": ["xueqiu", "baostock", "akshare", "efinance"],
    "index": ["baostock", "xueqiu", "akshare", "efinance"],
    "fund": ["akshare"],
}


class DataSourceSettings(BaseModel):
    """数据源优先级与限流策略。"""

    #: 优先级顺序，前面的失败会自动降级到后面的（未知资产类型用它）
    priority: list[str] = Field(default_factory=lambda: ["baostock", "akshare", "efinance"])
    #: 按资产类型覆盖上面的全局顺序；缺省时用 DEFAULT_PRIORITY_BY_ASSET
    priority_by_asset: dict[str, list[str]] = Field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_PRIORITY_BY_ASSET.items()}
    )
    request_interval_seconds: float = 0.5  # 任意两次外部请求的最小间隔
    max_retries: int = 3
    timeout_seconds: int = 15  # 单次请求超时
    #: 最后一天「尚未披露」时，多久内不重复请求（分钟）。0 = 不节流。
    disclosure_retry_minutes: int = 30
    batch_size: int = 500  # 长任务每 N 行提交一次
    #: 可选的增强数据源（同花顺）。不配密钥就完全不生效。
    hithink: HithinkSettings = Field(default_factory=HithinkSettings)

    @field_validator("priority", mode="before")
    @classmethod
    def _normalize_priority(cls, value: Any) -> Any:
        if value is None:
            return ["akshare", "efinance", "baostock"]
        if isinstance(value, str):
            value = [value]
        out = [str(v).strip().lower() for v in value if str(v).strip()]
        return out or ["akshare", "efinance", "baostock"]

    @field_validator("priority_by_asset", mode="before")
    @classmethod
    def _normalize_priority_by_asset(cls, value: Any) -> Any:
        """把按资产的优先级统一成「小写资产名 -> 小写源名列表」。

        空值/空列表回落默认顺序：宁可回到已知可用的链路，也不要让配置漏写
        变成「没有数据源」。未知资产名保留——注册表排序时按名字找不到就
        自然落到末尾，不影响其它资产。
        """
        if value is None:
            return {k: list(v) for k, v in DEFAULT_PRIORITY_BY_ASSET.items()}
        if not isinstance(value, dict):
            return {k: list(v) for k, v in DEFAULT_PRIORITY_BY_ASSET.items()}
        out: dict[str, list[str]] = {}
        for key, items in value.items():
            asset = str(key).strip().lower()
            if not asset:
                continue
            if isinstance(items, str):
                items = [items]
            names = [str(v).strip().lower() for v in (items or []) if str(v).strip()]
            if names:
                out[asset] = names
        for asset, names in DEFAULT_PRIORITY_BY_ASSET.items():
            out.setdefault(asset, list(names))
        return out

    @field_validator("request_interval_seconds")
    @classmethod
    def _non_negative(cls, value: float) -> float:
        if value < 0:
            raise ValueError("request_interval_seconds 不能为负数")
        return value

    @field_validator("disclosure_retry_minutes")
    @classmethod
    def _retry_minutes_non_negative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("disclosure_retry_minutes 不能为负数")
        return value


class StrategySettings(BaseModel):
    """策略与组合管理参数。"""

    #: 默认复权方式：qfq 前复权 / hfq 后复权 / none 不复权
    adjust: Literal["qfq", "hfq", "none"] = "qfq"
    #: 双均线策略
    ma_fast: int = 20
    ma_slow: int = 60
    #: 信号确认天数（L-27）：1=交叉当天发信号；2=多等一天确认，减少震荡市闪烁
    signal_confirm_days: int = 2
    #: 再平衡：每 20 个交易日检查一次
    rebalance_every_trading_days: int = 20
    #: 或某类资产权重偏离目标超过 15% 触发
    rebalance_drift_threshold: float = 0.15
    #: 单标的最大权重（风控提示用）
    max_single_weight: float = 0.20
    #: F-TB2：组合层目标波动率（年化）。预估波动高于此则按比例压缩持仓、释放现金。
    target_vol: float = 0.12
    #: F-TB2：组合回撤硬止损线（按当前权重回溯的复制组合，相对近一年高点）。
    #: 复制组合回撤跌破此值则把权益压到防守档（股票上限 defend_stock_cap）。
    portfolio_max_drawdown: float = -0.15
    #: F-TB2：回撤保护解除线。复制组合回撤收敛回此值且温度回均衡/进攻档才解除压缩。
    portfolio_drawdown_release: float = -0.075
    #: 回测初始资金
    backtest_initial_cash: float = 100000.0
    #: 回测手续费率（双边按成交额计）
    backtest_fee_rate: float = 0.0003


class TradingCostSettings(BaseModel):
    """交易成本（默认值来自用户的真实费率，可按自己券商改）。

    最低佣金**按资产类型分开**，因为券商的规则本来就不同：
        * 场外基金：申购/赎回是按比例收费，**不存在"最低 5 元"**（免五）
        * 股票：多数券商有 5 元最低佣金
        * ETF：视券商而定，有的免五有的不免

    用一个 `min_commission` 表达不了这个差别会算错成本——
    2 万元本金单笔才 2,000 元左右，ETF 佣金只有 0.2 元；
    若实际有 5 元最低，成本会被低估 25 倍。
    """

    #: 股票佣金费率（用户提供：0.000085540）
    stock_commission_rate: float = 0.000085540
    #: ETF 佣金费率（用户提供：0.0001）
    etf_commission_rate: float = 0.0001
    #: 股票最低佣金（用户：**不免五**）——单笔不足 5 元按 5 元收
    stock_min_commission: float = 5.0
    #: ETF 最低佣金（用户：**算基金，免五**）
    etf_min_commission: float = 0.0
    #: 场外基金最低佣金（用户：**免五**，按比例收申赎费即可）
    fund_min_commission: float = 0.0
    #: 兼容旧字段：未单独指定时的兜底最低佣金
    min_commission: float = 5.0
    #: 印花税，仅卖出收取；2023-08-28 起为 0.0005。ETF/基金免征
    stamp_tax_rate: float = 0.0005
    #: 过户费，双边，仅股票
    transfer_fee_rate: float = 0.00001
    #: 滑点（买入上浮、卖出下浮），默认 5 个基点
    slippage_rate: float = 0.0005
    #: 场外基金申购费率（估算用，A 类/未标注类别）
    fund_purchase_rate: float = 0.0015
    #: C/E 类申购费率（L-5：通常免申购费，改收销售服务费）
    fund_purchase_rate_c: float = 0.0
    fund_purchase_rate_e: float = 0.0
    #: 场外基金赎回费率（**短期**，持有不足 fund_redemption_free_days 天时）
    fund_redemption_rate: float = 0.005
    #: 持有满这么多自然日后基金赎回免费（用户口径：持有一段时间就不用手续费）
    fund_redemption_free_days: int = 30
    #: 持有不足这么多自然日收**惩罚性**赎回费。证监会《公开募集证券投资基金
    #: 运作管理办法》要求对持续持有期少于 7 日的投资人收取不低于 1.5% 的
    #: 赎回费并全额计入基金财产——这是短期频繁申赎的真实成本，不能漏。
    fund_redemption_punitive_days: int = 7
    #: 惩罚性赎回费率（默认 1.5%，监管下限）。
    fund_redemption_punitive_rate: float = 0.015
    #: 单日成交额参与率上限（0.10 = 最多吃掉当日成交额的 10%）。
    #: 依据：流动性约束回测的通用保守假设（不超过 ADV 的 10%），
    #: 再高会明显低估冲击成本；本账户资金量相对宽基 ETF 成交额很小，
    #: 正常不会触发，只用于拦住"低流动标的按理论全额成交"。
    max_participation_rate: float = 0.10

    def min_commission_for(self, asset_type: str) -> float:
        """按资产类型取最低佣金。"""
        kind = str(asset_type or "").lower()
        if kind == "stock":
            return self.stock_min_commission
        if kind == "etf":
            return self.etf_min_commission
        if kind == "fund":
            return self.fund_min_commission
        return self.min_commission

    def to_cost_settings(self):  # noqa: ANN201 - 避免循环导入，返回 app.sim.TradingCostSettings
        from app.sim.broker import TradingCostSettings as _Costs

        return _Costs(
            stock_commission_rate=self.stock_commission_rate,
            etf_commission_rate=self.etf_commission_rate,
            min_commission=self.min_commission,
            stock_min_commission=self.stock_min_commission,
            etf_min_commission=self.etf_min_commission,
            fund_min_commission=self.fund_min_commission,
            stamp_tax_rate=self.stamp_tax_rate,
            transfer_fee_rate=self.transfer_fee_rate,
            slippage_rate=self.slippage_rate,
            fund_purchase_rate=self.fund_purchase_rate,
            fund_purchase_rate_c=self.fund_purchase_rate_c,
            fund_purchase_rate_e=self.fund_purchase_rate_e,
            fund_redemption_rate=self.fund_redemption_rate,
            fund_redemption_free_days=self.fund_redemption_free_days,
            fund_redemption_punitive_days=self.fund_redemption_punitive_days,
            fund_redemption_punitive_rate=self.fund_redemption_punitive_rate,
            max_participation_rate=self.max_participation_rate,
        )


class BudgetSettings(BaseModel):
    """组合预算（用户级资金口径，设置页可改）。"""

    #: 组合总预算（元）：Web 组合回测的默认初始资金、ETF 条件单的默认权益。
    total_capital: float = Field(default=100000.0, gt=0.0)
    #: ETF 条件单单独使用的权益（元）。0 = 跟随 total_capital。
    etf_plan_equity: float = Field(default=0.0, ge=0.0)

    @property
    def effective_etf_equity(self) -> float:
        """ETF 条件单实际使用的权益（0 表示跟随总预算）。"""
        return float(self.etf_plan_equity or self.total_capital)


class EtfRiskSettings(BaseModel):
    max_symbol_weight: float = Field(default=1, gt=0, le=1)
    max_index_weight: float = Field(default=1, gt=0, le=1)
    max_category_weight: float = Field(default=1, gt=0, le=1)
    min_cash_weight: float = Field(default=0, ge=0, le=1)
    gap_loss_pct: float = Field(default=.10, gt=0, lt=1)


class EtfPlanSettings(BaseModel):
    """ETF 条件单报告的默认参数（设置页可改）。"""

    #: 单只单日最多吃掉 ADV20 的比例（容量上限）。
    participation: float = Field(default=0.05, gt=0.0, le=0.5)
    #: 止损 = 买入限价 - N × ATR(14)。
    stop_atr_multiple: float = Field(default=1.5, gt=0.0, le=10.0)
    #: 生成报告后是否默认写入 trade_plan(kind='etf')。
    auto_save: bool = False
    #: 余额宝/货币基金的参考年化（只用于报告估算，不进入回测）。
    cash_yield: float = Field(default=0.015, ge=0.0, le=0.2)
    corporate_actions_path: Path = Path("data/corporate_actions.csv")
    quote_snapshots_path: Path = Path("data/etf_quote_snapshots.json")
    quote_max_age_seconds: int = Field(default=120, gt=0)
    broker_snapshot_max_age_seconds: int = Field(default=120, gt=0)
    exchange_rules_path: Path = Path("data/etf_exchange_rules.csv")
    risk: EtfRiskSettings = Field(default_factory=EtfRiskSettings)


class QuoteGuardSettings(BaseModel):
    max_spread: float = Field(default=.005, gt=0, le=.05)
    max_buy_premium: float = Field(default=.01, gt=0, le=.15)
    max_sell_discount: float = Field(default=.01, gt=0, le=.15)


class ClosingReportSettings(BaseModel):
    """日历日交付时间及真实账户的股票研究预算。"""

    enabled: bool = True
    delivery_time: str = "18:30"
    retry_minutes: int = Field(default=15, ge=5, le=60)
    catchup_days: int = Field(default=7, ge=1, le=31)
    account_alias: str | None = Field(default=None, min_length=1, max_length=32)
    directory: Path = Path("data/reports/closing")
    stock_codes: list[str] = Field(default_factory=list)
    stock_holding_horizons: dict[str, Literal["short", "medium", "long"]] = Field(default_factory=dict)
    stock_budgets: dict[Literal["short", "medium", "long"], Annotated[float, Field(gt=0, le=1)]] = Field(default_factory=dict)
    stock_live_horizons: list[Literal["short", "medium", "long"]] = Field(default_factory=list)
    stock_quote_snapshots_path: Path = Path("data/stock_quote_snapshots.json")
    stock_fundamentals_path: Path = Path("data/stock_fundamentals.csv")
    sell_oco_supported: bool = False
    etf_quote_guard: QuoteGuardSettings = Field(default_factory=QuoteGuardSettings)
    stock_quote_guard: QuoteGuardSettings = Field(default_factory=lambda: QuoteGuardSettings(max_spread=.008))
    quote_guard_overrides: dict[str, QuoteGuardSettings] = Field(default_factory=dict)

    @field_validator("delivery_time")
    @classmethod
    def _closing_time(cls, value: str) -> str:
        hour, minute, formatted = _parse_hhmm(value)
        if (hour, minute) <= (15, 0):
            raise ValueError("日报交付时间须在收盘后")
        return formatted

    @model_validator(mode="after")
    def _closing_budgets(self):
        codes = set(self.stock_codes) | self.stock_holding_horizons.keys() | self.quote_guard_overrides.keys()
        if any(len(c) != 6 or not c.isascii() or not c.isdigit() for c in codes):
            raise ValueError("股票代码须为六位数字")
        if sum(self.stock_budgets.values()) > 1:
            raise ValueError("股票预算之和不能超过可用现金")
        return self


class SimAccountConfig(BaseModel):
    """一个策略模拟仓的配置。"""

    #: 账户标识（也用作数据库主键）
    id: str
    #: 账户展示名
    name: str = ""
    #: 策略名（app/strategies/registry.py 里的 key）
    strategy: str
    #: 初始资金（每个策略一份配额）
    initial_cash: float = 20000.0
    #: 该账户可交易的标的
    universe: list[str] = Field(default_factory=list)
    #: 从全市场股票池/基金池动态选标的（见 app/sim/pool.py）。
    #: 配置了就忽略手写 universe；池子在账户起始日冻结并落进
    #: sim_account.universe_json，之后不再漂移。
    #: 形如 {source: stock|fund|mixed, size: 60, min_bars: 250, ...}
    pool: dict[str, Any] | None = None
    #: 账户起始日（YYYY-MM-DD）。池化账户必须显式给，且**不从更早日期回填**：
    #: 一是避免用 HOLDOUT（2025-01-01~2026-10-15）做历史，
    #: 二是避免「用今天知道会活下来的标的」组池（幸存者偏差）。
    start_date: str | None = None
    #: 覆盖策略默认参数
    params: dict[str, Any] = Field(default_factory=dict)
    #: 是否启用
    enabled: bool = True


class AdviceFollowSettings(BaseModel):
    """E 账户「条件单跟单」：把系统自己的 trade_plan 推荐拿去纸面执行。

    与 A/B/C/D 的区别：那些账户跑的是**策略目标权重**，这里跑的是
    **给用户看的条件单**（触发价/限价/止损/止盈阶梯），因此能回答
    「我照你的建议做，到底行不行、卡在哪」。设计见
    docs/sim-advice-follow-design-2026-11-17.md。
    """

    #: 是否装配该账户（还需 simulation.enabled）
    enabled: bool = True
    account_id: str = "E-advice"
    name: str = "E · 条件单跟单"
    #: 初始资金默认 10 万而非 cash_per_strategy 的 2 万：条件单头寸按
    #: weight≈5% 推导，2 万账户每笔不足千元，高价股会大量撞上「不足 1 手」，
    #: 拒单被资金规模主导就看不出策略本身的问题。
    initial_cash: float = 100000.0
    #: 自动采纳 trade_plan 推荐（无需人工确认）
    auto_adopt: bool = True
    #: 同时持有的条件单标的数上限
    max_positions: int = 8
    #: 单标的占模拟权益上限
    per_position_cap: float = Field(default=0.20, ge=0.0, le=1.0)
    #: 总仓位上限（留现金应对费用与赎回）
    max_invested: float = Field(default=0.95, ge=0.0, le=1.0)

    def as_account(self) -> SimAccountConfig:
        """转成引擎认识的账户配置（strategy 固定为 advice-follow）。"""
        return SimAccountConfig(
            id=self.account_id,
            name=self.name,
            strategy="advice-follow",
            initial_cash=self.initial_cash,
            universe=[],
            params={
                "max_positions": self.max_positions,
                "per_position_cap": self.per_position_cap,
                "max_invested": self.max_invested,
            },
        )


class SimulationSettings(BaseModel):
    """多策略模拟仓总配置。"""

    #: 是否启用模拟仓
    enabled: bool = True
    #: 每个策略的资金配额（当账户未单独指定 initial_cash 时使用）
    cash_per_strategy: float = 20000.0
    #: 业务起始日（回测与补跑的起点）
    start_date: str = "2020-01-02"
    #: 再平衡/调仓的基准标的（市场状态识别用）
    benchmark: str = "000300"
    #: 默认候选池（账户未指定 universe 时使用）
    default_universe: list[str] = Field(
        default_factory=lambda: ["510300", "510500", "008163", "110020", "009267"]
    )
    #: 账户列表
    accounts: list[SimAccountConfig] = Field(default_factory=list)
    #: 单次补跑最多回补多少个交易日（防止误操作一次跑几千天）
    max_catchup_days: int = 400
    #: 调仓死区：权重偏离目标不足该比例就不交易。
    #: 没有死区时价格噪声会驱动频繁买卖，交易成本会吃掉收益。
    rebalance_band: float = 0.02

    #: L4：事件因子账户（默认关闭）。
    #: **只有 `research_trial` 里有 `subject='news_event' and verdict='pass'`
    #: 的记录时才会被装配**——配置只说"我想开"，数据库才说"有没有证据"。
    news_event_account: SimAccountConfig | None = None
    #: 因子新鲜度窗口（自然日）：取决策日或之前 N 天内最近的因子。
    #: **默认 1 天，不是 3 天**（M-27）：谷时抽取（18:05）在当日收盘后进行，
    #: 所以 16:15 的决策看到的"当天因子"总是还没物化——1 天窗口正好覆盖
    #: 这条流水线固有的延迟。3 天窗口会让一条过时消息持续多日影响仓位，
    #: 与 README/base.py「没数据就不调仓」的承诺矛盾。
    #: 窗口外一律视为没有数据（策略维持现状），绝不无限往前填。
    factor_max_age_days: int = 1
    #: 现金日度无风险年化收益（F12-3）。默认 0.0 保持历史回测数字不变；
    #: 验证防守档温度有效性时才开启，避免把现金收益误算成择时能力。
    cash_annual_yield: float = 0.0
    #: E 账户：条件单跟单（把 trade_plan 推荐冻结后按真实约束纸面执行）
    advice_follow: AdviceFollowSettings = Field(default_factory=AdviceFollowSettings)


class NewsSettings(BaseModel):
    """消息面抓取配置。"""

    enabled: bool = True
    #: 每次抓取保留的条数上限
    max_items: int = 40
    #: 关注的关键词（用于重要度打分）
    keywords: list[str] = Field(
        default_factory=lambda: [
            "降准", "降息", "加息", "LPR", "MLF", "逆回购", "财政", "国债",
            "证监会", "央行", "国常会", "政治局", "印花税", "IPO", "退市",
            "北向", "外资", "汇率", "人民币", "CPI", "PPI", "PMI", "GDP",
            "美联储", "关税", "制裁", "房地产", "新能源", "半导体", "人工智能",
        ]
    )


class LLMTaskSettings(BaseModel):
    """单个大模型任务的覆盖参数（不填就继承全局 `llm` 的设置）。"""

    model: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=1_000_000)


class LLMSettings(BaseModel):
    """大模型证据层配置（docs/LLM_PRD.md）。

    **默认关闭**，这是可关闭性的物理保证：
    `enabled=false` 时网关的每次调用都直接返回 `fallback=True`，
    不建连接、不读密钥、不产生任何网络请求，系统行为与不引入大模型完全一致。

    密钥**不要写进 config.yaml**（会跟着配置一起被备份/泄露）：
    用 `AFC_LLM__API_KEY` 放进 `.env`（已 gitignore）。

    任何 OpenAI 兼容端点都能用：DeepSeek / Qwen / vLLM / Ollama 只是 `base_url` 不同。
    换模型等于换策略——模型名与提示词版本都会进缓存键与审计表。
    """

    enabled: bool = False
    provider: Literal["openai_compatible", "none"] = "openai_compatible"
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-chat"
    #: 只从环境/.env 读，绝不写进 YAML；doctor 只显示掩码
    api_key: SecretStr | None = None
    #: 固定 0：同一输入尽量同一输出（确定性是可回放的前提）
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1, le=1_000_000)
    timeout_seconds: float = Field(default=30.0, gt=0.0)
    max_retries: int = Field(default=2, ge=0, le=5)
    cache_enabled: bool = True
    #: 回放模式：只读缓存，缓存缺失抛错（绝不重新调用模型）
    replay: bool = False
    #: 端点不支持 response_format 时自动降级一次再重试
    use_json_mode: bool = True
    #: 日成本上限（元）；<=0 表示不限制
    daily_cost_cap_cny: float = Field(default=5.0, ge=0.0)
    #: 生成日报时顺带写「今日要点」（L3 叙述层，**默认关闭**）。
    #: 关闭原因与 auto_extract 相同：每次叙述都要联网花钱，而它的价值
    #: 只在"你真的会读这一天"时才成立。想开启就显式打开，并接受这笔成本。
    #: 注意：叙述失败（未启用 / 网络 / 数字守卫拒收）**绝不会**让日报失败。
    #: 另：叙述**不会**写回 content_json —— 那是它的输入，写回去守卫就失真了。
    narrative_in_report: bool = False
    #: 是否让定时任务每天自动抽取新闻事件（**默认关闭**）。
    #: 关闭原因：事件因子在 253 天样本上判定 fail（IC=-0.006、命中率 49.5%），
    #: 继续每天自动抽取只是持续花钱。要重测时再打开，并把新试验登记进 research_trial。
    auto_extract: bool = False
    #: 只在谷时（空闲时段）调用：DeepSeek 谷时价格是高峰的一半。
    #: 周末与法定节假日按全天谷时处理（用项目自己的交易日历判断）。
    off_peak_only: bool = False
    #: 高峰时段（本地时区，HH:MM-HH:MM，左闭右开）
    peak_windows: list[str] = Field(default_factory=lambda: ["09:00-12:00", "14:00-18:00"])
    #: 成本估算单价（元/千 token）。仅是自我约束，不作为对账依据
    price_in_per_1k_cny: float = Field(default=0.001, ge=0.0)
    price_out_per_1k_cny: float = Field(default=0.002, ge=0.0)
    #: 按任务覆盖 model / temperature / max_tokens
    tasks: dict[str, LLMTaskSettings] = Field(default_factory=dict)
    #: 原样合并进请求体的额外字段（OpenAI SDK 里叫 extra_body）。
    #: 典型用法：DeepSeek 的 `{"thinking": {"type": "disabled"}}` 关掉思考模式
    #: （思考模式默认开启，输出 token 更贵，而且会忽略 temperature）。
    #: 注意：它会影响输出，所以会被算进缓存键——改它等于换了一个"策略"。
    extra_body: dict[str, Any] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        """去掉末尾斜杠，并要求是 http(s)。

        这里**不校验密钥是否为空**：配置错误要由具体命令（`afc llm doctor`）说清楚，
        不能让 `--help` 或无关命令因为一个可选功能没配好就起不来。
        """
        text = str(value).strip().rstrip("/")
        if not text:
            raise ValueError("llm.base_url 不能为空")
        if not text.lower().startswith(("http://", "https://")):
            raise ValueError(f"llm.base_url 必须以 http:// 或 https:// 开头，收到 {value!r}")
        return text

    @field_validator("model")
    @classmethod
    def _check_model(cls, value: str) -> str:
        text = str(value).strip()
        if not text:
            raise ValueError("llm.model 不能为空（换模型等于换策略，必须显式指定）")
        return text

    @field_validator("peak_windows")
    @classmethod
    def _check_peak_windows(cls, value: list[str]) -> list[str]:
        """格式校验（HH:MM-HH:MM，且结束晚于开始）。

        真正的解析在 `app.llm.peak`；这里只保证配置写错时**启动就报错**，
        而不是等到发请求时才炸——那时通常已经错过谷时窗口了。
        """
        cleaned: list[str] = []
        for item in value:
            text = str(item).strip()
            if not text:
                continue
            start, sep, end = text.partition("-")
            try:
                start_at = datetime.strptime(start.strip(), "%H:%M")
                end_at = datetime.strptime(end.strip(), "%H:%M")
            except ValueError as exc:
                raise ValueError(f"peak_windows 的格式应为 HH:MM-HH:MM，收到 {text!r}") from exc
            if not sep or end_at <= start_at:
                raise ValueError(f"peak_windows 的结束时间必须晚于开始时间：{text!r}")
            cleaned.append(f"{start_at.strftime('%H:%M')}-{end_at.strftime('%H:%M')}")
        return cleaned

    @property
    def api_key_value(self) -> str:
        """密钥明文（**只允许在构造请求头时使用，不得写入日志**）。"""
        return self.api_key.get_secret_value() if self.api_key else ""

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key_value)


class ScoringSettings(BaseModel):
    """市场温度评分权重（合计应为 1.0）。"""

    trend_weight: float = 0.30
    volume_weight: float = 0.20
    valuation_weight: float = 0.20
    capital_weight: float = 0.15
    sentiment_weight: float = 0.15

    #: 仓位建议分档阈值
    attack_threshold: float = 70.0  # > 70 进攻
    defend_threshold: float = 40.0  # < 40 防守
    #: 各档股票仓位上限
    attack_stock_cap: float = 0.80
    balance_stock_range: tuple[float, float] = (0.40, 0.60)
    defend_stock_cap: float = 0.30
    defend_bond_floor: float = 0.40
    #: 均衡档基金（固收）区间。**position_advice 的广告语与 action_plan 的
    #: 类别预算共用这一个配置**（M-22）——早先两处各写各的，出现"文档说
    #: 基金 20-30%、方案固收 35%"的矛盾，且用户改 config 没有任何效果。
    balance_fund_range: tuple[float, float] = (0.20, 0.30)

    #: 三档目标现金比例（F08 / D4 预算单一真源）。
    #: `budget.target_budget()` 用它保证 权益 + 固收 + 现金 = 1；
    #: 早先 market_score / portfolio / action_plan 各写一套数字，
    #: 同一温度会给出 80% / 72% / 80% 三种权益比例。
    cash_by_regime: dict[str, float] = Field(
        default_factory=lambda: {"attack": 0.10, "balance": 0.20, "defend": 0.25}
    )

    #: 趋势/资金因子回看的日线根数（够算 MA60 与近 5 日量比即可）
    trend_lookback_days: int = 200
    #: 估值因子回看根数（约 3 年交易日）
    valuation_lookback_days: int = 800


class ExecutionSettings(BaseModel):
    """出场、入场闸门与组合约束的**单一真源**（F01/F02/F04/F06/F07）。

    为什么要有这一节
    ----------------
    2026-11-11 的系统审查发现：止损 ATR 倍数、止盈档位、盈亏比门槛、
    反追高阈值全部写死在 `order_plan.py` / `trade_plan.py` 的模块常量里。
    配置改不动它们，反馈数据也就永远无法反哺参数——「系统变聪明」
    在架构上就不可能。这里把所有硬编码收敛成显式配置。

    所有值都保留代码内置默认值：单测直调 `build_order_plan()` 时
    不传 settings 也能跑，行为与配置缺省时一致。
    """

    # ---- 出场（F01 / F02）----
    #: 最低盈亏比。**低于此值直接 blocked**（旧实现只在 risks 里写一句话）
    min_risk_reward: float = 1.5
    #: 止损 ATR 倍数：按资产类型 / 持有模式分档
    stop_atr_multiple: dict[str, float] = Field(
        default_factory=lambda: {
            "stock": 1.5, "etf": 1.5, "fund": 1.5, "long_term_fund": 6.0,
        }
    )
    #: 止盈阶梯：[[ATR 倍数, 卖出占初始仓位比例], ...]
    take_profit_ladder: list[tuple[float, float]] = Field(
        default_factory=lambda: [(3.0, 0.33), (6.0, 0.33)]
    )
    #: 吊灯止损（跟踪止盈）回撤倍数
    trailing_atr_multiple: float = 3.0
    #: 最小止损距离（占价格比例）：低波动标的的 ATR 趋近 0 时兜底
    min_stop_pct: dict[str, float] = Field(
        default_factory=lambda: {"equity": 0.02, "fund": 0.01}
    )
    #: 买入限价单相对触发价的上浮
    entry_limit_slippage: float = 0.002
    #: 止损确认方式：intraday 到价即触发 / close 收盘确认
    stop_confirm: Literal["intraday", "close"] = "intraday"
    #: 收盘确认模式的容差缓冲
    stop_confirm_buffer: float = 0.003
    #: 时间止损（持有交易日数）。None = 关闭
    max_holding_days: int | None = None
    #: 首档止盈成交后，把剩余仓位止损上移到成本价（生成日即可确定的固定价）
    breakeven_after_tier1: bool = True

    # ---- 入场闸门（F06）----
    trend_gate_enabled: bool = True
    trend_ma_days: int = 60
    volume_confirm_ratio: float = 1.0
    #: 近 1 年涨幅超过此值视为过热（旧值 0.60 过松）
    overheat_ret_1y: float = 0.30
    overheat_percentile: float = 0.85
    overheat_action: Literal["reject", "penalize"] = "reject"

    # ---- 组合（F04 / F07 / F08）----
    max_theme_weight: float = 0.25
    correlation_window: int = 60
    correlation_threshold: float = 0.80
    #: 无止损持仓的风险代理：市值 × max(近 5 年最大回撤, 此值)
    missing_stop_risk_proxy: float = 0.15
    #: 权益预算缓冲系数（替代 portfolio.py 里 `*0.9 / *0.8` 的魔法数）
    equity_buffer: float = 1.0
    #: 温度硬闸门。**默认关闭**：`scripts/validate_temperature.py` 给出
    #: pass 判定之前，温度只作展示信息，不参与仓位硬约束（F08-5）
    temperature_gate_enabled: bool = False

    @model_validator(mode="after")
    def _check(self) -> ExecutionSettings:
        if self.min_risk_reward <= 0:
            raise ValueError("min_risk_reward 必须为正数")
        if not self.take_profit_ladder:
            raise ValueError("take_profit_ladder 至少需要一档")
        if any(mult <= 0 or not 0 < frac <= 1 for mult, frac in self.take_profit_ladder):
            raise ValueError("take_profit_ladder 的 ATR 倍数须为正、卖出比例须在 (0, 1]")
        if sum(frac for _, frac in self.take_profit_ladder) >= 1:
            raise ValueError("止盈阶梯卖出比例合计必须 < 1，否则没有剩余仓位可跟踪止盈")
        if self.trailing_atr_multiple <= 0:
            raise ValueError("trailing_atr_multiple 必须为正数")
        if not 0 < self.equity_buffer <= 1:
            raise ValueError("equity_buffer 必须在 (0, 1]")
        if self.max_holding_days is not None and self.max_holding_days < 1:
            raise ValueError("max_holding_days 要么为 None，要么 >= 1")
        return self

    def stop_multiple_for(self, asset_type: str, holding_mode: str = "trading") -> float:
        """按资产类型/持有模式取止损 ATR 倍数（未知类型 fail-closed 到较保守值）。"""
        if holding_mode == "long_term":
            return float(self.stop_atr_multiple.get("long_term_fund", 6.0))
        return float(self.stop_atr_multiple.get(asset_type, 1.5))

    def min_stop_for(self, asset_type: str) -> float:
        """按资产类型取最小止损距离比例。"""
        key = "fund" if asset_type == "fund" else "equity"
        return float(self.min_stop_pct.get(key, 0.02))


class WebSettings(BaseModel):
    """本地 Web 仪表盘。"""

    host: str = "127.0.0.1"  # 只监听本机，绝不暴露到局域网
    port: int = 8848
    title: str = "A股基金投资驾驶舱"
    reload: bool = False
    access_token: SecretStr | None = None


# ----------------------------------------------------------------------------
# 主配置
# ----------------------------------------------------------------------------


class AppSettings(BaseSettings):
    """全部配置的聚合根。"""

    model_config = SettingsConfigDict(
        env_prefix="AFC_",
        env_nested_delimiter="__",
        extra="ignore",
        case_sensitive=False,
        # 支持把口令等敏感项放在 .env（已 gitignore），避免写进 config.yaml：
        #   AFC_DATABASE__PASSWORD=你的口令
        env_file=(str(PROJECT_ROOT / ".env"), ".env"),
        env_file_encoding="utf-8",
    )

    # 数据起点：首次运行从这里开始全量拉取
    start_date: str = "2018-01-01"
    timezone: str = "Asia/Shanghai"

    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    watchlist: WatchlistSettings = Field(default_factory=WatchlistSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    data_sources: DataSourceSettings = Field(default_factory=DataSourceSettings)
    strategy: StrategySettings = Field(default_factory=StrategySettings)
    scoring: ScoringSettings = Field(default_factory=ScoringSettings)
    web: WebSettings = Field(default_factory=WebSettings)
    #: 交易成本（佣金/印花税/过户费/滑点）
    trading: TradingCostSettings = Field(default_factory=TradingCostSettings)
    risk_budget: RiskBudgetSettings = Field(default_factory=RiskBudgetSettings)
    #: 出场/入场闸门/组合约束（F01-F08 的单一真源）
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    #: 用户级资金预算（设置页可改）
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    #: ETF 条件单默认参数（设置页可改）
    etf_plan: EtfPlanSettings = Field(default_factory=EtfPlanSettings)
    closing_report: ClosingReportSettings = Field(default_factory=ClosingReportSettings)
    #: 多策略模拟仓
    simulation: SimulationSettings = Field(default_factory=SimulationSettings)
    #: 消息面抓取
    news: NewsSettings = Field(default_factory=NewsSettings)
    #: 大模型证据层（默认关闭；docs/LLM_PRD.md）
    llm: LLMSettings = Field(default_factory=LLMSettings)

    #: 本次实际生效的配置文件路径（便于报错与排查）
    config_path: str | None = Field(default=None, exclude=True)

    # ------------------------------------------------------------------
    # 校验
    # ------------------------------------------------------------------

    @field_validator("start_date")
    @classmethod
    def _check_start_date(cls, value: str) -> str:
        text = str(value).strip()
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"start_date 必须是 YYYY-MM-DD 格式，收到 {value!r}") from exc
        if parsed > date.today():
            raise ValueError(f"start_date({text}) 不能晚于今天")
        return parsed.isoformat()

    @property
    def start(self) -> date:
        """start_date 的 date 对象。"""
        return datetime.strptime(self.start_date, "%Y-%m-%d").date()

    @property
    def logs_dir(self) -> Path:
        return PROJECT_ROOT / "logs"

    @property
    def migrations_dir(self) -> Path:
        return PROJECT_ROOT / "migrations"

    # ------------------------------------------------------------------
    # 加载入口
    # ------------------------------------------------------------------

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """把 YAML 源插到「内置默认值之上、环境变量之下」。

        注意：`init_settings`（显式 kwargs）优先级最高，
        因此 `load_settings()` 里传入的显式参数会覆盖 YAML。
        """
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _YamlSettingsSource(settings_cls),
            file_secret_settings,
        )

    def watch_codes(self, asset_type: str) -> list[str]:
        """按资产类型取自选代码。"""
        mapping = {
            "stock": self.watchlist.stocks,
            "etf": self.watchlist.etfs,
            "fund": self.watchlist.funds,
            "index": self.watchlist.indices,
        }
        return list(mapping.get(asset_type, []))


class _YamlSettingsSource(PydanticBaseSettingsSource):
    """从 `AFC_CONFIG_FILE` 指定的 YAML 读取配置。

    路径由环境变量 `AFC_CONFIG_FILE` 提供（`load_settings()` 会设置它），
    这样即使用户通过 `--config` 传了任意路径也能被 pydantic-settings 读到。
    """

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        self._data: dict[str, Any] = {}

        raw_path = os.environ.get("AFC_CONFIG_FILE", "").strip()
        if not raw_path:
            return
        path = Path(raw_path)
        if not path.exists():
            raise ConfigError(f"配置文件不存在：{path}")
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigError(f"配置文件 YAML 解析失败：{path}\n{exc}") from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"配置文件顶层必须是映射（key: value）：{path}")
        self._data = loaded

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return self._data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._data)


# ----------------------------------------------------------------------------
# 模块级工具函数
# ----------------------------------------------------------------------------


def _parse_hhmm(value: str) -> tuple[int, int, str]:
    """解析 "15:30" -> (15, 30, "15:30")，非法则报错。"""
    text = str(value).strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"时间必须是 HH:MM 格式，收到 {value!r}")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValueError(f"时间必须是 HH:MM 格式，收到 {value!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间超出范围：{value!r}")
    return hour, minute, f"{hour:02d}:{minute:02d}"


def adjust_for_asset(asset_type: str, configured: str = "qfq") -> str:
    """统一的复权口径规则：**指数**一律 `none`，ETF 与其余按配置值（M-12）。

    为什么必须统一在一处：
        写库（sync）和读库（回测 / 信号 / 评分）必须用**同一个口径**，
        否则会出现「数据明明同步了，回测却查不到」的静默失败。

    为什么指数是 none、ETF 不是（M-12，一个被改过的结论）：
        指数没有分红，none 是唯一正确口径。但 **ETF 有年度分红**——
        一律 none 会让除息日在 MA/RSI/ATR/网格基准上制造假跌
        （与场外基金分红被当成亏损是同一类 bug，H-6 已在净值侧修掉）。
        东财 `fund_etf_hist_em` 支持 qfq/hfq，baostock 对 ETF 也支持
        adjustflag，所以 ETF 按配置走复权；只有确认**不支持复权**的
        兜底链路（如新浪 `fund_etf_hist_sina`）才拒绝复权请求而不是
        偷偷用不复权数据冒充（见各数据源实现）。

    存量数据过渡：库里 2026-10-23 之前的 ETF 日线都是 `none` 口径。
    改口径后读 qfq 时 `prices._resolve_adjust` 会探测到只有 none、
        打警告并按 none 读取（不静默返回空）；重新同步 ETF 后自动切到 qfq。
    """
    return "none" if asset_type == "index" else configured


def normalize_code(raw: Any) -> str:
    """把各种写法的证券代码归一化成 6 位数字字符串。

    支持：`000001` / `1` / `sz000001` / `SH600519` / `000001.SZ` / `sh.600519`
    非 6 位数字的（如港股 5 位）原样返回去空格结果。
    """
    if raw is None:
        return ""
    text = str(raw).strip().upper()
    if not text:
        return ""
    # baostock 风格：sh.600519 / sz.000001 / bj.430047（点在中间）
    if "." in text:
        head, _, tail = text.partition(".")
        if head in {"SH", "SZ", "BJ"} and tail:
            text = tail
    # 后缀风格：000001.SZ / 110022.OF
    for suffix in (".SH", ".SZ", ".BJ", ".OF"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    # 前缀风格：sz000001 / SH600519
    for prefix in ("SH", "SZ", "BJ"):
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix) :]
    text = text.strip().lstrip(".")
    if text.isdigit():
        return text.zfill(6)
    return text


def find_config_file(explicit: str | Path | None = None, *, cwd: Path | None = None) -> Path | None:
    """定位配置文件。

    顺序：显式路径(必须存在) -> 环境变量 AFC_CONFIG_FILE -> ./config.yaml
         -> ./config.local.yaml -> <仓库根>/config.yaml
    """
    if explicit:
        path = Path(explicit)
        if not path.is_absolute():
            path = (cwd or Path.cwd()) / path
        if not path.exists():
            raise ConfigError(f"指定的配置文件不存在：{path}")
        return path

    env_path = os.environ.get("AFC_CONFIG_FILE", "").strip()
    if env_path:
        path = Path(env_path)
        if path.exists():
            return path

    for base in (cwd or Path.cwd(), PROJECT_ROOT):
        for name in DEFAULT_CONFIG_NAMES:
            candidate = base / name
            if candidate.exists():
                return candidate
    return None


def load_settings(
    config_file: str | Path | None = None,
    *,
    require: bool = False,
    cwd: Path | None = None,
    **overrides: Any,
) -> AppSettings:
    """加载配置。

    Args:
        config_file: 显式配置文件路径。
        require: True 时找不到配置文件即报错（生产运行建议 True）。
        overrides: 直接覆盖顶层字段，优先级最高。

    Raises:
        ConfigError: 文件缺失（require=True）或格式非法。
    """
    path = find_config_file(config_file, cwd=cwd)
    if path is None and require:
        raise ConfigError(
            "未找到配置文件。请先复制模板：\n"
            "    copy config.example.yaml config.yaml   (Windows)\n"
            "    cp config.example.yaml config.yaml     (macOS/Linux)\n"
            "然后填写 database.password，或改用环境变量：\n"
            "    set AFC_DATABASE__PASSWORD=你的口令"
        )

    previous = os.environ.get("AFC_CONFIG_FILE")
    if path is not None:
        os.environ["AFC_CONFIG_FILE"] = str(path)
    try:
        settings = AppSettings(**overrides)
    except Exception as exc:  # pydantic ValidationError -> 统一成 ConfigError
        raise ConfigError(f"配置校验失败（{path or '内置默认值'}）：\n{exc}") from exc
    finally:
        if previous is None:
            os.environ.pop("AFC_CONFIG_FILE", None)
        else:
            os.environ["AFC_CONFIG_FILE"] = previous

    settings.config_path = str(path) if path is not None else None
    # 设置页写入的覆盖层：YAML 之上、显式 kwargs 之下（显式参数最后再盖一次）。
    try:
        from app.settings_store import apply_overrides, load_overrides

        overrides_data = load_overrides()
        if overrides_data:
            settings = apply_overrides(settings, overrides_data)
            if overrides:
                merged = settings.model_dump()
                for key, value in overrides.items():
                    merged[key] = value
                settings = type(settings)(**merged)
                settings.config_path = str(path) if path is not None else None
    except Exception as exc:  # noqa: BLE001 - 覆盖文件问题必须显式暴露
        raise ConfigError(f"用户参数覆盖（data/settings_overrides.json）加载失败：{exc}") from exc
    return settings


__all__ = [
    "PROJECT_ROOT",
    "INDEX_NAMES",
    "DEFAULT_BENCHMARK_INDICES",
    "ConfigError",
    "DatabaseSettings",
    "WatchlistSettings",
    "ScheduleSettings",
    "DataSourceSettings",
    "StrategySettings",
    "ScoringSettings",
    "BudgetSettings",
    "EtfPlanSettings",
    "WebSettings",
    "AppSettings",
    "load_settings",
    "find_config_file",
    "normalize_code",
    "adjust_for_asset",
]
