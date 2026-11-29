"""回测入口共用的试验约束与登记。"""

from __future__ import annotations

import math
from datetime import date

from app.analysis import holdout, trials


def validate_request(start: date, end: date, *, cash: float, policy: str, params: dict,
                     participation: float, caller: str, allow_holdout: bool = False,
                     purpose: str = "") -> dict:
    from app.bt.policy import POLICIES

    if start > end:
        raise ValueError("回测起始日期须早于或等于结束日期")
    if not math.isfinite(cash) or cash <= 0 or not math.isfinite(participation) or not 0 < participation <= 1:
        raise ValueError("初始资金须为正，参与率须在 0 和 1 之间")
    if policy not in POLICIES or not isinstance(params, dict):
        raise ValueError("策略名称或参数对象无效")
    if allow_holdout and holdout.overlaps_holdout(start, end) and not purpose.strip():
        raise ValueError("需要填写验证集访问用途")
    try:
        return holdout.guard_range(start, end, allow_holdout=allow_holdout, purpose=purpose,
                                   caller=caller, params=params)
    except holdout.HoldoutViolation as exc:
        raise ValueError(str(exc)) from exc


def register_result(result, policy: str, params: dict, access: dict, *, caller: str):
    summary = result.summary or {}
    manifest_keys = (
        "market_data", "execution_mode", "initial_entry_decision", "implementation_sha256", "calendar_sha256", "rules_sha256",
        "actions_sha256", "price_basis", "fees", "participation", "slippage_override", "slippage_multiplier",
        "cash_start", "benchmark", "universe", "effective_end", "codes",
    )
    return trials.record_trial(
        script=caller, kind=trials.KIND_PARAM_TRIAL,
        family=f"bt:{policy}", account="bt", strategy=policy,
        params={**params, "_execution_manifest": {
            key: value for key, value in (summary.get("data_audit") or {}).items()
            if key in manifest_keys
        }},
        window=[result.start.isoformat(), result.end.isoformat()],
        metrics={
            "final_equity": result.equity_final, "total_return": result.total_return,
            "cagr": summary.get("cagr"), "sharpe": summary.get("sharpe"),
            "max_drawdown": summary.get("max_drawdown"), "days": result.days,
        },
        n_obs=result.days, note=f"run_id={result.run_id} holdout={access.get('stamp') or 'none'}",
    )
