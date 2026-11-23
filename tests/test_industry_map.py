"""行业分类 PIT 闸门回归：快照只能在 asof 及之后使用。

为什么这不是"顺手加的一个校验"
--------------------------
行业归属会变（重组、借壳、主业变更、分类改版），公开接口基本只给**当前**快照。
把今天的行业贴到 2020 年的股票上，等于让回测"提前知道"哪些股票后来被归进
强势行业——这是最隐蔽的前视偏差：不报错、结果更好看，而且几乎没人复查。

所以闸门是硬错误（`IndustryLookaheadError`），不是警告、不是降级：
静默降级正是前视偏差进入回测的通道。这里锁死：
    1. day < asof 抛错，day >= asof 放行；
    2. 序列化 round-trip 后 asof 与映射不丢；
    3. 文件不存在时 load 返回 None（调用方自己决定怎么降级）；
    4. 空行业名的脏数据在 build 时就被丢掉，不制造"有行业但值为空"的假象。
"""
from __future__ import annotations

import json
from datetime import date

import pytest

from app.data.industry import (
    DEFAULT_PATH,
    SCHEMA_VERSION,
    IndustryLookaheadError,
    IndustryMap,
    load_industry_map,
)

ASOF = date(2026, 11, 23)


def _map() -> IndustryMap:
    return IndustryMap.build(
        {"600000": "银行", "000001": "银行", "300750": "电池", "": "垃圾"},
        asof=ASOF,
        source="unit-test",
    )


def test_build_drops_blank_industry_names():
    mapping = _map()
    assert "" not in mapping.by_code
    assert len(mapping) == 3


def test_usable_on_boundary_dates():
    mapping = _map()
    assert mapping.usable_on(ASOF) is True
    assert mapping.usable_on(date(2026, 11, 24)) is True
    assert mapping.usable_on(date(2026, 11, 22)) is False


def test_assert_usable_raises_before_asof():
    mapping = _map()
    with pytest.raises(IndustryLookaheadError) as excinfo:
        mapping.assert_usable(date(2024, 6, 30))
    message = str(excinfo.value)
    assert "2026-11-23" in message and "2024-06-30" in message
    # 报错必须给出可执行的修复方向，否则调用方只会把校验删掉
    assert "历史" in message


def test_assert_usable_passes_on_or_after_asof():
    _map().assert_usable(ASOF)  # 不应抛错


def test_industries_and_mapping_are_deterministic():
    mapping = _map()
    assert mapping.industries == ("电池", "银行")
    assert mapping.mapping(["600000", "999999", "300750"]) == {
        "600000": "银行",
        "300750": "电池",
    }
    assert mapping.industry_of("999999") is None


def test_save_and_load_round_trip(tmp_path):
    path = tmp_path / "industry_map.json"
    mapping = _map()
    saved = mapping.save(path)

    assert saved == path
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["asof"] == ASOF.isoformat()
    assert payload["n_instruments"] == 3

    loaded = IndustryMap.load(path)
    assert loaded is not None
    assert loaded.asof == ASOF
    assert dict(loaded.by_code) == dict(mapping.by_code)

    # 加载后闸门依然生效（防止"读回来就忘了校验"）
    with pytest.raises(IndustryLookaheadError):
        loaded.assert_usable(date(2020, 1, 2))


def test_load_missing_file_returns_none(tmp_path):
    assert IndustryMap.load(tmp_path / "nope.json") is None
    assert load_industry_map(tmp_path / "nope.json") is None


def test_load_rejects_missing_asof(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"by_code": {"600000": "银行"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="asof"):
        IndustryMap.load(path)


def test_to_dict_note_explains_limitation():
    payload = _map().to_dict()
    assert "IndustryLookaheadError" in payload["note"]


def test_default_path_points_inside_data_dir():
    assert DEFAULT_PATH.parent.name == "data"
