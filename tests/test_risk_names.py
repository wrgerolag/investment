"""风险名单口径回归：ST / 退市整理判定必须「按形态」而不是「按子串」。

为什么值得单独测
---------------
选股层原先用 `str.contains("ST|退")`，两个方向都会错：

* **假剔除**：`BEST`、`EAST`、`STONE` 这类名字里有拉丁 st 的正常股被当成 ST，
  名单里混入正常标的，且随新股上市缓慢增加——不报错，只是悄悄少了一批候选。
* **假保留**：只判"名字里有没有 ST" 无法区分主板 ST（±5%）与创业板 ST（±20%），
  也无法识别退市整理期（15 个交易日后摘牌，买入即无退出通道）。

所以这里锁死：前缀判定、精确形态判定、两条口径可独立开关。
"""

from __future__ import annotations

import pandas as pd
import pytest

from app.data import risk_names as rn


@pytest.mark.parametrize(
    "name",
    ["ST泰禾", "st泰禾", "*ST新纺", "S*ST天化", "SST华新", " ST 泰禾 "],
)
def test_st_prefixes_are_detected(name: str):
    assert rn.is_st_name(name) is True


@pytest.mark.parametrize("name", ["BEST", "EAST", "STONE", "上海机场", "510300", "", None])
def test_latin_st_inside_name_is_not_st(name):
    """子串匹配会误杀这些，前缀匹配必须放过。"""
    assert rn.is_st_name(name) is False


@pytest.mark.parametrize("name", ["退市海润", "海润退", "退市锐电"])
def test_delisting_shapes_are_detected(name: str):
    assert rn.is_delisting_name(name) is True


@pytest.mark.parametrize("name", ["紫金矿业", "ST泰禾", "510300", "", None])
def test_normal_names_are_not_delisting(name):
    assert rn.is_delisting_name(name) is False


def test_labels_can_hit_both_rules():
    """同时命中两条的极端名字（历史上出现过 `*ST海润退`）。"""
    assert rn.risk_labels("*ST海润退") == (rn.LABEL_ST, rn.LABEL_DELISTING)
    assert rn.risk_labels("上海机场") == ()
    assert rn.is_risk_name("上海机场") is False


def test_exclude_reason_translates_labels():
    assert rn.exclude_reason((rn.LABEL_ST,)) == rn.EXCLUDE_REASON_ST
    assert rn.exclude_reason((rn.LABEL_DELISTING,)) == rn.EXCLUDE_REASON_DELISTING
    both = rn.exclude_reason((rn.LABEL_ST, rn.LABEL_DELISTING))
    assert rn.EXCLUDE_REASON_ST in both and rn.EXCLUDE_REASON_DELISTING in both
    assert rn.exclude_reason(()) == ""


def test_mask_matches_prefix_rules_and_keeps_index():
    names = pd.Series(["600000", "BEST", "ST圣莱", "海润退", "510300"], index=list("abcde"))
    mask = rn.risk_name_mask(names)
    assert mask.tolist() == [False, False, True, True, False]
    assert mask.index.tolist() == list("abcde")


def test_mask_switches_are_independent():
    names = pd.Series(["ST圣莱", "海润退", "600000"])
    assert rn.risk_name_mask(names, drop_st=False, drop_delisting=True).tolist() == [
        False,
        True,
        False,
    ]
    assert rn.risk_name_mask(names, drop_st=True, drop_delisting=False).tolist() == [
        True,
        False,
        False,
    ]


def test_filter_risk_frame_drops_only_risky_names():
    frame = pd.DataFrame(
        {"code": ["600000", "000001", "000002"], "name": ["浦发银行", "ST圣莱", "BEST"]}
    )
    kept = rn.filter_risk_frame(frame)
    assert kept["code"].tolist() == ["600000", "000002"]
    # 原表不动（避免调用方以为过滤是原地发生的）
    assert len(frame) == 3


def test_filter_risk_frame_without_name_column_is_passthrough():
    """宁可原样返回，也不静默丢掉整个 DataFrame。"""
    frame = pd.DataFrame({"code": ["600000"]})
    assert rn.filter_risk_frame(frame) is frame


def test_empty_mask_returns_frame_untouched():
    frame = pd.DataFrame({"code": ["600000"], "name": ["浦发银行"]})
    assert rn.filter_risk_frame(frame) is frame
