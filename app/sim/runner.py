"""模拟仓运行器：启动补跑、增量推进、批量回测。

这是"程序不一定时刻运行"的落点
--------------------------------
三种运行模式：

1. **回测模式** `run_backtest()`：从配置起点跑到指定结束日，
   一次性重放所有交易日。用于研究历史表现。

2. **增量模式** `run_incremental()`：从每个账户的 `last_settle_date` 的下一个
   交易日开始，补到最新交易日。**这是日常运行的模式**——
   程序开了就跑一次，跳过几天也没关系，因为：
     * 缺哪些天由交易日历算出来，不靠内存；
     * 补跑时用的是**那些天的真实价格**，与当天连续运行结果一致；
     * 每天的结果都落库（决策台账 + 净值），可复核。

3. **状态模式** `status()`：只看不跑，回答"我现在该做什么"。

幂等性
------
重复运行不会重复写入：`sim_decision` 与 `sim_equity` 都按
(account_id, trade_date) 唯一；`sim_trade` 只在真正成交时追加。
若某天已经跑过，`run_incremental` 会从那天之后开始，不会重放。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import text

from app.analysis.prices import resolve_asset_type
from app.config import AppSettings, adjust_for_asset, normalize_code
from app.data.calendar import get_calendar
from app.data.sources import data_type_of
from app.db import get_engine, read_df
from app.sim.advice import ADVICE_STRATEGY, adopt_plans
from app.sim.engine import SimEngine, load_market_data
from app.sim.metrics import PerformanceMetrics, compare_accounts
from app.sim.metrics import format_comparison as _format_comparison
from app.sim.pool import (
    PoolError,
    PoolResult,
    build_account_pool,
    pool_from_account,
)
from app.strategies.etf_plan_follow import EtfPlanFollowStrategy, load_plan_codes

#: 允许的最大补跑天数（超过则要求显式确认，避免误操作拉几千天）
DEFAULT_MAX_CATCHUP = 400


@dataclass
class CatchupPlan:
    """补跑计划（先算清楚要跑哪些天，再决定跑不跑）。"""

    account_id: str
    strategy: str
    last_settle: date | None
    start: date | None
    end: date | None
    days: list[date] = field(default_factory=list)
    reason: str = ""

    @property
    def count(self) -> int:
        return len(self.days)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "strategy": self.strategy,
            "last_settle": self.last_settle.isoformat() if self.last_settle else None,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "missing_days": self.count,
            "reason": self.reason,
        }


@dataclass
class SimRunReport:
    """一次运行的总汇总。"""

    mode: str = ""
    plans: list[CatchupPlan] = field(default_factory=list)
    reports: list[dict[str, Any]] = field(default_factory=list)
    metrics: list[PerformanceMetrics] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "plans": [p.to_dict() for p in self.plans],
            "reports": self.reports,
            "metrics": [m.to_dict() for m in self.metrics],
            "notes": self.notes,
        }

    def render(self) -> str:
        lines: list[str] = []
        lines.append(f"=== 模拟仓运行报告（模式：{self.mode}） ===")
        if self.plans:
            lines.append("")
            lines.append("补跑计划：")
            for p in self.plans:
                if p.count:
                    lines.append(
                        f"  {p.account_id:16s} {p.strategy:14s} "
                        f"水位 {p.last_settle or '（首次）'} -> 需补 {p.count} 个交易日 "
                        f"（{p.start} ~ {p.end}）"
                    )
                else:
                    lines.append(f"  {p.account_id:16s} {p.strategy:14s} 已是最新，无需补跑")
        if self.reports:
            lines.append("")
            lines.append("各账户运行结果：")
            for r in self.reports:
                lines.append(
                    f"  {r['account_id']:16s} 运行 {r['days']:>4d} 天，成交 {r['trades']:>4d} 笔，"
                    f"期末权益 {r['final_equity']:>10,.2f}（{r['total_return'] * 100:+.2f}%）"
                )
        if self.metrics:
            lines.append("")
            lines.append("绩效对比：")
            lines.append(_format_comparison(self.metrics))
        if self.notes:
            lines.append("")
            lines.append("说明：")
            for note in self.notes:
                lines.append(f"  - {note}")
        return "\n".join(lines)


class SimRunner:
    """把配置、数据、引擎、绩效串起来的运行器。"""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.sim_settings = settings.simulation
        self.costs = settings.trading.to_cost_settings()
        #: 事件因子账户是否因为"没过线"被挡掉（CLI 用来解释为什么只有 3 个账户）
        self.event_account_blocked: bool = False
        #: 本次运行内冻结的候选池（account_id -> PoolResult），避免重复建池
        self._pools: dict[str, PoolResult] = {}

    # -- 配置 ---------------------------------------------------------------

    def accounts(self) -> list[Any]:
        """生效的账户配置（配置为空时给一套默认三策略配置）。"""
        configured = [a for a in self.sim_settings.accounts if a.enabled]
        if not configured:
            configured = _default_accounts(self.settings)
        return self._with_advice_account(self._with_event_account(configured))

    def _with_advice_account(self, accounts: list[Any]) -> list[Any]:
        """装配 E 账户（条件单跟单：把系统自己的推荐用真实现金约束跑一遍）。

        与 D 账户不同，E **不设研究闸门**：它执行的是系统已经生成、用户已经
        在条件单页看到的推荐，回答的是"照做会怎样、哪里做不成"，
        不是一个新策略主张。开关在 `simulation.advice_follow.enabled`。
        """
        cfg = self.sim_settings.advice_follow
        if not cfg.enabled:
            return accounts
        if any(account.id == cfg.account_id for account in accounts):
            return accounts
        account = cfg.as_account()
        account.universe = self.advice_codes()
        return [*accounts, account]

    def advice_codes(self) -> list[str]:
        """E 账户的标的池：历史推荐涉及的标的 + 已冻结单据的标的。

        表缺失（未迁移 / 测试镜像没建）时按空处理并记 debug：E 没有单据可执行，
        但不该因此让 A/B/C 也装配不起来。
        """
        engine_db = get_engine(self.settings)
        queries = (
            (
                "SELECT DISTINCT code FROM trade_plan"
                " WHERE entry_trigger > 0 AND action IN ('buy', 'add')",
                {},
            ),
            (
                "SELECT DISTINCT code FROM sim_advice_order WHERE account_id = :aid",
                {"aid": self.sim_settings.advice_follow.account_id},
            ),
        )
        codes: set[str] = set()
        for sql, params in queries:
            try:
                frame = read_df(text(sql), params, engine=engine_db)
            except Exception as exc:  # noqa: BLE001 - 表可能还没建
                logger.debug(f"[条件单跟单] 读取标的池失败（按空处理）：{exc}")
                continue
            if not frame.empty:
                codes.update(normalize_code(str(c)) for c in frame["code"].tolist() if c)
        return sorted(codes)

    def advice_start(self) -> date:
        """E 账户首次运行的起点 = 最早一条可采纳推荐的日期（没有推荐则今天）。

        为什么不用 `simulation.start_date`：E 在有推荐之前无事可做。用 2020
        当起点会让首次补跑算出上千天，撞上 `max_catchup_days` 上限，而
        `run_incremental` 的上限检查是**整批拦截**——会把 A/B/C 的日常推进
        一起挡掉。这是装配新账户时最容易踩的连带故障。
        """
        try:
            frame = read_df(
                text(
                    "SELECT min(plan_date) AS first_day FROM trade_plan"
                    " WHERE entry_trigger > 0 AND action IN ('buy', 'add')"
                ),
                engine=get_engine(self.settings),
            )
            if not frame.empty and frame.iloc[0]["first_day"] is not None:
                value = frame.iloc[0]["first_day"]
                return value.date() if hasattr(value, "date") else date.fromisoformat(str(value))
        except Exception as exc:  # noqa: BLE001 - 读不到就从今天开始
            logger.debug(f"[条件单跟单] 读取最早推荐日期失败，从今天开始：{exc}")
        return date.today()

    def _with_event_account(self, accounts: list[Any]) -> list[Any]:
        """按闸门决定是否装配 D 账户（**A/B/C 永不受影响**）。

        闸门读的是 `research_trial`：没有 `subject='news_event' and verdict='pass'`
        就不装配，并记一条 WARNING 说明原因。配置里的 `enabled: true` 只是"我想开"，
        不能替代"有证据"。
        """
        extra = self.sim_settings.news_event_account
        if extra is None or not extra.enabled:
            return accounts
        if any(account.id == extra.id for account in accounts):
            return accounts

        from app.analysis.news_factor import factor_approved

        if not factor_approved(self.settings):
            self.event_account_blocked = True
            logger.warning(
                "[模拟仓] 事件因子账户配置为启用，但**未通过否决线**"
                "（research_trial 里没有 subject=news_event 且 verdict=pass 的记录），"
                "本次不装配 D 账户。先跑 afc llm eval --record；判定 pass 后才会启用。"
            )
            return accounts
        logger.info(f"[模拟仓] 事件因子账户已通过否决线，装配 {extra.id}")
        return [*accounts, extra]

    def universe_of(self, account: Any) -> list[str]:
        """账户的可交易标的。

        池化账户（`pool` 配置）返回**冻结池成员**，绝不再回落到
        `default_universe`——那会让策略去买别的账户/基准的标的。
        """
        if pool_from_account(account) is not None:
            return list(self.pool_of(account).codes)
        raw = getattr(account, "universe", None)
        if getattr(account, "strategy", "") == ADVICE_STRATEGY:
            # E 的标的池就是推荐涉及的标的，**不退回 default_universe**：
            # 那会让它装载一堆自己永远不会交易的行情，还会把无关标的算进
            # "最后一天有没有行情"的判定。
            raw = raw or []
        else:
            raw = raw or self.sim_settings.default_universe
        return [normalize_code(c) for c in raw if str(c).strip()]

    def start_of(self, account: Any) -> date:
        """账户首次运行的起点。

        池化账户必须在配置里显式给 `start_date`，否则会按 2020 回填：
        既用到了 HOLDOUT（2025-01-01~2026-10-15），又是"用今天知道
        会活下来的标的"组池——两样都是项目明令禁止的。
        """
        raw = getattr(account, "start_date", None)
        if raw:
            try:
                return date.fromisoformat(str(raw))
            except ValueError:
                logger.warning(f"[模拟仓] {account.id} 的 start_date 非法（{raw}），退回配置起点")
        if pool_from_account(account) is not None:
            raise ValueError(f"池化账户 {account.id} 必须在 simulation.accounts 里配置 start_date")
        return self.settings_start()

    def pool_of(self, account: Any) -> PoolResult:
        """账户的候选池：**落库快照优先**，没有才按配置现建。

        为什么必须先读库：同一账户一旦跑过，候选池就是它历史的一部分。
        重开机重新按当时的成交额排序，会选出另一批标的，台账就不可复现了。
        """
        account_id = str(getattr(account, "id", ""))
        cached = self._pools.get(account_id)
        if cached is not None:
            return cached
        spec = pool_from_account(account)
        if spec is None:
            raise ValueError(f"{account_id} 没有配置候选池（pool）")
        stored = self._stored_pool(account_id)
        if stored is not None:
            self._pools[account_id] = stored
            logger.info(
                f"[模拟仓] {account_id} 使用已冻结的候选池：{len(stored.codes)} 只"
                f"（冻结日 {stored.as_of}）"
            )
            return stored
        frozen = build_account_pool(self.settings, account)
        if frozen is None:  # 理论上不可达：上面已确认 spec 存在
            raise PoolError(f"{account_id} 配置了候选池却没能建出池子")
        self._pools[account_id] = frozen
        logger.info(
            f"[模拟仓] {account_id} 新建候选池：{len(frozen.codes)} 只"
            f"（source={frozen.spec.source}，冻结日 {frozen.as_of}）"
        )
        return frozen

    def _pool_json(self, account: Any) -> str:
        """账户冻结池的序列化原文（非池化账户返回空串）。"""
        if pool_from_account(account) is None:
            return ""
        return self.pool_of(account).to_json()

    def _stored_pool(self, account_id: str) -> PoolResult | None:
        """读库里已冻结的池快照（迁移前的旧账户/未落库时返回 None）。"""
        try:
            frame = read_df(
                text("SELECT universe_json FROM sim_account WHERE id = :aid"),
                {"aid": account_id},
                engine=get_engine(self.settings),
            )
        except Exception as exc:  # noqa: BLE001 - 表可能还没迁移
            logger.debug(f"[模拟仓] 读取 {account_id} 的候选池快照失败（按未冻结处理）：{exc}")
            return None
        if frame.empty:
            return None
        raw = frame.iloc[0]["universe_json"]
        if not raw:
            return None
        return PoolResult.from_json(str(raw))

    def settings_start(self) -> date:
        try:
            return date.fromisoformat(str(self.sim_settings.start_date))
        except ValueError:
            logger.warning(f"simulation.start_date 非法（{self.sim_settings.start_date}），退回 2020-01-02")
            return date(2020, 1, 2)

    # -- 交易日 -------------------------------------------------------------

    def trading_days(self, start: date, end: date) -> list[date]:
        """区间内的交易日（来自本地交易日历）。"""
        from datetime import timedelta as _td

        calendar = get_calendar(get_engine(self.settings))
        # 日历是"数据完整到某日"，取区间时向后多留一点缓冲
        warm_start = start - _td(days=400)  # 供策略算均线/动量的预热期
        days = calendar.trading_days(warm_start, end)
        return [d for d in days if d <= end and d >= warm_start]

    def signal_days(self, start: date, end: date) -> list[date]:
        """需要产生决策的交易日（不含预热期，用于补跑计数）。"""
        calendar = get_calendar(get_engine(self.settings))
        return calendar.trading_days(start, end)

    def _settle_horizon(
        self,
        engine: SimEngine,
        days: Sequence[date],
        *,
        codes: Sequence[str] | None = None,
    ) -> date | None:
        """区间内最后一个**可结算**交易日。

        默认取所有已装载标的（含候选池），这是历史语义，测试与独立调用依赖它；
        日常运行路径应传 `codes=self._valuation_codes(engine)`——候选池里
        一只长期停牌股不该把整个模拟仓卡住，它没持仓就不影响估值。

        判据与豁免规则见 `_horizon_from` 的文档。
        """
        if codes is None:
            codes = [c for c in engine.market.codes if engine.market.prices.get(c)]
        else:
            codes = [c for c in codes if engine.market.prices.get(c)]
        if not codes:
            return None
        latest = {c: max(engine.market.prices[c]) for c in codes}
        watermarks = self._sync_watermarks(engine, codes)
        return self._horizon_from(latest, days, watermarks)

    def _valuation_codes(self, engine: SimEngine) -> list[str]:
        """估值相关的标的：各账户持仓 ∪ 基准指数。

        候选池只决定「能买什么」，不决定「今天能不能结算」。把几千只
        未持仓的候选算进地平线，只要有一只停牌/退市，所有账户就永远不推进。
        """
        codes = {normalize_code(self.sim_settings.benchmark)}
        for state in engine.accounts.values():
            codes.update(normalize_code(code) for code in state.positions)
        return [code for code in sorted(codes) if engine.market.prices.get(code)]

    def _horizon_from(
        self,
        latest: dict[str, date],
        days: Sequence[date],
        watermarks: dict[str, date],
    ) -> date | None:
        """由「每只标的最后一根行情日」算最后一个可结算交易日。

        取**最小值**（最差的那只说话），与执行层新鲜度闸门同一口径。
        豁免（不约束 horizon）需**同时**满足两条：

        1. `sync_state` 水位已越过该标的自身最后一根行情日——同步层已向源
           核对过、源确认此后无记录（停牌 / 退市）；
        2. 落后幅度**超过 1 个交易日**。当日尚未披露属于一天内的正常时滞，
           那一天本来就该等；而停牌是长期无记录。

        水位没越过就是**我们自己还没拿到数据**，一律不许结算。尚未成立的标的
        在首根行情日之前本来就取不到价，由引擎按「未上市」处理，不约束 horizon。
        """
        ordered = sorted(days)
        if not ordered or not latest:
            return None
        newest = max(latest.values())
        binding: list[date] = []
        for code, last in latest.items():
            watermark = watermarks.get(code)
            proven_absent = watermark is not None and watermark > last
            behind = sum(1 for d in ordered if last < d <= newest)
            if proven_absent and behind > 1:
                continue
            binding.append(last)
        if not binding:
            return None
        horizon = min(binding)
        eligible = [d for d in ordered if d <= horizon]
        return eligible[-1] if eligible else None

    def settle_horizon(
        self,
        days: Sequence[date],
        *,
        start: date | None = None,
        end: date | None = None,
    ) -> dict[str, object]:
        """对外暴露「这批日子里最后能结算到哪一天」。

        纯数据库计算：只查**当前持仓 + 基准**的最后行情日，不 `build_engine`。
        全市场候选池有几千只标的，为了纸面台账一行状态去装配引擎要几十秒，
        且候选股停牌会把「可补日」永久压住。

        `start` / `end` 仅为兼容旧调用保留（现在不影响计算）。
        """
        ordered = sorted(days)
        if not ordered:
            return {"horizon": None, "raw_horizon": None, "laggards": "", "n_instruments": 0}
        kinds = self._valuation_kinds()
        latest = self._latest_prices(kinds)
        if not latest:
            return {"horizon": None, "raw_horizon": None, "laggards": "", "n_instruments": 0}
        watermarks = self._sync_watermarks_for(kinds)
        horizon = self._horizon_from(latest, ordered, watermarks)
        raw = min(latest.values())
        return {
            "horizon": horizon,
            "raw_horizon": raw,
            "laggards": self._laggards_text(latest, raw),
            "n_instruments": len(latest),
        }

    def _valuation_kinds(self) -> dict[str, str]:
        """持仓 + 基准的 (code -> asset_type)，供纯 DB 估值使用。"""
        kinds: dict[str, str] = {}
        frame = read_df(
            text("SELECT DISTINCT code, asset_type FROM sim_position WHERE shares > 0"),
            engine=get_engine(self.settings),
        )
        for row in frame.to_dict("records"):
            code = normalize_code(str(row["code"]))
            asset_type = str(row.get("asset_type") or "").strip()
            kinds[code] = asset_type or resolve_asset_type(self.settings, code)
        benchmark = normalize_code(self.sim_settings.benchmark)
        kinds[benchmark] = "index"
        return kinds

    def _latest_prices(self, kinds: dict[str, str]) -> dict[str, date]:
        """按类型查每只持仓/基准的最后行情日（纯 DB，不装载行情）。"""
        by_kind: dict[str, list[str]] = {}
        for code, kind in kinds.items():
            by_kind.setdefault(kind, []).append(code)
        engine = get_engine(self.settings)
        out: dict[str, date] = {}
        for kind, codes in by_kind.items():
            frame = read_df(
                text(
                    "SELECT code, MAX(trade_date) AS last_date FROM daily_bars "
                    "WHERE asset_type = :kind AND code = ANY(:codes) GROUP BY code"
                ),
                {"codes": codes, "kind": kind},
                engine=engine,
            )
            for row in frame.to_dict("records"):
                value = row["last_date"]
                if value is None:
                    continue
                day = value.date() if hasattr(value, "date") else value
                out[normalize_code(str(row["code"]))] = day
        return out

    @staticmethod
    def _laggards_text(latest: dict[str, date], horizon: date | None) -> str:
        if horizon is None:
            return ""
        items = [
            f"{code} 行情只到 {last}" for code, last in latest.items() if last <= horizon
        ]
        return "；".join(sorted(items)) if items else "无持仓标的落后"

    def _horizon_laggards(
        self,
        engine: SimEngine,
        horizon: date,
        *,
        codes: Sequence[str] | None = None,
    ) -> str:
        """点名把 horizon 拖住的标的，让「为什么没推进」可直接照着补数据。"""
        pool = engine.market.codes if codes is None else codes
        items = [
            f"{c} 行情只到 {max(engine.market.prices[c])}"
            for c in pool
            if engine.market.prices.get(c) and max(engine.market.prices[c]) <= horizon
        ]
        return "；".join(sorted(items)) if items else "无已装载标的落后"

    def _sync_watermarks(self, engine: SimEngine, codes: Sequence[str]) -> dict[str, date]:
        """按 (code, data_type, adjust) 读同步水位，与写库口径完全一致。

        不能只按 code 取：ETF 存量还有 `none` 双键，两行水位不同，
        取错行会把「源已确认无记录」判到另一条复权口径上。
        """
        kinds = {c: engine.market.asset_types.get(c, "stock") for c in codes}
        return self._sync_watermarks_for(kinds)

    def _sync_watermarks_for(self, kinds: dict[str, str]) -> dict[str, date]:
        """同 `_sync_watermarks`，但直接吃 (code -> asset_type)，供纯 DB 路径复用。"""
        if not kinds:
            return {}
        wanted = {
            (code, data_type_of(kind), adjust_for_asset(kind, self.settings.strategy.adjust))
            for code, kind in kinds.items()
        }
        rows = read_df(
            text("SELECT code, data_type, adjust, last_date FROM sync_state WHERE code = ANY(:codes)"),
            {"codes": list(kinds)},
            engine=get_engine(self.settings),
        )
        out: dict[str, date] = {}
        for row in rows.to_dict("records"):
            code = normalize_code(str(row["code"]))
            if (code, str(row["data_type"]), str(row["adjust"])) not in wanted:
                continue
            value = row["last_date"]
            if value is None:
                continue
            day = value.date() if hasattr(value, "date") else value
            out[code] = max(out.get(code, day), day)
        return out

    # -- 引擎装配 -----------------------------------------------------------

    def build_engine(
        self,
        *,
        start: date,
        end: date,
        restore: bool = False,
        account_ids: Sequence[str] | None = None,
    ) -> SimEngine:
        """装配引擎：装载行情 + 建立/恢复账户。

        `account_ids` 只装配指定账户（单账户重跑用）。不传 = 全部启用账户。
        限定账户同时会缩小需要装载的行情范围——这也是重跑全市场池账户时
        不必连带装载其它账户几千只标的的原因。
        """
        accounts = self.accounts()
        if account_ids:
            wanted = set(account_ids)
            unknown = wanted - {a.id for a in accounts}
            if unknown:
                raise ValueError(
                    f"未知或未启用的模拟仓账户：{sorted(unknown)}；"
                    f"可用：{sorted(a.id for a in accounts)}"
                )
            accounts = [a for a in accounts if a.id in wanted]
        codes: set[str] = {normalize_code(self.sim_settings.benchmark)}
        types: dict[str, str] = {}
        for account in accounts:
            if pool_from_account(account) is not None:
                # 池成员的 asset_type 来自日线的真实类型（universe 表里 ETF
                # 常被记成 fund，照抄会读错表、一行行情都装不进来）。
                for code, asset_type in self.pool_of(account).asset_types().items():
                    codes.add(code)
                    types[code] = asset_type
                continue
            for code in self.universe_of(account):
                codes.add(code)
                types[code] = resolve_asset_type(self.settings, code)
        # I 账户跟单 ETF 条件单：标的范围就是计划表里出现过的代码。不这样补，
        # 行情只装了 benchmark，账户每天都因为没有价格而无法成交。
        for account in accounts:
            if account.strategy != EtfPlanFollowStrategy.name:
                continue
            for code in load_plan_codes(self.settings):
                codes.add(code)
                types[code] = "etf"
        types[normalize_code(self.sim_settings.benchmark)] = "index"

        engine = SimEngine(
            self.settings,
            costs=self.costs,
            benchmark=normalize_code(self.sim_settings.benchmark),
            rebalance_band=float(self.sim_settings.rebalance_band),
        )
        # 行情需要覆盖预热期，才能在第 start 天就有均线可用
        warm_start = start - timedelta(days=420)
        engine.market = load_market_data(
            self.settings, sorted(codes), start=warm_start, end=end, asset_types=types
        )
        if not engine.market.codes:
            raise RuntimeError(
                f"没有装载到任何行情（{sorted(codes)}，{warm_start}~{end}）。"
                "请先 python -m app.cli sync 同步数据。"
            )
        logger.info(
            f"[模拟仓] 装载 {len(engine.market.codes)} 个标的的行情"
            f"（{warm_start}~{end}），账户 {len(accounts)} 个"
        )

        if restore:
            engine.restore_accounts(accounts)
            # 配置里有但库里没有的账户，补建
            for account in accounts:
                if account.id not in engine.accounts:
                    engine.add_account(
                        account.id,
                        strategy=account.strategy,
                        initial_cash=account.initial_cash,
                        name=account.name or account.id,
                        params=dict(account.params or {}),
                        universe=self.universe_of(account),
                        universe_json=self._pool_json(account),
                    )
        else:
            engine.load_accounts(accounts)
        # 池化账户：内存态必须与**冻结池**一致。
        # restore 的场景里旧库行可能还没有 universe_json（迁移刚加列），
        # 这里统一补上，随后第一次落库就会把它写死。
        for account in accounts:
            if pool_from_account(account) is None or account.id not in engine.accounts:
                continue
            pool = self.pool_of(account)
            state = engine.accounts[account.id]
            state.universe = list(pool.codes)
            state.universe_json = pool.to_json()
        for account in accounts:
            if account.strategy == ADVICE_STRATEGY and account.id in engine.accounts:
                # 已冻结的单据是 E 的"接力状态"，必须在推进前装载
                engine.load_advice_orders(account.id)
        return engine

    def _advice_hook(self, engine: SimEngine, account_id: str) -> Callable[[date], None] | None:
        """E 账户的**逐日采纳**回调（`auto_adopt=False` 时返回 None）。

        为什么逐日而不是开跑前一次性采纳：同一标的会被反复推荐，一次性全采纳
        会把后来那些全判成"重复标的"而作废——尽管按时间顺序前一张单早已平仓。
        逐日采纳让去重发生在正确的时间点上，回测与日常增量因此同口径。

        `since` 是采纳水位（已冻结单据里最大的 plan_date），用它把每天的查询
        缩到"新推荐"，避免逐日重读全表。
        """
        cfg = self.sim_settings.advice_follow
        if not cfg.auto_adopt:
            return None
        orders = engine.advice_orders(account_id)
        watermark = max((o.plan_date for o in orders), default=None)

        def before_day(day: date) -> None:
            nonlocal watermark
            result = adopt_plans(
                self.settings, account_id, day, cfg=cfg, existing=orders, since=watermark
            )
            if result["adopted"] or result["duplicates"]:
                watermark = max((o.plan_date for o in orders), default=watermark)

        return before_day

    # -- 补跑计划 -----------------------------------------------------------

    def plan_catchup(self, *, as_of: date | None = None) -> list[CatchupPlan]:
        """算出每个账户需要补跑哪些交易日（不执行）。

        这是"程序不常开"的核心：缺哪些天由**数据库水位 + 交易日历**决定，
        不依赖进程是否一直在运行。
        """
        end = as_of or date.today()
        plans: list[CatchupPlan] = []
        engine_db = get_engine(self.settings)

        for account in self.accounts():
            row = read_df(
                text("SELECT last_settle_date FROM sim_account WHERE id = :aid"),
                {"aid": account.id},
                engine=engine_db,
            )
            last_settle: date | None = None
            if not row.empty and row.iloc[0]["last_settle_date"] is not None:
                value = row.iloc[0]["last_settle_date"]
                last_settle = value.date() if hasattr(value, "date") else value

            if last_settle is None:
                if account.strategy == ADVICE_STRATEGY:
                    start = self.advice_start()
                    reason = f"首次运行，从最早一条条件单推荐 {start} 开始"
                else:
                    start = self.start_of(account)
                    reason = f"首次运行，从账户起点 {start} 开始"
            else:
                start = last_settle + timedelta(days=1)
                reason = f"上次结算到 {last_settle}，接着补"

            if start > end:
                plans.append(
                    CatchupPlan(account.id, account.strategy, last_settle, None, None, [], "已是最新")
                )
                continue

            days = self.signal_days(start, end)
            if not days:
                plans.append(
                    CatchupPlan(account.id, account.strategy, last_settle, start, end, [],
                                f"{start}~{end} 之间没有交易日（休市）")
                )
                continue
            plans.append(
                CatchupPlan(account.id, account.strategy, last_settle, days[0], days[-1], days, reason)
            )
        return plans

    # -- 运行 ---------------------------------------------------------------

    def run_backtest(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        persist: bool = True,
        reset: bool = False,
        account_ids: Sequence[str] | None = None,
    ) -> SimRunReport:
        """全历史回测（从配置起点重放）。

        Args:
            reset: 是否先清空账户再回测。**必须显式传 True 才能重复回测**——
                见下面的幂等守卫说明。
            account_ids: 只重跑指定账户（不传 = 全部启用账户）。池化账户
                必须显式给 start，否则会按全局起点回填六年。

        Note:
            幂等守卫：回测会从初始资金重放并**重新插入**成交流水，
            而 `sim_equity` 是按 (account_id, trade_date) 覆盖写。
            若账户已有流水还不 reset 就再跑一次，权益曲线是对的，
            但流水会翻倍——而**费用占比、换手率、胜率、成交笔数全部来自流水**。
            实测重复一次：C 的费用占比 6.68% → 13.37%、换手 4.33 → 8.66。
            这不会报错，只会让这些指标悄悄翻倍，所以直接拦住。
        """
        begin = start or self.settings_start()
        finish = end or date.today()
        report = SimRunReport(mode="回测")

        if persist and not reset:
            existing = self._existing_trade_counts(account_ids)
            if existing:
                detail = "、".join(f"{k} {v} 笔" for k, v in sorted(existing.items()))
                raise RuntimeError(
                    f"账户已有成交流水（{detail}），直接重新回测会让流水翻倍，"
                    "进而使费用占比/换手率/胜率翻倍。"
                    "请显式加 --reset 重跑（会清空该账户的历史后重建）。"
                )

        if reset:
            self.reset_accounts(account_ids)

        engine = self.build_engine(
            start=begin, end=finish, restore=False, account_ids=account_ids
        )
        days = self.signal_days(begin, finish)
        if not days:
            report.notes.append(f"{begin}~{finish} 没有交易日")
            return report

        # **截断到最后一个可结算交易日**（判据见 `_settle_horizon`）。
        #
        # 交易日历是按规则生成的，会认"今天"是交易日，但数据源通常要等到
        # 收盘后才出——于是回测最后一天可能**一条行情都没有**。
        # 引擎遇到"无行情"会用持仓成本价兜底估值（`SimPositionState.market_value`），
        # 结果最后一天的 equity 是陈旧值：实测 4929 行权益与成交重算对不上，
        # C 账户差 768 元。这不是算错钱，但**让期末数字不可信**，而且会让
        # 对账脚本一直报红——久了就没人看对账了。
        valuation = self._valuation_codes(engine)
        last_with_data = self._settle_horizon(engine, days, codes=valuation)
        if last_with_data is not None and last_with_data < days[-1]:
            dropped = [d for d in days if d > last_with_data]
            report.notes.append(
                f"末日 {dropped[0]} 起有标的取不到行情（{self._horizon_laggards(engine, last_with_data, codes=valuation)}），"
                f"回测截止到 {last_with_data}；已跳过 {len(dropped)} 个不可结算交易日："
                f"{dropped[0]}~{dropped[-1]}"
            )
            days = [d for d in days if d <= last_with_data]
        if not days:
            report.notes.append("区间内没有任何行情数据")
            return report

        report.notes.append(
            f"回测区间 {days[0]} ~ {days[-1]}，共 {len(days)} 个交易日；"
            f"决策日 D 收盘产生信号、D+1 成交（无未来函数）"
        )
        if days[0] > begin:
            report.notes.append(f"起点 {begin} 非交易日，实际从 {days[0]} 开始")

        for account in self.accounts():
            if account.id not in engine.accounts:
                continue
            hook = (
                self._advice_hook(engine, account.id)
                if account.strategy == ADVICE_STRATEGY
                else None
            )
            result = engine.run(account.id, days, persist=persist, on_before_day=hook)
            report.reports.append(result.to_dict())
            report.plans.append(
                CatchupPlan(account.id, account.strategy, None, days[0], days[-1], days, "全量回测")
            )

        if persist:
            report.metrics = compare_accounts(self.settings)
        report.notes.append(
            "所有指标基于模拟撮合，已计入佣金/印花税/过户费/滑点，"
            "并处理 T+1、涨跌停与停牌。历史回测不代表未来收益。"
        )
        return report

    def run_incremental(
        self,
        *,
        as_of: date | None = None,
        persist: bool = True,
        max_days: int | None = None,
        force: bool = False,
    ) -> SimRunReport:
        """增量补跑（日常运行模式）。"""
        report = SimRunReport(mode="增量补跑")
        plans = self.plan_catchup(as_of=as_of)
        report.plans = plans

        todo = [p for p in plans if p.count]
        if not todo:
            report.notes.append("所有账户都已是最新，无需补跑（这就是幂等：重复运行没有副作用）")
            report.metrics = compare_accounts(self.settings)
            return report

        cap = max_days or self.sim_settings.max_catchup_days
        over = [p for p in todo if p.count > cap]
        if over and not force:
            for p in over:
                report.notes.append(
                    f"{p.account_id} 需要补 {p.count} 天，超过上限 {cap} 天。"
                    "确认无误后加 --force，或调大 simulation.max_catchup_days"
                )
            return report

        earliest = min(p.start for p in todo if p.start)
        latest = max(p.end for p in todo if p.end)
        engine = self.build_engine(start=earliest, end=latest, restore=True)

        # 同样要截断"日历说是交易日、但还有标的估不了值"的那几天。
        # 否则会把无数据的一天推进并落库：水位前进、equity 用成本价估值，
        # 之后即使数据到位也不会再补（水位已经过了）——**数据永久缺失**。
        all_days = sorted({d for plan in todo for d in plan.days})
        valuation = self._valuation_codes(engine)
        last_with_data = self._settle_horizon(engine, all_days, codes=valuation)
        if last_with_data is None:
            report.notes.append("待补区间内没有任何可结算行情，未做推进")
            return report
        if last_with_data < all_days[-1]:
            dropped = [d for d in all_days if d > last_with_data]
            report.notes.append(
                f"{dropped[0]} 起有标的取不到行情（{self._horizon_laggards(engine, last_with_data, codes=valuation)}），"
                f"本次只推进到 {last_with_data}，这 {len(dropped)} 天留待下次补跑。"
                "先跑 `python -m app.cli sync` 补齐落后标的，再补跑模拟仓"
            )

        touched: dict[str, list[date]] = {}
        for plan in todo:
            if plan.account_id not in engine.accounts:
                logger.warning(f"[模拟仓] 账户 {plan.account_id} 未能建立，跳过")
                continue
            days = [d for d in plan.days if d <= last_with_data]
            if not days:
                continue
            hook = (
                self._advice_hook(engine, plan.account_id)
                if plan.strategy == ADVICE_STRATEGY
                else None
            )
            result = engine.run(plan.account_id, days, persist=persist, on_before_day=hook)
            report.reports.append(result.to_dict())
            touched[plan.account_id] = days

        if persist:
            report.metrics = compare_accounts(self.settings)
        if any(p.strategy == ADVICE_STRATEGY for p in todo):
            report.notes.append(
                "E 条件单跟单：推荐在生成当日冻结成条件单（参数不再随后续修订变化），"
                "次一交易日起按 T+1/整手/涨跌停/现金等真实约束撮合；"
                "未触发、被拒单、过期作废都会计入诊断，不当成亏损。"
            )
        report.notes.append(
            "增量补跑用的是**历史每一天的真实价格**，因此跳过几天再开"
            "与当天连续运行的结果一致（决策不依赖运行时刻，只依赖当天数据）。"
        )
        return report

    # -- 维护 ---------------------------------------------------------------

    def _existing_trade_counts(self, account_ids: Sequence[str] | None = None) -> dict[str, int]:
        """各账户已有的成交流水笔数（用于回测幂等守卫）。

        与 `reset_accounts` 用同一份 id 列表，保证口径一致。
        """
        engine = get_engine(self.settings)
        ids = (
            list(account_ids)
            if account_ids
            else [a.id for a in self.accounts()]
        )
        if not ids:
            return {}
        frame = read_df(
            text(
                """
                SELECT account_id, count(*) AS n
                FROM sim_trade WHERE account_id = ANY(:ids)
                GROUP BY account_id
                """
            ),
            {"ids": ids},
            engine=engine,
        )
        if frame.empty:
            return {}
        return {
            str(r["account_id"]): int(r["n"])
            for r in frame.to_dict("records")
            if int(r["n"]) > 0
        }

    def reset_accounts(self, account_ids: Sequence[str] | None = None) -> int:
        """清空模拟仓数据（不影响真实持仓 portfolio/trades，也不动 trade_plan 推荐）。

        E 账户的冻结单据一并清空：单据是模拟仓的接力状态，留着会让重跑
        从"已采纳"继续，而不是从推荐重新冻结。
        """
        engine = get_engine(self.settings)
        ids = list(account_ids) if account_ids else [a.id for a in self.accounts()]
        with engine.begin() as conn:
            for table in ("sim_trade", "sim_decision", "sim_equity", "sim_position", "sim_advice_order"):
                conn.execute(
                    text(f"DELETE FROM {table} WHERE account_id = ANY(:ids)"),  # noqa: S608 - 表名是固定白名单
                    {"ids": ids},
                )
            conn.execute(text("DELETE FROM sim_account WHERE id = ANY(:ids)"), {"ids": ids})
        logger.info(f"[模拟仓] 已清空 {len(ids)} 个账户的历史数据：{ids}")
        return len(ids)

    def status(self) -> dict[str, Any]:
        """当前状态快照（不运行）。"""
        engine_db = get_engine(self.settings)
        accounts = read_df(
            text(
                """
                SELECT id, name, strategy, initial_cash, cash, equity, peak_equity,
                       last_settle_date, regime, status, universe_json
                FROM sim_account ORDER BY id
                """
            ),
            engine=engine_db,
        )
        positions = read_df(
            text(
                """
                SELECT account_id, code, name, asset_type, shares, sellable, cost_price, highest_price
                FROM sim_position WHERE shares > 0 ORDER BY account_id, code
                """
            ),
            engine=engine_db,
        )
        by_account: dict[str, list[dict[str, Any]]] = {}
        for row in positions.to_dict("records"):
            by_account.setdefault(str(row["account_id"]), []).append(row)

        out_accounts: list[dict[str, Any]] = []
        for row in accounts.to_dict("records"):
            item = dict(row)
            # 池快照原文不下发（几十 KB），只给摘要
            item["pool"] = _pool_summary(item.pop("universe_json", None))
            for key in ("last_settle_date",):
                if hasattr(item.get(key), "isoformat"):
                    item[key] = item[key].isoformat()
            for key in ("initial_cash", "cash", "equity", "peak_equity"):
                if item.get(key) is not None:
                    item[key] = float(item[key])
            item["positions"] = by_account.get(str(row["id"]), [])
            out_accounts.append(item)

        return {
            "accounts": out_accounts,
            "plans": [p.to_dict() for p in self.plan_catchup()],
            "metrics": [m.to_dict() for m in compare_accounts(self.settings)],
        }


def _pool_summary(raw: Any) -> dict[str, Any] | None:
    """把落库的池快照压成状态页需要的摘要（不解出全部成员）。"""
    if not raw:
        return None
    try:
        snapshot = json.loads(str(raw))
    except (TypeError, ValueError):
        return None
    if not isinstance(snapshot, dict):
        return None
    spec = snapshot.get("spec") if isinstance(snapshot.get("spec"), dict) else {}
    stats = snapshot.get("stats") if isinstance(snapshot.get("stats"), dict) else {}
    codes = snapshot.get("codes") or []
    return {
        "as_of": snapshot.get("as_of"),
        "source": spec.get("source"),
        "size": len(codes),
        "spec": spec,
        "by_asset_type": stats.get("by_asset_type"),
    }


def _default_accounts(settings: AppSettings) -> list[Any]:
    """配置里没写 accounts 时，给三个策略各 2 万配额的默认配置。"""
    from app.config import SimAccountConfig

    cash = settings.simulation.cash_per_strategy
    universe = list(settings.simulation.default_universe)
    return [
        SimAccountConfig(
            id="A-trend-guard", name="A 慢趋势跟踪", strategy="trend-guard",
            initial_cash=cash, universe=universe,
        ),
        SimAccountConfig(
            id="B-inv-vol", name="B 逆波动率配置", strategy="inv-vol",
            initial_cash=cash, universe=universe,
        ),
        SimAccountConfig(
            id="C-dual-momentum", name="C 双动量", strategy="dual-momentum",
            initial_cash=cash, universe=universe,
        ),
    ]


__all__ = [
    "SimRunner",
    "CatchupPlan",
    "SimRunReport",
    "DEFAULT_MAX_CATCHUP",
]
