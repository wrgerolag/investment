"""全市场资本驱动回测（docs/design/full-market-backtest.md）。

模块分工：

* :mod:app.bt.rules      —— 涨跌停/印花税/滑点等制度规则（代码化、可复现）
* :mod:app.bt.features   —— 横截面特征（动量、波动、流动性），全向量化
* :mod:app.bt.panel      —— 复权宽表面板（close/open/raw_close/volume/amount）
* :mod:app.bt.universe   —— as-of 宇宙掩码（上市/退市/历史/流动性/ST/巡检）
* :mod:app.bt.policy     —— 策略族（etf_rotation / stock_momentum / mixed）
* :mod:app.bt.portfolio  —— 资金 -> 目标权重 -> 整数手订单
* :mod:app.bt.execute    —— 逐日撮合（T+1、涨跌停、停牌、容量、费用）
* :mod:app.bt.engine     —— 每日循环 + 幂等落库
* :mod:app.bt.report     —— 指标、报告与数据偏差声明

设计约束（与设计稿 §3 一致）：

1. 价格一律来自 app.bt.panel.load_panel（内部走 daily_bars 的不复权行 +
   阶梯因子现算），不在回测里另写复权 SQL；
2. 每日只用当天可知的信息（as-of），instruments 的当前快照只决定
   "谁能被交易"，不决定"当时它是什么状态"；
3. 每笔成交都写 reason，可逐笔复盘；
4. 同参数同数据 + 同代码版本 -> 结果逐位相同。
"""

from __future__ import annotations

__all__ = ["__version__"]

#: 回测引擎版本号（写入 bt_run.code_version，与 git 短哈希一起构成复现依据）
__version__ = "0.1.0"
