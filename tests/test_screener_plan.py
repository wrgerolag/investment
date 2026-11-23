"""自主选股选基 与 可执行方案 的单元测试。

覆盖重点：
    * **数据质量闸门**：异常收益率必须被拦下（排行接口有净值重置等脏数据）
    * **反追涨**：涨得多的品种必须被扣分而不是加分
    * **分类正确性**：名字里含品类词不能误判（招商品质成长 ≠ 商品）
    * **预算与筛选解耦**：仓位由市场温度决定，不由筛选器决定
    * **止盈止损**：分批止盈档位与类别专属止损说明
    * **NaN 陷阱**：库里的 NULL 经 pandas 变 NaN，bool(nan) 为 True
"""

from __future__ import annotations

from typing import Any

import pytest

from app.analysis.action_plan import (
    DEFAULT_STOP_LOSS,
    TAKE_PROFIT_LADDER,
    ActionPlanBuilder,
    ActionSettings,
    stop_loss_note,
)
from app.analysis.screener import (
    CATEGORY_WINDOW_REQUIREMENTS,
    Candidate,
    ScreenSettings,
    requires_positive,
    score_candidate,
    windows_for,
)
from app.data.universe import (
    CATEGORIES,
    classify,
    is_index_fund,
    sanitize_return,
    to_decimal,
)
from app.utils.numbers import finite, fmt, has_value

# ---------------------------------------------------------------------------
# 数据质量闸门
# ---------------------------------------------------------------------------


class TestReturnSanity:
    """排行接口存在脏数据，必须拦下而不是照单全收。

    实测样例：中加优享纯债债券C（013835）给出「近1周 +221.78%」——
    纯债基金不可能有这个收益，几乎肯定是净值重置造成的假象。
    """

    def test_rejects_implausible_bond_return(self) -> None:
        value, why = sanitize_return("ret_1w", 2.2178)
        assert value is None, "单周 221% 必须被拦下"
        assert "合理上限" in why

    def test_accepts_normal_returns(self) -> None:
        for field_name, raw in (("ret_1w", 0.02), ("ret_1m", 0.15), ("ret_1y", 0.45)):
            value, why = sanitize_return(field_name, raw)
            assert value == raw
            assert why == ""

    def test_boundary_is_inclusive(self) -> None:
        value, _ = sanitize_return("ret_1m", 0.60)
        assert value == 0.60, "恰好等于上限应当放行"

    def test_rejects_huge_three_year(self) -> None:
        value, _ = sanitize_return("ret_3y", 9.99)
        assert value is None

    def test_none_passes_through(self) -> None:
        assert sanitize_return("ret_1y", None) == (None, "")

    def test_unknown_field_is_not_gated(self) -> None:
        """没有配置上限的字段原样返回（避免误拦未来新增字段）。"""
        assert sanitize_return("ret_5y", 99.0) == (99.0, "")


class TestToDecimal:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            (221.78, 2.2178),
            (-5.85, -0.0585),
            ("12.5", 0.125),
            ("---", None),
            ("--", None),
            ("暂无数据", None),
            ("", None),
            (None, None),
            (0.0, 0.0),
        ],
    )
    def test_conversion(self, raw, expected) -> None:
        result = to_decimal(raw)
        if expected is None:
            assert result is None
        else:
            # -5.85/100 在浮点下是 -0.058499999999999996，
            # 所以必须用 approx 而不是 ==（否则测的是浮点表示而不是逻辑）。
            assert result == pytest.approx(expected)


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------


class TestClassify:
    """分类必须优先用权威的「基金类型」字段，名字只作兜底。

    回归背景：早先版本把类型与名字**拼起来**做子串匹配，结果
    「招商**商品**质成长混合A」被错分到商品、「工银7天**理财**债券B」
    被错分到货币。
    """

    @pytest.mark.parametrize(
        "ftype,name,expected",
        [
            ("混合型-灵活", "招商品质成长混合A", "权益主动"),
            ("债券型-混合一级", "工银7天理财债券B", "固收"),
            ("货币型", "华夏现金增利货币A", "货币"),
            ("指数型-股票", "泰康香港银行指数A", "权益指数"),
            ("指数型-股票", "南方标普红利低波50ETF联接A", "权益指数"),
            ("指数型-海外股票", "标普500ETF博时", "QDII"),
            ("债券型-长债", "华安中债7-10年国开债A", "固收"),
            ("商品型", "大成有色金属期货ETF联接A", "商品"),
        ],
    )
    def test_uses_fund_type_first(self, ftype: str, name: str, expected: str) -> None:
        assert classify(ftype, name) == expected

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("广发双债添利债券E", "固收"),
            ("易方达黄金ETF联接A", "商品"),
            ("华泰柏瑞沪深300ETF联接A", "权益指数"),
            ("景顺长城优质成长股票A", "权益主动"),
            ("天弘余额宝货币", "货币"),
        ],
    )
    def test_name_fallback_when_type_missing(self, name: str, expected: str) -> None:
        assert classify("", name) == expected

    def test_empty_input_is_other(self) -> None:
        assert classify("", "") == "其他"

    def test_all_results_are_known_categories(self) -> None:
        for ftype, name in (
            ("混合型-灵活", "X混合"),
            ("", "Y债券"),
            ("", "随便什么"),
        ):
            assert classify(ftype, name) in CATEGORIES

    def test_is_index_fund(self) -> None:
        assert is_index_fund("指数型-股票", "沪深300指数A")
        assert is_index_fund("", "创业板ETF联接")
        assert not is_index_fund("混合型-灵活", "某某成长混合")


class TestClassifyByAssetType:
    """个股与 ETF 必须走单独分支。

    回归背景（两处真实错分）：
      1. 个股名字里可能含品类词——「山东黄金」「中国有色」被错分到**商品**
         （实测重建前 stock/商品 有 2 只）。
      2. ETF 的类型字段常常只是泛泛的"指数型"，不含"商品"字样，
         于是黄金 ETF 被归到权益指数，**商品腿直接消失**（实测 3 只黄金 ETF）。
    """

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("山东黄金", "权益主动"),
            ("中国有色", "权益主动"),
            ("紫金矿业", "权益主动"),
            ("中金黄金", "权益主动"),
            ("洛阳钼业", "权益主动"),
        ],
    )
    def test_stocks_are_always_equity(self, name: str, expected: str) -> None:
        """个股一律权益，即使名字里有"黄金""有色"这类商品词。"""
        assert classify("", name, "stock") == expected

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("黄金ETF华安", "商品"),
            ("黄金ETF国泰", "商品"),
            ("黄金ETF易方达", "商品"),
            ("豆粕ETF", "商品"),
            ("十年国债ETF", "固收"),
            ("国债ETF国泰", "固收"),
            ("货币ETF易方达", "货币"),
            ("沪深300ETF华泰柏瑞", "权益指数"),
        ],
    )
    def test_etf_uses_name_because_type_is_generic(self, name: str, expected: str) -> None:
        """ETF 先看名字——它的类型字段说明不了商品/债券。"""
        assert classify("指数型-股票", name, "etf") == expected

    def test_etf_commodity_detected_even_with_equity_type(self) -> None:
        """这是商品腿能否可用的关键：类型是"指数型-股票"也要认出黄金。"""
        assert classify("指数型-股票", "黄金ETF华安", "etf") == "商品"

    def test_fund_still_uses_type_first(self) -> None:
        """基金保持原逻辑：类型字段权威。"""
        assert classify("混合型-灵活", "招商品质成长混合A", "fund") == "权益主动"
        assert classify("债券型-混合一级", "工银7天理财债券B", "fund") == "固收"

    def test_commodity_linked_fund_is_commodity(self) -> None:
        """场外商品联接基金（名字含黄金/有色）也应归商品。"""
        assert classify("", "易方达黄金ETF联接A", "fund") == "商品"
        assert classify("", "大成有色金属期货ETF联接A", "fund") == "商品"


# ---------------------------------------------------------------------------
# 反追涨评分（本模块最重要的行为）
# ---------------------------------------------------------------------------


class TestAntiChaseScoring:
    """评分必须让"涨得多"不是主要加分项。

    实测动机：按近1年收益排序，权益指数基金第一名全是半导体主题
    （华夏上证科创板半导体材料设备主题ETF联接A 近1年 +67.65%）。
    直接推荐它就是在用历史最高涨幅做建仓建议。
    """

    def _row(self, **kwargs) -> dict:
        base = {
            "code": "000001",
            "name": "测试基金",
            "is_index_fund": True,
            "ret_1m": 0.01,
            "ret_3m": 0.05,
            "ret_6m": 0.10,
            "ret_1y": 0.15,
            "ret_3y": 0.30,
        }
        base.update(kwargs)
        return base

    def test_overheated_fund_is_rejected_by_default(self) -> None:
        """F06-4：默认**直接剔除**并留痕，不再只扣几分仍可能入选。"""
        from app.analysis.screener import OVERHEAT_REJECT_SCORE

        normal = self._row(ret_1y=0.15)
        hot = self._row(ret_1y=0.90)

        normal_score, _, _ = score_candidate(normal, ScreenSettings())
        hot_score, hot_reasons, hot_risks = score_candidate(hot, ScreenSettings())

        assert normal_score > 0
        assert hot_score == OVERHEAT_REJECT_SCORE
        assert any("反追高剔除" in r for r in hot_reasons), "必须留下剔除原因"
        assert any("剔除" in r for r in hot_risks)

    def test_overheated_fund_penalize_mode_is_configurable(self) -> None:
        """`overheat_action="penalize"` 是可回退开关，退回旧的扣分行为。"""
        settings = ScreenSettings(overheat_action="penalize")
        at_60 = score_candidate(self._row(ret_1y=0.60), settings)[0]
        at_90 = score_candidate(self._row(ret_1y=0.90), settings)[0]
        assert at_90 < at_60, "涨幅越高扣得越多"

    def test_short_term_spike_is_penalized(self) -> None:
        calm = self._row(ret_1m=0.01)
        spike = self._row(ret_1m=0.40)
        settings = ScreenSettings()
        assert score_candidate(spike, settings)[0] < score_candidate(calm, settings)[0]

    def test_consistency_bonus(self) -> None:
        """多窗口一致为正应加分。"""
        consistent = self._row(ret_3m=0.05, ret_6m=0.10, ret_1y=0.15)
        mixed = self._row(ret_3m=-0.05, ret_6m=0.10, ret_1y=0.15)
        settings = ScreenSettings()
        score_ok, reasons, _ = score_candidate(consistent, settings)
        score_mixed, _, risks = score_candidate(mixed, settings)
        assert score_ok > score_mixed
        assert any("多窗口" in r for r in reasons)
        assert any("为负" in r for r in risks)

    def test_index_fund_bonus(self) -> None:
        index_fund = self._row(is_index_fund=True)
        active_fund = self._row(is_index_fund=False)
        settings = ScreenSettings()
        assert score_candidate(index_fund, settings)[0] > score_candidate(active_fund, settings)[0]

    def test_missing_windows_do_not_crash(self) -> None:
        row = {"code": "x", "name": "y", "is_index_fund": False}
        score, _, _ = score_candidate(row, ScreenSettings())
        assert isinstance(score, float)

    def test_long_term_loss_penalized(self) -> None:
        losing = self._row(ret_3y=-0.20)
        gaining = self._row(ret_3y=0.30)
        settings = ScreenSettings()
        score_lose, _, risks = score_candidate(losing, settings)
        assert score_lose < score_candidate(gaining, settings)[0]
        assert any("近3年" in r for r in risks)

    def test_negative_momentum_is_not_a_reason_to_buy(self) -> None:
        """负动量必须写进**风险**，不能写进"优点"。

        回归背景：早先无条件写"中期动量稳健（…年化约 X）"，
        于是商品候选的推荐理由里出现了
        「中期动量稳健（近3月与近6月均值年化约 -14.7%）」——
        负动能不能叫"稳健"，那是自相矛盾的推荐理由。
        """
        settings = ScreenSettings()
        negative = self._row(
            ret_1m=-0.04, ret_3m=-0.14, ret_6m=-0.15, ret_1y=-0.08
        )
        _, reasons, risks = score_candidate(negative, settings)
        assert not any("动量" in r for r in reasons), f"负动量不该出现在优点里：{reasons}"
        assert any("动量为负" in r for r in risks), f"负动量应写进风险：{risks}"

    def test_positive_momentum_is_still_a_reason(self) -> None:
        settings = ScreenSettings()
        positive = self._row(ret_3m=0.11, ret_6m=0.12, ret_1y=0.26)
        score, reasons, _ = score_candidate(positive, settings)
        assert any("中期动量为正" in r for r in reasons)
        assert score > 20

    def test_momentum_uses_per_window_annualization(self) -> None:
        """年化必须逐窗口算，不能拿"均值×2"糊过去。

        回归背景：原实现是 `(ret_3m + ret_6m)/2 * 2`：
          1. 3 个月的正确年化是 `(1+r)^4-1`，6 个月是 `(1+r)^2-1`，
             两者倍数不同，不能套同一个 ×2；
          2. 更严重的是把方向相反的两个窗口**平均掉**——
             实测 014737 近3月 −26.59%、近6月 +30.71%，
             平均后竟输出"中期动量稳健（年化约 +4.1%）"，
             一只近三月跌 26.6% 的基金被写成动量稳健。
             全市场有 185 只出现这种符号反转。
        """
        settings = ScreenSettings()
        divergent = self._row(ret_3m=-0.2659, ret_6m=0.3071, ret_1y=0.10)

        score, reasons, risks = score_candidate(divergent, settings)

        assert not any("动量为正" in r for r in reasons), (
            f"方向相反的窗口不该被平均成「稳健」：{reasons}"
        )
        assert any("动量为负" in r for r in risks), f"应判为负动量：{risks}"
        assert any("方向不一致" in r for r in risks), f"应提示方向打架：{risks}"
        # 保守取值：min(−71.0%, +70.9%) = −71.0% -> 动量加分为 0
        assert score < 15, f"负动量不该拿到动量加分，实得 {score}"


# ---------------------------------------------------------------------------
# 按类别的窗口要求
# ---------------------------------------------------------------------------


class TestCategoryWindows:
    def test_money_market_has_no_window_requirement(self) -> None:
        """货币基金没有区间收益数据，不能要求它。"""
        assert windows_for("货币", ("ret_1y",)) == ()
        assert not requires_positive("货币")

    def test_commodity_allows_negative(self) -> None:
        """黄金会有回调年份，不能要求所有窗口为正。"""
        assert "ret_1y" in windows_for("商品", ())
        assert not requires_positive("商品")

    def test_equity_requires_consistency(self) -> None:
        windows = windows_for("权益指数", ())
        assert set(windows) == {"ret_3m", "ret_6m", "ret_1y"}
        assert requires_positive("权益指数")

    def test_unknown_category_uses_default(self) -> None:
        assert windows_for("未知类别", ("ret_1y",)) == ("ret_1y",)

    def test_all_configured_categories_are_known(self) -> None:
        for category in CATEGORY_WINDOW_REQUIREMENTS:
            assert category in CATEGORIES


# ---------------------------------------------------------------------------
# 仓位预算：由市场温度决定，不由筛选器决定
# ---------------------------------------------------------------------------


class TestCategoryBudget:
    """这是本模块最重要的设计约束。

    如果让筛选器决定权重，结果必然是"全押当下最热的类别"——那就是追涨。
    """

    @pytest.fixture
    def builder(self, settings):
        return ActionPlanBuilder(settings, ActionSettings())

    def test_defensive_budget_has_large_bond_weight(self, builder) -> None:
        """防守档债券必须是最重的一类。

        注意：默认 max_category_weight=0.45 会把原始预算里的 0.55 压到 0.45
        （防止单类吃满）。所以这里断言的是"最重且不低于 45%"，而不是 55%。
        """
        budget = builder.category_budget("防守")
        assert budget.get("固收", 0) >= 0.45, "防守档债券必须是底仓"
        assert budget.get("固收", 0) == max(budget.values()), "债券应是最重的类别"
        assert budget.get("权益指数", 0) <= 0.25, "防守档权益要压住"

    def test_aggressive_budget_has_large_equity_weight(self, builder) -> None:
        budget = builder.category_budget("进攻")
        equity = budget.get("权益指数", 0) + budget.get("权益主动", 0)
        assert equity >= 0.6

    def test_balanced_budget_sits_between(self, builder) -> None:
        defensive = builder.category_budget("防守")
        balanced = builder.category_budget("均衡")
        aggressive = builder.category_budget("进攻")
        assert (
            defensive.get("固收", 0)
            > balanced.get("固收", 0)
            > aggressive.get("固收", 0)
        )

    def test_budget_never_exceeds_one(self, builder) -> None:
        for advice in ("进攻", "均衡", "防守"):
            total = sum(builder.category_budget(advice).values())
            assert total <= 1.0 + 1e-9, f"{advice} 档预算合计 {total} 超过 100%"

    def test_single_category_respects_cap(self, settings) -> None:
        builder = ActionPlanBuilder(settings, ActionSettings(max_category_weight=0.30))
        for advice in ("进攻", "均衡", "防守"):
            for category, weight in builder.category_budget(advice).items():
                assert weight <= 0.30 + 1e-9, f"{advice}/{category} 超过单类上限"

    def test_budget_derives_from_config(self, settings) -> None:
        """M-22：预算必须从 config 温度档位派生——改 config 就要能改预算。

        早先的矛盾：进攻档 config 说股票上限 80%，方案权益合计只有 70%；
        均衡档 position_advice 广告"基金 20-30%"，方案固收给到 35%。
        """
        # 进攻档：权益合计 == attack_stock_cap
        builder = ActionPlanBuilder(settings, ActionSettings())
        budget = builder.category_budget("进攻")
        equity = budget.get("权益指数", 0) + budget.get("权益主动", 0)
        assert equity == pytest.approx(settings.scoring.attack_stock_cap, abs=1e-6), (
            f"进攻档权益合计 {equity} 应等于 config 的 attack_stock_cap "
            f"{settings.scoring.attack_stock_cap}"
        )
        # 均衡档：固收落在 position_advice 广告的基金区间内
        balanced = builder.category_budget("均衡")
        fund_low, fund_high = settings.scoring.balance_fund_range
        assert fund_low - 1e-9 <= balanced.get("固收", 0) <= fund_high + 1e-9, (
            f"均衡档固收 {balanced.get('固收')} 超出广告区间 {fund_low}~{fund_high}"
        )
        # 改 config 必须能改预算（默认 cap 0.45 足够宽，不触发裁剪）
        from app.config import ScoringSettings

        settings.scoring = ScoringSettings(attack_stock_cap=0.60)
        builder2 = ActionPlanBuilder(settings, ActionSettings())
        budget2 = builder2.category_budget("进攻")
        equity2 = budget2.get("权益指数", 0) + budget2.get("权益主动", 0)
        assert equity2 == pytest.approx(0.60, abs=1e-6), "改 attack_stock_cap 后权益合计应跟着变"

    def test_category_cap_renormalizes_instead_of_silent_shrink(self, settings) -> None:
        """M-29：单类上限裁剪后必须重归一，合计不能静默缩水。"""
        builder = ActionPlanBuilder(settings, ActionSettings(max_category_weight=0.30))
        for advice in ("进攻", "均衡", "防守"):
            budget = builder.category_budget(advice)
            total = sum(budget.values())
            assert total == pytest.approx(1.0, abs=1e-6), (
                f"{advice} 档裁剪后合计 {total}——预算不能静默消失"
            )


# ---------------------------------------------------------------------------
# 建仓与定投
# ---------------------------------------------------------------------------


def make_candidate(code: str, name: str, score: float = 50.0, **kwargs) -> Candidate:
    return Candidate(
        code=code, name=name, asset_type="fund", category=kwargs.pop("category", "权益指数"),
        score=score, **kwargs
    )


class TestReturnPreservation:
    """重建标的池时**不能把已补好的区间收益覆盖成空**。

    回归背景（真实踩坑）：
        ETF 的区间收益靠 `etf_backfill` 单独补（基金排行接口不覆盖 ETF），
        而 ETF 快照本身**不带收益字段**。于是每重建一次标的池，
        13 只 ETF 的收益就被写 NULL 覆盖一次，商品腿跟着消失——
        而且没有任何报错，是**静默退化**。
    """

    @staticmethod
    def _reader(rows: list[dict]):
        """构造一个假的读库函数（替代 read_df）。

        用**依赖注入**而不是 monkeypatch 模块属性：
        早先 monkeypatch `app.data.universe.read_df` 时，单独跑这个文件
        能过，和 `test_config_cli.py` 一起跑就失败（count 变成 0）——
        症状是"打了桩却仍在读真库"，根因是模块身份/导入方式导致桩打在
        了另一个模块实例上。把读函数做成参数后，测试与导入方式无关。
        """

        class FakeFrame:
            empty = not rows

            def to_dict(self, _how):  # noqa: ANN201
                return list(rows)

        return lambda *a, **kw: FakeFrame()

    def test_preserve_fills_only_empty_slots(self) -> None:
        """本次没数据 -> 回填旧值；本次有数据 -> 用新值（新数据优先）。"""
        from app.data import universe as uni

        payload = [
            # 本次带全了收益 -> 不该被旧值覆盖
            {"code": "000001", "asset_type": "etf", "ret_1y": 0.99},
            # 本次是空的 -> 应当回填
            {"code": "518880", "asset_type": "etf", "ret_1y": None},
        ]
        reader = self._reader([
            {"code": "000001", "asset_type": "etf", "ret_1y": 0.11,
             "ret_1w": None, "ret_1m": None, "ret_3m": None,
             "ret_6m": None, "ret_3y": None, "ret_ytd": None},
            {"code": "518880", "asset_type": "etf", "ret_1y": -0.0778,
             "ret_1w": 0.01, "ret_1m": None, "ret_3m": None,
             "ret_6m": -0.16, "ret_3y": 0.90, "ret_ytd": None},
        ])

        count = uni._preserve_existing_returns(None, payload, read_frame=reader)
        # 逐层定位：这条曾经"单跑通过、全量失败"，把中间量都留在断言里
        assert count == 1, (
            f"count={count}；"
            f"_RETURN_FIELDS={uni._RETURN_FIELDS!r}；"
            f"need={[r['code'] for r in payload if any(r.get(f) is None for f in uni._RETURN_FIELDS)]}；"
            f"reader行数={len(reader('x').to_dict('records'))}；"
            f"reader首行={reader('x').to_dict('records')[0] if reader('x').to_dict('records') else None}；"
            f"payload={payload}"
        )
        assert payload[0]["ret_1y"] == 0.99, "本次有数据时必须用新值"
        assert payload[1]["ret_1y"] == pytest.approx(-0.0778), "空值应被回填"
        assert payload[1]["ret_6m"] == pytest.approx(-0.16)
        # 字段"不存在"与"值为 None"都算空，所以用 get 而不是下标
        assert payload[1].get("ret_1m") is None, "旧值也是空就保持空"

    def test_preserve_skips_nan(self) -> None:
        """pandas 把 NULL 读成 NaN，NaN 不能当有效值回填。"""
        from app.data import universe as uni

        payload = [{"code": "518880", "asset_type": "etf", "ret_1y": None}]
        reader = self._reader([
            {"code": "518880", "asset_type": "etf", "ret_1y": float("nan"),
             "ret_1w": None, "ret_1m": None, "ret_3m": None,
             "ret_6m": None, "ret_3y": None, "ret_ytd": None},
        ])
        assert uni._preserve_existing_returns(None, payload, read_frame=reader) == 0
        assert payload[0]["ret_1y"] is None, "NaN 不该被当成有效值回填"

    def test_preserve_handles_read_failure(self) -> None:
        """读库失败不能影响主流程（重建标的池比保留收益重要）。"""
        from app.data import universe as uni

        payload = [{"code": "518880", "asset_type": "etf", "ret_1y": None}]

        def boom(*a, **kw):  # noqa: ANN002, ANN003, ANN201
            raise RuntimeError("db down")

        assert uni._preserve_existing_returns(None, payload, read_frame=boom) == 0

    def test_preserve_noop_when_all_fields_present(self) -> None:
        """本次数据齐全时不该去查库（避免无谓的大查询）。"""
        from app.data import universe as uni

        full = {f: 0.1 for f in uni._RETURN_FIELDS}
        payload = [{"code": "000001", "asset_type": "etf", **full}]

        def should_not_be_called(*a, **kw):  # noqa: ANN002, ANN003, ANN201
            pytest.fail("数据齐全时不该查库")

        assert (
            uni._preserve_existing_returns(
                None, payload, read_frame=should_not_be_called
            )
            == 0
        )
        assert uni._preserve_existing_returns(None, payload) == 0


class TestScreenerCache:
    """/pick 之前一次请求会算 3 遍市场温度、跑 2 遍筛选。"""

    def test_same_key_hits_cache(self) -> None:
        from app.utils import cache

        cache.clear()
        calls: list[int] = []

        def factory() -> str:
            calls.append(1)
            return "value"

        assert cache.memo("k1", factory) == "value"
        assert cache.memo("k1", factory) == "value"
        assert len(calls) == 1, "第二次必须命中缓存，不能重算"

    def test_different_key_does_not_collide(self) -> None:
        from app.utils import cache

        cache.clear()
        assert cache.memo("a", lambda: 1) == 1
        assert cache.memo("b", lambda: 2) == 2

    def test_clear_empties_cache(self) -> None:
        from app.utils import cache

        cache.clear()
        cache.memo("k", lambda: 1)
        assert cache.clear("测试") >= 1
        assert cache.stats()["条目数"] == 0

    def test_expired_day_misses(self) -> None:
        """跨交易日必须失效，否则用户第二天还看到旧的市场温度。"""
        from datetime import date, timedelta

        from app.utils import cache

        cache.clear()
        calls: list[int] = []

        def factory() -> int:
            calls.append(1)
            return len(calls)

        yesterday = date.today() - timedelta(days=1)
        assert cache.memo("day", factory, day=yesterday) == 1
        assert cache.memo("day", factory) == 2, "换到今天就该重算"


class TestBuildEntries:
    @pytest.fixture
    def builder(self, settings):
        return ActionPlanBuilder(settings, ActionSettings(portfolio_size=120_000.0, dca_times=6))

    def test_generates_open_and_dca(self, builder) -> None:
        candidates = {"权益指数": [make_candidate("000001", "测试指数A")]}
        items = builder.build_entries(candidates, {"权益指数": 0.30})
        actions = {i.action for i in items}
        assert "open" in actions and "dca" in actions

    def test_open_amount_respects_concentration_cap(self, builder) -> None:
        """建仓金额受**单标的上限**约束，不是直接用类别预算。

        回归背景：这里最初期望 0.30×120000/6 = 6000，但
        `max_single_weight=0.25` 会把类别预算 0.30 压到 0.25
        （防止单一标的占比过高），因此首笔是 0.25×120000/6 = 5000。
        上限生效是**正确的**，错的是我的期望值。
        """
        candidates = {"权益指数": [make_candidate("000001", "测试指数A")]}
        items = builder.build_entries(candidates, {"权益指数": 0.30})
        open_item = next(i for i in items if i.action == "open")
        cap = builder.action.max_single_weight
        assert open_item.suggested_weight <= cap + 1e-9, "分配权重不得超过单标的上限"
        assert open_item.amount == pytest.approx(
            open_item.suggested_weight * 120_000.0 / 6, rel=0.01
        )

    def test_dca_amount_equals_first_installment(self, builder) -> None:
        candidates = {"权益指数": [make_candidate("000001", "测试指数A")]}
        items = builder.build_entries(candidates, {"权益指数": 0.30})
        open_item = next(i for i in items if i.action == "open")
        dca = next(i for i in items if i.action == "dca")
        assert dca.dca_times == 5, "首笔之外还有 5 期"
        assert dca.dca_amount == pytest.approx(open_item.amount), "每期金额应与首笔一致"

    def test_total_plan_covers_category_budget(self, builder) -> None:
        """首笔 + 定投各期应覆盖该类别的分配金额。"""
        candidates = {"权益指数": [make_candidate("000001", "测试指数A")]}
        items = builder.build_entries(candidates, {"权益指数": 0.30})
        open_item = next(i for i in items if i.action == "open")
        dca = next(i for i in items if i.action == "dca")
        total = open_item.amount + dca.dca_amount * dca.dca_times
        expected = open_item.suggested_weight * 120_000.0
        assert total == pytest.approx(expected, rel=0.02)

    def test_empty_category_becomes_watch(self, builder) -> None:
        items = builder.build_entries({}, {"商品": 0.10})
        assert len(items) == 1
        assert items[0].action == "watch"
        assert "暂不建仓" in items[0].reason

    def test_existing_holding_becomes_hold(self, builder) -> None:
        """持仓正好等于类内目标 -> 维持（不产生买卖）。"""
        candidates = {"权益指数": [make_candidate("000001", "测试指数A")]}
        items = builder.build_entries(
            candidates, {"权益指数": 0.20}, current_weights={"000001": 0.20}
        )
        assert all(i.action == "hold" for i in items)

    def test_holding_above_single_cap_triggers_reduce(self, builder) -> None:
        """M-28：持仓超过单标的上限/类内目标 -> 减仓，而不是"维持"。

        早先这里一律 hold：预算 30% 分给 1 只标的后被单标的上限削到 25%，
        用户持仓 30% 却被告知"维持"——超出的 5 个百分点永远不会降回来。
        """
        candidates = {"权益指数": [make_candidate("000001", "测试指数A")]}
        items = builder.build_entries(
            candidates, {"权益指数": 0.30}, current_weights={"000001": 0.30}
        )
        assert [i.action for i in items] == ["reduce"]
        assert items[0].suggested_weight == pytest.approx(0.25, abs=1e-9)
        assert "减仓" in items[0].reason

    def test_every_open_has_stop_loss_and_reason(self, builder) -> None:
        candidates = {"权益指数": [make_candidate("000001", "测试指数A")]}
        for item in builder.build_entries(candidates, {"权益指数": 0.30}):
            if item.action == "open":
                assert item.stop_loss is not None, "建仓方案必须有止损线"
                assert item.reason, "建仓方案必须说明理由"
                assert item.risk, "建仓方案必须给出风险提示"


# ---------------------------------------------------------------------------
# 止盈与止损
# ---------------------------------------------------------------------------


class _Position:
    """模拟 PositionView（只需用到几个字段）。"""

    def __init__(self, code, name, profit_pct, weight=0.1, market_value=10000.0, asset_type="fund"):
        self.code = code
        self.name = name
        self.profit_pct = profit_pct
        self.weight = weight
        self.market_value = market_value
        self.asset_type = asset_type


class TestBuildExits:
    @pytest.fixture
    def builder(self, settings):
        return ActionPlanBuilder(settings, ActionSettings())

    def test_profit_above_first_rung_triggers_take_profit(self, builder) -> None:
        positions = [_Position("000001", "测试基金", profit_pct=25.0)]
        items = builder.build_exits(positions)
        assert items[0].action == "take_profit"
        assert items[0].trigger_value == TAKE_PROFIT_LADDER[0][0]

    def test_profit_below_first_rung_is_hold(self, builder) -> None:
        positions = [_Position("000001", "测试基金", profit_pct=5.0)]
        items = builder.build_exits(positions)
        assert items[0].action == "hold"
        assert items[0].take_profit == TAKE_PROFIT_LADDER[0][0]

    def test_loss_becomes_watch(self, builder) -> None:
        positions = [_Position("000001", "测试基金", profit_pct=-10.0)]
        items = builder.build_exits(positions)
        assert items[0].action == "watch"

    def test_higher_profit_uses_higher_rung(self, builder) -> None:
        positions = [_Position("000001", "测试基金", profit_pct=40.0)]
        items = builder.build_exits(positions)
        assert items[0].trigger_value == TAKE_PROFIT_LADDER[1][0]

    def test_take_profit_amount_is_partial(self, builder) -> None:
        """分批止盈：不能建议全清。"""
        positions = [_Position("000001", "测试基金", profit_pct=25.0, market_value=10000.0)]
        items = builder.build_exits(positions)
        assert 0 < items[0].amount < 10000.0, "止盈必须是部分减仓"

    def test_disabled_take_profit_returns_empty(self, settings) -> None:
        builder = ActionPlanBuilder(settings, ActionSettings(with_take_profit=False))
        assert builder.build_exits([_Position("000001", "x", 50.0)]) == []


class TestStopLossNotes:
    """止损说明必须**类别专属**。

    回归背景：早先版本对所有类别都写"债券基金出现明显回撤通常意味着
    信用事件"，对权益基金是错的——权益回撤是常态而非信用事件。
    """

    def test_bond_note_mentions_credit_event(self) -> None:
        note = stop_loss_note("固收", -0.05)
        assert "信用事件" in note or "利率" in note

    def test_equity_note_does_not_mention_credit_event(self) -> None:
        note = stop_loss_note("权益指数", -0.15)
        assert "信用事件" not in note, "权益类不该提信用事件"
        assert "常态" in note or "止损" in note

    def test_qdii_note_mentions_fx_or_quota(self) -> None:
        note = stop_loss_note("QDII", -0.15)
        assert "汇率" in note or "额度" in note

    def test_all_categories_have_their_own_stop_loss(self) -> None:
        for category in ("固收", "货币", "权益指数", "权益主动", "商品", "QDII"):
            assert category in DEFAULT_STOP_LOSS
            assert DEFAULT_STOP_LOSS[category] < 0, "止损线必须是负数"

    def test_unknown_category_still_gets_a_note(self) -> None:
        note = stop_loss_note("未知", -0.10)
        assert "-10%" in note


# ---------------------------------------------------------------------------
# NaN 陷阱（本项目已踩过三次）
# ---------------------------------------------------------------------------


class TestFinite:
    """库里的 NULL 经 pandas 会变成 NaN，而 bool(nan) 为 True。

    所有 `if row["x"]:` 形式的判断在 NULL 上都会误判为"有值"，
    然后把 nan 打印给用户。这是本项目的惯犯 bug，必须用 finite()。
    """

    @pytest.mark.parametrize("value", [None, float("nan"), float("inf"), "", "abc"])
    def test_non_values_become_none(self, value) -> None:
        assert finite(value) is None

    @pytest.mark.parametrize("value,expected", [(1.5, 1.5), ("2.5", 2.5), (3, 3.0), (-1.0, -1.0)])
    def test_numbers_pass_through(self, value, expected) -> None:
        assert finite(value) == expected

    def test_nan_is_truthy_which_is_the_trap(self) -> None:
        """证明这个陷阱真实存在（不是多虑）。"""
        assert bool(float("nan")) is True
        assert float("nan") is not None
        assert has_value(float("nan")) is False, "has_value 必须看穿 NaN"

    def test_has_value(self) -> None:
        assert has_value(0) is True, "0 是有意义的数值"
        assert has_value(0.0) is True
        assert has_value("") is False
        assert has_value("x") is True

    def test_fmt_avoids_printing_nan(self) -> None:
        assert fmt(None, default="—") == "—"
        assert fmt(float("nan"), default="—") == "—"
        assert fmt(1234.5) == "1,234"
        assert fmt(0.15, "{:.1%}") == "15.0%"


class TestGuessCategoryForExistingHoldings:
    """M-17：已有持仓的类别判定必须走全库唯一分类器，债券 ETF 不能错配权益止损。

    回归背景：`_guess_category` 早先对 `asset_type in ("stock","etf")`
    一律返回"权益指数"——债券 ETF（应 -5%）拿到 -15% 权益止损，
    与"债券回撤通常意味着信用事件，不要扛"直接矛盾。
    """

    @pytest.mark.parametrize(
        ("name", "asset_type", "expected"),
        [
            ("国债ETF", "etf", "固收"),
            ("十年国债ETF", "etf", "固收"),
            ("黄金ETF", "etf", "商品"),
            ("沪深300ETF", "etf", "权益指数"),
            ("山东黄金", "stock", "权益主动"),  # 个股名带"黄金"也不是商品
            ("兴华安悦纯债C", "fund", "固收"),
            ("博时保证金货币ETFC", "fund", "货币"),
        ],
    )
    def test_category_matches_canonical_classifier(self, name, asset_type, expected) -> None:
        from app.analysis.action_plan import _guess_category

        assert _guess_category(name, asset_type) == expected

    def test_bond_etf_gets_bond_stop_loss(self, settings) -> None:
        """端到端：债券 ETF 持仓拿到的止损线必须是固收档（-5%），不是权益档（-15%）。"""
        from app.analysis.action_plan import DEFAULT_STOP_LOSS, ActionPlanBuilder, ActionSettings

        builder = ActionPlanBuilder(settings, ActionSettings())
        items = builder.build_exits([_Position("511010", "国债ETF", profit_pct=5.0, asset_type="etf")])
        assert items, "持仓 5% 浮盈应生成持有/止盈方案"
        assert items[0].stop_loss == DEFAULT_STOP_LOSS["固收"] == -0.05, (
            f"债券 ETF 止损线错配：实得 {items[0].stop_loss}"
        )


class TestRiskGate:
    """M-16 / M-25：风险闸门的窗口口径与货币类豁免。

    M-16：回撤闸门早先按**全历史**算——沪深300 完整覆盖 2015-2016 暴跌
    （约 -46%），于是"记录完整"的宽基 ETF 被 -35% 永久剔除，而 2016 年后
    成立的同标的 ETF 因为没见过暴跌反而通过：惩罚的是记录长度。
    M-25：`CATEGORY_WINDOW_REQUIREMENTS` 专门为货币类放行窗口要求，
    下一层风险闸门却用波动下限把它们全部筛掉，前面的用心被自己抵消。
    """

    @pytest.fixture
    def screener(self, settings):
        from app.analysis.screener import InstrumentScreener, ScreenSettings

        return InstrumentScreener(settings, ScreenSettings())

    @staticmethod
    def _cand(category: str = "权益指数", **kw):
        from app.analysis.screener import Candidate

        base = dict(code="510300", name="沪深300ETF", asset_type="etf", category=category)
        base.update(kw)
        return Candidate(**base)

    def test_money_fund_exempt_from_vol_floor(self, screener) -> None:
        """货币类不被波动下限剔除（M-25）。"""
        money = self._cand("货币", volatility=0.0002, max_drawdown=-0.0001)
        assert screener._passes_risk_gate(money) is True

    def test_non_money_still_floor_checked(self, screener) -> None:
        """非货币类仍受波动下限约束（豁免只给货币类）。"""
        equity = self._cand("权益指数", volatility=0.0002, max_drawdown=-0.05)
        assert screener._passes_risk_gate(equity) is False

    def test_high_drawdown_still_rejected(self, screener) -> None:
        """回撤超限仍然剔除（窗口化不等于放水）。"""
        bad = self._cand(volatility=0.20, max_drawdown=-0.46)
        assert screener._passes_risk_gate(bad) is False

    def test_drawdown_threshold_not_inverted(self, screener) -> None:
        """负数口径下阈值方向不能反：-30% 放行、-40% 剔除（上限 -35%）。"""
        ok = self._cand(volatility=0.20, max_drawdown=-0.30)
        bad = self._cand(volatility=0.20, max_drawdown=-0.40)
        assert screener._passes_risk_gate(ok) is True, ok.risks
        assert screener._passes_risk_gate(bad) is False

    def test_missing_metrics_fail_closed(self, screener) -> None:
        """L-10：指标缺失不能默认放行（没有证据 ≠ 低风险）。"""
        missing = self._cand()
        assert screener._passes_risk_gate(missing) is False
        assert any("指标缺失" in r for r in missing.risks)

    def test_missing_only_volatility_fail_closed(self, screener) -> None:
        partial = self._cand(max_drawdown=-0.10)
        assert screener._passes_risk_gate(partial) is False

    def test_recent_window_truncates_old_crash(self, screener) -> None:
        """近 5 年窗口裁剪掉 2015 年的暴跌，08 年之后的数据不再决定闸门。"""
        import numpy as np
        import pandas as pd

        # 2015 年一次 -60% 暴跌 + 近 5 年温和上涨
        idx_old = pd.bdate_range("2015-01-05", periods=200)
        crash = pd.Series(np.linspace(4.0, 1.6, 200), index=idx_old)
        idx_new = pd.bdate_range("2021-06-01", periods=300)
        calm = pd.Series(4.0 + np.linspace(0, 0.4, 300), index=idx_new)
        series = pd.concat([crash, calm])

        window, note = screener._recent_window(series)
        assert len(window) < len(series), "窗口应裁掉 2015 年的暴跌段"
        assert window.index[0] >= pd.Timestamp("2021-05-01")
        assert "近 5 年窗口" in note and "M-16" in note
        # 全历史回撤 -60%，窗口内回撤很小 -> 闸门必须放行
        from app.analysis.fund import fund_metrics
        full = fund_metrics(series)["max_drawdown"]
        recent = fund_metrics(window)["max_drawdown"]
        assert abs(full) > 0.5, "全历史回撤应包含 2015 暴跌"
        assert abs(recent) < 0.1, "窗口内回撤应很小"

    def test_sparse_window_falls_back_to_all_history(self, screener) -> None:
        """窗口内数据太少（长期停牌/稀疏）时退回全部可得历史，并如实说明。"""
        import numpy as np
        import pandas as pd

        old_idx = pd.bdate_range("2010-01-04", periods=150)
        old = pd.Series(1.0 + np.linspace(0, 0.3, 150), index=old_idx)
        new_idx = pd.bdate_range("2025-01-02", periods=30)  # 窗口内仅 30 天
        new = pd.Series(1.3 + np.linspace(0, 0.02, 30), index=new_idx)
        series = pd.concat([old, new])

        window, note = screener._recent_window(series)
        assert len(window) == len(series), "窗口内样本太少时必须退回全部历史"
        assert "全部可得历史" in note


class TestRebalanceAndCandidateDisclosure:
    """M-28：方案层要能"卖"，且落选候选不能静默消失。"""

    @pytest.fixture
    def builder(self, settings):
        return ActionPlanBuilder(settings, ActionSettings())

    def test_dropped_candidates_are_explained(self, builder) -> None:
        """选 5 只、方案只用 2 只：未入选的必须点名说明去向。"""
        candidates = {
            "权益指数": [make_candidate(f"00000{i}", f"测试指数{i}") for i in range(1, 6)]
        }
        skips: list[str] = []
        builder.build_entries(
            candidates, {"权益指数": 0.45}, skipped_out=skips
        )
        assert skips, "落选候选必须留痕"
        joined = "；".join(skips)
        assert "未入选" in joined
        assert "000003" in joined or "000004" in joined or "000005" in joined

    def test_holding_in_zero_budget_category_gets_reduce(self, builder) -> None:
        """某类预算为 0（如进攻档不含货币）时，持仓必须给减仓建议。"""
        items = builder.build_entries(
            {},
            {"权益指数": 0.45, "权益主动": 0.35, "固收": 0.10, "商品": 0.10},
            current_weights={"511990": 0.12},
            held_details={
                "511990": {
                    "name": "华宝添益货币ETF",
                    "asset_type": "etf",
                    "category": "货币",
                }
            },
        )
        reduce_items = [i for i in items if i.action == "reduce" and i.code == "511990"]
        assert reduce_items, f"预算为 0 的类别持仓必须给减仓建议，实得 {[i.action for i in items]}"
        assert reduce_items[0].suggested_weight == 0.0
        assert "没有预算" in reduce_items[0].reason

    def test_holding_within_budget_not_forced_to_sell(self, builder) -> None:
        """有预算的类别里、只是不在候选池的持仓：不得强行换仓。"""
        items = builder.build_entries(
            {},
            {"固收": 0.25, "商品": 0.10, "货币": 0.15, "权益指数": 0.30},
            current_weights={"009267": 0.10},
            held_details={
                "009267": {"name": "广发双债添利债券E", "asset_type": "fund", "category": "固收"}
            },
        )
        assert not [i for i in items if i.code == "009267"], "有预算的持仓不该被强制减仓"


class TestCrossSectionalOverheat:
    """M-21：反追高必须按**同类横截面**判定，不能围着单只样本调绝对值。

    回归背景：0.60 的阈值是拿"某半导体 ETF +67.65%"这一个样本试出来的
    （比较 0.50/0.60 两档对它的惩罚力度），正是模块自述反对的
    "为了某个品种入选/出局去调参"。
    现在：绝对下限 + 同类前 15% 双条件——牛市普涨时相对最强不算追高，
    单独暴涨才重扣。
    """

    def _row(self, **kwargs) -> dict:
        base = {
            "code": "000001", "name": "测试基金", "is_index_fund": True,
            "ret_1m": 0.01, "ret_3m": 0.05, "ret_6m": 0.10, "ret_1y": 0.15, "ret_3y": 0.30,
        }
        base.update(kwargs)
        return base

    def test_alone_in_cold_pool_is_rejected(self) -> None:
        """同类普遍 20%、它 90% -> 横截面 top，默认剔除并留痕。"""
        from app.analysis.screener import OVERHEAT_REJECT_SCORE

        settings = ScreenSettings()
        pool = [0.15, 0.18, 0.20, 0.22, 0.25, 0.28, 0.20, 0.17]
        hot = self._row(ret_1y=0.90)
        score, reasons, _ = score_candidate(hot, settings, pool)
        base_score, _, _ = score_candidate(hot, settings)  # 无池 -> 绝对口径
        assert score == OVERHEAT_REJECT_SCORE
        assert base_score == OVERHEAT_REJECT_SCORE, "绝对口径同样过热"
        assert any("反追高剔除" in r for r in reasons)

    def test_bull_market_peer_not_penalized_heavily(self) -> None:
        """同类都在 60-80%（牛市）：相对最强的那只不该按追高重扣。"""
        settings = ScreenSettings()
        pool = [0.55, 0.58, 0.60, 0.62, 0.65, 0.68, 0.70, 0.72]
        fund = self._row(ret_1y=0.66)
        score_relative, reasons, _ = score_candidate(fund, settings, pool)
        score_absolute, _, _ = score_candidate(fund, settings)  # 旧口径：按 0.60 起扣
        # 0.66 在池内并非 top 15%（P85≈0.70）-> 不触发相对判定，惩罚更轻
        assert score_relative > score_absolute, "同类普涨时不该按绝对阈值重扣"
        assert any("横截面校准" in r for r in reasons)

    def test_small_pool_falls_back_to_absolute(self) -> None:
        """同类样本不足 8 只时分位无意义，退回绝对下限。"""
        settings = ScreenSettings()
        tiny_pool = [0.10, 0.20, 0.30]
        fund = self._row(ret_1y=0.90)
        with_pool = score_candidate(fund, settings, tiny_pool)[0]
        without = score_candidate(fund, settings)[0]
        assert with_pool == pytest.approx(without), "小样本不应启用分位口径"


# ---------------------------------------------------------------------------
# 回归：/pick 默认不传 asset_types 时 shortlist 不应抛 ArgumentError
# ---------------------------------------------------------------------------


class TestShortlistBindparamRegression:
    """2026-11-12 修复：选股选基页（/pick）100% 报「服务端处理失败」。

    根因：`shortlist` 在 SQL 文本里只在 ``asset_types`` 为真时才拼入
    ``asset_type IN :asset_types`` 子句，却**无条件**给 ``text()`` 注册了
    ``bindparam("asset_types", expanding=True)``。当 ``asset_types`` 为空
    （api_pick 默认就是 None），SQL 里没有 ``:asset_types`` 占位符，
    SQLAlchemy 抛 ``ArgumentError: This text() construct doesn't define a
    bound parameter named 'asset_types'``。修复后 bindparams 列表必须动态化。
    """

    @staticmethod
    def _make_universe_engine() -> Any:
        from sqlalchemy import (
            Boolean,
            Column,
            Float,
            Integer,
            MetaData,
            String,
            Table,
            create_engine,
        )

        meta = MetaData()
        universe = Table(
            "universe",
            meta,
            Column("code", String(32), primary_key=True),
            Column("name", String(128)),
            Column("asset_type", String(16)),
            Column("category", String(32)),
            Column("is_index_fund", Boolean),
            Column("source", String(32)),
            Column("nav", Float),
            Column("ret_1m", Float),
            Column("ret_3m", Float),
            Column("ret_6m", Float),
            Column("ret_1y", Float),
            Column("ret_3y", Float),
            Column("pos_5y", Float),
            Column("bars_5y", Integer),
        )
        engine = create_engine("sqlite://")
        meta.create_all(engine)
        with engine.begin() as conn:
            conn.execute(
                universe.insert(),
                [
                    dict(
                        code="600519",
                        name="贵州茅台",
                        asset_type="stock",
                        category="权益主动",
                        is_index_fund=False,
                        source="universe",
                        nav=None,
                        ret_1m=0.02,
                        ret_3m=0.05,
                        ret_6m=0.08,
                        ret_1y=0.15,
                        ret_3y=0.40,
                        pos_5y=0.30,
                        bars_5y=1200,
                    ),
                    dict(
                        code="110022",
                        name="易方达蓝筹",
                        asset_type="fund",
                        category="权益主动",
                        is_index_fund=False,
                        source="universe",
                        nav=2.5,
                        ret_1m=0.01,
                        ret_3m=0.04,
                        ret_6m=0.07,
                        ret_1y=0.12,
                        ret_3y=0.35,
                        pos_5y=0.25,
                        bars_5y=1000,
                    ),
                ],
            )
        return engine

    def test_shortlist_without_asset_types(self, settings, monkeypatch) -> None:
        """不传 asset_types（=None，即 /pick 默认路径）不得抛 ArgumentError。"""
        import app.analysis.screener as sc

        engine = self._make_universe_engine()
        monkeypatch.setattr(sc, "get_engine", lambda *a, **k: engine)

        screener = sc.InstrumentScreener(settings, sc.ScreenSettings())
        # asset_types 默认 None —— 正是触发 bug 的路径；只验证 SQL 形状。
        result = screener.shortlist(require_universe=False)
        assert isinstance(result, dict)

    def test_shortlist_with_asset_types(self, settings, monkeypatch) -> None:
        """传 asset_types 时也应正常（两种路径都不能回归）。"""
        import app.analysis.screener as sc

        engine = self._make_universe_engine()
        monkeypatch.setattr(sc, "get_engine", lambda *a, **k: engine)

        screener = sc.InstrumentScreener(settings, sc.ScreenSettings())
        result = screener.shortlist(asset_types=["stock"], require_universe=False)
        assert isinstance(result, dict)
        # 只筛股票：基金行不应进入任何类别候选
        codes = {c.code for items in result.values() for c in items}
        assert "110022" not in codes
