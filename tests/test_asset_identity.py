"""app/data/asset.py 的单元测试：身份解析不依赖数据库（用 candidates 注入）。"""
from __future__ import annotations

import pytest

from app.data.asset import (
    AssetKey,
    UnknownAsset,
    clear_cache,
    is_ambiguous,
    resolve_asset,
    resolve_asset_or_none,
)


def test_asset_key_parse_and_str():
    assert AssetKey.parse("stock:000001") == AssetKey("stock", "000001")
    assert AssetKey.parse("ETF:510300") == AssetKey("etf", "510300")
    assert AssetKey.parse("600866.SH") == AssetKey("stock", "600866")
    assert str(AssetKey("index", "000905")) == "index:000905"


def test_asset_key_rejects_unknown_type():
    with pytest.raises(ValueError):
        AssetKey("bond", "019547")


def test_single_candidate_resolves():
    key = resolve_asset("510300", candidates=[AssetKey("etf", "510300")])
    assert key == AssetKey("etf", "510300")


def test_ambiguous_picks_priority_stock_first():
    # 000001 = 平安银行 + 上证指数（场外基金身份已随 ETF-only 停用，不再参与候选）
    candidates = [AssetKey("index", "000001"), AssetKey("stock", "000001")]
    assert resolve_asset("000001", candidates=candidates) == AssetKey("stock", "000001")
    assert is_ambiguous("000001", candidates=candidates) is True


def test_explicit_type_wins_over_priority():
    candidates = [AssetKey("stock", "000905"), AssetKey("index", "000905")]
    assert resolve_asset("000905", asset_type="index", candidates=candidates) == AssetKey(
        "index", "000905"
    )


def test_explicit_type_not_registered_raises():
    # 合法但未登记的资产类型 -> UnknownAsset（fund 已不是合法类型，见下条）
    with pytest.raises(UnknownAsset):
        resolve_asset("000905", asset_type="etf", candidates=[AssetKey("index", "000905")])


def test_explicit_type_not_registered_allowed_when_unknown_ok():
    key = resolve_asset(
        "000905", asset_type="etf", candidates=[AssetKey("index", "000905")], allow_unknown=True
    )
    assert key == AssetKey("etf", "000905")


def test_fund_asset_type_is_rejected_as_unknown_type():
    """ETF-only 后 fund 不再是合法资产类型（ASSET_TYPES 只有 stock/etf/index）。

    旧行为把 fund 当成合法类型、仅在候选缺失时降级为 UnknownAsset；现在构造
    AssetKey 就会 ValueError，resolve_asset 也在查候选之前拒绝，allow_unknown
    不会放行——场外基金身份彻底退出身份体系。
    """
    with pytest.raises(ValueError):
        AssetKey("fund", "000001")
    with pytest.raises(ValueError):
        resolve_asset(
            "000905",
            asset_type="fund",
            candidates=[AssetKey("index", "000905")],
            allow_unknown=True,
        )


def test_unknown_code_raises_or_falls_back():
    with pytest.raises(UnknownAsset):
        resolve_asset("999999", candidates=[])
    assert resolve_asset("999999", candidates=[], allow_unknown=True) == AssetKey("stock", "999999")


def test_resolve_or_none_swallows_lookup_errors():
    assert resolve_asset_or_none("999999", candidates=[]) is None


def test_priority_is_configurable():
    candidates = [AssetKey("stock", "000905"), AssetKey("index", "000905")]
    key = resolve_asset("000905", candidates=candidates, priority=("index", "stock"))
    assert key == AssetKey("index", "000905")


def test_bad_asset_type_argument_rejected():
    with pytest.raises(ValueError):
        resolve_asset("000001", asset_type="bond", candidates=[AssetKey("stock", "000001")])


def test_cache_clear_is_idempotent():
    clear_cache()
    assert clear_cache() == 0
    assert clear_cache("000001") == 0
