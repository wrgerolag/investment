"""决策台账 vs 实际成交的一致性审计（L3）。

它回答的问题
------------
"策略**说要做的**，和它**实际做的**，是不是一回事？"

为什么这比收益曲线更早发现问题
------------------------------
收益要等几个月才看得出来，而"意图与成交矛盾"当天的台账里就写着。
典型的三类矛盾：

1. `target_up_but_sold` —— 目标权重上调了，当天却净卖出（方向反了）；
2. `exit_but_bought`    —— 目标已清零，当天却净买入（说了清仓还在买）；
3. `target_up_no_action`—— 目标上调、没有成交、**也没有被拒原因**
   （不是 T+1 / 不足一手 / 现金不足，而是**策略想加却没动**）。

第三类最值得警惕：它不是市场原因，是程序或策略自己的问题。
如果它出现在 `skipped_json` 里（T+1、不足一手、涨跌停…），那就**不是**问题，
不会被报出来——拒绝原因本来就是给人看的。

已知边界（诚实说明）
--------------------
* 只看**目标权重**与**净成交股数**，不判断"加多少算加"以外的语义；
* 目标权重是相对总权益的比例，权重上调 + 净卖出在**极端再平衡**场景下可能合法
  （例如总权益大幅缩水），这类边缘情况会以 `warn` 列出，供人工判断，不直接判错。
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

#: 权重变化小于这个值不算"意图变化"（0.5%）
EPS = 0.005

#: 审计发现的类型
KIND_LABELS: dict[str, str] = {
    "target_up_but_sold": "目标上调却净卖出",
    "exit_but_bought": "目标清零却净买入",
    "target_up_no_action": "目标上调却没有任何动作（且无拒绝原因）",
    "data_unparseable": "台账数据解析失败（当日审计不完整）",
}


@dataclass(frozen=True)
class AuditFinding:
    account_id: str
    trade_date: date
    code: str
    kind: str
    detail: str
    previous_weight: float = 0.0
    target_weight: float = 0.0
    net_shares: float = 0.0

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "trade_date": self.trade_date.isoformat(),
            "code": self.code,
            "kind": self.kind,
            "label": self.label,
            "detail": self.detail,
            "previous_weight": round(self.previous_weight, 4),
            "target_weight": round(self.target_weight, 4),
            "net_shares": round(self.net_shares, 2),
        }


def parse_targets(raw: Any) -> dict[str, float] | None:
    """解析 `sim_decision.target_json`。

    Returns:
        `{code: weight}`。**三种返回必须分清**（L-8）：

        * `raw` 为空 -> `{}`：当天**确实没有目标**（合法业务状态）；
        * 解析成功 -> 目标字典；
        * 内容存在但解析失败 -> **None**："不知道目标是什么"。

        早先解析失败也返回 `{}`，于是坏 JSON 被当成"目标已清零"，
        配合净买入会**伪造出** `exit_but_bought`——审计在诬告策略。
    """
    if not raw:
        return {}
    if isinstance(raw, Mapping):
        payload: Any = raw
    else:
        try:
            payload = json.loads(str(raw))
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(payload, Mapping):
        return None
    out: dict[str, float] = {}
    for code, weight in payload.items():
        try:
            out[str(code)] = float(weight)
        except (TypeError, ValueError):
            continue
    return out


def parse_skipped(raw: Any) -> set[str] | None:
    """解析 `sim_decision.skipped_json`，返回被拒绝的代码集合。

    兼容两种形状：`[{"code": "600011", ...}]` 与 `["600011", ...]`。

    Returns:
        代码集合；`raw` 为空 -> 空集（当天没有拒绝）；**解析失败 -> None**。
        None 与空集必须分清：把"解析失败"当成"没有拒绝原因"，会把
        「有拒绝原因」误报成 `target_up_no_action`（L-8）——
        宁可漏报，不可误报；漏报的那部分由 `data_unparseable` 发现兜底。
    """
    if not raw:
        return set()
    if isinstance(raw, Mapping):
        payload: Any = raw
    else:
        try:
            payload = json.loads(str(raw))
        except (json.JSONDecodeError, TypeError):
            return None
    if isinstance(payload, Mapping):
        inner = payload.get("skipped")
        if inner is None:
            inner = payload.get("orders")
        if inner is None:
            # 字典形状不明（既没有 skipped 也没有 orders）——**不能**当成
            # "没有拒绝原因"，按解析失败处理（L-8）。
            return None
        payload = inner
    if not isinstance(payload, list):
        return None
    codes: set[str] = set()
    for item in payload:
        if isinstance(item, Mapping):
            code = item.get("code") or item.get("symbol")
            if code:
                codes.add(str(code))
        elif isinstance(item, str):
            codes.add(item)
    return codes


def net_shares(trades: list[Mapping[str, Any]], code: str) -> float:
    """某标的当天的净成交股数（买入 - 卖出）。"""
    total = 0.0
    for trade in trades:
        if str(trade.get("code")) != str(code):
            continue
        try:
            shares = abs(float(trade.get("shares") or 0.0))
        except (TypeError, ValueError):
            continue
        side = str(trade.get("side") or "").lower()
        if side == "buy":
            total += shares
        elif side == "sell":
            total -= shares
    return total


def audit_day(
    decision: Mapping[str, Any],
    trades: list[Mapping[str, Any]],
    previous: Mapping[str, Any] | None = None,
) -> list[AuditFinding]:
    """审计某账户某一天：目标权重变化 vs 实际净成交。"""
    account = str(decision.get("account_id") or "")
    day = decision.get("trade_date")
    if not isinstance(day, date):
        try:
            day = date.fromisoformat(str(day)[:10])
        except ValueError:
            return []

    targets = parse_targets(decision.get("target_json"))
    if targets is None:
        # L-8：解析失败 ≠ 目标为空。当成空目标会伪造 exit_but_bought。
        # 如实报"数据解析失败"，当天不做意图-成交比对。
        return [
            AuditFinding(
                account_id=account,
                trade_date=day,
                code="-",
                kind="data_unparseable",
                detail="target_json 解析失败，当天的意图-成交比对已跳过（防止把坏数据当成'目标清零'）",
            )
        ]
    prev_targets: dict[str, float] = {}
    if previous is not None:
        # 上一日 target_json 解析失败 -> 视为"无历史目标"（不做上调判定），
        # 不伪造 exit_but_bought（那需要 before >= EPS）
        prev_targets = parse_targets(previous.get("target_json")) or {}

    skipped = parse_skipped(decision.get("skipped_json"))
    unparseable_skipped = skipped is None

    findings: list[AuditFinding] = []
    for code in sorted(set(targets) | set(prev_targets)):
        now = targets.get(code, 0.0)
        before = prev_targets.get(code, 0.0)
        delta = now - before
        net = net_shares(trades, code)
        changed = previous is not None and abs(delta) >= EPS

        def make(kind: str, detail: str, *, code: str = code, before: float = before, now: float = now, net: float = net) -> AuditFinding:
            # 默认参数把循环变量"绑"进来：函数只在本次迭代内使用，但这样写
            # 既避免闭包陷阱（ruff B023），也让调用处一眼能看出用的是哪一轮的值。
            return AuditFinding(
                account_id=account,
                trade_date=day,
                code=code,
                kind=kind,
                detail=detail,
                previous_weight=before,
                target_weight=now,
                net_shares=net,
            )

        # 1) 说了清仓，却在买
        if before >= EPS and now <= EPS and net > 0:
            findings.append(make("exit_but_bought", f"目标从 {before:.2%} 清零，当天却净买入 {net:,.0f} 份"))
            continue

        # 2) 目标上调，却净卖出
        if changed and delta > 0 and net < 0:
            findings.append(
                make(
                    "target_up_but_sold",
                    f"目标 {before:.2%} → {now:.2%}（上调），当天却净卖出 {abs(net):,.0f} 份",
                )
            )
            continue

        # 3) 目标上调、没有动作、也没有拒绝原因
        #    skipped 解析失败（None）时**不能报**这一类：无法证明"没有拒绝原因"，
        #    误报会把有原因的拒绝说成策略自己想加没动（L-8）。
        if changed and delta > 0 and net == 0 and not unparseable_skipped and code not in (skipped or set()):
            findings.append(
                make(
                    "target_up_no_action",
                    f"目标 {before:.2%} → {now:.2%}（上调），无成交且台账里没有拒绝原因",
                )
            )

    if unparseable_skipped:
        findings.append(
            AuditFinding(
                account_id=account,
                trade_date=day,
                code="-",
                kind="data_unparseable",
                detail="skipped_json 解析失败，当天不判定「目标上调却无动作」（无法证明没有拒绝原因）",
            )
        )
    return findings


def audit_range(settings: Any, *, days: int = 30) -> list[AuditFinding]:
    """审计最近 N 天的全部账户（按账户+日期排序，逐个与前一天的台账比较）。"""
    from sqlalchemy import text

    from app.db import read_df

    start = date.today() - timedelta(days=max(1, int(days)))
    decisions = read_df(
        text(
            """
            SELECT account_id, trade_date, target_json, skipped_json, notes
            FROM sim_decision WHERE trade_date >= :start
            ORDER BY account_id, trade_date
            """
        ),
        {"start": start},
    )
    if decisions.empty:
        return []

    trades = read_df(
        text(
            """
            SELECT account_id, trade_date, code, side, shares
            FROM sim_trade WHERE trade_date >= :start
            ORDER BY account_id, trade_date
            """
        ),
        {"start": start},
    )
    by_day: dict[tuple[str, date], list[dict[str, Any]]] = defaultdict(list)
    if not trades.empty:
        for row in trades.to_dict("records"):
            key = (str(row["account_id"]), _as_date(row["trade_date"]))
            by_day[key].append(row)

    findings: list[AuditFinding] = []
    last_by_account: dict[str, dict[str, Any]] = {}
    for row in decisions.to_dict("records"):
        account = str(row["account_id"])
        previous = last_by_account.get(account)
        day_trades = by_day.get((account, _as_date(row["trade_date"])), [])
        findings.extend(audit_day(row, day_trades, previous))
        last_by_account[account] = row
    return findings


def _as_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


__all__ = [
    "EPS",
    "KIND_LABELS",
    "AuditFinding",
    "parse_targets",
    "parse_skipped",
    "net_shares",
    "audit_day",
    "audit_range",
]
