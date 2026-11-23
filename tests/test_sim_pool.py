"""候选池（app/sim/pool.py）：参数校验、排序过滤、无未来函数、场外基金槽位。

为什么这些断言必须存在
---------------------
池化模拟仓和手写 universe 的账户有一个本质区别：**它的可交易集合是算出来的**。
算错了不会有异常，只会让账户悄悄交易另一批标的——历史看起来正常，但不可复现。
这里锁住四条：

* 参数拼错必须报错（否则 `min_amout` 这类笔误会被静默忽略）；
* 选池只看 as_of **之前**的流动性（用未来数据组池 = 幸存者偏差）；
* 6 位代码股票/基金重码时，类型以日线为准（否则引擎会读错表）；
* 池子选不出来就报错，绝不退回"全部已装载行情"。
"""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from app.sim import pool


# ---------------------------------------------------------------------------
# 参数与序列化（纯内存）
# ---------------------------------------------------------------------------


class TestPoolSpec:
    def test_defaults(self) -> None:
        spec = pool.PoolSpec()
        assert spec.source == "stock"
        assert spec.size == 40
        assert spec.min_bars == 250
        assert spec.otc_slots == 0

    def test_unknown_field_rejected(self) -> None:
        # 配置里写了不存在的字段（拼写错误）时必须立刻报错
        with pytest.raises(pool.PoolError, match="未知字段"):
            pool.PoolSpec.from_dict({"source": "stock", "min_amout": 1e7})

    def test_bad_source_rejected(self) -> None:
        with pytest.raises(pool.PoolError, match="source"):
            pool.PoolSpec(source="crypto")

    def test_size_bounds(self) -> None:
        # size=0 表示全市场（只做可交易性过滤，不截断）
        assert pool.PoolSpec(size=0).size == 0
        assert pool.PoolSpec(size=20000).size == 20000
        with pytest.raises(pool.PoolError):
            pool.PoolSpec(size=-1)
        with pytest.raises(pool.PoolError):
            pool.PoolSpec(size=20001)

    def test_otc_slots_only_for_fund_pools(self) -> None:
        with pytest.raises(pool.PoolError, match="otc_slots"):
            pool.PoolSpec(source="stock", otc_slots=2)

    def test_roundtrip_dict(self) -> None:
        spec = pool.PoolSpec(
            source="fund",
            size=12,
            as_of="2026-10-16",
            per_category_cap=3,
            otc_slots=1,
        )
        restored = pool.PoolSpec.from_dict(spec.to_dict())
        assert restored.to_dict() == spec.to_dict()
        assert restored.as_of == date(2026, 10, 16)


class TestPoolResult:
    def _result(self) -> pool.PoolResult:
        spec = pool.PoolSpec(source="stock", size=2, as_of=date(2026, 10, 16))
        members = [
            pool.PoolMember(code="000001", name="平安银行", asset_type="stock", amount_avg=9e7),
            pool.PoolMember(code="510300", name="沪深300ETF", asset_type="etf", amount_avg=8e7),
        ]
        return pool.PoolResult(
            codes=[m.code for m in members],
            members=members,
            spec=spec,
            as_of=date(2026, 10, 16),
            stats={"final": 2},
        )

    def test_json_roundtrip_and_asset_types(self) -> None:
        result = self._result()
        restored = pool.PoolResult.from_json(result.to_json())
        assert restored is not None
        assert restored.codes == ["000001", "510300"]
        assert restored.asset_types() == {"000001": "stock", "510300": "etf"}
        assert restored.member("000001").name == "平安银行"

    def test_from_json_rejects_empty(self) -> None:
        assert pool.PoolResult.from_json(None) is None
        assert pool.PoolResult.from_json("") is None
        assert pool.PoolResult.from_json("not json") is None
        # 没有 codes 的快照视为无效（否则会把账户恢复成"不限制"）
        assert pool.PoolResult.from_json(json.dumps({"version": 1})) is None

    def test_category_cap(self) -> None:
        members = [
            pool.PoolMember(code=str(i), category="固收") for i in range(4)
        ] + [pool.PoolMember(code="x", category="QDII")]
        kept = pool._apply_category_cap(members, 2)
        assert [m.code for m in kept] == ["0", "1", "x"]

    def test_category_cap_zero_keeps_all(self) -> None:
        members = [pool.PoolMember(code=str(i), category="固收") for i in range(4)]
        assert len(pool._apply_category_cap(members, 0)) == 4


class TestAccountHelpers:
    def test_pool_from_account(self) -> None:
        account = SimpleNamespace(id="S", pool={"source": "stock", "size": 5})
        spec = pool.pool_from_account(account)
        assert spec is not None and spec.size == 5
        assert pool.pool_from_account(SimpleNamespace(id="A", pool=None)) is None
        assert pool.pool_from_account(SimpleNamespace(id="A")) is None

    def test_account_start(self) -> None:
        assert pool.account_start(SimpleNamespace(start_date="2026-10-16")) == date(2026, 10, 16)
        assert pool.account_start(SimpleNamespace(start_date=None)) is None

    def test_build_account_pool_freezes_on_start_date(self, monkeypatch) -> None:
        captured: dict = {}

        def fake_build(settings, spec, *, as_of=None):
            captured["as_of"] = as_of
            return pool.PoolResult(
                codes=["000001"],
                members=[pool.PoolMember(code="000001", asset_type="stock")],
                spec=spec,
                as_of=as_of,
            )

        monkeypatch.setattr(pool, "build_pool", fake_build)
        account = SimpleNamespace(
            id="S", pool={"source": "stock", "size": 5}, start_date="2026-10-16"
        )
        result = pool.build_account_pool(SimpleNamespace(), account)
        # 冻结日必须等于账户起点：每次重跑都得到同一份池子
        assert captured["as_of"] == date(2026, 10, 16)
        assert result is not None and result.codes == ["000001"]

    def test_build_account_pool_without_pool(self) -> None:
        assert pool.build_account_pool(SimpleNamespace(), SimpleNamespace(pool=None)) is None


# ---------------------------------------------------------------------------
# build_pool：用假 read_df 验证排序/过滤/类型/场外槽位/无未来函数
# ---------------------------------------------------------------------------


class FakeDB:
    """把 pool 模块的 read_df 换成按 SQL 分发的假数据源。"""

    def __init__(self) -> None:
        self.params: list[tuple[str, dict]] = []

    def install(self, monkeypatch, *, universe, liquidity, detail, otc=None, collisions=None) -> None:
        frames = {
            "universe": pd.DataFrame(universe),
            "liquidity": pd.DataFrame(liquidity),
            "detail": pd.DataFrame(detail),
            "otc": pd.DataFrame(otc or []),
            "collisions": pd.DataFrame({"code": list(collisions or [])}),
        }

        def fake_read_df(stmt, params=None, engine=None):
            sql = str(stmt)
            self.params.append((sql, dict(params or {})))
            if "trade_calendar" in sql:
                # 没有日历：_trading_day_before 返回 None，走自然日兜底
                return pd.DataFrame({"trade_date": []})
            if "asset_type = 'stock'" in sql and "DISTINCT code" in sql:
                # 场外基金与股票 6 位代码重码检测
                return frames["collisions"]
            if "FROM universe" in sql:
                return frames["universe"]
            if "FROM fund_nav" in sql:
                return frames["otc"]
            if "COUNT(*) AS bars" in sql:
                return frames["detail"]
            if "AVG(amount)" in sql:
                return frames["liquidity"]
            raise AssertionError(f"未预期的 SQL：{sql}")

        monkeypatch.setattr(pool, "read_df", fake_read_df)
        monkeypatch.setattr(pool, "get_engine", lambda settings, **kwargs: object())

    def params_of(self, needle: str) -> dict:
        for sql, params in self.params:
            if needle in sql:
                return params
        raise AssertionError(f"没有执行过含 {needle!r} 的查询")


AS_OF = date(2026, 10, 16)

UNIVERSE = [
    {"code": "000001", "name": "平安银行", "asset_type": "stock", "category": "银行", "status": "active"},
    {"code": "000002", "name": "万科A", "asset_type": "stock", "category": "房地产", "status": "active"},
    {"code": "600000", "name": "浦发银行", "asset_type": "stock", "category": "银行", "status": "active"},
    {"code": "300750", "name": "宁德时代", "asset_type": "stock", "category": "电池", "status": "active"},
    {"code": "999999", "name": "ST退市", "asset_type": "stock", "category": "其他", "status": "active"},
    # 生产 universe 会把 ETF 记成 fund —— 选池必须以日线类型为准
    {"code": "510300", "name": "沪深300ETF", "asset_type": "fund", "category": "权益指数", "status": "active"},
    # 场外基金只在 universe 里，没有日线
    {"code": "000411", "name": "华夏纯债债券A", "asset_type": "fund", "category": "固收", "status": "active"},
    {"code": "000960", "name": "华夏全球精选", "asset_type": "fund", "category": "QDII", "status": "active"},
]

LIQUIDITY = [
    # code, asset_type, amount_avg, bars, last_date
    {"code": "000001", "asset_type": "stock", "amount_avg": 9e7, "bars": 20, "last_date": AS_OF},
    {"code": "510300", "asset_type": "etf", "amount_avg": 8e7, "bars": 20, "last_date": AS_OF},
    {"code": "000001", "asset_type": "etf", "amount_avg": 6e7, "bars": 20, "last_date": AS_OF},
    {"code": "000002", "asset_type": "stock", "amount_avg": 5e7, "bars": 20, "last_date": AS_OF},
    {"code": "600000", "asset_type": "stock", "amount_avg": 3e7, "bars": 20, "last_date": AS_OF},
    {"code": "300750", "asset_type": "stock", "amount_avg": 2e7, "bars": 20, "last_date": AS_OF},
]

DETAIL = [
    {"code": "000001", "asset_type": "stock", "bars": 300, "first_date": date(2015, 1, 5), "last_date": AS_OF},
    {"code": "510300", "asset_type": "etf", "bars": 300, "first_date": date(2015, 1, 5), "last_date": AS_OF},
    {"code": "000002", "asset_type": "stock", "bars": 300, "first_date": date(2015, 1, 5), "last_date": AS_OF},
    {"code": "000001", "asset_type": "etf", "bars": 300, "first_date": date(2015, 1, 5), "last_date": AS_OF},
]

OTC = [
    {"code": "000411", "bars": 3000, "first_date": date(2014, 1, 2), "last_date": AS_OF},
    {"code": "000960", "bars": 2800, "first_date": date(2015, 1, 2), "last_date": AS_OF},
]


def _spec(**overrides) -> pool.PoolSpec:
    base = dict(
        source="mixed",
        size=10,
        as_of=AS_OF,
        min_bars=100,
        min_listing_days=0,
        min_amount=4e7,
        liquidity_window=5,
    )
    base.update(overrides)
    return pool.PoolSpec(**base)


class TestBuildPool:
    def test_ranks_by_liquidity_and_filters(self, monkeypatch) -> None:
        db = FakeDB()
        db.install(monkeypatch, universe=UNIVERSE, liquidity=LIQUIDITY, detail=DETAIL)
        result = pool.build_pool(SimpleNamespace(), _spec())
        # 9e7、8e7、5e7 入选；3e7/2e7 低于门槛；ST 名称被剔除
        assert [m.code for m in result.members] == ["000001", "510300", "000002"]
        assert "999999" not in result.codes
        assert result.stats["final"] == 3

    def test_asset_type_comes_from_bars_not_universe(self, monkeypatch) -> None:
        db = FakeDB()
        db.install(monkeypatch, universe=UNIVERSE, liquidity=LIQUIDITY, detail=DETAIL)
        result = pool.build_pool(SimpleNamespace(), _spec())
        # universe 说 510300 是 fund，但日线是 etf：引擎按 asset_type 选表
        assert result.asset_types()["510300"] == "etf"

    def test_code_collision_keeps_one_member(self, monkeypatch) -> None:
        db = FakeDB()
        db.install(monkeypatch, universe=UNIVERSE, liquidity=LIQUIDITY, detail=DETAIL)
        result = pool.build_pool(SimpleNamespace(), _spec())
        # 000001 同时有 stock（9e7）与 etf（6e7）序列，只留流动性更高的那条
        assert len(result.codes) == len(set(result.codes))
        assert result.asset_types()["000001"] == "stock"

    def test_no_lookahead_in_queries(self, monkeypatch) -> None:
        db = FakeDB()
        db.install(monkeypatch, universe=UNIVERSE, liquidity=LIQUIDITY, detail=DETAIL)
        pool.build_pool(SimpleNamespace(), _spec())
        liq = db.params_of("AVG(amount)")
        # 成交额窗口必须整段落在冻结日之前（含冻结日当天收盘）
        assert liq["as_of"] == AS_OF
        assert liq["window_start"] <= AS_OF
        detail = db.params_of("COUNT(*) AS bars")
        assert detail["as_of"] == AS_OF

    def test_otc_slots_only_for_fund_pools(self, monkeypatch) -> None:
        db = FakeDB()
        db.install(monkeypatch, universe=UNIVERSE, liquidity=LIQUIDITY, detail=DETAIL, otc=OTC)
        result = pool.build_pool(SimpleNamespace(), _spec(otc_slots=2))
        otc_codes = [m.code for m in result.members if m.source == "nav"]
        assert otc_codes == ["000411", "000960"]
        assert result.stats["otc"] == 2

    def test_per_category_cap(self, monkeypatch) -> None:
        db = FakeDB()
        db.install(monkeypatch, universe=UNIVERSE, liquidity=LIQUIDITY, detail=DETAIL)
        result = pool.build_pool(SimpleNamespace(), _spec(per_category_cap=1))
        # 银行只有一只（000001；600000 已因成交额出局）
        assert [m.code for m in result.members] == ["000001", "510300", "000002"]

    def test_size_zero_keeps_every_candidate(self, monkeypatch) -> None:
        db = FakeDB()
        db.install(monkeypatch, universe=UNIVERSE, liquidity=LIQUIDITY, detail=DETAIL)
        result = pool.build_pool(SimpleNamespace(), _spec(size=0))
        # 全市场口径：不按 size 截断，过了可交易性过滤的全部保留
        assert result.stats["size_cap"] == 0
        assert result.stats["probed"] == result.stats["after_amount_active"]
        assert len(result.members) == result.stats["after_bars_listing"]

    def test_otc_stock_code_collision_removed(self, monkeypatch) -> None:
        db = FakeDB()
        db.install(
            monkeypatch,
            universe=UNIVERSE,
            liquidity=LIQUIDITY,
            detail=DETAIL,
            otc=OTC,
            collisions=["000411"],
        )
        result = pool.build_pool(SimpleNamespace(), _spec(otc_slots=2))
        # 000411 同时是股票代码：引擎以 code 为键，不能同时装两份 → 剔除
        otc_codes = [m.code for m in result.members if m.source == "nav"]
        assert otc_codes == ["000960"]
        assert result.stats["otc_collisions"] == 1

    def test_active_filter_drops_stale(self, monkeypatch) -> None:
        stale = [dict(row) for row in LIQUIDITY]
        for row in stale:
            if row["code"] == "000002":
                row["last_date"] = date(2026, 1, 5)  # 早已停牌
        db = FakeDB()
        db.install(monkeypatch, universe=UNIVERSE, liquidity=stale, detail=DETAIL)
        result = pool.build_pool(SimpleNamespace(), _spec())
        assert "000002" not in result.codes

    def test_empty_pool_raises_instead_of_falling_back(self, monkeypatch) -> None:
        db = FakeDB()
        db.install(
            monkeypatch,
            universe=UNIVERSE,
            liquidity=[dict(row, amount_avg=1.0) for row in LIQUIDITY],
            detail=DETAIL,
        )
        with pytest.raises(pool.PoolError):
            pool.build_pool(SimpleNamespace(), _spec())
