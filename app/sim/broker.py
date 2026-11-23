"""模拟撮合层：交易成本模型 + A 股交易约束 + 模拟账户撮合。

为什么单独一层
--------------
回测最容易骗自己的地方就是成本与约束。这一层把三件事从策略里**剥离**出来：

1. **成本**（`TradingCostSettings`）：佣金、印花税、过户费、滑点。
   费率来自配置，不写死在策略里。
2. **A 股约束**（`OrderGuard`）：T+1 可卖数量、涨跌停不能成交、停牌跳过、
   最小交易单位（1 手 = 100 份）、最小金额。
3. **撮合**（`SimBroker`）：把策略给出的"目标权重"翻译成可执行订单，
   按约束裁剪后成交，并记录每一笔的费用明细。

诚实声明
--------
* 成交价一律用**当日收盘价 ± 滑点**，没有盘口、没有成交量冲击模型。
  这是保守的简化：真实成交可能更好也可能更差。
* 涨跌停判定收紧（F12-4）：「一字板（最高价==最低价）」或「收盘价处于
  涨跌停价且买一/卖一不可用」时拒单。**这是基于日线的近似判定，不是真实
  盘口**——本地日线只有 OHLCV，没有买一/卖一挂单量，用「收盘封在当日
  最高/最低价」近似「封板无对手盘」，按「未知 fail-closed」保守拒单。
* 停牌用"当日无行情记录"判定。
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date

from app.data.risk_names import is_delisting_name

# ---------------------------------------------------------------------------
# 成本模型
# ---------------------------------------------------------------------------


def fund_share_class(name: str | None) -> str:
    """从基金名称末尾识别份额类别（A/C/E），识别不到按 A 类处理（L-5）。

    例子：
        南方标普红利低波50ETF联接A -> A
        广发双债添利债券E         -> E
        某某成长混合C类           -> C
        某某纯债基金              -> A（保守按有申购费的 A 类）
    """
    if not name:
        return "A"
    text = str(name).strip().replace("（", "(").replace("）", ")").replace(" ", "").upper()
    if text.endswith("类") and len(text) >= 2:
        text = text[:-1]
    last = text[-1:] if text else ""
    return last if last in ("A", "C", "E") else "A"


@dataclass
class TradingCostSettings:
    """交易成本参数（默认值来自用户提供的真实费率）。

    Attributes:
        stock_commission_rate: 股票佣金费率。用户提供 0.000085540。
        etf_commission_rate: ETF 佣金费率。用户提供 0.0001。
        stock_min_commission / etf_min_commission / fund_min_commission:
            最低佣金**按资产类型分开**，因为券商规则不同（用户口径）：
              * 场外基金 —— **免五**（申购/赎回按比例收费，无最低佣金）
              * 股票 —— **不免五**，单笔不足 5 元按 5 元收
              * ETF —— 默认按**免五**处理（`etf_min_commission=0.0`）；
                若你的券商对 ETF 也不免五，把它调成 5.0 即可
            用单一 min_commission 表达不了这个差别会算错成本。
        min_commission: 兜底值（资产类型未单独指定时使用）。
        stamp_tax_rate: 印花税，**仅卖出**收取。默认 0.0005
            （2023-08-28 起由 0.001 减半为 0.0005）。ETF 与基金**免征**。
        transfer_fee_rate: 过户费，双边收取，默认 0.00001。仅股票收取。
        slippage_rate: 滑点，买入按 `价格*(1+滑点)`、卖出按 `价格*(1-滑点)`。
            默认 0.0005（5 个基点），保守估计。
        fund_purchase_rate: 场外基金 A 类/未标注类别的申购费（买入即收）。
        fund_purchase_rate_c / fund_purchase_rate_e: C/E 类申购费（L-5）。
            份额类别从基金名称末尾识别；C/E 类通常不收申购费、改收销售服务费，
            继续用 A 类 0.15% 会系统性高估成本。
        fund_redemption_rate: **短期**赎回费率（持有不足 free_after_days 天时）。
        fund_redemption_free_days: 持有满这么多**自然日**后赎回免费。
            用户口径："卖岀的话是持有一段时间就可以不用手续费了"。
            A 股场外基金普遍是"持有满 7 天费率降到 0.5%、满 30 天降到 0.1%、
            满 1~2 年免赎回费"，各家不同，所以做成配置项而不是写死。
            保守默认 30 天（宁可高估成本）。
    """

    stock_commission_rate: float = 0.000085540
    etf_commission_rate: float = 0.0001
    min_commission: float = 0.0
    #: 分资产类型的最低佣金（用户口径：**基金与 ETF 都免五**、股票不免五）
    stock_min_commission: float = 5.0
    etf_min_commission: float = 0.0
    fund_min_commission: float = 0.0
    stamp_tax_rate: float = 0.0005
    transfer_fee_rate: float = 0.00001
    slippage_rate: float = 0.0005
    #: 场外基金的申购/赎回费（按持有期分档太复杂，这里用一个固定上限估计）
    fund_purchase_rate: float = 0.0015  # A 类/未标注
    fund_purchase_rate_c: float = 0.0  # C 类通常免申购费
    fund_purchase_rate_e: float = 0.0  # E 类（平台份额）通常免申购费
    fund_redemption_rate: float = 0.005
    #: 持有满这么多自然日后赎回免费（用户口径：持有一段时间就不用手续费）
    fund_redemption_free_days: int = 30
    #: 持有不足这么多自然日收惩罚性赎回费（监管要求 <7 天 ≥1.5%）
    fund_redemption_punitive_days: int = 7
    #: 惩罚性赎回费率（短期频繁申赎的真实成本）
    fund_redemption_punitive_rate: float = 0.015
    #: 场外基金是否有"最低佣金"（用户口径：免五 -> False）
    fund_has_min_commission: bool = False
    #: 单日成交额参与率上限（0.10 = 最多吃掉当日成交额的 10%）。
    #
    # 依据：这是流动性约束回测的通用保守假设（"不超过 ADV 的 10%"），
    # Almgren-Chriss 一类冲击成本模型的常用执行上限；再高会明显低估冲击成本。
    # 本账户资金量相对宽基 ETF 成交额很小，正常交易日不会触发；该上限只用于
    # 拦住"小市值/低流动标的按理论全额成交"这种不可能的结果。
    max_participation_rate: float = 0.10

    def commission_rate(self, asset_type: str) -> float:
        """按资产类型取佣金费率。"""
        if asset_type in ("etf", "fund", "index"):
            return self.etf_commission_rate
        return self.stock_commission_rate

    def min_commission_for(self, asset_type: str) -> float:
        """按资产类型取最低佣金（用户口径：基金与 ETF 默认免五；股票不免五）。"""
        if asset_type == "fund":
            return 0.0 if not self.fund_has_min_commission else self.fund_min_commission
        if asset_type == "etf":
            return self.etf_min_commission
        if asset_type == "stock":
            return self.stock_min_commission
        return self.min_commission

    def fund_purchase_rate_for(self, share_class: str = "") -> float:
        """按份额类别取申购费率（L-5）。未识别/未知类别按 A 类保守处理。"""
        cls = str(share_class or "").strip().upper()
        if cls == "C":
            return self.fund_purchase_rate_c
        if cls == "E":
            return self.fund_purchase_rate_e
        return self.fund_purchase_rate

    def fund_redemption_rate_for(self, holding_days: int | None) -> float:
        """按持有天数取赎回费率（三档：惩罚 / 短期 / 免费）。

        为什么必须看持有期：一直按 0.5% 收会**严重高估长持成本**。
        用户持仓里 009267 已持有数年，实盘赎回很可能免费，
        而模型一直按 0.5% 扣——这会让"长期持有"看起来比实际贵得多。

        反过来，持有 <7 天的惩罚性赎回费（监管要求 ≥1.5%）也不能漏：
        漏掉它会**低估短期换手成本**，让频繁申赎的策略期望虚高。

        Args:
            holding_days: 持有自然日数；None 表示未知（按短期费率，保守）。
        """
        if holding_days is not None:
            if holding_days < self.fund_redemption_punitive_days:
                return self.fund_redemption_punitive_rate
            if holding_days >= self.fund_redemption_free_days:
                return 0.0
        return self.fund_redemption_rate

    def is_stamp_tax_exempt(self, asset_type: str) -> bool:
        """ETF 与场外基金免征印花税。"""
        return asset_type in ("etf", "fund", "index")


@dataclass
class FeeBreakdown:
    """一笔交易的费用明细。"""

    gross: float = 0.0  # 成交金额（不含费）
    commission: float = 0.0
    stamp_tax: float = 0.0
    transfer_fee: float = 0.0
    slippage_cost: float = 0.0

    @property
    def total(self) -> float:
        return self.commission + self.stamp_tax + self.transfer_fee

    def to_dict(self) -> dict[str, float]:
        return {
            "amount": round(self.gross, 6),
            "commission": round(self.commission, 6),
            "stamp_tax": round(self.stamp_tax, 6),
            "transfer_fee": round(self.transfer_fee, 6),
            "total_fee": round(self.total, 6),
            "slippage_cost": round(self.slippage_cost, 6),
        }


def compute_fees(
    *,
    side: str,
    price: float,
    shares: float,
    asset_type: str,
    costs: TradingCostSettings,
    holding_days: int | None = None,
    share_class: str = "",
) -> tuple[float, FeeBreakdown]:
    """计算成交价（含滑点）与费用。

    Args:
        side: buy / sell。
        price: 参考价（通常用收盘价）。
        shares: 份数。
        asset_type: stock / etf / fund / index。
        holding_days: **场外基金专用**——持有自然日数。
            赎回费按它决定（持够 `fund_redemption_free_days` 天则免费）。
            其它资产类型忽略此参数。
        share_class: 场外基金份额类别（A/C/E），决定申购费率；其它类型忽略。

    Returns:
        (含滑点的实际成交价, 费用明细)。
    """
    slip = costs.slippage_rate * price
    # 场外基金按**未知价法**成交（当日净值），没有买卖价差——
    # 对它套 5bp 滑点是无依据的人为缓冲（L-5），会让长期定投的
    # 成本被系统性高估。
    if asset_type == "fund":
        slip = 0.0
    fill_price = price + slip if side == "buy" else price - slip

    gross = fill_price * shares
    fee = FeeBreakdown(gross=gross, slippage_cost=abs(slip * shares))

    if asset_type == "fund":
        # 场外基金不是"佣金"，是申购费/赎回费，且**免五**（按比例收）。
        # 赎回费按持有期：持够久免费——一直按 0.5% 收会严重高估长持成本。
        if side == "buy":
            # L-5：按 A/C/E 份额类别取申购费率；C/E 类通常免申购费。
            # 口径：gross = 净值×份额 = **净申购额**，申购费 = 净额×费率。
            # `plan_buy` 已按 (1+费率) 折算份数，所以从总预算看实际费率是
            # r/(1+r)，与"总申购金额含费"的场外基金口径一致，不存在重复高估。
            fee.commission = gross * costs.fund_purchase_rate_for(share_class)
        else:
            rate_fund = costs.fund_redemption_rate_for(holding_days)
            fee.commission = gross * rate_fund
        fee.transfer_fee = 0.0
        return fill_price, fee

    rate = costs.commission_rate(asset_type)
    fee.commission = max(costs.min_commission_for(asset_type), gross * rate)

    if side == "sell" and not costs.is_stamp_tax_exempt(asset_type):
        fee.stamp_tax = gross * costs.stamp_tax_rate

    if asset_type == "stock":
        fee.transfer_fee = gross * costs.transfer_fee_rate

    return fill_price, fee


# ---------------------------------------------------------------------------
# A 股交易约束
# ---------------------------------------------------------------------------


@dataclass
class MarketSnapshot:
    """某个标的在某一天的行情快照（策略与撮合都用它，避免再查库）。"""

    code: str
    trade_date: date
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume: float | None = None
    #: 当日成交额（元）。流动性上限用它；缺失时不做参与率截断（fail-open 仅限此字段）
    amount: float | None = None
    prev_close: float | None = None
    asset_type: str = "etf"
    name: str = ""

    @property
    def price(self) -> float | None:
        """可用成交参考价（收盘价优先）。"""
        return self.close if self.close else None

    def liquidity_cap(self, price: float, rate: float) -> float | None:
        """按「当日成交额 × 参与率」折算最大可成交份额。

        Returns:
            可成交份额上限；成交额缺失/非正时返回 None（不截断）。
        """
        if not self.amount or self.amount <= 0 or price <= 0 or rate <= 0:
            return None
        return float(self.amount) * float(rate) / float(price)

    def limit_move(self, threshold: float | None = None) -> int:
        """涨跌停近似判定（F12-4 收紧）。

        Returns:
            1 = 涨停（无法买入），-1 = 跌停（无法卖出），0 = 正常。

        【这是基于日线的近似判定，不是真实盘口】
        本地日线只有 OHLCV，没有买一/卖一挂单量，无法确认涨跌停价上
        是否真有可成交的对手盘。按 §0「未知 fail-closed」，这里用两个
        日线可得的近似条件代替真实盘口：

          * 一字板：「最高价 == 最低价」（全天只有一个成交价）；
          * 封板：「收盘价处于涨跌停价」（相对昨收涨跌幅达到板块阈值）
            且「买一/卖一不可用」——近似为**收盘封在当日最高/最低价**
            （涨停封板收盘==最高价、无卖一；跌停封板收盘==最低价、无买一）。

        满足「一字板 或 封板」且涨跌幅达到板块阈值时按方向拒单。相比旧版
        「仅一字板（还要 flat 且达阈值）」，本版额外拦住「有振幅但收盘封死在
        涨跌停价」的 K 线——这是收紧。反之，收盘未封在极值（如盘中触及涨停
        后回落、收盘价低于当日最高）说明当日有对手盘成交，不按封板拒单。

        L-4：阈值按板块取 `price_limit_pct`；场外基金/指数按净值申赎，
        不套涨跌停（早先对基金套 10% 一字板会错误拒绝申赎）。
        """
        if self.asset_type in ("fund", "index"):
            return 0
        if self.prev_close is None or not self.close or not self.high or not self.low:
            return 0
        if self.prev_close <= 0:
            return 0
        if threshold is None:
            # 延迟导入：`app.analysis.__init__` 会导入回测，而回测又导入本模块，
            # 顶层导入 indicators 会形成循环。
            from app.analysis.indicators import price_limit_pct

            # 0.2 个百分点是涨跌幅报价取整容差（与市场温度因子一致）
            threshold = max(0.0, price_limit_pct(self.code, self.name) - 0.002)
        change = self.close / self.prev_close - 1.0

        # 条件一：一字板（最高价 == 最低价）
        one_price_board = abs(self.high - self.low) < 1e-9
        # 条件二：封板 —— 收盘封在当日最高/最低价，近似「买一/卖一不可用」。
        # 本地日线没有盘口数据，这是**近似**而非真实买卖盘判断。
        sealed_up = abs(self.close - self.high) < 1e-9
        sealed_down = abs(self.close - self.low) < 1e-9

        if change >= threshold and (one_price_board or sealed_up):
            return 1
        if change <= -threshold and (one_price_board or sealed_down):
            return -1
        return 0


#: A 股最小交易单位：1 手 = 100 份（ETF 与股票同）
LOT_SIZE = 100

#: 单笔最小成交金额（低于此金额的交易意义不大，且会被最低佣金吃掉）
MIN_TRADE_AMOUNT = 100.0


@dataclass
class OrderRequest:
    """策略想做的交易（未考虑约束）。"""

    code: str
    side: str  # buy / sell
    target_weight: float = 0.0
    reason: str = ""


@dataclass
class PlannedOrder:
    """经约束裁剪后的可执行订单。"""

    code: str
    side: str
    shares: float
    price: float
    amount: float
    reason: str = ""
    rejected_reason: str = ""

    @property
    def ok(self) -> bool:
        return self.shares > 0 and not self.rejected_reason


class OrderGuard:
    """A 股交易约束判定器。

    策略只管"我想买多少"，本类负责回答"这笔到底能不能成交、能成交多少"。
    """

    def __init__(self, costs: TradingCostSettings) -> None:
        self.costs = costs

    def round_lot(
        self,
        shares: float,
        *,
        side: str = "buy",
        sellable: float | None = None,
        asset_type: str = "stock",
    ) -> float:
        """把份数规整到最小交易单位。

        Args:
            shares: 想成交的份数。
            side: buy / sell。
            sellable: **卖出专用**——当前可卖总份额。
                用于判断这次是不是"清仓"。
            asset_type: 资产类型。**场外基金不受整手约束**（H-8）——
                按份额申赎，可以买/卖 3.7 份，精度到 0.01。
                交易所规则（整手、tick）只套交易所标的。

        规则（A 股）：
            * 买入：向下取整到 100 的整数倍（不能超买，也不能买零股）
            * 卖出：**必须是 100 的整数倍**；只有当这次卖出等于全部可卖份额时，
              才允许把不足 100 的零股一次性卖掉

        为什么卖出也要取整手：
            早先卖出只做 `floor(shares)`（取整到 1 股），于是产生了
            **148 笔"非整百且卖出后仍有剩余"的委托**，例如
            `510300 卖 642 份（持有 1300，余 658）`。
            交易所不接受这种委托——**回测能成交、实盘会被拒**，
            成交序列因此不可复现，调仓精度被高估。
        """
        if shares <= 0:
            return 0.0
        if asset_type == "fund":
            # 场外基金：按 0.01 份取整（与 plan_sell 的基金豁免对称）。
            # 早先只有卖出侧豁免，买入侧照样 round_lot(100)——
            # 2 万账户 5% 权重应申购 958.14 份，实买 900 份，
            # 权重越小相对偏差越大，且"卖掉 3.7 份后永远买不回 3.7 份"。
            return float(math.floor(shares * 100.0) / 100.0)
        if side == "sell":
            # 清仓：允许一次把零股卖完
            if sellable is not None and sellable > 0 and shares >= sellable - 1e-9:
                return float(math.floor(sellable))
            return float(math.floor(shares / LOT_SIZE) * LOT_SIZE)
        return float(math.floor(shares / LOT_SIZE) * LOT_SIZE)

    def can_buy(self, snapshot: MarketSnapshot | None) -> tuple[bool, str]:
        """能否买入。"""
        if snapshot is None or snapshot.price is None:
            return False, "当日无行情（停牌或未上市）"
        if snapshot.price <= 0:
            return False, "价格异常"
        # 退市整理期（名称「退市XX」/「XX退」）只有 15 个交易日，买入即接盘。
        # 放在涨跌停判定之前：这类标的常常连续跌停，先说清原因比说"跌停买不进"有用。
        if is_delisting_name(getattr(snapshot, "name", "")):
            return False, "退市整理期不可买入：15 个交易日后摘牌，买入无退出通道"
        move = snapshot.limit_move()
        if move > 0:
            # 明确标注：这是基于日线的近似判定，不是真实盘口（F12-4）。
            return False, "涨停，买不进（基于日线的近似判定，不是真实盘口）"
        return True, ""

    def can_sell(self, snapshot: MarketSnapshot | None, sellable: float) -> tuple[bool, str]:
        """能否卖出。"""
        if sellable <= 0:
            return False, "无可卖份额（T+1：当日买入次日才可卖）"
        if snapshot is None or snapshot.price is None:
            return False, "当日无行情（停牌）"
        move = snapshot.limit_move()
        if move < 0:
            # 明确标注：这是基于日线的近似判定，不是真实盘口（F12-4）。
            return False, "跌停，卖不出（基于日线的近似判定，不是真实盘口）"
        return True, ""

    def plan_buy(
        self,
        *,
        code: str,
        target_amount: float,
        snapshot: MarketSnapshot | None,
        cash: float,
        reason: str = "",
        reference_price: float | None = None,
    ) -> PlannedOrder:
        """把"目标买入金额"翻译成可执行买单。

        Args:
            reference_price: 成交参考价覆盖。默认 None = 用当日收盘价（现行为）。
                条件单跟单用它把成交价钉在**触发价/跳空开盘价**上——那张单
                本来就是"到这个价才买"，再按收盘价成交就不是同一笔交易了。
                能否买入（停牌/涨停）仍按 snapshot 判定，不受此参数影响。
        """
        ok, why = self.can_buy(snapshot)
        if not ok:
            return PlannedOrder(code=code, side="buy", shares=0.0, price=0.0, amount=0.0,
                                reason=reason, rejected_reason=why)
        price = float(reference_price) if reference_price else float(snapshot.price)  # type: ignore[union-attr]
        share_class = fund_share_class(snapshot.name)  # type: ignore[union-attr]
        fill_price, _ = compute_fees(
            side="buy", price=price, shares=1.0, asset_type=snapshot.asset_type,  # type: ignore[union-attr]
            costs=self.costs, share_class=share_class,
        )
        asset_type = snapshot.asset_type  # type: ignore[union-attr]
        # 预算 = 目标金额，但要留出费用空间：按**真实费率**折算可买份数。
        # 早先对所有资产类型都用 commission_rate（基金走 0.01%），而成交阶段
        # 实收 fund_purchase_rate（0.15%）——现金恰好等于目标金额时，
        # 基金买单会以"现金不足"被丢弃，报错误导（H-8）。
        # L-5：份额类别费率也必须参与预算，否则 C/E 类会被过度预留。
        if asset_type == "fund":
            cost_rate = 1.0 + self.costs.fund_purchase_rate_for(share_class)
        else:
            cost_rate = 1.0 + self.costs.commission_rate(asset_type)
        budget = min(target_amount, cash)
        if budget < MIN_TRADE_AMOUNT:
            # 区分两种"钱不够"：账户现金本身就少，还是本次要买的份额太小。
            # 这决定了用户的下一步动作（入金 vs 调大目标），所以要说清楚。
            shortfall = "现金不足" if cash < MIN_TRADE_AMOUNT else "目标金额过小"
            return PlannedOrder(code=code, side="buy", shares=0.0, price=fill_price, amount=0.0,
                                reason=reason,
                                rejected_reason=(
                                    f"{shortfall}：可用预算 {budget:.0f} 元（目标 {target_amount:.0f} / "
                                    f"现金 {cash:.0f}）低于最小交易金额 {MIN_TRADE_AMOUNT:.0f} 元"
                                ))
        shares = self.round_lot(budget / (fill_price * cost_rate), side="buy", asset_type=asset_type)
        if shares <= 0:
            hint = f"不足 1 手（{LOT_SIZE} 份）" if asset_type != "fund" else "不足 0.01 份"
            return PlannedOrder(code=code, side="buy", shares=0.0, price=fill_price, amount=0.0,
                                reason=reason, rejected_reason=hint)
        # 流动性上限：最多吃掉当日成交额的固定比例，超出部分不成交。
        cap = snapshot.liquidity_cap(fill_price, self.costs.max_participation_rate)
        if cap is not None and shares > cap:
            shares = self.round_lot(cap, side="buy", asset_type=asset_type)
            if shares <= 0:
                return PlannedOrder(
                    code=code, side="buy", shares=0.0, price=fill_price, amount=0.0, reason=reason,
                    rejected_reason=(
                        f"流动性上限：当日成交额 {snapshot.amount:,.0f} 元 × "
                        f"{self.costs.max_participation_rate:.0%} 不足 1 手"
                    ),
                )
            reason = (
                f"{reason}（流动性上限：按当日成交额 {self.costs.max_participation_rate:.0%} 截断）"
            ).strip()
        amount = shares * fill_price
        if amount < MIN_TRADE_AMOUNT:
            return PlannedOrder(code=code, side="buy", shares=0.0, price=fill_price, amount=amount,
                                reason=reason, rejected_reason="成交金额过小")
        return PlannedOrder(code=code, side="buy", shares=shares, price=fill_price, amount=amount, reason=reason)

    def plan_sell(
        self,
        *,
        code: str,
        shares_wanted: float,
        snapshot: MarketSnapshot | None,
        sellable: float,
        reason: str = "",
        reference_price: float | None = None,
    ) -> PlannedOrder:
        """把"想卖多少份"翻译成可执行卖单。

        Args:
            reference_price: 成交参考价覆盖（同 `plan_buy`）。止损/止盈单
                成交在止损价/止盈价或跳空开盘价，而不是当日收盘价。
        """
        ok, why = self.can_sell(snapshot, sellable)
        if not ok:
            return PlannedOrder(code=code, side="sell", shares=0.0, price=0.0, amount=0.0,
                                reason=reason, rejected_reason=why)
        price = float(reference_price) if reference_price else float(snapshot.price)  # type: ignore[union-attr]
        fill_price, _ = compute_fees(
            side="sell", price=price, shares=1.0, asset_type=snapshot.asset_type,  # type: ignore[union-attr]
            costs=self.costs, share_class=fund_share_class(snapshot.name),  # type: ignore[union-attr]
        )
        asset_type = snapshot.asset_type  # type: ignore[union-attr]
        if asset_type == "fund":
            # **场外基金不受整手约束**：按份额申赎，可以卖 3.7 份。
            # 对它套用 A 股整手规则会凭空拒掉大量合法赎回。
            # 精度与买入侧统一到 0.01 份（H-8）。
            shares = min(float(shares_wanted), sellable)
            shares = math.floor(shares * 100.0) / 100.0
        else:
            # 交易所标的：卖出须整手，只有清仓才允许卖零股。
            shares = min(self.round_lot(shares_wanted, side="sell", sellable=sellable), sellable)
        if shares <= 0:
            return PlannedOrder(code=code, side="sell", shares=0.0, price=fill_price, amount=0.0,
                                reason=reason, rejected_reason="可卖份数为 0")
        # 流动性上限：卖出同样不能超过当日成交额的固定比例。
        cap = snapshot.liquidity_cap(fill_price, self.costs.max_participation_rate)
        if cap is not None and shares > cap:
            if asset_type == "fund":
                shares = math.floor(cap * 100.0) / 100.0
            else:
                shares = self.round_lot(min(cap, sellable), side="sell", sellable=sellable)
            if shares <= 0:
                return PlannedOrder(
                    code=code, side="sell", shares=0.0, price=fill_price, amount=0.0, reason=reason,
                    rejected_reason=(
                        f"流动性上限：当日成交额 {snapshot.amount:,.0f} 元 × "
                        f"{self.costs.max_participation_rate:.0%} 不足最小卖出单位"
                    ),
                )
            reason = (
                f"{reason}（流动性上限：按当日成交额 {self.costs.max_participation_rate:.0%} 截断）"
            ).strip()
        return PlannedOrder(code=code, side="sell", shares=shares, price=fill_price,
                            amount=shares * fill_price, reason=reason)


# ---------------------------------------------------------------------------
# 账户状态
# ---------------------------------------------------------------------------


@dataclass
class SimPositionState:
    """模拟仓里的一个持仓（内存态）。"""

    code: str
    name: str = ""
    asset_type: str = "etf"
    shares: float = 0.0
    sellable: float = 0.0
    cost_price: float = 0.0
    open_date: date | None = None
    highest_price: float | None = None
    #: 买入批次 [(日期, 份数), ...]，用于按批次计算赎回费（L-6）。
    #: 历史持仓可能为空，此时退化为用 open_date 的最早建仓日。
    lots: list[tuple[date, float]] = field(default_factory=list)

    def take_lots(self, shares: float, as_of: date) -> list[tuple[float, int | None]]:
        """FIFO 消耗卖出份额，返回 [(份数, 持有天数)]（L-6）。

        批次不足（历史持仓没有 lots_json）时，剩余部分用 `open_date` 兜底；
        连 open_date 都没有就返回 None，让费用层按短期费率保守处理。
        """
        remaining = max(0.0, float(shares))
        portions: list[tuple[float, int | None]] = []
        kept: list[tuple[date, float]] = []
        for bought, lot_shares in self.lots:
            if remaining <= 1e-9:
                kept.append((bought, lot_shares))
                continue
            take = min(lot_shares, remaining)
            portions.append((take, max(0, (as_of - bought).days)))
            remaining -= take
            if lot_shares - take > 1e-9:
                kept.append((bought, lot_shares - take))
        if remaining > 1e-9:
            days = max(0, (as_of - self.open_date).days) if self.open_date else None
            portions.append((remaining, days))
        self.lots = kept
        return portions

    def market_value(self, price: float | None) -> float:
        return self.shares * (price if price else self.cost_price)

    def unrealized_pnl(self, price: float | None) -> float:
        if price is None:
            return 0.0
        return (price - self.cost_price) * self.shares

    def unrealized_pct(self, price: float | None) -> float:
        if price is None or self.cost_price <= 0:
            return 0.0
        return price / self.cost_price - 1.0

    def drawdown_from_peak(self, price: float | None) -> float:
        """相对持仓期间最高价的回撤（跟踪止损用）。"""
        if price is None or not self.highest_price or self.highest_price <= 0:
            return 0.0
        return price / self.highest_price - 1.0


def lots_to_json(lots: list[tuple[date, float]]) -> str | None:
    """把买入批次序列化成 JSON（L-6 持久化用）。"""
    if not lots:
        return None
    return json.dumps(
        [[bought.isoformat(), round(float(shares), 6)] for bought, shares in lots],
        ensure_ascii=False,
    )


def lots_from_json(raw: object) -> list[tuple[date, float]]:
    """解析 `sim_position.lots_json`；坏数据/空值返回空列表（历史持仓走 open_date 兜底）。"""
    if not raw:
        return []
    try:
        payload = json.loads(str(raw))
    except (TypeError, ValueError):
        return []
    if not isinstance(payload, list):
        return []
    out: list[tuple[date, float]] = []
    for item in payload:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            bought = date.fromisoformat(str(item[0])[:10])
            shares = float(item[1])
        except (TypeError, ValueError):
            continue
        if shares > 0:
            out.append((bought, shares))
    return out


def total_equity(cash: float, positions: Iterable[SimPositionState], prices: dict[str, float | None]) -> float:
    """账户总权益 = 现金 + 持仓市值。"""
    return cash + sum(p.market_value(prices.get(p.code)) for p in positions)


__all__ = [
    "TradingCostSettings",
    "FeeBreakdown",
    "compute_fees",
    "MarketSnapshot",
    "OrderGuard",
    "OrderRequest",
    "PlannedOrder",
    "SimPositionState",
    "lots_to_json",
    "lots_from_json",
    "fund_share_class",
    "total_equity",
    "LOT_SIZE",
    "MIN_TRADE_AMOUNT",
]
