"""真实账本：交割单 CSV 解析与校验。

列契约（与 `docs/real-use.md` 一致）：

    event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id

设计取舍：

* **只认 canonical 列名**。券商列名差异由用户先转成本模板（后续可加 per-broker
  映射，见 `docs/design/real-ledger.md` §5.1），解析器不做模糊匹配——
  模糊匹配在账本上等于猜，猜错一条就整本失真。
* **不静默丢弃坏行**。任何一行不合格都进 `issues`，由调用方决定「整批拒绝」
  还是「只导好行」。默认整批拒绝（账本宁可不导，不可错导）。
* **编码**：先按 utf-8-sig 读（兼容 Excel 导出的 BOM），失败再退 GBK
  ——券商导出的 CSV 在中文 Windows 上多数是 GBK。
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path

#: 允许的事件类型。与迁移 042 的 CHECK 约束必须一致。
KINDS = (
    "deposit",   # 入金（外部资金流入）
    "withdraw",  # 出金（外部资金流出）
    "buy",       # 买入
    "sell",      # 卖出
    "dividend",  # 分红（内部收益，不是外部现金流）
    "interest",  # 利息
    "fee",       # 单独计的费用
    "adjust",    # 持仓校准（送转/拆分，只改股数不动现金）
)

#: 需要代码/数量/价格的类型。
TRADE_KINDS = ("buy", "sell")
#: 计入「外部现金流」的类型（TWR/IRR 用这个，分红不算外部流入）。
EXTERNAL_KINDS = ("deposit", "withdraw")

REQUIRED_COLUMNS = ("event_id", "date", "kind")


@dataclass(slots=True)
class LedgerEvent:
    """一条标准化后的事件。"""

    event_id: str
    event_date: date
    kind: str
    code: str | None = None
    asset_type: str | None = None
    shares: float = 0.0
    price: float = 0.0
    fee: float = 0.0
    amount: float = 0.0
    plan_id: str | None = None
    broker_time: time | None = None
    broker_sequence: int | None = None
    opening_date: date | None = None

    @property
    def cash_delta(self) -> float:
        """对现金的影响（正=流入）。成交的费用并入。"""
        if self.kind in ("deposit", "dividend", "interest"):
            return self.amount
        if self.kind in ("withdraw", "fee"):
            return -self.amount
        if self.kind == "buy":
            return -(self.shares * self.price) - self.fee
        if self.kind == "sell":
            return self.shares * self.price - self.fee
        return 0.0  # adjust or opening position


@dataclass(slots=True)
class Issue:
    """一条不合格的输入。"""

    row: int
    field: str
    message: str

    def as_text(self) -> str:
        return f"第 {self.row} 行 [{self.field}] {self.message}"


@dataclass(slots=True)
class ParseResult:
    events: list[LedgerEvent] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    duplicates_in_file: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues


def _to_float(raw: str | None, *, row: int, field_name: str, issues: list[Issue]) -> float:
    text = (raw or "").strip().replace(",", "")
    if not text:
        return 0.0
    try:
        value = float(text)
        if not math.isfinite(value):
            raise ValueError
        return value
    except ValueError:
        issues.append(Issue(row, field_name, f"不是数字：{raw!r}"))
        return 0.0


def _to_date(raw: str | None, *, row: int, issues: list[Issue]) -> date | None:
    text = (raw or "").strip()
    if not text:
        issues.append(Issue(row, "date", "日期为空"))
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            from datetime import datetime

            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    issues.append(Issue(row, "date", f"日期格式不支持：{text!r}（用 YYYY-MM-DD）"))
    return None


def _normalise_code(raw: str | None) -> str | None:
    text = (raw or "").strip().upper()
    if not text:
        return None
    # 兼容 510300.SH / SH510300 两种写法
    if "." in text:
        text = text.split(".", 1)[0]
    if text.startswith(("SH", "SZ", "BJ")) and len(text) > 6:
        text = text[2:]
    return text.zfill(6) if text.isdigit() else text


def read_text(path: Path) -> str:
    """按 utf-8-sig → gbk 顺序解码；都失败就抛错（不猜）。"""
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"无法解码 {path}：既不是 UTF-8 也不是 GBK")


def parse_csv(path: Path) -> ParseResult:
    """解析交割单 CSV。任何一行不合格都记 issue，不抛异常。"""
    return parse_text(read_text(path))


def parse_text(source: str) -> ParseResult:
    reader = csv.DictReader(io.StringIO(source.lstrip("\ufeff")))
    result = ParseResult()

    header = [h.strip() for h in (reader.fieldnames or [])]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        # 表头不对就整批没法处理，直接返回
        result.issues.append(Issue(0, "header", f"缺少必需列：{missing}；实际表头 {header}"))
        return result

    seen: set[str] = set()
    # 从第 2 行（表头是第 1 行）开始计数，方便用户对着 Excel 找
    for offset, row in enumerate(reader, start=2):
        event_id = (row.get("event_id") or "").strip()
        if not event_id:
            result.issues.append(Issue(offset, "event_id", "流水号为空（账户内必须唯一）"))
            continue
        if event_id in seen:
            result.duplicates_in_file.append(event_id)
            result.issues.append(Issue(offset, "event_id", f"文件内重复：{event_id}"))
            continue
        seen.add(event_id)

        kind = (row.get("kind") or "").strip().lower()
        if kind == "withdrawal":
            kind = "withdraw"
        if kind not in KINDS:
            result.issues.append(Issue(offset, "kind", f"不支持的类型：{kind!r}，可选 {list(KINDS)}"))
            continue

        event_date = _to_date(row.get("date"), row=offset, issues=result.issues)
        if event_date is None:
            continue

        code = _normalise_code(row.get("code"))
        asset_type = (row.get("asset_type") or "").strip().lower() or None
        issue_count = len(result.issues)
        shares = _to_float(row.get("shares"), row=offset, field_name="shares", issues=result.issues)
        price = _to_float(row.get("price"), row=offset, field_name="price", issues=result.issues)
        fee = _to_float(row.get("fee"), row=offset, field_name="fee", issues=result.issues)
        amount = _to_float(row.get("amount"), row=offset, field_name="amount", issues=result.issues)

        if len(result.issues) != issue_count:
            continue
        if len(event_id) > 64 or fee < 0:
            result.issues.append(Issue(offset, "event_id/fee", "流水编号过长或费用为负"))
            continue
        if kind in (*TRADE_KINDS, "adjust") and (not code or len(code) != 6 or not code.isascii()
                                                  or not code.isdigit() or asset_type not in ("stock", "etf")):
            result.issues.append(Issue(offset, "code/asset_type", "需填写六位代码和 stock/etf 类型"))
            continue
        if kind in TRADE_KINDS:
            if not code:
                result.issues.append(Issue(offset, "code", "成交必须填代码"))
                continue
            if not asset_type:
                result.issues.append(Issue(offset, "asset_type", "成交必须填 stock/etf"))
                continue
            if shares <= 0:
                result.issues.append(Issue(offset, "shares", "成交数量必须为正"))
                continue
            if price <= 0:
                result.issues.append(Issue(offset, "price", "成交价必须为正"))
                continue
        elif kind == "adjust":
            if not code or shares == 0:
                result.issues.append(Issue(offset, "adjust", "校准必须填代码与股数增量"))
                continue
        else:
            if amount <= 0:
                result.issues.append(Issue(offset, "amount", "现金事件金额必须为正（方向由 kind 决定）"))
                continue

        try:
            broker_time = time.fromisoformat(row["broker_time"].strip()) if row.get("broker_time") else None
            broker_sequence = int(row["broker_sequence"]) if row.get("broker_sequence") else None
            if ((broker_time and broker_time.tzinfo is not None)
                    or (broker_sequence is not None and not 0 <= broker_sequence < 2**63)):
                raise ValueError
        except ValueError:
            result.issues.append(Issue(offset, "broker_time/broker_sequence", "使用北京时间 HH:MM:SS 及非负流水顺序号"))
            continue
        result.events.append(
            LedgerEvent(
                event_id=event_id,
                event_date=event_date,
                kind=kind,
                code=code,
                asset_type=asset_type,
                shares=shares,
                price=price,
                fee=fee,
                amount=amount,
                plan_id=(row.get("plan_id") or "").strip() or None,
                broker_time=broker_time, broker_sequence=broker_sequence,
            )
        )

    return result


def row_fingerprint(event: LedgerEvent) -> str:
    """没有券商流水号时，用关键字段生成稳定指纹（导入器兜底用）。"""
    text = "|".join(
        [
            event.event_date.isoformat(),
            event.kind,
            event.code or "",
            f"{event.shares:.4f}",
            f"{event.price:.6f}",
            f"{event.amount:.2f}",
        ]
    )
    return "fp-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def write_template(path: Path, rows: Iterable[dict[str, str]] | None = None) -> Path:
    """写出空的导入模板（带示例行），方便用户照着填。"""
    header = ["event_id", "date", "kind", "code", "asset_type", "shares", "price", "fee", "amount", "plan_id", "broker_time", "broker_sequence"]
    sample = rows or [
        {"event_id": "transfer-01", "date": "2026-11-27", "kind": "deposit", "amount": "20000"},
        {"event_id": "execution-01", "date": "2026-11-27", "kind": "buy",
         "code": "510300", "asset_type": "etf", "shares": "100", "price": "3.959", "fee": "5"},
        {"event_id": "dividend-01", "date": "2026-11-28", "kind": "dividend", "amount": "3"},
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=header)
        writer.writeheader()
        for row in sample:
            writer.writerow({k: row.get(k, "") for k in header})
    return path
