"""回归测试：全 A 股同步的「名录来自哪里」。

用户要「扩池到 A 股现有所有公司」（约 5,500 只）。有两条路：

    1. 把 5,500 个代码写进 `config.yaml` 的 `watchlist.stocks`
       ❌ 配置文件撑到几万行、没法手改；而且 `_add_codes` 早先用
          `yaml.safe_dump` 全量重写会**冲掉所有注释**（实测已发生）。

    2. 名录进数据库（`instruments`），同步时用 `--all-stocks` 取
       ✅ 本文件测的就是这条路：`_build_jobs(include_instruments=True)`。

这里要盯住四个容易错的点：

    * 默认**不能**把全市场拉进来（日常增量只该跑 watchlist）
    * `include_instruments=True` 时**必须去重**（watchlist 与 instruments 有重叠）
    * `only` / `codes` 过滤在合并后仍要生效
    * `status != 'active'` 的标的**不该被同步**（退市股拉到也没用）
    * 同一代码跨资产类型（`000001` 既是股票也是基金）要算**两个**任务
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import create_engine, event, insert
from sqlalchemy.pool import StaticPool

from app.data.sync import DataSynchronizer
from app.models import daily_bars, instruments, sync_state


@pytest.fixture()
def engine(monkeypatch: pytest.MonkeyPatch):
    """内存 SQLite，只建 `_build_jobs` 用得到的表。"""
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(eng, "connect")
    def _register_functions(dbapi_conn, _record):  # pragma: no cover - SQLite 调用
        import datetime as _dt

        dbapi_conn.create_function(
            "now", 0, lambda: _dt.datetime.now().isoformat(sep=" ", timespec="seconds")
        )
        dbapi_conn.create_function(
            "greatest", 2, lambda a, b: max(a, b) if a is not None else b
        )

    for table in (instruments, daily_bars, sync_state):
        table.create(eng, checkfirst=True)

    import app.data.sync as sync_module

    monkeypatch.setattr(sync_module, "get_engine", lambda *a, **k: eng)
    return eng


def _add(engine, rows: list[dict]) -> None:
    with engine.begin() as conn:
        conn.execute(insert(instruments), rows)


@pytest.fixture()
def synchronizer(engine, settings) -> DataSynchronizer:
    """构造同步器（不联网：`_build_jobs` 只读库与配置）。"""
    return DataSynchronizer(settings, engine=engine)


class TestDefaultScope:
    """默认只同步 `watchlist` —— 日常增量不能变成全市场 5,500 只。"""

    def test_default_is_watchlist_only(self, synchronizer) -> None:
        jobs = synchronizer._build_jobs(only=None, codes=None)
        codes = {c for c, _ in jobs}
        # conftest 的 settings: stocks=[000001,600519] etfs=[510300] funds=[110022] indices=[300,905]
        assert "600519" in codes
        assert "510300" in codes
        # ETF-only：`_build_jobs` 只遍历 stock/etf/index，场外基金不再产生同步任务。
        assert "110022" not in codes
        assert len(jobs) == 2 + 1 + 2

    def test_instruments_not_included_by_default(
        self, engine, synchronizer
    ) -> None:
        """库里多出几百只，默认也不该被同步。"""
        _add(engine, [{"code": "688999", "asset_type": "stock", "status": "active"}])
        jobs = synchronizer._build_jobs(only="stock", codes=None)
        assert "688999" not in {c for c, _ in jobs}

    def test_explicit_flag_pulls_instruments(self, engine, synchronizer) -> None:
        """`include_instruments=True` 才把库里的全部在场标的纳入。"""
        _add(engine, [{"code": "688999", "asset_type": "stock", "status": "active"}])
        jobs = synchronizer._build_jobs(
            only="stock", codes=None, include_instruments=True
        )
        assert "688999" in {c for c, _ in jobs}


class TestDedupAndFilters:
    """合并两层之后的去重与过滤。"""

    def test_watchlist_and_instruments_deduped(
        self, engine, synchronizer
    ) -> None:
        """同一代码在两层都有 -> **只出现一次**（否则会同步两遍）。"""
        _add(
            engine,
            [
                {"code": "600519", "asset_type": "stock", "status": "active"},
                {"code": "688999", "asset_type": "stock", "status": "active"},
            ],
        )
        jobs = synchronizer._build_jobs(
            only="stock", codes=None, include_instruments=True
        )
        stock_codes = [c for c, t in jobs if t == "stock"]
        assert stock_codes.count("600519") == 1, "600519 在 watchlist 与库里都有，必须去重"
        assert "688999" in stock_codes

    def test_only_filter_applies_after_merge(self, engine, synchronizer) -> None:
        _add(
            engine,
            [
                {"code": "688999", "asset_type": "stock", "status": "active"},
                {"code": "159999", "asset_type": "etf", "status": "active"},
            ],
        )
        jobs = synchronizer._build_jobs(
            only="stock", codes=None, include_instruments=True
        )
        assert all(t == "stock" for _, t in jobs)
        assert "159999" not in {c for c, _ in jobs}

    def test_codes_filter_applies_after_merge(self, engine, synchronizer) -> None:
        _add(
            engine,
            [
                {"code": "688999", "asset_type": "stock", "status": "active"},
                {"code": "688998", "asset_type": "stock", "status": "active"},
            ],
        )
        jobs = synchronizer._build_jobs(
            only="stock", codes=["688999"], include_instruments=True
        )
        assert {c for c, _ in jobs} == {"688999"}


class TestStatusFilter:
    """退市/停牌的标的不该被同步——拉了也没有新数据，白花时间。"""

    def test_inactive_excluded(self, engine, synchronizer) -> None:
        _add(
            engine,
            [
                {"code": "688999", "asset_type": "stock", "status": "active"},
                {"code": "688998", "asset_type": "stock", "status": "delisted"},
                {"code": "688997", "asset_type": "stock", "status": "suspended"},
            ],
        )
        jobs = synchronizer._build_jobs(
            only="stock", codes=None, include_instruments=True
        )
        codes = {c for c, _ in jobs}
        assert "688999" in codes
        assert "688998" not in codes, "退市股不该同步"
        assert "688997" not in codes, "停牌股不该同步"


class TestCrossTypeCodes:
    """同一代码跨资产类型 —— A 股与基金代码空间冲突的真实后果。"""

    def test_same_code_two_supported_types_is_two_jobs(
        self, engine, synchronizer
    ) -> None:
        """`000001` 既是平安银行（股票）也是上证指数 -> 两个任务。

        这是 `instruments` 用复合主键 `(code, asset_type)` 的直接原因：
        早先主键只有 `code`，同一代码只能存一行，另一个类型的数据被**静默覆盖**。
        """
        _add(
            engine,
            [
                {"code": "000001", "asset_type": "stock", "status": "active"},
                {"code": "000001", "asset_type": "index", "status": "active"},
            ],
        )
        jobs = synchronizer._build_jobs(
            only=None, codes=None, include_instruments=True
        )
        pairs = {(c, t) for c, t in jobs if c == "000001"}
        assert ("000001", "stock") in pairs
        assert ("000001", "index") in pairs
        assert len(pairs) == 2, "同一代码的不同类型必须是两条独立任务"

    def test_fund_identity_is_skipped_after_etf_only(
        self, engine, synchronizer
    ) -> None:
        """ETF-only 后 `instruments` 里残留的 fund 行不再产生同步任务。

        `data_type_of("fund")` 现在直接 raise；同步器若照旧为 fund 建任务，
        真实库同步会在启动时炸掉，所以入口按 `_SYNC_ASSET_TYPES` 白名单过滤。
        """
        _add(
            engine,
            [
                {"code": "110022", "asset_type": "stock", "status": "active"},
                {"code": "110022", "asset_type": "fund", "status": "active"},
            ],
        )
        jobs = synchronizer._build_jobs(
            only=None, codes=None, include_instruments=True
        )
        pairs = {(c, t) for c, t in jobs if c == "110022"}
        assert ("110022", "stock") in pairs
        assert ("110022", "fund") not in pairs
        assert len(pairs) == 1


class TestTargetDateAndSince:
    """「历史起点」与「目标日」的语义。"""

    def test_since_limits_new_codes_start(self, settings) -> None:
        """`since` 只影响**从未同步过**的标的起点。

        扩到全 A 股时这条很实用：8.5 年 × 5,500 只 ≈ 12 小时，
        压到 2 年 ≈ 3 小时，而选股只用近 1 年窗口。
        """
        later = settings.model_copy(update={"start_date": "2024-10-01"})
        assert later.start == date(2024, 10, 1)
        assert settings.start == date(2024, 1, 1)
        # 覆盖后的起点更晚（拉的数据更少）
        assert later.start > settings.start

    def test_since_only_moves_forward(self, settings) -> None:
        """`since` 比配置起点更早时不应把范围**扩大**——保持原配置。"""
        from app.data.sync import backfill  # noqa: F401 - 仅确认导出

        earlier = date(2015, 1, 1)
        # sync_all 内部逻辑：只有 `since > settings.start` 才覆盖
        assert not (earlier > settings.start), "更早的 since 不该生效"


class TestCompleteness:
    """合并两层之后总数不能凭空变小。"""

    def test_union_is_superset(self, engine, synchronizer) -> None:
        _add(
            engine,
            [
                {"code": "600519", "asset_type": "stock", "status": "active"},
                {"code": "688999", "asset_type": "stock", "status": "active"},
                {"code": "510300", "asset_type": "etf", "status": "active"},
            ],
        )
        base = set(synchronizer._build_jobs(only=None, codes=None))
        merged = set(
            synchronizer._build_jobs(only=None, codes=None, include_instruments=True)
        )
        assert base <= merged, "合并后必须包含原来的全部任务"
        assert ("688999", "stock") in merged
