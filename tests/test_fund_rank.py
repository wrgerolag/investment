"""基金全市场同类排名的离线测试（不联网、不连库）。

这块的价值全在**判错方向**上：4433 之前因为池内分母太小而恒为 False，
接入同类真值后必须真的能通过；但一旦数据缺失/样本不足，又必须老老实实
退回"不予通过"并说明原因，不能用一个缺字段的排名凑出一个漂亮的结论。

因此测试覆盖三条主线：
1. 解析层：百分数转小数、缺失字段留 None（**绝不用 0 填充**）；
2. 取数层：无密钥不发请求、后缀逐个回退、密钥错误不重试；
3. 判定层：真值可判过、样本不足不可判过、降级必须写清原因。
"""

from __future__ import annotations

from datetime import date

import pytest

from app.analysis import fund as fund_mod
from app.config import AppSettings, DataSourceSettings, HithinkSettings, WatchlistSettings
from app.data import fund_rank as fr
from app.schemas import FundScreeningRow

TODAY = date(2026, 11, 4)


def _settings(api_key: str = "", **hithink_kwargs) -> AppSettings:
    """最小可用的配置对象。不连库，只读数据源设置。"""
    return AppSettings(
        start_date="2024-01-01",
        watchlist=WatchlistSettings(stocks=[], etfs=["510300"], funds=["110022"], indices=[]),
        data_sources=DataSourceSettings(
            request_interval_seconds=0.0,
            max_retries=0,  # 测试里不重试，避免退避等待拖慢用例
            hithink=HithinkSettings(api_key=api_key, **hithink_kwargs),
        ),
    )


@pytest.fixture(autouse=True)
def _no_limiter(monkeypatch):
    """关掉全局限流器：它按 request_interval 睡，会让用例慢得莫名其妙。"""
    monkeypatch.setattr(fr, "GLOBAL_LIMITER", None)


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
        "peer_average_hyear": 6.10,
        "peer_average_year": 9.80,
        "peer_average_twoyear": 14.20,
        "peer_average_tyear": 18.30,
    }
    base.update(overrides)
    return base


def _peer_rank(code: str, ranks=(1, 1, 1, 1), totals=(500, 480, 450, 400)) -> fr.FundPeerRank:
    windows = {}
    for name, rank, total in zip(fr.WINDOW_FIELDS, ranks, totals, strict=True):
        windows[name] = fr.WindowRank(window=name, ret=0.1, rank=rank, total=total, peer_avg=0.05)
    return fr.FundPeerRank(code=code, as_of=TODAY, thscode=f"{code}.OF", windows=windows)


# ---------------------------------------------------------------------------
# 1. 解析层
# ---------------------------------------------------------------------------


def test_parse_item_converts_percent_to_decimal():
    """同花顺给百分数原值（19.66 = 19.66%），项目内部统一用小数。"""
    rank = fr.parse_item("110022", _item(), thscode="110022.OF", as_of=TODAY)

    assert rank.windows["return_1y"].ret == pytest.approx(0.1966)
    assert rank.windows["return_6m"].ret == pytest.approx(0.1234)
    assert rank.windows["return_1y"].rank == 120
    assert rank.windows["return_1y"].total == 860
    assert rank.windows["return_1y"].percentile == pytest.approx(120 / 860)


def test_parse_item_keeps_missing_as_none_not_zero():
    """缺失字段必须是 None。

    用 0 冒充会制造两个致命错误：
    * 收益 0% 看起来"不亏不赚"，比真实的"没有数据"更容易通过筛选；
    * 排名 0/total 会被算成"前 0%"，直接判成同类第一。
    """
    rank = fr.parse_item("110022", {"return_year": 19.66}, thscode="110022.OF", as_of=TODAY)

    assert rank.windows["return_1y"].ret == pytest.approx(0.1966)
    assert rank.windows["return_1y"].rank is None
    assert rank.windows["return_1y"].percentile is None
    assert rank.windows["return_3y"].ret is None
    assert rank.windows["return_3y"].rank is None


def test_to_row_and_from_row_roundtrip():
    """落库展平与读回必须无损，否则缓存等于白存。"""
    rank = fr.parse_item("110022", _item(), thscode="110022.OF", as_of=TODAY)
    row = rank.to_row()

    assert row["ret_1y"] == pytest.approx(0.1966)
    assert row["rank_1y"] == 120
    assert row["total_1y"] == 860

    back = fr.FundPeerRank.from_row(row)
    assert back.code == "110022"
    assert back.windows["return_1y"].rank == 120
    assert back.windows["return_1y"].total == 860
    assert back.windows["return_1y"].ret == pytest.approx(0.1966)


# ---------------------------------------------------------------------------
# 2. 取数层
# ---------------------------------------------------------------------------


def test_no_api_key_never_touches_network(monkeypatch):
    """没配密钥时**一次请求都不能发**。

    这是"可选增强源"的底线：不配密钥的用户，行为必须与接入前完全一致，
    包括不能因为新增模块而多出任何网络延迟。
    """
    called: list[str] = []
    monkeypatch.setattr(fr, "_http_get_json", lambda *a, **k: called.append("x") or {})

    settings = _settings(api_key="")
    assert fr.is_available(settings) is False
    assert fr.fetch_peer_rank(settings, "110022") is None
    assert fr.load_peer_ranks(settings, ["110022"]) == {}
    assert called == []
    assert "未配置同花顺密钥" in fr.unavailable_reason(settings)


def test_auth_error_is_not_retried(monkeypatch):
    """密钥无效属于配置问题，重试只会白耗配额，必须立刻抛出。"""
    calls: list[str] = []

    def fake_get(url, *, api_key, timeout):
        calls.append(url)
        return {"code": 2003, "message": "Invalid or revoked API key", "data": None}

    monkeypatch.setattr(fr, "_http_get_json", fake_get)

    with pytest.raises(fr.HithinkAuthError):
        fr.fetch_peer_rank(_settings(api_key="sk-fuyao-bad"), "110022")
    assert len(calls) == 1  # 只打了一次，没有重试


def test_thscode_fallback_tries_next_suffix(monkeypatch):
    """第一个后缀查不到数据时，必须换下一个候选取。

    161725 这类 LOF 既在场外申购、又有场内份额，光看 6 位代码判不出唯一答案。
    硬猜一个后缀会拿到空数据 —— 而空数据看起来像"这只基金没有排名"，
    比报错更难排查。
    """
    seen: list[str] = []

    def fake_get(url, *, api_key, timeout):
        seen.append(url)
        if ".SZ" in url:
            return {"code": 0, "message": "success", "data": {"item": []}}
        return {"code": 0, "message": "success", "data": {"item": [_item()]}}

    monkeypatch.setattr(fr, "_http_get_json", fake_get)

    rank = fr.fetch_peer_rank(_settings(api_key="sk-fuyao-ok"), "161725")

    assert rank is not None
    assert rank.thscode == "161725.OF"  # 第一个候选 .SZ 无数据，退到 .OF
    assert len(seen) == 2


def test_rate_limit_error_is_not_auth_error():
    """限流（4001）必须与鉴权失败区分：前者该退避重试，后者该直接报配置错误。"""
    with pytest.raises(fr.HithinkError) as excinfo:
        fr._parse_payload({"code": 4001, "message": "too many requests"})
    assert not isinstance(excinfo.value, fr.HithinkAuthError)
    assert "限流" in str(excinfo.value)


def test_parse_payload_returns_none_on_empty_items():
    assert fr._parse_payload({"code": 0, "data": {"item": []}}) is None
    assert fr._parse_payload({"code": 0, "data": {}}) is None


def test_thscode_candidates_order():
    """候选顺序：场外 .OF 优先，场内先按交易所，161725 这类 LOF 先试 .SZ。"""
    assert fr.thscode_candidates("110022") == ["110022.OF"]
    assert fr.thscode_candidates("009267") == ["009267.OF"]
    assert fr.thscode_candidates("510300")[0] == "510300.SH"
    assert fr.thscode_candidates("510300", asset_type="etf")[0] == "510300.SH"
    assert fr.thscode_candidates("161725")[0] == "161725.SZ"
    assert fr.thscode_candidates("110022.OF") == ["110022.OF"]


# ---------------------------------------------------------------------------
# 3. 判定层
# ---------------------------------------------------------------------------


def _row(code: str, days: int = 400) -> FundScreeningRow:
    return FundScreeningRow(code=code, name=code, days=days, sharpe=1.0)


def test_peer_4433_passes_without_pool_size():
    """同类口径下，**池子只有 2 只也能通过**。

    这正是本次改动的目的：`MIN_POOL_SIZE` 是为"池内分位分母太小"设的，
    分母换成全市场同类后就不该再拿它否决。
    """
    settings = _settings(api_key="sk-fuyao-ok")
    rows = [_row("110022"), _row("161725")]
    peers = {"110022": _peer_rank("110022"), "161725": _peer_rank("161725")}

    fund_mod._apply_peer_4433(settings, rows, peers, pool_size=2)

    assert rows[0].pass_4433 is True
    assert rows[0].rank_scope == "peer_market"
    assert rows[0].rank_1y == 1
    # totals 按 WINDOW_FIELDS 顺序给出：6m=500, 1y=480, 2y=450, 3y=400
    assert rows[0].rank_total_1y == 480  # 分母来自全市场，不是池子的 2
    assert rows[0].rank_as_of == TODAY


def test_peer_4433_rejects_when_sample_too_small():
    """同类分母太小（细分品类只有 5 只）时不予判定。

    5 只里的第 1 名"前 20%"看起来达标，但它说明不了任何事。
    这种样本必须当作"判不出来"，而不是"通过了"。
    """
    settings = _settings(api_key="sk-fuyao-ok", min_peer_total=30)
    rows = [_row("110022")]
    peers = {"110022": _peer_rank("110022", totals=(5, 5, 5, 5))}

    fund_mod._apply_peer_4433(settings, rows, peers, pool_size=8)

    assert rows[0].pass_4433 is False
    assert any("同类样本仅 5 只" in r for r in rows[0].reasons)


def test_peer_4433_fails_when_one_window_misses():
    """四个窗口缺一个就不通过——这是 L-16 定下的规矩，别退回去。"""
    settings = _settings(api_key="sk-fuyao-ok")
    rows = [_row("110022")]
    rank = _peer_rank("110022", ranks=(1, 1, 1, None), totals=(500, 480, 450, None))
    fund_mod._apply_peer_4433(settings, rows, {"110022": rank}, pool_size=8)

    assert rows[0].pass_4433 is False
    assert any("可判定窗口 3/4" in r for r in rows[0].reasons)


def test_peer_4433_windows_detail_per_gate():
    """U2：rank_windows 逐窗口给出 4 关的阈值/排名/分位/判定，供前端展示「过了哪几关」。

    早先 annotate 只回一句「通过/未通过」，用户看不到 1 年关明明过了
    却整体未通过是挂在哪关。这里钉死明细结构与 4433 阈值口径。
    """
    settings = _settings(api_key="sk-fuyao-ok")
    rows = [_row("110022")]
    fund_mod._apply_peer_4433(settings, rows, {"110022": _peer_rank("110022")}, pool_size=8)

    windows = rows[0].rank_windows
    assert len(windows) == 4
    assert {w["label"] for w in windows} == {
        "近 1 年前 40%", "近 2 年前 33%", "近 3 年前 33%", "近 6 个月前 33%"
    }
    for w in windows:
        assert set(w) >= {"label", "months", "threshold", "rank", "total", "percentile", "ok", "status"}
        assert w["status"] == "pass" and w["ok"] is True
        assert w["rank"] == 1 and w["total"] >= 400
        assert w["percentile"] <= w["threshold"]
    by_label = {w["label"]: w for w in windows}
    assert by_label["近 1 年前 40%"]["threshold"] == 0.40
    assert by_label["近 1 年前 40%"]["months"] == 12
    assert by_label["近 2 年前 33%"]["threshold"] == 0.33


def test_peer_4433_windows_detail_marks_missing():
    """缺失窗口标 status=missing、rank/ok 留 None——绝不用 0 填充冒充已判定。"""
    settings = _settings(api_key="sk-fuyao-ok")
    rows = [_row("110022")]
    rank = _peer_rank("110022", ranks=(1, 1, 1, None), totals=(500, 480, 450, None))
    fund_mod._apply_peer_4433(settings, rows, {"110022": rank}, pool_size=8)

    windows = rows[0].rank_windows
    assert len(windows) == 4
    missing = [w for w in windows if w["status"] == "missing"]
    assert len(missing) == 1
    assert missing[0]["rank"] is None and missing[0]["ok"] is None


def test_peer_4433_windows_detail_marks_small_sample():
    """同类分母太小的窗口标 status=small_sample、ok=None（不据此判定）。"""
    settings = _settings(api_key="sk-fuyao-ok", min_peer_total=30)
    rows = [_row("110022")]
    fund_mod._apply_peer_4433(
        settings, rows, {"110022": _peer_rank("110022", totals=(5, 5, 5, 5))}, pool_size=8
    )
    windows = rows[0].rank_windows
    assert len(windows) == 4
    assert all(w["status"] == "small_sample" for w in windows)
    assert all(w["ok"] is None for w in windows)


def test_pool_fallback_marks_reason_and_scope():
    """降级到池内口径时，必须显式标注"为什么"和"口径是什么"。

    这是项目「诚实标注」硬约束的落点：池内分位不是同类分位，
    读者必须一眼看出这次结论建立在什么之上。
    """
    rows = [_row("110022"), _row("161725")]
    window_returns = {
        "110022": {"return_1y": 0.20, "return_2y": 0.30, "return_3y": 0.40, "return_6m": 0.10},
        "161725": {"return_1y": 0.10, "return_2y": 0.20, "return_3y": 0.30, "return_6m": 0.05},
    }

    fund_mod._apply_pool_4433(rows, window_returns, pool_size=2, fallback="未配置同花顺密钥")

    for row in rows:
        assert row.rank_scope == "pool"
        assert any("降级为池内排名" in r for r in row.reasons)
        assert any("未配置同花顺密钥" in r for r in row.reasons)
    # 池子只有 2 只，低于 MIN_POOL_SIZE，两个窗口的排名都算不出来 → 不通过
    assert rows[0].pass_4433 is False
    assert any("池子太小" in r for r in rows[0].reasons)


def test_fallback_reason_distinguishes_no_key_from_stale_cache():
    """两种"拿不到"要给不同指引：没密钥是配置问题，缓存过期是操作问题。"""
    assert "未配置同花顺密钥" in fund_mod._peer_fallback_reason(_settings(api_key=""))
    # 提示里的命令必须真实存在：早先写的是 `afc refresh-fund-rank`（并不存在），
    # 用户照着敲只会得到 "No such command"。文案也是功能的一部分。
    assert "afc fund rank" in fund_mod._peer_fallback_reason(_settings(api_key="sk-fuyao-ok"))
