"""L-30 / F05 / F08-5 / F10-4：验证脚本的回归测试。

约束（重要）
------------
* **不连真实 PostgreSQL**：数据库相关脚本一律走 ``--dry-run``，纯函数直接构造
  数据验证；OOS 流程用注入的 ``run_segment_fn`` stub，绝不触发 build_engine。
* 产物文件（data/*.json）只做**结构 / 口径**断言，不重复跑回测。
"""

from __future__ import annotations

import importlib.util
import json
import math
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
SCRIPTS = ROOT / "scripts"


def _load_script(filename: str = "validate_strategies.py"):
    """用独立模块名加载脚本（dataclasses 需要模块已注册进 sys.modules）。"""
    name = Path(filename).stem
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _read_json(path: Path) -> dict:
    assert path.is_file(), f"缺少产物：{path}"
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 沿用 L-30：敏感性扰动围绕账户当前配置
# ---------------------------------------------------------------------------


def test_current_value_keeps_table_unchanged() -> None:
    module = _load_script()
    assert module._centered_values([90, 120, 150], 120) == [90, 120, 150]


def test_current_value_centers_the_sweep() -> None:
    module = _load_script()
    assert module._centered_values([90, 120, 150], 100) == [70, 100, 130]
    assert module._centered_values([1, 2, 3], 4) == [3, 4, 5]


def test_missing_current_value_is_safe() -> None:
    module = _load_script()
    assert module._centered_values([0.09, 0.12, 0.16], None) == [0.09, 0.12, 0.16]


# ---------------------------------------------------------------------------
# F05-1：敏感性窗口 = TRAIN；selected_params.json 结构
# ---------------------------------------------------------------------------


def test_sensitivity_window_is_train() -> None:
    module = _load_script()
    assert module.SENSITIVITY_WINDOW == module.TRAIN
    assert module.SENSITIVITY_WINDOW != (module.TRAIN[0], module.VALID[1])


def test_selected_params_schema() -> None:
    module = _load_script()
    data = _read_json(DATA / "selected_params.json")
    assert data["selected_on"] == "train"
    assert data["window"] == [module.TRAIN[0].isoformat(), module.TRAIN[1].isoformat()]
    assert isinstance(data["params"], dict) and data["params"]
    assert data["rule"]
    assert isinstance(data["ineffective_params"], list)


# ---------------------------------------------------------------------------
# F05-3：失效参数检测与报警
# ---------------------------------------------------------------------------


def test_ineffective_param_warning() -> None:
    module = _load_script()
    records = [
        {"account": "A", "param": "target_vol", "value": v, "total_return": 0.0656}
        for v in (0.09, 0.12, 0.16)
    ]
    records += [
        {"account": "A", "param": "slow_window", "value": v, "total_return": r}
        for v, r in ((90, -0.03), (120, 0.02), (150, 0.05))
    ]
    warnings = module.detect_ineffective_params(records)
    assert len(warnings) == 1
    warning = warnings[0]
    assert warning["type"] == "ineffective_param"
    assert warning["param"] == "target_vol"
    # Tier D（2026-11-13）：target_vol 已改为「regime 相对档位 × 配置系数」，
    # 不再被 REGIME_BEHAVIOR 覆盖；同值报警只说明该参数在**当前池/市况**
    # 下不可识别，不能再声称是代码覆盖。
    assert "REGIME_BEHAVIOR" not in warning["note"]
    assert "完全相同" in warning["note"]
    # 有效参数（三档结果不同）不应报警
    assert module.detect_ineffective_params(records[3:]) == []


def test_validation_json_target_vol_is_effective() -> None:
    """回归：target_vol 参数必须真正生效，不再出现在失效报警里（Tier D）。"""
    data = _read_json(DATA / "validation.json")
    warnings = data.get("warnings", [])
    assert not any(
        w.get("type") == "ineffective_param" and w.get("param") == "target_vol"
        for w in warnings
    ), "target_vol 已改为 regime 档位 × 配置系数，不应再被判为失效"


def test_validation_json_sensitivity_window_and_ineffective_warning() -> None:
    """两条不依赖任何具体收益数字的口径断言（F05-1 / F05-3）。

    敏感性窗口必须等于 TRAIN，且产物里必须存在 ineffective_param 报警；
    universe / 行情口径变化不应影响这两条结论。
    """
    module = _load_script()
    data = _read_json(DATA / "validation.json")
    train_window = [module.TRAIN[0].isoformat(), module.TRAIN[1].isoformat()]
    assert data["sensitivity_window"] == train_window
    assert data["train_window"] == train_window
    assert data["sensitivity"]
    assert all(record["window"] == train_window for record in data["sensitivity"])
    ineffective = [w for w in data["warnings"] if w.get("type") == "ineffective_param"]
    assert ineffective, "必须存在 ineffective_param 报警"
    # Tier D（2026-11-13）：target_vol 已改为「regime 档位 × 配置系数」，
    # 不再失效；剩余报警应是横截面依赖型参数（当前池不可识别）。
    assert not any(w.get("param") == "target_vol" for w in ineffective)
    assert all(
        w.get("diagnosis") == "unidentifiable_in_universe" for w in ineffective
    ), "剩余报警应全部标注为当前池/市况不可识别"


# ---------------------------------------------------------------------------
# F05-4：win_rate / profit_factor 字段合法（不绑定具体数值）
# ---------------------------------------------------------------------------


def test_validation_json_win_rate_field_is_valid() -> None:
    """产物只保证字段存在且类型合法，不断言具体收益/胜率数值（会随 universe 变化）。

    「能算出非空 win_rate」由下面的纯函数链路测试严格保证，与 config 数字解耦。
    """
    data = _read_json(DATA / "validation.json")
    for section in ("train", "valid", "full"):
        assert data[section], f"{section} 段为空"
        for item in data[section]:
            assert "win_rate" in item
            win_rate = item["win_rate"]
            assert win_rate is None or (
                isinstance(win_rate, (int, float))
                and not isinstance(win_rate, bool)
                and 0.0 <= win_rate <= 1.0
            )
            assert "profit_factor" in item
            profit_factor = item["profit_factor"]
            assert profit_factor is None or (
                isinstance(profit_factor, (int, float)) and math.isfinite(profit_factor)
            )


def test_pair_trades_pnl_fifo() -> None:
    module = _load_script()
    records = [
        {"code": "x", "side": "buy", "shares": 100, "price": 10},
        {"code": "x", "side": "sell", "shares": 100, "price": 12},
        {"code": "x", "side": "buy", "shares": 100, "price": 10},
        {"code": "x", "side": "sell", "shares": 100, "price": 9},
    ]
    paired = module.pair_trades_pnl(records)
    assert paired[0]["pnl"] is None
    assert paired[1]["pnl"] == 200.0
    assert paired[3]["pnl"] == -100.0


def test_paired_pnl_yields_win_rate() -> None:
    """配对买卖后的 pnl 交给 compute_metrics，必须能算出非空胜率（不再写死 None）。"""
    import pandas as pd

    from app.sim.metrics import compute_metrics

    module = _load_script()
    paired = module.pair_trades_pnl(
        [
            {"code": "x", "side": "buy", "shares": 100, "price": 10},
            {"code": "x", "side": "sell", "shares": 100, "price": 12},
            {"code": "x", "side": "buy", "shares": 100, "price": 10},
            {"code": "x", "side": "sell", "shares": 100, "price": 9},
        ]
    )
    curve = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"]),
            "equity": [100.0, 110.0, 105.0],
        }
    )
    metrics = compute_metrics(
        account_id="x",
        strategy="s",
        equity_curve=curve,
        trades=pd.DataFrame(paired),
        initial_cash=100.0,
    )
    assert metrics.win_rate is not None and 0.0 <= metrics.win_rate <= 1.0
    assert metrics.profit_factor is not None


# ---------------------------------------------------------------------------
# F05-1：OOS 只评估一次
# ---------------------------------------------------------------------------


def test_oos_evaluated_once() -> None:
    """注入 stub，验证每个账户 VALID 段恰好评估一次、且用选中参数。"""
    module = _load_script()
    calls: list[dict] = []

    def fake_fn(
        runner,  # noqa: ANN001
        account_id,  # noqa: ANN001
        strategy,  # noqa: ANN001
        segment,  # noqa: ANN001
        start,  # noqa: ANN001
        end,  # noqa: ANN001
        *,
        params_override=None,  # noqa: ANN001
        fill="close",  # noqa: ANN001
    ):
        calls.append(
            {
                "account": account_id,
                "segment": segment,
                "start": start,
                "end": end,
                "params_override": params_override,
                "fill": fill,
            }
        )
        return module.SegmentResult(
            account=account_id, strategy=strategy, segment=segment, start=start, end=end
        )

    accounts = [
        ("A-trend-guard", "trend-guard"),
        ("B-inv-vol", "inv-vol"),
        ("C-dual-momentum", "dual-momentum"),
    ]
    selected = {"A-trend-guard": {"slow_window": 150}}
    out = module.run_oos_segments(object(), accounts, selected, run_segment_fn=fake_fn)
    assert out["valid_eval_count"] == len(accounts)

    valid = [c for c in calls if c["segment"] == "验证"]
    assert len(valid) == len(accounts), "VALID 段不得被重复评估"
    assert all(c["start"] == module.VALID[0] and c["end"] == module.VALID[1] for c in valid)
    assert [c["params_override"] for c in valid] == [selected.get(a[0]) for a in accounts]

    train = [c for c in calls if c["segment"] == "训练"]
    assert len(train) == len(accounts)
    assert all(c["start"] == module.TRAIN[0] and c["end"] == module.TRAIN[1] for c in train)


def test_sensitivity_records_only_train_window() -> None:
    """产物里每条敏感性记录的窗口都等于 TRAIN（证明未在 VALID 上扫描）。"""
    data = _read_json(DATA / "validation.json")
    assert data["sensitivity_window"] == data["train_window"]
    assert data["oos_eval_count"] == len(data["valid"])
    assert data["sensitivity"]
    for record in data["sensitivity"]:
        assert record["window"] == data["train_window"]


# ---------------------------------------------------------------------------
# F05-2：walk-forward（train=前 3 年 / test=第 4 年）
# ---------------------------------------------------------------------------


def test_walk_forward_folds_train_three_years() -> None:
    module = _load_script()
    folds = module.walk_forward_folds()
    assert folds
    for fold in folds:
        assert fold["test_year"] - int(fold["train"][0][:4]) == 3
        assert int(fold["train"][1][:4]) == fold["test_year"] - 1
        assert int(fold["test"][0][:4]) == fold["test_year"]


def test_walk_forward_product_schema() -> None:
    path = DATA / "walk_forward.json"
    if not path.is_file():  # 后台产物尚未生成时不强制失败
        return
    data = _read_json(path)
    assert data["train_years"] == 3
    for key in ("folds", "oos_returns", "t_stat", "p_value", "verdict"):
        assert key in data


# ---------------------------------------------------------------------------
# F05-5：--fill next_open 保守对照
# ---------------------------------------------------------------------------


@dataclass
class _Snap:
    code: str
    trade_date: date
    open: float | None
    high: float
    low: float
    close: float
    prev_close: float | None = None
    asset_type: str = "etf"
    name: str = ""


def test_apply_fill_mode_close_and_next_open() -> None:
    module = _load_script()
    day = date(2024, 1, 2)

    class _Market:
        def __init__(self) -> None:
            self.snaps: dict = {}

        def snapshot(self, code, d):  # noqa: ANN001, ANN202
            return self.snaps.get((code, d))

    class _Engine:
        def __init__(self) -> None:
            self.market = _Market()

    engine = _Engine()
    engine.market.snaps[("x", day)] = _Snap("x", day, 10.5, 11.0, 10.0, 10.8)

    module.apply_fill_mode(engine, "close")
    assert engine.market.snapshot("x", day).close == 10.8

    module.apply_fill_mode(engine, "next_open")
    changed = engine.market.snapshot("x", day)
    assert changed.close == 10.5  # 成交价改用开盘价
    assert changed.high == 11.0 and changed.low == 10.0


# ---------------------------------------------------------------------------
# F08-5：温度脚本 verdict 合法 + 无 DB 优雅降级
# ---------------------------------------------------------------------------


def test_temperature_decide_verdict_all_values() -> None:
    module = _load_script("validate_temperature.py")
    assert module.VALID_VERDICTS == frozenset({"pass", "fail", "inconclusive"})
    assert module.decide_verdict([0.01, 0.02] * 25, 50, 30) == "pass"
    assert module.decide_verdict([-0.01, -0.02] * 25, 50, 30) == "fail"
    assert module.decide_verdict([0.01, -0.01] * 25, 50, 30) == "inconclusive"
    # 样本不足一律 fail-closed
    assert module.decide_verdict([0.01, 0.02] * 25, 5, 30) == "inconclusive"


def test_temperature_dry_run_verdict_is_valid(tmp_path: Path) -> None:
    out = tmp_path / "temperature.json"
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPTS / "validate_temperature.py"), "--dry-run", "--out", str(out)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0
    data = _read_json(out)
    assert data["verdict"] in {"pass", "fail", "inconclusive"}
    assert data["verdict"] == "inconclusive"  # 无 DB 必须降级
    assert data["degraded"] is True
    assert data["trial_recorded"] is False
    assert any("样本不足" in note for note in data["notes"])
    for key in ("per_horizon", "walk_forward", "regime_equity", "horizons"):
        assert key in data


# ---------------------------------------------------------------------------
# F10-4：反馈脚本只产出建议、绝不写 config
# ---------------------------------------------------------------------------


def test_feedback_dry_run_does_not_write_config(tmp_path: Path) -> None:
    config_files = [ROOT / "config.yaml", ROOT / "config.example.yaml", ROOT / "config_merged.yaml"]
    before = {str(p): p.read_bytes() for p in config_files if p.is_file()}
    assert before, "至少应有一个 config 文件用于对比"

    out = tmp_path / "feedback.json"
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPTS / "feedback_report.py"), "--dry-run", "--out", str(out)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0
    after = {str(p): p.read_bytes() for p in config_files if p.is_file()}
    assert before == after, "反馈脚本不得改动任何 config 文件"

    data = _read_json(out)
    assert data["config_written"] is False
    assert data["applied"] is False
    assert data["config_files_touched"] == []
    for key in ("groups", "suggestions", "notes", "total_samples"):
        assert key in data
    assert any("样本不足，未计入结论" in note for note in data["notes"])


def test_feedback_build_suggestions_text() -> None:
    module = _load_script("feedback_report.py")
    # 12 笔同组止损单：atr=(11-9.5)/1.5=1.0，2.0x 新止损=9.0
    wins = [
        {"entry_style": "pullback", "atr_multiple": 1.5, "entry_limit": 11.0,
         "stop_price": 9.5, "future_high": 11.6, "future_low": 9.4}
        for _ in range(6)
    ]
    losses = [
        {"entry_style": "pullback", "atr_multiple": 1.5, "entry_limit": 11.0,
         "stop_price": 9.5, "future_high": 10.5, "future_low": 8.8}
        for _ in range(6)
    ]
    result = module.build_suggestions([*wins, *losses], 5, 10)
    assert result["config_written"] is False
    assert result["applied"] is False
    assert any("若把止损倍数从 1.5 调到 2.0" in line for line in result["suggestions"])
    assert any(group["sufficient"] for group in result["groups"])
