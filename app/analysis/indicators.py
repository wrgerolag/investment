"""技术指标：真实波幅（ATR）与由它派生的**止损/头寸**计算。

为什么单独一个模块
------------------
ATR 是「条件单价格」的行业标准地基，**定义必须严格**，否则算出来的止损位
偏一点，实盘就会被反复打掉。所以这里按原始定义实现并逐项测试。

专业依据
--------
* **真实波幅 TR**（J. Welles Wilder, 1978）：

      TR = max(High − Low, |High − Close_prev|, |Low − Close_prev|)

  取三者最大值是为了把**跳空缺口**算进去——只用 High−Low 会低估波动，
  而 A 股跳空（尤其停牌复牌、涨跌停连续）非常常见。

* **ATR 平滑**：Wilder 原始用的是递归平滑（不是简单均线）：

      ATR_t = (ATR_{t-1} × (n−1) + TR_t) / n

  等价于 α = 1/n 的指数平滑。**第一根用前 n 根的简单平均做种子**——
  直接拿第一根 TR 当种子会让早期 ATR 严重偏小，进而算出过窄的止损。

* **止损位**：海龟法则用 2N（N 即 ATR）；中线 2×、短线 1.5×。
* **头寸规模**：`单位 = (账户 × 单笔风险%) / (ATR × 每点价值)`。
  波动大时自动减仓，使**每一笔的最大亏损金额恒定**。

    > 这正是把"可接受回撤"翻译成"能买多少"的桥梁：
    > 16% 组合回撤 ÷ 8 个持仓 ≈ 每笔 2% 风险预算。

数据不足时的行为
----------------
**返回 None，绝不返回一个瞎猜的数字。** 新股/停牌导致历史不足时，
如果硬算一个 ATR，用户会拿着一个没有意义的止损价去下单。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

#: 默认 ATR 周期（Wilder 建议日线用 14）
DEFAULT_ATR_PERIOD = 14

#: 止损的 ATR 倍数：中线 2.0、短线 1.5（见模块文档引用）
STOP_ATR_MULTIPLE_SWING = 2.0
STOP_ATR_MULTIPLE_SHORT = 1.5
#: 场外基金专用倍数（L-25）。基金没有日内高低点，ATR 退化为收盘对收盘，
#: 会略小于真实波动，因此用 1.5× 补偿；单独命名，避免 ETF 调参时误伤基金。
STOP_ATR_MULTIPLE_FUND = 1.5

#: 至少要多少根 K 线才敢算 ATR。少于 2 个完整周期时估计极不稳定。
MIN_BARS_FOR_ATR = 20


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """真实波幅 TR（含跳空缺口）。

    Args:
        high/low/close: 等高线序列，按时间升序。
            **high/low 可以是 None** —— 场外基金只有单位净值，没有日内高低点。
            此时退化为「收盘价对收盘价的绝对变动」，并在下方文档说明其影响。

    Returns:
        TR 序列，**第一根为 NaN**（没有前收盘价，无法算跳空项）。

    Note:
        缺 high/low 时的退化口径：
            场外基金按日只有一个净值，**日内高低点客观不存在**，
            所以退化为 `|Close_t − Close_{t-1}|` 不是偷懒，而是唯一可得的口径。
            它会让 ATR 略小于真实波动（少了日内振幅），
            因此对基金我们额外用更小的止损倍数（1.5×）来补偿，
            并在订单计划里标注口径来源。
    """
    close = pd.to_numeric(close, errors="coerce")
    prev_close = close.shift(1)

    if high is None or low is None:
        tr = (close - prev_close).abs()
        tr[prev_close.isna()] = np.nan
        return tr

    high = pd.to_numeric(high, errors="coerce")
    low = pd.to_numeric(low, errors="coerce")
    ranges = pd.concat(
        [
            (high - low).abs(),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    )
    tr = ranges.max(axis=1)
    # 第一根没有前收盘价：max 会把 NaN 当 0 参与比较，必须显式置回 NaN
    tr[prev_close.isna()] = np.nan
    return tr


def atr(
    high: pd.Series | None,
    low: pd.Series | None,
    close: pd.Series,
    period: int = DEFAULT_ATR_PERIOD,
) -> pd.Series:
    """平均真实波幅 ATR（Wilder 原始递归平滑）。

    Args:
        high/low: 可为 None（场外基金无日内高低点，见 `true_range` 说明）。
        period: 周期，默认 14。

    Returns:
        ATR 序列（与输入等长，前 `period` 根为 NaN）。

    Note:
        实现方式：先用前 `period` 个 TR 的**简单平均**做种子，
        之后按 `(prev*(n-1) + tr)/n` 递归。
        这与 `pandas.ewm(alpha=1/n, adjust=False)` 在第一根之后完全等价，
        但种子明确，便于测试与复核。

        L-25 的两个已知口径差异（**刻意保留，改动会平移全部止损价与回测**）：
        * TR[0] 没有前收盘价、恒为 NaN，所以种子实际用了 `period-1` 个有效
          TR，并在索引 `period-1` 落位；与"前 period 个 TR 平均"字面上少一个样本。
        * 种子窗口内的 NaN 用 `nanmean` 跳过；递归阶段遇到 NaN 则沿用上一个
          ATR（停牌/缺数据不断链）。两种处理都写在这里，避免读者以为不一致。
    """
    if period < 2:
        raise ValueError("ATR 周期必须 >= 2")
    tr = true_range(high, low, close)
    out = pd.Series(np.nan, index=tr.index, dtype=float)
    if len(tr) < period + 1:
        return out

    values = tr.to_numpy(dtype=float)
    # 种子：第 period 根（索引 period-1 之后）用前 period 个有效 TR 的均值
    seed_idx = period - 1
    window = values[1 : seed_idx + 1]  # 第 0 根是 NaN，跳过
    if len(window) < period - 1 or np.isnan(window).all():
        return out
    prev = float(np.nanmean(window))
    out.iloc[seed_idx] = prev
    for i in range(seed_idx + 1, len(values)):
        current = values[i]
        if np.isnan(current):
            out.iloc[i] = prev  # 停牌/缺数据：沿用上一个 ATR，不让它断掉
            continue
        prev = (prev * (period - 1) + current) / period
        out.iloc[i] = prev
    return out


def atr_latest(
    high: pd.Series | None,
    low: pd.Series | None,
    close: pd.Series,
    period: int = DEFAULT_ATR_PERIOD,
) -> float | None:
    """取最新 ATR；**数据不足返回 None**（不要拿瞎猜的数字去下单）。"""
    if close is None or len(close) < MIN_BARS_FOR_ATR:
        return None
    series = atr(high, low, close, period)
    if series.empty:
        return None
    value = series.iloc[-1]
    if value is None or not np.isfinite(value) or value <= 0:
        return None
    return float(value)


def wilder_smooth(values: pd.Series, period: int) -> pd.Series:
    """Wilder 平滑（递归平滑，α = 1/period）。

    递推：种子 = 前 `period` 个**有效值**的简单平均，之后
    `prev*(n-1) + current) / n`。RSI 的 gain/loss 平滑用它。

    Note:
        种子取"前 period 个有效值"（跳过前导 NaN），与教科书一致。
        本模块的 `atr` 种子口径是"前 period-1 个值、早一根落位"——
        两者相差一个样本，这是审计报告 L-25 记录的**已知低风险差异**，
        ATR 的行为刻意未动（它牵动全部止损价与回测产物）。
    """
    if period < 2:
        raise ValueError("Wilder 平滑周期必须 >= 2")
    out = pd.Series(np.nan, index=values.index, dtype=float)
    arr = values.to_numpy(dtype=float)
    valid = np.flatnonzero(~np.isnan(arr))
    if len(valid) < period:
        return out
    seed_pos = int(valid[period - 1])
    prev = float(arr[valid[:period]].mean())
    out.iloc[seed_pos] = prev
    for i in range(seed_pos + 1, len(arr)):
        current = arr[i]
        if np.isnan(current):
            out.iloc[i] = prev  # 缺数据沿用上一个值，不让序列断掉
            continue
        prev = (prev * (period - 1) + current) / period
        out.iloc[i] = prev
    return out


def rsi(close: pd.Series, period: int = DEFAULT_ATR_PERIOD) -> pd.Series:
    """RSI（Wilder 原始口径：涨/跌动的 Wilder 平滑）。

    为什么必须用 Wilder 平滑（M-11，一个真实的口径错误）
    ------------------------------------------------
    同花顺 / TradingView / TA-Lib 的 RSI 全部是 Wilder 递推。
    早先本项目用**简单移动平均**算 gain/loss，用户拿本地 RSI 与行情软件
    对不上会直接质疑数据质量——本项目对 ATR 严格要求 Wilder，RSI 却降级，
    属于自己打自己脸。递推部分复用 `wilder_smooth`（全库唯一实现）。

    Args:
        close: 收盘价序列（升序）。
        period: 周期，默认 14（Wilder 建议值）。

    Returns:
        RSI 序列（0-100），前 `period` 根为 NaN。
    """
    close = pd.to_numeric(close, errors="coerce")
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = wilder_smooth(gain, period)
    avg_loss = wilder_smooth(loss, period)
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - 100.0 / (1.0 + rs)
    # 全程无下跌：avg_loss=0 → RSI=100（不是 NaN）
    out = out.where(~((avg_gain > 0) & (avg_loss == 0)), 100.0)
    # 全程无上涨：avg_gain=0 → RSI=0
    out = out.where(~((avg_gain == 0) & (avg_loss > 0)), 0.0)
    # 两者都为 0（价格不动）：无波动，RSI 无定义
    out = out.where(~((avg_gain == 0) & (avg_loss == 0)), np.nan)
    return out


def atr_percent(price: float, atr_value: float | None) -> float | None:
    """ATR 占价格的比例（ATRP）。

    这个指标比 ATR 绝对值更有用：它让不同价位的标的**可比**。
    例如 ATR% = 2% 的股票，2 倍止损就是 4% 的价格空间。
    """
    if not price or atr_value is None or price <= 0:
        return None
    return float(atr_value / price)


@dataclass
class PositionSizing:
    """一笔交易的头寸规模（由风险预算反推）。"""

    #: 单笔允许亏损的金额（元）
    risk_amount: float
    #: 每股的风险（入场价 − 止损价）
    risk_per_share: float
    #: 按风险预算能买多少股（**未取整手**）
    shares_raw: float
    #: 取整手后的股数
    shares: float
    #: 取整手后的实际风险金额
    actual_risk: float
    #: 实际占用资金
    amount: float
    #: 因取整手被"浪费"的风险预算占比（信息性）
    risk_utilization: float
    #: 备注（例如"不足 1 手"）
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.shares > 0


def position_size(
    *,
    equity: float,
    risk_pct: float,
    entry: float,
    stop: float,
    lot_size: int = 100,
    cash: float | None = None,
    max_weight: float | None = None,
    amount_budget: float | None = None,
) -> PositionSizing:
    """按**风险预算**反推头寸规模（海龟法则的做法）。

    公式::

        每股风险   = |入场价 − 止损价|
        可买股数   = (账户权益 × 单笔风险%) / 每股风险

    这样做的意义：**波动大的标的自动买得少**，使每一笔的最大亏损金额恒定。
    固定金额买入（例如每次都买 1 万）在波动大的标的上会承担大得多的风险。

    Args:
        equity: 账户总权益。
        risk_pct: 单笔风险占权益的比例（如 0.02 表示 2%）。
        entry: 计划入场价。
        stop: 止损价。
        lot_size: 最小交易单位（A 股 100 股；场外基金 1 份）。
        cash: 可用现金上限（买入不能超过它）。
        max_weight: 单一标的最大权重上限（避免集中度过高）。
        amount_budget: **这条建议分配到的金额上限**。

            与 `max_weight` 的区别：`max_weight` 只约束"单一标的别太重"，
            但它管不住**合计**。实测三只股票各按 20% 上限买，
            合计占掉 60% 权益——而当时的权益目标只有 24%。
            把"权益预算 ÷ 推荐数量"作为 `amount_budget` 传进来，
            才能真正让合计不超预算。

    Returns:
        头寸规模；**无法下单时 `shares=0` 并给出 note**。
    """
    risk_per_share = abs(entry - stop)
    if equity <= 0 or entry <= 0 or risk_per_share <= 0:
        # **一律用关键字传参**：这个 dataclass 有 8 个字段，
        # 按位置传过一次就错位了（note 落进了 risk_utilization），
        # 而且不报错、只是字段串位。关键字传参从根上避免这类错误。
        return PositionSizing(
            risk_amount=0.0,
            risk_per_share=risk_per_share,
            shares_raw=0.0,
            shares=0.0,
            actual_risk=0.0,
            amount=0.0,
            risk_utilization=0.0,
            note="参数无效",
        )

    risk_amount = equity * risk_pct
    shares_raw = risk_amount / risk_per_share

    # 资金上限：可用现金 / 单一标的权重 / 本条预算，取最严的
    caps: list[float] = []
    if cash is not None:
        caps.append(max(0.0, cash) / entry)
    if max_weight is not None:
        caps.append((equity * max_weight) / entry)
    if amount_budget is not None:
        caps.append(max(0.0, amount_budget) / entry)
    if caps:
        shares_raw = min(shares_raw, min(caps))

    shares = float(int(shares_raw // lot_size) * lot_size)
    if shares <= 0:
        # 说清是哪一种"买不起"，两者的处理方式完全不同
        min_amount = lot_size * entry
        if amount_budget is not None and amount_budget < min_amount:
            binding = "本条建议的金额预算"
        elif cash is not None and cash < min_amount:
            binding = "可用现金"
        elif max_weight is not None and equity * max_weight < min_amount:
            binding = "单一标的权重上限"
        else:
            binding = "单笔风险预算"
        return PositionSizing(
            risk_amount=risk_amount,
            risk_per_share=risk_per_share,
            shares_raw=shares_raw,
            shares=0.0,
            actual_risk=0.0,
            amount=0.0,
            risk_utilization=0.0,
            note=(
                f"不足 1 手：最小 {lot_size} 股需 {min_amount:,.0f} 元，"
                f"受{binding}限制（预算风险 {risk_amount:,.0f} 元 ÷ 每股风险 "
                f"{risk_per_share:.4f} = {shares_raw:.0f} 股）。"
                "要么放宽风险预算，要么选价格更低的标的。"
            ),
        )

    actual_risk = shares * risk_per_share
    amount = shares * entry
    return PositionSizing(
        risk_amount=risk_amount,
        risk_per_share=risk_per_share,
        shares_raw=shares_raw,
        shares=shares,
        actual_risk=actual_risk,
        amount=amount,
        risk_utilization=(actual_risk / risk_amount) if risk_amount else 0.0,
    )


def atr_stop_price(
    entry: float,
    atr_value: float,
    *,
    side: str = "long",
    multiple: float = STOP_ATR_MULTIPLE_SWING,
) -> float:
    """ATR 止损价（海龟法则的 2N）。"""
    if side == "long":
        return float(entry - multiple * atr_value)
    return float(entry + multiple * atr_value)


def price_limit_pct(code: str = "", name: str = "") -> float:
    """A 股单日涨跌幅限制（小数）。全库唯一口径。

    规则（按板块）：
        创业板 30x / 科创板 688x/689x   ±20%
        北交所 8xx/4xx/920x            ±30%
        主板 ST / *ST                  ±5%
        主板 / 中小板                   ±10%

    两个容易写错的点（L-23）：
    * 北交所新代码段是 **920xxx**，只判断 `8`/`4` 会把它当主板 ±10%；
    * ST 必须按**名称前缀**判断，不能用 `"ST" in name`——名称里
      任何位置出现拉丁字母 "st"（如 "BEST"）都会被误判成 ST。
    * 创业板/科创板的 ST 股涨跌幅仍是 ±20%，不能先套主板 ST 的 5%。

    为什么需要：如果算出的止损价**低于跌停价**，那根 K 线根本到不了那个价格，
    条件单永远不触发——用户会以为"挂了止损"，实际上没有保护。
    """
    code = str(code or "")
    text = str(name or "").strip().upper()
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if code.startswith(("8", "4", "920")):
        return 0.30
    if text.startswith(("ST", "*ST", "SST", "S*ST")):
        return 0.05
    return 0.10


def a_share_price_limits(prev_close: float, code: str = "", name: str = "") -> tuple[float, float]:
    """A 股涨跌停价（用于检查止损价是否"根本不可能成交"）。

    板块与 ST 规则见 `price_limit_pct`（全库唯一口径）。
    """
    limit = price_limit_pct(code, name)
    return (
        round(prev_close * (1 - limit), 2),
        round(prev_close * (1 + limit), 2),
    )
