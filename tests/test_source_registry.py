"""回归测试：名录拉取的**降级链与缓存**。

背景（两个真实缺陷）
--------------------
1. **`SourceRegistry` 没有 `fetch_instruments`**：名录拉取在各处**直接指定某个源**，
   第一个源挂了就整体失败——与"多源自动降级"的核心设计不一致。
2. **没有缓存，导致 N 次全量查询**：给 80 只股票取名时，逐个调用
   `fetch_name` -> 每次都重新拉一遍全量名录（baostock 5000+ 条）。
   实测耗时 **20 分钟以上**，而拉一次只要约 1 秒——
   因为瓶颈根本不是网络，是重复拉取。

外部影响：库里的股票只有 2 只时，市场温度的量能因子（权重 20%）与
情绪因子（权重 15%）合计 **35% 的权重空缺**；扩池是唯一的补救路径，
而扩池的第一步就是"能可靠且快速地拿到名录"。
"""

from __future__ import annotations

from datetime import date

import pytest

from app.data.sources.base import InstrumentInfo, SourceRegistry


class FakeSource:
    """可控的假数据源：记录被调用了几次。"""

    def __init__(self, name: str, items: list[InstrumentInfo] | None = None, *, boom: bool = False):
        self.name = name
        self._items = items or []
        self._boom = boom
        self.calls = 0

    def supports(self, asset_type: str) -> bool:
        return True

    def is_available(self) -> tuple[bool, str]:
        return True, ""

    def fetch_instruments(self, asset_type: str = "stock") -> list[InstrumentInfo]:
        self.calls += 1
        if self._boom:
            raise RuntimeError(f"{self.name} 挂了")
        return list(self._items)

    def fetch_name(self, code: str, *, asset_type: str = "stock") -> str:
        for item in self.fetch_instruments(asset_type):
            if item.code == code:
                return item.name
        return ""


def _items(*pairs: tuple[str, str]) -> list[InstrumentInfo]:
    return [InstrumentInfo(code=c, name=n, asset_type="stock") for c, n in pairs]


class TestFetchInstruments:
    def test_returns_first_source_with_data(self) -> None:
        good = FakeSource("good", _items(("600000", "浦发银行")))
        registry = SourceRegistry([good])
        out = registry.fetch_instruments("stock")
        assert [i.code for i in out] == ["600000"]

    def test_falls_back_when_first_source_raises(self) -> None:
        """**这就是多源降级**：第一个源挂了要用第二个。"""
        broken = FakeSource("broken", boom=True)
        good = FakeSource("good", _items(("600519", "贵州茅台")))
        registry = SourceRegistry([broken, good])
        out = registry.fetch_instruments("stock")
        assert [i.code for i in out] == ["600519"]
        assert broken.calls == 1, "应该尝试过第一个源"
        assert good.calls == 1

    def test_falls_back_when_source_returns_empty(self) -> None:
        empty = FakeSource("empty", [])
        good = FakeSource("good", _items(("000001", "平安银行")))
        registry = SourceRegistry([empty, good])
        assert [i.code for i in registry.fetch_instruments("stock")] == ["000001"]

    def test_all_sources_failing_returns_empty_not_raise(self) -> None:
        """全部失败返回空列表——由调用方决定怎么提示，不要抛异常。"""
        registry = SourceRegistry([FakeSource("a", boom=True), FakeSource("b", boom=True)])
        assert registry.fetch_instruments("stock") == []


class TestNameMapCaching:
    """`name_map` 必须**只拉一次**——这是 20 分钟 → 1 分钟的关键。"""

    def test_fetches_once_for_many_lookups(self) -> None:
        src = FakeSource(
            "s",
            _items(("600000", "浦发银行"), ("600004", "白云机场"), ("600006", "东风股份")),
        )
        registry = SourceRegistry([src])

        names = registry.name_map("stock")
        assert len(names) == 3
        assert src.calls == 1, "第一次调用应拉取名录"

        # 反复调用命中缓存
        for _ in range(50):
            registry.name_map("stock")
        assert src.calls == 1, f"缓存失效了：被调用了 {src.calls} 次"

    def test_lookup_by_code(self) -> None:
        src = FakeSource("s", _items(("600000", "浦发银行")))
        registry = SourceRegistry([src])
        assert registry.name_map("stock").get("600000") == "浦发银行"
        assert registry.name_map("stock").get("999999") is None

    def test_cache_is_per_asset_type(self) -> None:
        """不同资产类型要分别拉取（股票名录不能用来查基金名）。"""
        src = FakeSource("s", _items(("600000", "浦发银行")))
        registry = SourceRegistry([src])
        registry.name_map("stock")
        registry.name_map("fund")
        assert src.calls == 2, "两种资产类型各拉一次"

    def test_simulated_bulk_registration_is_cheap(self) -> None:
        """模拟真实场景：94 个标的取名，名录只应拉 3 次（stock/etf/fund）。"""
        src = FakeSource("s", _items(("600000", "浦发银行")))
        registry = SourceRegistry([src])
        codes = [f"6000{i:02d}" for i in range(94)]
        for _asset in ("stock", "etf", "fund"):
            names = registry.name_map(_asset)
            for code in codes:
                names.get(code)
        assert src.calls == 3, f"应只拉 3 次，实际 {src.calls} 次"


class TestInstrumentInfoShape:
    def test_minimal_fields(self) -> None:
        item = InstrumentInfo(code="600000", name="浦发银行", asset_type="stock")
        assert item.code == "600000"
        assert item.asset_type == "stock"

    def test_name_map_keys_are_codes(self) -> None:
        src = FakeSource("s", _items(("600000", "浦发银行")))
        registry = SourceRegistry([src])
        assert set(registry.name_map("stock")) == {"600000"}
        _ = date.today  # 保持导入整洁
        _ = pytest
