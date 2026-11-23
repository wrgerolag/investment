"""选基审查修复的回归测试（不联网、不连真实库）。

对应 docs/pick-logic-review-2026-11-14.md 里分给 fund-fixer 的三块：
* A — fund.py：长期一致性样本惩罚、逐行 4433 标注、annotate_peer_4433；
* B — fund_rank.py：data_as_of（上游数据日）、缺列兼容、候选池与代码校验；
* C — etf_backfill.py：本地 daily_bars 批量回填 ETF 区间收益。

所有用例都通过 monkeypatch 把读库/写库/取数替换成内存实现，
既不连 PostgreSQL、也不发起任何网络请求。
"""

from __future__ import annotations

import contextlib
from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from app.analysis import fund as fund_mod
from app.config import AppSettings, DataSourceSettings, HithinkSettings, WatchlistSettings
from app.data import etf_backfill as eb
from app.data import fund_rank as fr
from app.schemas import FundScreeningRow

TODAY = date.today()


def _settings(api_key: str = "", **hithink_kwargs) -> AppSettings:
    """最小可用的配置对象（不连库，只读数据源设置）。"""
    return AppSettings(
        start_date="2024-01-01",
        watchlist=WatchlistSettings(stocks=[], etfs=["510300"], funds=["110022"], indices=[]),
        data_sources=DataSourceSettings(
            request_interval_seconds=0.0,
            max_retries=0,
            hithink=HithinkSettings(api_key=api_key, **hithink_kwargs),
        ),
    )


def _item(**overrides) -> dict:
    """一份典型的同花顺响应 item（百分数原值）。"""
    base = {
        "return_hyear": 12.34,
        "return_year": 19.66,
        "return_twoyear": 28.69,
        "return_tyear": 41.20,
        "rank_hyear": 80,
        "rank_year": 120,
        "rank_twoyear": 90,
        "rank_tyear": 60,
        "rank_total_hyear": 900,
        "rank_total_year": 860,
        "rank_total_twoyear": 780,
        "rank_total_tyear": 700,
    }
    base.update(overrides)
    return base


def _peer_rank(code: str, ranks=(1, 1, 1, 1), totals=(500, 480, 450, 400)) -> fr.FundPeerRank:
    windows = {}
    for name, rank, total in zip(fr.WINDOW_FIELDS, ranks, totals, strict=True):
        windows[name] = fr.WindowRank(window=name, ret=0.1, rank=rank, total=total, peer_avg=0.05)
    return fr.FundPeerRank(code=code, as_of=TODAY, thscode=f"{code}.OF", windows=windows)


# ---------------------------------------------------------------------------
# A. fund.py
# ---------------------------------------------------------------------------


class TestConsistencySamplePenalty:
    """§4.4 低 #32：1 个窗口满分不该赢过 3 个窗口的多数一致。"""

    def test_one_window_gets_at_most_one_third(self) -> None:
        one = FundScreeningRow(code="A", return_2y=0.2, return_3y=None, return_5y=None)
        _, detail = fund_mod.fund_quality_score(one)
        assert detail["可用长期窗口数"] == 1.0
        assert detail["长期窗口总数"] == 3.0
        assert detail["长期一致性"] == pytest.approx(20.0 / 3, abs=0.01)
        assert detail["样本不足惩罚"] == pytest.approx(2 / 3, abs=0.01)
        assert any("样本不足" in r for r in one.reasons)

    def test_three_positive_windows_get_full_score(self) -> None:
        three = FundScreeningRow(code="B", return_2y=0.2, return_3y=0.2, return_5y=0.2)
        _, detail = fund_mod.fund_quality_score(three)
        assert detail["长期一致性"] == pytest.approx(20.0, abs=0.01)
        assert not any("样本不足" in r for r in three.reasons)

    def test_small_sample_no_longer_beats_larger_mixed_sample(self) -> None:
        """修复前 1/1 正 = 20 分 > 3 窗口 2 正 1 负 = 13.3 分；修复后必须反过来。"""
        one = FundScreeningRow(code="A", return_2y=0.2, return_3y=None, return_5y=None)
        mixed = FundScreeningRow(code="B", return_2y=0.2, return_3y=-0.1, return_5y=0.2)
        s_one, _ = fund_mod.fund_quality_score(one)
        s_mixed, _ = fund_mod.fund_quality_score(mixed)
        assert s_mixed > s_one

    def test_no_windows_scores_zero_and_stays_explainable(self) -> None:
        none = FundScreeningRow(code="C", return_2y=None, return_3y=None, return_5y=None)
        score, detail = fund_mod.fund_quality_score(none)
        assert score >= 0
        assert detail["长期一致性"] == 0.0
        assert detail["可用长期窗口数"] == 0.0


class TestPeer4433PerRow:
    """A.2 / A.3：缺排名的行标 unknown，绝不整批伪装成池内近似。"""

    def test_missing_rank_is_unknown_not_pool(self) -> None:
        rows = [FundScreeningRow(code="110022", days=400), FundScreeningRow(code="161725", days=400)]
        fund_mod._apply_peer_4433(
            _settings(api_key="sk-ok"), rows, {"110022": _peer_rank("110022")}, pool_size=8
        )
        assert rows[0].rank_scope == "peer_market"
        assert rows[1].rank_scope == "unknown"
        assert rows[1].pass_4433 is False
        assert rows[1].rank_as_of is None
        assert "无可用同类排名，未做 4433 判定" in rows[1].reasons[0]
        assert not any("降级为池内" in r for r in rows[1].reasons)

    def test_short_history_is_unknown_not_peer_market(self) -> None:
        row = FundScreeningRow(code="110022", days=3)
        fund_mod._apply_peer_4433(
            _settings(api_key="sk-ok"), [row], {"110022": _peer_rank("110022")}, pool_size=8
        )
        assert row.rank_scope == "unknown"
        assert "未做 4433 判定" in row.reasons[0]

    def test_screen_funds_partial_cache_is_per_row(self, monkeypatch) -> None:
        rows = [FundScreeningRow(code=c, days=400) for c in ("110022", "161725")]
        monkeypatch.setattr(
            fund_mod, "fund_performance", lambda s, c: next(r for r in rows if r.code == c)
        )
        monkeypatch.setattr(
            fund_mod, "_load_peer_ranks_safe", lambda s, c, **k: {"110022": _peer_rank("110022")}
        )
        monkeypatch.setattr(fund_mod.fund_rank, "is_available", lambda s: True)
        out = fund_mod.screen_funds(
            _settings(api_key="sk-ok"), codes=["110022", "161725"], persist=False
        )
        assert out[0].rank_scope == "peer_market"
        assert out[1].rank_scope == "unknown"
        assert "无可用同类排名" in out[1].reasons[0]

    def test_screen_funds_stale_cache_never_returns_pool(self, monkeypatch) -> None:
        """缓存全过期时只得到 unknown + 更新指引，不静默退化成 pool 结论（H-4）。"""
        row = FundScreeningRow(code="110022", days=400)
        monkeypatch.setattr(fund_mod, "fund_performance", lambda s, c: row)
        monkeypatch.setattr(fund_mod, "_load_peer_ranks_safe", lambda s, c, **k: {})
        monkeypatch.setattr(fund_mod.fund_rank, "is_available", lambda s: True)
        out = fund_mod.screen_funds(_settings(api_key="sk-ok"), codes=["110022"], persist=False)
        assert out[0].rank_scope == "unknown"
        assert any("afc fund rank" in r for r in out[0].reasons)

    def test_screen_funds_no_key_keeps_pool_fallback(self, monkeypatch) -> None:
        """没密钥时保持「接入前」的池内近似行为，不破坏可选源的兼容契约。"""
        rows = [FundScreeningRow(code=c, days=400) for c in ("110022", "161725")]
        monkeypatch.setattr(
            fund_mod, "fund_performance", lambda s, c: next(r for r in rows if r.code == c)
        )
        monkeypatch.setattr(fund_mod, "load_nav_series", lambda *a, **k: pd.Series(dtype=float))
        monkeypatch.setattr(fund_mod.fund_rank, "is_available", lambda s: False)
        out = fund_mod.screen_funds(_settings(api_key=""), codes=["110022", "161725"], persist=False)
        assert all(r.rank_scope == "pool" for r in out)


class TestAnnotatePeer4433:
    """A.4：给选基链路接线的轻量标注。"""

    @staticmethod
    def _loader(fresh: dict, stale: dict):
        def loader(settings, codes, *, max_age_days=None):
            source = fresh if max_age_days is None else stale
            return {c: source[c] for c in codes if c in source}

        return loader

    def test_fresh_expired_unknown(self, monkeypatch) -> None:
        monkeypatch.setattr(
            fund_mod,
            "_load_peer_ranks_safe",
            self._loader({"110022": _peer_rank("110022")}, {"161725": _peer_rank("161725")}),
        )
        monkeypatch.setattr(fund_mod.fund_rank, "is_available", lambda s: True)
        out = fund_mod.annotate_peer_4433(
            _settings(api_key="sk-ok"), ["110022", "161725", "000001"]
        )
        assert out["110022"]["rank_scope"] == "peer_market"
        assert out["110022"]["pass_4433"] is True
        assert out["110022"]["rank_as_of"] == TODAY.isoformat()
        assert out["161725"]["rank_scope"] == "expired"
        assert out["161725"]["pass_4433"] is None
        assert "afc fund rank" in out["161725"]["note"]
        assert out["000001"]["rank_scope"] == "unknown"
        assert out["000001"]["pass_4433"] is None
        assert "未做 4433 判定" in out["000001"]["note"]

    def test_annotate_passes_per_window_detail(self, monkeypatch) -> None:
        """U2：peer_market 口径透传逐窗口明细；expired/unknown 给空列表（不伪装已判定）。"""
        monkeypatch.setattr(
            fund_mod,
            "_load_peer_ranks_safe",
            self._loader({"110022": _peer_rank("110022")}, {"161725": _peer_rank("161725")}),
        )
        monkeypatch.setattr(fund_mod.fund_rank, "is_available", lambda s: True)
        out = fund_mod.annotate_peer_4433(
            _settings(api_key="sk-ok"), ["110022", "161725", "000001"]
        )
        windows = out["110022"]["windows"]
        assert len(windows) == 4
        assert all(w["status"] == "pass" for w in windows)
        assert {w["label"] for w in windows} == {
            "近 1 年前 40%", "近 2 年前 33%", "近 3 年前 33%", "近 6 个月前 33%"
        }
        assert out["161725"]["windows"] == []
        assert out["000001"]["windows"] == []

    def test_expired_note_is_not_a_pool_conclusion(self, monkeypatch) -> None:
        monkeypatch.setattr(
            fund_mod, "_load_peer_ranks_safe", self._loader({}, {"110022": _peer_rank("110022")})
        )
        monkeypatch.setattr(fund_mod.fund_rank, "is_available", lambda s: True)
        out = fund_mod.annotate_peer_4433(_settings(api_key="sk-ok"), ["110022"])
        assert out["110022"]["rank_scope"] == "expired"
        assert "pool" not in out["110022"]["rank_scope"]

    def test_no_key_returns_empty(self, monkeypatch) -> None:
        monkeypatch.setattr(fund_mod.fund_rank, "is_available", lambda s: False)
        assert fund_mod.annotate_peer_4433(_settings(api_key=""), ["110022"]) == {}

    def test_no_table_returns_empty(self, monkeypatch) -> None:
        monkeypatch.setattr(fund_mod, "_load_peer_ranks_safe", lambda *a, **k: {})
        monkeypatch.setattr(fund_mod.fund_rank, "is_available", lambda s: True)
        assert fund_mod.annotate_peer_4433(_settings(api_key="sk-ok"), ["110022"]) == {}

    def test_empty_codes_returns_empty(self) -> None:
        assert fund_mod.annotate_peer_4433(_settings(api_key="sk-ok"), []) == {}


# ---------------------------------------------------------------------------
# B. fund_rank.py
# ---------------------------------------------------------------------------


class TestDataAsOf:
    """B.1：data_as_of 优先上游数据日、缺失回退 as_of、落库读回无损。"""

    def test_parse_item_prefers_upstream_rank_date(self) -> None:
        rank = fr.parse_item("110022", _item(end_date="2026-10-31"), thscode="110022.OF", as_of=TODAY)
        assert rank.data_as_of == date(2026, 10, 31)
        assert rank.as_of == TODAY

    def test_parse_item_falls_back_to_as_of(self) -> None:
        rank = fr.parse_item("110022", _item(), thscode="110022.OF", as_of=TODAY)
        assert rank.data_as_of == TODAY

    def test_parse_item_explicit_data_as_of_wins(self) -> None:
        rank = fr.parse_item(
            "110022", _item(end_date="2026-10-31"), thscode="110022.OF",
            as_of=TODAY, data_as_of=date(2026, 9, 30),
        )
        assert rank.data_as_of == date(2026, 9, 30)

    def test_to_row_from_row_roundtrip(self) -> None:
        rank = fr.parse_item("110022", _item(end_date="2026-10-31"), thscode="110022.OF", as_of=TODAY)
        row = rank.to_row()
        assert row["data_as_of"] == date(2026, 10, 31)
        back = fr.FundPeerRank.from_row(row)
        assert back.data_as_of == date(2026, 10, 31)
        assert back.as_of == TODAY

    def test_from_row_missing_column_is_none(self) -> None:
        row = fr.parse_item("110022", _item(), thscode="110022.OF", as_of=TODAY).to_row()
        row.pop("data_as_of")
        assert fr.FundPeerRank.from_row(row).data_as_of is None


class TestLoadPeerRanksFreshness:
    """B.2：按 data_as_of 判保鲜、缺列回退 as_of、超长保鲜期可读回过期行。"""

    @staticmethod
    def _patch(monkeypatch, frame: pd.DataFrame) -> None:
        monkeypatch.setattr(fr, "is_available", lambda s: True)
        monkeypatch.setattr(fr, "get_engine", lambda s: object())
        monkeypatch.setattr(fr, "read_df", lambda stmt, params=None, *, engine=None: frame)

    def test_data_as_of_overrides_fresh_as_of(self, monkeypatch) -> None:
        """抓取日很新但数据日已过期：必须按数据日过滤掉（M-12）。"""
        frame = pd.DataFrame(
            [{"code": "110022", "as_of": TODAY, "data_as_of": TODAY - timedelta(days=30)}]
        )
        self._patch(monkeypatch, frame)
        assert fr.load_peer_ranks(_settings(api_key="sk-ok"), ["110022"]) == {}

    def test_missing_column_falls_back_to_as_of(self, monkeypatch) -> None:
        frame = pd.DataFrame([{"code": "110022", "as_of": TODAY}])  # 无 data_as_of 列
        self._patch(monkeypatch, frame)
        out = fr.load_peer_ranks(_settings(api_key="sk-ok"), ["110022"])
        assert "110022" in out
        assert out["110022"].data_as_of is None

    def test_large_max_age_returns_stale_rows(self, monkeypatch) -> None:
        frame = pd.DataFrame(
            [{"code": "110022", "as_of": TODAY - timedelta(days=30),
              "data_as_of": TODAY - timedelta(days=30)}]
        )
        self._patch(monkeypatch, frame)
        settings = _settings(api_key="sk-ok")
        assert fr.load_peer_ranks(settings, ["110022"]) == {}
        assert "110022" in fr.load_peer_ranks(settings, ["110022"], max_age_days=3650)


class TestSavePeerRanks:
    """B.1：save 按实际列裁剪，兼容没有 data_as_of 的旧库 / SQLite 镜像。"""

    @staticmethod
    def _patch(monkeypatch, columns):
        captured = {}

        @contextlib.contextmanager
        def fake_transaction(*a, **k):
            yield object()

        monkeypatch.setattr(fr, "transaction", fake_transaction)
        monkeypatch.setattr(
            fr, "inspect",
            lambda conn: SimpleNamespace(get_columns=lambda name: [{"name": c} for c in columns]),
        )

        def fake_upsert(table, rows, conflict_cols=None, update_cols=None, *, conn=None, **kw):
            captured["rows"] = [dict(r) for r in rows]
            return len(rows)

        monkeypatch.setattr(fr, "upsert", fake_upsert)
        return captured

    def test_strips_data_as_of_when_column_missing(self, monkeypatch) -> None:
        captured = self._patch(monkeypatch, ["code", "as_of"])
        ranks = [fr.parse_item("110022", _item(), thscode="110022.OF", as_of=TODAY)]
        assert fr.save_peer_ranks(_settings(), ranks) == 1
        assert "data_as_of" not in captured["rows"][0]

    def test_keeps_data_as_of_when_column_exists(self, monkeypatch) -> None:
        captured = self._patch(monkeypatch, ["code", "as_of", "data_as_of"])
        ranks = [fr.parse_item("110022", _item(), thscode="110022.OF", as_of=TODAY)]
        assert fr.save_peer_ranks(_settings(), ranks) == 1
        assert captured["rows"][0]["data_as_of"] == TODAY


class TestRefreshFundRanks:
    """B.3：候选池 codes、上游代码一致性校验。"""

    def test_fetch_peer_rank_drops_mismatched_code(self, monkeypatch) -> None:
        """后缀回退命中别的基金时，取数层就要丢弃，不能一路带到落库。"""
        monkeypatch.setattr(fr, "GLOBAL_LIMITER", None)

        def fake_get(url, *, api_key, timeout):
            return {"code": 0, "message": "success", "data": {"item": [_item(thscode="999999.OF")]}}

        monkeypatch.setattr(fr, "_http_get_json", fake_get)
        assert fr.fetch_peer_rank(_settings(api_key="sk-ok"), "110022") is None

    def test_item_matches_code(self) -> None:
        assert fr._item_matches_code({"thscode": "110022.OF"}, "110022") is True
        assert fr._item_matches_code({"thscode": "999999.OF"}, "110022") is False
        assert fr._item_matches_code({}, "110022") is True  # 上游没给代码字段，放行

    def test_candidate_pool_is_used(self, monkeypatch) -> None:
        seen: list[str] = []
        monkeypatch.setattr(fr, "is_available", lambda s: True)
        monkeypatch.setattr(
            fr, "fetch_peer_rank", lambda s, code: seen.append(code) or _peer_rank(code)
        )
        monkeypatch.setattr(fr, "save_peer_ranks", lambda s, ranks: len(ranks))
        report = fr.refresh_fund_ranks(
            _settings(api_key="sk-ok"), candidate_pool=["008163", "009267"], persist=True
        )
        assert seen == ["008163", "009267"]  # 不是 watchlist.funds = ["110022"]
        assert report.ok == ["008163", "009267"]

    def test_mismatched_upstream_code_is_dropped(self, monkeypatch) -> None:
        monkeypatch.setattr(fr, "is_available", lambda s: True)
        monkeypatch.setattr(
            fr, "fetch_peer_rank",
            lambda s, code: fr.FundPeerRank(code="999999", as_of=TODAY, thscode="999999.OF"),
        )
        monkeypatch.setattr(fr, "save_peer_ranks", lambda s, ranks: len(ranks))
        report = fr.refresh_fund_ranks(
            _settings(api_key="sk-ok"), codes=["110022"], persist=False
        )
        assert report.ok == []
        assert "不一致" in report.failed["110022"]


# ---------------------------------------------------------------------------
# C. etf_backfill.py
# ---------------------------------------------------------------------------

_ETF_COLUMNS = [
    "code", "asset_type", "ret_1m", "ret_3m", "ret_6m", "ret_1y", "ret_3y", "returns_as_of",
]


def _bars_frame(codes: list[str]) -> pd.DataFrame:
    days = pd.bdate_range("2024-01-01", periods=400)
    rows = [
        {"code": code, "trade_date": day.date(), "close": 1.0 + i * 0.001, "adjust": "qfq"}
        for code in codes
        for i, day in enumerate(days)
    ]
    return pd.DataFrame(rows)


def _patch_backfill(monkeypatch, universe_frame: pd.DataFrame, bars: pd.DataFrame, columns):
    """把 etf_backfill 的全部 I/O 替换成内存实现，返回捕获到的 upsert 参数。"""
    captured: dict = {"read_sql": []}
    monkeypatch.setattr(eb, "get_engine", lambda s: object())

    def fake_read_df(stmt, params=None, *, engine=None, **kw):
        sql = str(stmt)
        captured["read_sql"].append(sql)
        if "daily_bars" in sql:
            wanted = {v for k, v in (params or {}).items() if k.startswith("c")}
            return bars[bars["code"].isin(wanted)].copy()
        return universe_frame

    monkeypatch.setattr(eb, "read_df", fake_read_df)
    monkeypatch.setattr(
        eb, "inspect",
        lambda conn: SimpleNamespace(get_columns=lambda name: [{"name": c} for c in columns]),
    )

    @contextlib.contextmanager
    def fake_transaction(engine=None, *, settings=None):
        yield object()

    monkeypatch.setattr(eb, "transaction", fake_transaction)

    def fake_upsert(table, rows, conflict_cols, update_cols=None, *, conn=None, **kw):
        captured["rows"] = [dict(r) for r in rows]
        captured["conflict_cols"] = list(conflict_cols)
        captured["update_cols"] = list(update_cols or [])
        return len(rows)

    monkeypatch.setattr(eb, "upsert", fake_upsert)
    return captured


class TestBackfillEtfReturns:
    """C：本地 daily_bars 批量回填，幂等 / 高性能 / 不联网 / 缺列兼容。"""

    @staticmethod
    def _universe() -> pd.DataFrame:
        return pd.DataFrame(
            [
                {"code": "510300", "asset_type": "etf", "ret_1y": None},
                {"code": "159915", "asset_type": "etf", "ret_1y": None},
                {"code": "518880", "asset_type": "etf", "ret_1y": 0.12},  # 已有，不覆盖
            ]
        )

    def test_only_missing_does_not_overwrite(self, monkeypatch) -> None:
        universe = self._universe()
        bars = _bars_frame(["510300", "159915", "518880"])
        captured = _patch_backfill(monkeypatch, universe, bars, _ETF_COLUMNS)
        result = eb.backfill_etf_returns(_settings(), only_missing=True)
        assert result == {"scanned": 2, "updated": 2, "failed": 0}
        assert {r["code"] for r in captured["rows"]} == {"510300", "159915"}
        assert captured["conflict_cols"] == ["code", "asset_type"]
        assert all(r["returns_as_of"] == bars["trade_date"].max() for r in captured["rows"])
        assert all("ret_1y" in r for r in captured["rows"])

    def test_only_missing_false_refreshes_existing(self, monkeypatch) -> None:
        captured = _patch_backfill(
            monkeypatch, self._universe(), _bars_frame(["510300", "159915", "518880"]), _ETF_COLUMNS
        )
        result = eb.backfill_etf_returns(_settings(), only_missing=False)
        assert result == {"scanned": 3, "updated": 3, "failed": 0}
        assert len(captured["rows"]) == 3

    def test_limit_caps_work(self, monkeypatch) -> None:
        captured = _patch_backfill(
            monkeypatch, self._universe(), _bars_frame(["510300", "159915", "518880"]), _ETF_COLUMNS
        )
        result = eb.backfill_etf_returns(_settings(), only_missing=False, limit=1)
        assert result == {"scanned": 1, "updated": 1, "failed": 0}
        assert len(captured["rows"]) == 1

    def test_single_bars_query(self, monkeypatch) -> None:
        """一次查询取全部日线，不逐只跑 SQL。"""
        captured = _patch_backfill(
            monkeypatch, self._universe(), _bars_frame(["510300", "159915", "518880"]), _ETF_COLUMNS
        )
        eb.backfill_etf_returns(_settings(), only_missing=False)
        bars_queries = [s for s in captured["read_sql"] if "daily_bars" in s]
        assert len(bars_queries) == 1

    def test_missing_returns_as_of_column_is_tolerated(self, monkeypatch) -> None:
        columns = [c for c in _ETF_COLUMNS if c != "returns_as_of"]
        captured = _patch_backfill(
            monkeypatch, self._universe(), _bars_frame(["510300", "159915", "518880"]), columns
        )
        result = eb.backfill_etf_returns(_settings(), only_missing=True)
        assert result["updated"] == 2
        assert "returns_as_of" not in captured["update_cols"]
        assert all("returns_as_of" not in r for r in captured["rows"])

    def test_codes_without_bars_are_counted_as_failed(self, monkeypatch) -> None:
        """目标里没有本地日线的代码不能静默消失（漏斗留痕）。"""
        bars = _bars_frame(["510300"])  # 另 1 只缺收益的没有日线
        captured = _patch_backfill(monkeypatch, self._universe(), bars, _ETF_COLUMNS)
        result = eb.backfill_etf_returns(_settings(), only_missing=True)
        assert result == {"scanned": 1, "updated": 1, "failed": 1}
        assert {r["code"] for r in captured["rows"]} == {"510300"}

    def test_no_bars_at_all_counts_all_as_failed(self, monkeypatch) -> None:
        empty_bars = pd.DataFrame(columns=["code", "trade_date", "close", "adjust"])
        _patch_backfill(monkeypatch, self._universe(), empty_bars, _ETF_COLUMNS)
        result = eb.backfill_etf_returns(_settings(), only_missing=True)
        assert result == {"scanned": 0, "updated": 0, "failed": 2}

    def test_empty_universe(self, monkeypatch) -> None:
        _patch_backfill(monkeypatch, pd.DataFrame(), _bars_frame([]), _ETF_COLUMNS)
        assert eb.backfill_etf_returns(_settings()) == {"scanned": 0, "updated": 0, "failed": 0}

    def test_network_helper_still_available_under_old_name(self) -> None:
        """旧联网补数能力被重命名而非删除，仍可从 __all__ 导入。"""
        assert "backfill_etf_history" in eb.__all__
        assert callable(eb.backfill_etf_history)
        assert callable(eb.backfill_etf_returns)
