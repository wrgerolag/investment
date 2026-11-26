"""设置页可写参数的单一真源：白名单、校验与持久化。

设计取舍
--------
* 配置文件的优先级链条（内置默认值 < YAML < .env/环境变量）不动；用户在网页上
  改的值写进独立文件 data/settings_overrides.json，加载时覆盖 YAML，但显式
  传入的 load_settings(**overrides) 仍然最高（测试与 CLI 依赖这一点）。
* 只允许改白名单里的键。数据库口令、数据源密钥这类凭据永远不能从网页写，
  避免一次误操作把口令持久化到明文 JSON 里。
* JSON 是覆盖层而不是全量配置：删掉某个键就回退到 YAML/默认值，不需要猜原值。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OVERRIDES_PATH = PROJECT_ROOT / "data" / "settings_overrides.json"


class SettingsOverrideError(ValueError):
    """覆盖值不合法（字段未知、类型不对、越界）。"""


@dataclass(frozen=True)
class EditableField:
    """一个允许在设置页修改的参数。"""

    key: str
    label: str
    group: str
    kind: str  # money / percent / number / int / bool
    step: float
    minimum: float | None = None
    maximum: float | None = None
    unit: str = ""
    help: str = ""
    restart_required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


FIELDS: tuple[EditableField, ...] = (
    EditableField(
        "budget.total_capital", "组合总预算", "预算与资金", "money", 1000, 1000, 1e10, "元",
        "Web 组合回测的默认初始资金，也是 ETF 条件单的默认权益。", False,
    ),
    EditableField(
        "budget.etf_plan_equity", "ETF 条件单权益", "预算与资金", "money", 1000, 0, 1e10, "元",
        "单独给 ETF 条件单用的权益；填 0 表示跟随总预算。", False,
    ),
    EditableField(
        "strategy.backtest_initial_cash", "单标的回测初始资金", "预算与资金", "money", 10000, 1000, 1e10, "元",
        "回测页（单标的）的默认本金；组合回测默认用「组合总预算」。", False,
    ),
    EditableField(
        "risk_budget.max_drawdown_tolerance", "组合最大回撤容忍", "风控", "percent", 0.01, 0.01, 0.6, "",
        "组合层风控预算；超过后计划会按比例缩减。", False,
    ),
    EditableField(
        "risk_budget.planned_positions", "计划持仓只数", "风控", "int", 1, 1, 50, "只",
        "生成交易计划时按这个只数分配风险预算。", False,
    ),
    EditableField(
        "risk_budget.max_positions", "最大持仓只数", "风控", "int", 1, 1, 100, "只",
        "硬上限；超过后不再开新仓。", False,
    ),
    EditableField(
        "risk_budget.max_weight_per_position", "单只最大权重", "风控", "percent", 0.01, 0.01, 1.0, "",
        "单只标的占总权益的上限。", False,
    ),
    EditableField(
        "trading.etf_commission_rate", "ETF 佣金费率", "交易成本", "percent", 0.0001, 0, 0.01, "",
        "按成交额计，双边。", False,
    ),
    EditableField(
        "trading.stock_commission_rate", "股票佣金费率", "交易成本", "percent", 0.0001, 0, 0.01, "",
        "按成交额计，双边。", False,
    ),
    EditableField(
        "trading.stock_min_commission", "股票最低佣金", "交易成本", "money", 1, 0, 100, "元",
        "单笔不足该金额按该金额收（多数券商 5 元）。", False,
    ),
    EditableField(
        "trading.etf_min_commission", "ETF 最低佣金", "交易成本", "money", 1, 0, 100, "元",
        "ETF 免五时填 0。", False,
    ),
    EditableField(
        "trading.slippage_rate", "固定滑点", "交易成本", "percent", 0.0001, 0, 0.05, "",
        "模拟仓与单标的回测使用的固定滑点；组合回测按 ADV 分档另有规则。", False,
    ),
    EditableField(
        "execution.min_risk_reward", "最小盈亏比", "执行与条件单", "number", 0.1, 0.1, 10, "",
        "低于该盈亏比的计划会被拒绝。", False,
    ),
    EditableField(
        "execution.stop_atr_multiple.etf", "ETF 止损 ATR 倍数", "执行与条件单", "number", 0.1, 0.5, 10, "×",
        "交易计划的 ETF 止损 = 买入价 − N × ATR(14)。", False,
    ),
    EditableField(
        "execution.entry_limit_slippage", "买入限价上浮", "执行与条件单", "percent", 0.001, 0, 0.05, "",
        "条件单限价 = 触发价 × (1 + 该值)。", False,
    ),
    EditableField(
        "etf_plan.participation", "ETF 单日参与率", "执行与条件单", "percent", 0.005, 0.001, 0.5, "",
        "单只单日最多吃掉 ADV20 的比例（容量上限）。", False,
    ),
    EditableField(
        "etf_plan.stop_atr_multiple", "ETF 条件单止损倍数", "执行与条件单", "number", 0.1, 0.5, 10, "×",
        "ETF 条件单报告里 ATR 止损的倍数。", False,
    ),
    EditableField(
        "etf_plan.auto_save", "ETF 报告自动写入台账", "执行与条件单", "bool", 1, None, None, "",
        "开启后生成 ETF 条件单报告时默认落 trade_plan(kind='etf')。", False,
    ),
    EditableField(
        "etf_plan.cash_yield", "闲置现金参考年化（余额宝）", "执行与条件单", "percent", 0.001, 0, 0.2, "",
        "防御腿整手买不起时，闲置现金按货币基金计息的参考年化（只用于报告估算）。", False,
    ),
    EditableField(
        "simulation.cash_per_strategy", "模拟仓单策略资金", "模拟仓", "money", 1000, 1000, 1e9, "元",
        "新建模拟仓账户的默认资金（已有账户不受影响）。", True,
    ),
    EditableField(
        "simulation.rebalance_band", "模拟仓调仓死区", "模拟仓", "percent", 0.005, 0, 0.2, "",
        "权重偏离目标不足该比例就不交易。", True,
    ),
    EditableField(
        "simulation.max_catchup_days", "模拟仓最大补跑天数", "模拟仓", "int", 1, 1, 2000, "个交易日",
        "单次补跑上限，防止误操作一次跑几千天。", True,
    ),
)

FIELD_BY_KEY: dict[str, EditableField] = {field.key: field for field in FIELDS}
GROUP_ORDER: tuple[str, ...] = ("预算与资金", "风控", "交易成本", "执行与条件单", "模拟仓")


def overrides_path() -> Path:
    """覆盖文件路径；测试可用 AFC_SETTINGS_OVERRIDES 指到临时目录。"""
    raw = os.environ.get("AFC_SETTINGS_OVERRIDES", "").strip()
    return Path(raw) if raw else DEFAULT_OVERRIDES_PATH


def _flatten(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (data or {}).items():
        dotted = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            out.update(_flatten(value, dotted))
        else:
            out[dotted] = value
    return out


def _nest(flat: dict[str, Any]) -> dict[str, Any]:
    nested: dict[str, Any] = {}
    for dotted, value in flat.items():
        node = nested
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return nested


def _coerce(field: EditableField, value: Any) -> Any:
    if field.kind == "bool":
        if not isinstance(value, bool):
            raise SettingsOverrideError(f"{field.label} 必须是 true/false")
        return value
    if isinstance(value, bool) or value is None:
        raise SettingsOverrideError(f"{field.label} 必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise SettingsOverrideError(f"{field.label} 必须是数字，收到 {value!r}") from exc
    if field.kind == "int":
        if abs(number - round(number)) > 1e-9:
            raise SettingsOverrideError(f"{field.label} 必须是整数，收到 {value!r}")
        number = float(round(number))
    if field.minimum is not None and number < field.minimum:
        raise SettingsOverrideError(f"{field.label} 不能小于 {field.minimum:g}")
    if field.maximum is not None and number > field.maximum:
        raise SettingsOverrideError(f"{field.label} 不能大于 {field.maximum:g}")
    return int(number) if field.kind == "int" else float(number)


def load_overrides(path: Path | str | None = None) -> dict[str, Any]:
    """读取并过滤覆盖文件（只保留白名单键、只做类型/范围校验）。

    未知键会被忽略（字段改名后旧文件不应让程序起不来），非法值直接报错
    ——静默丢弃非法值会让用户以为已经生效。
    """
    target = Path(path) if path else overrides_path()
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SettingsOverrideError(f"读取 {target} 失败：{exc}") from exc
    if not isinstance(raw, dict):
        raise SettingsOverrideError(f"{target} 的顶层必须是 JSON 对象")
    flat: dict[str, Any] = {}
    for key, value in _flatten(raw).items():
        field = FIELD_BY_KEY.get(key)
        if field is None:
            continue
        flat[key] = _coerce(field, value)
    return _nest(flat)


def effective_values(settings: Any) -> dict[str, Any]:
    """从 AppSettings 读白名单字段的当前值。"""
    values: dict[str, Any] = {}
    for field in FIELDS:
        node: Any = settings
        ok = True
        for part in field.key.split("."):
            if isinstance(node, dict):
                if part not in node:
                    ok = False
                    break
                node = node[part]
            elif hasattr(node, part):
                node = getattr(node, part)
            else:
                ok = False
                break
        if ok:
            values[field.key] = node
    return values


def snapshot(settings: Any) -> dict[str, Any]:
    """给设置页的完整快照：字段元数据 + 当前值 + 文件位置。"""
    path = overrides_path()
    return {
        "fields": [field.to_dict() for field in FIELDS],
        "groups": list(GROUP_ORDER),
        "values": effective_values(settings),
        "path": str(path),
        "exists": path.is_file(),
        "config_path": getattr(settings, "config_path", None),
        "restart_required": [field.key for field in FIELDS if field.restart_required],
    }


def save_overrides(changes: dict[str, Any], *, path: Path | str | None = None) -> dict[str, Any]:
    """把若干字段写入覆盖文件（其余字段保持不变）。返回写入后的嵌套字典。"""
    if not isinstance(changes, dict) or not changes:
        raise SettingsOverrideError("没有要保存的参数")
    target = Path(path) if path else overrides_path()
    current = _flatten(load_overrides(target))
    for key, value in changes.items():
        field = FIELD_BY_KEY.get(key)
        if field is None:
            raise SettingsOverrideError(f"不支持的参数：{key}")
        current[key] = _coerce(field, value)
    nested = _nest(current)
    _write(target, nested)
    return nested


def clear_overrides(keys: list[str] | None = None, *, path: Path | str | None = None) -> dict[str, Any]:
    """清除覆盖：keys 为空 = 删除整个覆盖文件，否则只删这些键。"""
    target = Path(path) if path else overrides_path()
    if not keys:
        if target.is_file():
            target.unlink()
        return {}
    current = _flatten(load_overrides(target))
    for key in keys:
        current.pop(key, None)
    nested = _nest(current)
    if nested:
        _write(target, nested)
    elif target.is_file():
        target.unlink()
    return nested


def apply_overrides(settings: Any, overrides: dict[str, Any] | None) -> Any:
    """把覆盖层合并到一个 AppSettings 副本上并重新校验。"""
    data = overrides or {}
    if not data:
        return settings
    from app.config import AppSettings

    merged = settings.model_dump()
    flat = _flatten(data)
    for key, value in flat.items():
        field = FIELD_BY_KEY.get(key)
        if field is not None:
            value = _coerce(field, value)
        node = merged
        parts = key.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    fresh = AppSettings(**merged)
    fresh.config_path = getattr(settings, "config_path", None)
    return fresh


def _write(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, target)


__all__ = [
    "EditableField",
    "FIELDS",
    "GROUP_ORDER",
    "SettingsOverrideError",
    "apply_overrides",
    "clear_overrides",
    "effective_values",
    "load_overrides",
    "overrides_path",
    "save_overrides",
    "snapshot",
]
