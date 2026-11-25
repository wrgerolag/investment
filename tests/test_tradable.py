"""北交所排除标记与过滤测试。"""

from __future__ import annotations

import pandas as pd

from app.data.tradable import filter_tradable_frame, is_b_share, is_bse_stock, is_out_of_scope_stock


def test_prefix_rule_only_applies_to_stocks():
    # 88 前缀里有场外基金，不能一刀切
    assert is_bse_stock("880001", "fund") is False
    assert is_bse_stock("880001", "stock") is True
    assert is_bse_stock("920003", "stock") is True
    assert is_bse_stock("430047", "stock") is True
    assert is_bse_stock("830799", "stock") is True
    assert is_bse_stock("870204", "stock") is True
    assert is_bse_stock("000001", "stock") is False
    assert is_bse_stock("600519", "stock") is False
    assert is_bse_stock("159915", "etf") is False
    # B 股：深市 200xxx、沪市 900xxx；900 不是沪市 A 股代码段
    assert is_b_share("200016", "stock") is True
    assert is_b_share("900951", "stock") is True
    assert is_b_share("600519", "stock") is False
    assert is_b_share("510300", "etf") is False
    assert is_out_of_scope_stock("920001", "stock") is True
    assert is_out_of_scope_stock("900951", "stock") is True
    assert is_out_of_scope_stock("000001", "stock") is False


def test_filter_tradable_frame_keeps_untouched_when_column_missing():
    frame = pd.DataFrame({"code": ["000001", "920003"]})
    assert len(filter_tradable_frame(frame)) == 2


def test_filter_tradable_frame_drops_false():
    frame = pd.DataFrame(
        {"code": ["000001", "920003", "600519"], "tradable": [True, False, None]}
    )
    kept = filter_tradable_frame(frame)
    assert kept["code"].tolist() == ["000001", "600519"]
