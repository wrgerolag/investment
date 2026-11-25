"""sweep 模块的纯函数测试（不打数据库、不跑回测）。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.bt.sweep import (
    _fold_windows,
    capacity_markdown,
    expand_grid,
    grid_markdown,
    sort_rows,
    walk_forward_markdown,
)


def test_expand_grid_empty_returns_single_empty_combo():
    assert expand_grid(None) == [{}]
    assert expand_grid({}) == [{}]


def test_expand_grid_cartesian_product():
    combos = expand_grid({"top_k": [5, 10], "max_weight": [0.05, 0.1]})
    assert len(combos) == 4
    assert combos[0] == {"top_k": 5, "max_weight": 0.05}
    assert combos[-1] == {"top_k": 10, "max_weight": 0.1}


def test_expand_grid_rejects_empty_values():
    with pytest.raises(ValueError):
        expand_grid({"top_k": []})


def test_fold_windows_expanding_train_and_contiguous_test():
    days = [date(2020, 1, 1) + timedelta(days=i) for i in range(400)]
    windows = _fold_windows(days, 3)
    assert len(windows) == 3
    assert len(windows[0][0]) == 100
    assert len(windows[0][1]) == 100
    assert windows[1][0][-1] < windows[1][1][0]
    assert windows[-1][1][-1] == days[-1]
    # 测试窗不重叠且覆盖后半段
    seen = [day for _train, test in windows for day in test]
    assert seen == days[100:]


def test_fold_windows_rejects_short_range():
    days = [date(2020, 1, 1) + timedelta(days=i) for i in range(100)]
    with pytest.raises(ValueError):
        _fold_windows(days, 3)


def test_sort_rows_puts_missing_last():
    rows = [{"sharpe": None}, {"sharpe": 1.0}, {"sharpe": -2.0}]
    ordered = sort_rows(rows, "sharpe")
    assert [row["sharpe"] for row in ordered] == [1.0, -2.0, None]


def test_grid_markdown_has_ranked_rows():
    rows = [
        {"params": {"top_k": 3}, "total_return": 0.1, "cagr": 0.05, "sharpe": 0.4,
         "max_drawdown": -0.2, "fee_bps": 12.0, "n_trades": 30, "n_rejected": 1, "run_id": "a"},
        {"params": {"top_k": 5}, "total_return": 0.3, "cagr": 0.12, "sharpe": 0.9,
         "max_drawdown": -0.3, "fee_bps": 20.0, "n_trades": 40, "n_rejected": 2, "run_id": "b"},
    ]
    text = grid_markdown(rows, title="扫描", key="sharpe")
    assert "| 1 | top_k=5" in text
    assert "30.00%" in text
    assert text.index("top_k=5") < text.index("top_k=3")


def test_capacity_markdown_prints_delta():
    rows = [
        {"cash": 1_000_000, "total_return": 0.2, "cagr": 0.1, "sharpe": 0.5,
         "max_drawdown": -0.1, "fee_bps": 10.0, "n_trades": 20, "n_rejected": 0,
         "return_delta_vs_base": 0.0},
        {"cash": 100_000_000, "total_return": 0.05, "cagr": 0.03, "sharpe": 0.1,
         "max_drawdown": -0.1, "fee_bps": 30.0, "n_trades": 18, "n_rejected": 9,
         "return_delta_vs_base": -0.15},
    ]
    text = capacity_markdown(rows)
    assert "1,000,000" in text and "100,000,000" in text
    assert "-15.00%" in text


def test_walk_forward_markdown_handles_skipped_and_done():
    payload = {
        "summary": {
            "folds": 2,
            "done_folds": 1,
            "select": "sharpe",
            "mean_test_return": 0.05,
            "mean_test_sharpe": 0.3,
            "positive_folds": 1,
            "distinct_param_sets": 1,
        },
        "folds": [
            {"fold": 1, "status": "skipped", "train_start": "2020-01-01",
             "train_end": "2020-06-30", "test_start": "2020-07-01", "test_end": "2020-12-31"},
            {"fold": 2, "status": "done", "train_start": "2020-01-01", "train_end": "2020-12-31",
             "test_start": "2021-01-01", "test_end": "2021-06-30",
             "best_params": {"top_k": 3},
             "test": {"total_return": 0.05, "sharpe": 0.3, "max_drawdown": -0.08}},
        ],
    }
    text = walk_forward_markdown(payload)
    assert "跳过" in text
    assert "top_k=3" in text
    assert "1/2" in text
