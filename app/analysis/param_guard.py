"""参数一致性闸门：让「验证的是一套、跑的是另一套」无法再静默发生。

背景
----
``scripts/admission_report.py`` 会把训练段选出的参数写进
``data/selected_params.json``，并给出准入三态结论；生产实际跑的是
``config.yaml`` 的 ``simulation.accounts[].params``。两者不一致本身不是 bug
（未准入的参数**本来就不该**自动上生产），真正的 bug 是 **没有任何地方披露
这件事**：页面照常渲染、日报照常出建议，用户以为验证结论已经生效。

本模块的职责
------------
1. 读出 selected / admission / config 三方状态；
2. 按准入结论给不一致定性：
   * ``pass`` + 不一致 → **blocking**（已验证通过却没回接，必须修）；
   * ``insufficient`` / ``reject`` + 不一致 → **expected**（未准入，不回接是对的，
     但要显式说明「为什么没生效」）；
   * 准入报告缺失 → **unknown**（不可判定，按需人工确认）；
3. 检查各模拟账户的标的池是否小到「参数不可识别」（例如 2 只 ETF 时
   ``top_n`` / ``switch_buffer`` 多档结果完全相同）；
4. 只读，**绝不自动改写 config.yaml**——自动回接会把未经独立样本外验证的
   过拟合解直接推上生产，比不一致更危险。

口径
----
* 只比较 ``selected_params.params`` 里出现的键；生产配置未显式设置的键
  记为 ``missing``（可能取策略默认值），不当作一致。
* ``data/*.json`` 缺失时如实返回 ``available=False``，不猜。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from loguru import logger

from app.analysis.admission import DEFAULT_CONFIG_PATH, selected_vs_config
from app.config import AppSettings

#: 少于该数量的标的池视为「参数不可识别」的观察下限。
#: 5 只是经验值：top_n=2 + 现金/防守腿至少还要有 3 个可替换候选，
#: 否则「切换」这件事根本没有发生空间（C 账户 top_n/switch_buffer
#: 多档结果完全相同已实证）。
MIN_POOL_FOR_IDENTIFIABILITY = 5

#: 准入报告超过该天数视为过期（研究产物会随数据更新失效）。
ADMISSION_STALE_DAYS = 45

#: 前向纸面晋级的最低天数（交易日，约 6 个月）。
#: 政策：**前向纸面是唯一晋级通道**——准入统计（DSR/置换检验）只能证明
#: 「训练段没被噪声骗」，不能证明参数在真实未来仍然有效；holdout 已被消费，
#: 唯一干净的样本外就是 paper_tracking 逐日冻结的前向快照。
PROMOTION_MIN_PAPER_DAYS = 120

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SELECTED_PATH = ROOT / "data" / "selected_params.json"
DEFAULT_ADMISSION_PATH = ROOT / "data" / "admission_report.json"

#: severity 排序，便于前端挑最高级别展示。
SEVERITY_ORDER = {"ok": 0, "expected": 1, "unknown": 2, "blocking": 3}


@dataclass
class PoolWarning:
    """单个模拟账户的标的池充足度。"""

    account: str
    strategy: str
    universe_size: int
    min_required: int = MIN_POOL_FOR_IDENTIFIABILITY

    @property
    def adequate(self) -> bool:
        return self.universe_size >= self.min_required

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "strategy": self.strategy,
            "universe_size": self.universe_size,
            "min_required": self.min_required,
            "adequate": self.adequate,
            "message": (
                ""
                if self.adequate
                else (
                    f"{self.account} 标的池仅 {self.universe_size} 只"
                    f"（< {self.min_required}）：参数可能不可识别，"
                    "top_n / switch_buffer 等档位差异不能当作有效结论。"
                )
            ),
        }


@dataclass
class PromotionGate:
    """前向纸面晋级闸门：参数要上生产，先过纸面。"""

    required_days: int = PROMOTION_MIN_PAPER_DAYS
    covered_days: int | None = None
    paper_start: str | None = None
    lag_trading_days: int | None = None
    available: bool = False
    message: str = ""

    @property
    def ready(self) -> bool:
        return self.available and self.covered_days is not None and self.covered_days >= self.required_days

    def to_dict(self) -> dict[str, Any]:
        covered = "未知" if self.covered_days is None else str(self.covered_days)
        return {
            "required_days": self.required_days,
            "covered_days": self.covered_days,
            "paper_start": self.paper_start,
            "lag_trading_days": self.lag_trading_days,
            "available": self.available,
            "ready": self.ready,
            "message": self.message
            or (
                f"前向纸面 {covered}/{self.required_days} 天："
                + (
                    "已达晋级天数（是否回接仍需人工复核滞后与缺口）。"
                    if self.ready
                    else "未满晋级天数，训练段最优参数不得回接生产——前向纸面是唯一晋级通道。"
                )
            ),
        }


@dataclass
class ParamConsistencyReport:
    """参数一致性 + 池子充足度的只读快照。"""

    checked_at: str
    available: bool
    severity: str
    admission_verdict: str | None
    admission_label: str | None
    admission_generated_at: str | None
    selected_generated_at: str | None
    n_mismatches: int
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    missing_params: list[dict[str, Any]] = field(default_factory=list)
    ineffective_params: list[dict[str, Any]] = field(default_factory=list)
    pool_warnings: list[PoolWarning] = field(default_factory=list)
    promotion: PromotionGate = field(default_factory=PromotionGate)
    notes: list[str] = field(default_factory=list)
    config_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "available": self.available,
            "severity": self.severity,
            "admission_verdict": self.admission_verdict,
            "admission_label": self.admission_label,
            "admission_generated_at": self.admission_generated_at,
            "selected_generated_at": self.selected_generated_at,
            "n_mismatches": self.n_mismatches,
            "mismatches": self.mismatches,
            "missing_params": self.missing_params,
            "ineffective_params": self.ineffective_params,
            "pool_warnings": [w.to_dict() for w in self.pool_warnings],
            "promotion": self.promotion.to_dict(),
            "notes": self.notes,
            "config_path": self.config_path,
            "all_in_effect": self.n_mismatches == 0,
        }


def _load_json(path: Path) -> dict[str, Any] | None:
    """读 JSON；缺失/损坏返回 None（调用方据此判 ``available``）。"""
    try:
        if not path.exists():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # noqa: BLE001 - 读不到不该让页面 500
        logger.warning(f"参数一致性闸门：读取 {path} 失败：{exc}")
        return None
    return payload if isinstance(payload, dict) else None


def _admission_is_stale(generated_at: str | None) -> bool:
    if not generated_at:
        return True
    try:
        generated = date.fromisoformat(str(generated_at)[:10])
    except ValueError:
        return True
    return (date.today() - generated).days > ADMISSION_STALE_DAYS


def _pool_warnings(settings: AppSettings) -> list[PoolWarning]:
    """各模拟账户的标的池充足度（E-advice 的 universe 为空是设计如此，跳过）。"""
    warnings: list[PoolWarning] = []
    for account in settings.simulation.accounts:
        if account.strategy == "advice-follow":
            continue
        size = len(account.universe or [])
        warning = PoolWarning(
            account=account.id,
            strategy=account.strategy,
            universe_size=size,
        )
        if not warning.adequate:
            warnings.append(warning)
    return warnings


def _paper_status(settings: AppSettings) -> dict[str, Any] | None:
    """读前向纸面台账状态；失败返回 None（不可判定，不猜）。"""
    try:
        from app.analysis.paper_tracking import status as paper_status

        return paper_status(settings)
    except Exception as exc:  # noqa: BLE001 - 纸面状态缺失不该拖垮参数闸门
        logger.debug(f"前向纸面状态读取失败：{exc}")
        return None


def _promotion_gate(
    settings: AppSettings,
    *,
    injected: dict[str, Any] | None,
    unavailable: bool = False,
) -> PromotionGate:
    """构建晋级闸门；``injected`` 供测试注入，``unavailable`` 模拟读不到，生产读 paper_tracking。"""
    if unavailable:
        return PromotionGate(
            available=False,
            message="前向纸面状态不可读：无法确认晋级进度，按「不可回接」处理。",
        )
    payload = injected if injected is not None else _paper_status(settings)
    if payload is None:
        return PromotionGate(
            available=False,
            message="前向纸面状态不可读：无法确认晋级进度，按「不可回接」处理。",
        )
    covered = payload.get("covered_days")
    lag = payload.get("lag_trading_days")
    try:
        covered_days = int(covered) if covered is not None else None
    except (TypeError, ValueError):
        covered_days = None
    gate = PromotionGate(
        required_days=PROMOTION_MIN_PAPER_DAYS,
        covered_days=covered_days,
        paper_start=payload.get("paper_start"),
        lag_trading_days=int(lag) if lag is not None else None,
        available=True,
    )
    if gate.lag_trading_days is not None and gate.lag_trading_days > 5:
        gate.message = (
            f"前向纸面已落后 {gate.lag_trading_days} 个交易日未补："
            "快照不连续的「前向证据」不算数，先补台账再谈晋级。"
        )
    return gate


def check_param_consistency(
    settings: AppSettings,
    *,
    selected_path: Path | str | None = None,
    admission_path: Path | str | None = None,
    config_path: Path | str | None = None,
    paper_status_payload: dict[str, Any] | None = None,
    paper_unavailable: bool = False,
) -> ParamConsistencyReport:
    """构建只读一致性快照。

    Args:
        settings: 生效配置（用于池子充足度；E-advice 从 advice_follow 取）。
        selected_path / admission_path: 默认 ``data/selected_params.json`` /
            ``data/admission_report.json``，测试可注入。
        config_path: 默认用 ``settings.config_path``，其次项目根 ``config.yaml``。
    """
    selected_file = Path(selected_path) if selected_path else DEFAULT_SELECTED_PATH
    admission_file = Path(admission_path) if admission_path else DEFAULT_ADMISSION_PATH
    cfg = Path(config_path) if config_path else Path(settings.config_path or DEFAULT_CONFIG_PATH)

    selected = _load_json(selected_file)
    admission = _load_json(admission_file)

    notes: list[str] = []
    mismatches: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    ineffective: list[dict[str, Any]] = []
    config_compared = False

    if selected is None:
        notes.append(
            f"未找到 {selected_file.name}：无法比对训练段参数与生产配置"
            "（先跑 scripts/admission_report.py 生成）。"
        )
    else:
        try:
            consistency = selected_vs_config(selected.get("params") or {}, cfg)
            config_compared = True
        except Exception as exc:  # noqa: BLE001 - 配置缺失/损坏不该让页面 500
            logger.warning(f"参数一致性闸门：读取 {cfg} 失败：{exc}")
            notes.append(f"无法读取生产配置 {cfg}：{exc}；本次不判定是否一致。")
            consistency = {}
        mismatches = list(consistency.get("mismatches") or [])
        missing = [
            row
            for row in (consistency.get("rows") or [])
            if row.get("in_config") is False and row.get("param") != "*"
        ]
        ineffective = list(selected.get("ineffective_params") or [])
        if missing:
            notes.append(
                f"{len(missing)} 个被验证参数未在生产配置显式设置（可能取策略默认值），"
                "无法确认实际生效值。"
            )

    verdict = None
    label = None
    generated_at = None
    if admission is not None:
        block = admission.get("admission") or {}
        verdict = block.get("verdict")
        label = block.get("verdict_label")
        generated_at = admission.get("generated_at")
        if _admission_is_stale(generated_at):
            notes.append(
                f"准入报告生成于 {generated_at or '未知日期'}，已超过 "
                f"{ADMISSION_STALE_DAYS} 天：结论可能随数据更新失效，需重跑。"
            )
    else:
        notes.append(
            f"未找到 {admission_file.name}：无法判定参数是否已准入，"
            "不一致按「需人工确认」处理。"
        )

    # 晋级闸门：训练段/准入统计说了不算，前向纸面说了才算。
    promotion = _promotion_gate(
        settings, injected=paper_status_payload, unavailable=paper_unavailable
    )

    # 定性：不一致到底是不是问题，取决于准入结论 + 前向纸面进度。
    if selected is None or not config_compared:
        # 没有训练段参数记录/配置读不出来，就无法断言「一致」——宁可说不可判定，
        # 也不能把「没检查」伪装成「没问题」。
        severity = "unknown"
    elif not mismatches:
        severity = "ok"
    elif verdict == "pass" and promotion.ready:
        severity = "blocking"
        notes.insert(
            0,
            f"⚠️ 准入结论为「{label or '通过'}」且前向纸面已满 "
            f"{promotion.required_days} 天，但有 {len(mismatches)} 处已验证参数"
            "未回接生产配置——晋级通道已走完而结论没生效，必须回接或说明原因。",
        )
    elif verdict == "pass":
        # 准入通过但纸面未满：按「前向纸面是唯一晋级通道」的政策，
        # 不回接是预期行为，不是脱节。
        severity = "expected"
        notes.insert(
            0,
            f"{len(mismatches)} 处参数未回接生产，属预期：准入统计虽已通过"
            f"（{label or 'pass'}），但前向纸面仅 "
            f"{'未知' if promotion.covered_days is None else promotion.covered_days}"
            f"/{promotion.required_days} 天，晋级通道未走完。",
        )
    elif verdict in ("insufficient", "reject"):
        severity = "expected"
        notes.insert(
            0,
            f"{len(mismatches)} 处训练段最优参数未回接生产，属预期：准入结论为"
            f"「{label or verdict}」，未准入的参数不应自动上生产。"
            "待前向纸面（唯一晋级通道）积累足够证据后再回接。",
        )
    else:
        severity = "unknown"
        notes.insert(
            0,
            f"{len(mismatches)} 处参数未回接，但准入结论不可判定，需人工确认"
            "是否应生效。",
        )

    return ParamConsistencyReport(
        checked_at=date.today().isoformat(),
        available=selected is not None and admission is not None,
        severity=severity,
        admission_verdict=verdict,
        admission_label=label,
        admission_generated_at=generated_at,
        selected_generated_at=(selected or {}).get("generated_at"),
        n_mismatches=len(mismatches),
        mismatches=mismatches,
        missing_params=missing,
        ineffective_params=ineffective,
        pool_warnings=_pool_warnings(settings),
        promotion=promotion,
        notes=notes,
        config_path=str(cfg),
    )


def format_report_text(report: ParamConsistencyReport) -> str:
    """CLI/日志用的人读文本（不依赖 rich/typer，便于测试）。"""
    lines = [
        f"检查日期：{report.checked_at}",
        f"准入结论：{report.admission_label or '（无准入报告）'}"
        f"（生成于 {report.admission_generated_at or '未知'}）",
        f"参数一致性：{report.n_mismatches} 处未回接 / 严重度 {report.severity}",
        f"晋级闸门：{report.promotion.to_dict()['message']}",
    ]
    for row in report.mismatches:
        lines.append(
            f"  - {row.get('account')}.{row.get('param')}: "
            f"selected={row.get('selected')} config={row.get('config')}"
        )
    for warning in report.pool_warnings:
        lines.append(f"  ! {warning.to_dict()['message']}")
    for note in report.notes:
        lines.append(f"  · {note}")
    return "\n".join(lines)
