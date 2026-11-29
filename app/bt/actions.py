"""已核实的公司行动。阶梯因子仅用于发现缺项，不能反推现金或份数。"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path


@dataclass(frozen=True)
class CorporateAction:
    code: str
    asset_type: str
    ex_date: date
    pay_date: date
    cash_per_share: float
    share_ratio: float
    source: str


def load_actions(path: Path) -> list[CorporateAction]:
    if not path.is_file():
        return []
    actions = []
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for line, row in enumerate(csv.DictReader(stream), start=2):
            try:
                ex_date = date.fromisoformat(row["ex_date"])
                pay_date = date.fromisoformat(row["pay_date"] or row["ex_date"])
                action = CorporateAction(
                    row["code"], row["asset_type"], ex_date, pay_date,
                    float(row["cash_per_share"] or 0), float(row["share_ratio"] or 1),
                    row["source"].strip(),
                )
                key = action.code, action.asset_type, ex_date
                if (key in seen or not action.source or pay_date < ex_date
                        or not math.isfinite(action.cash_per_share) or action.cash_per_share < 0
                        or not math.isfinite(action.share_ratio) or action.share_ratio < 0
                        or (action.share_ratio == 0 and not action.cash_per_share)
                        or (action.cash_per_share and not row["pay_date"])
                        or (not action.cash_per_share and action.share_ratio == 1)
                        or action.asset_type not in {"etf", "stock"}):
                    raise ValueError
            except (TypeError, KeyError, ValueError) as exc:
                raise ValueError(f"公司行动第 {line} 行无效或重复") from exc
            actions.append(action)
            seen.add(key)
    return actions
