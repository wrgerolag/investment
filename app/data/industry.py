"""行业分类的 point-in-time 读取层。

为什么先有读取层，而不是直接做行业中性化
--------------------------------------
U5 要做「行业中性化」，前提是**每根历史 K 线都知道当时的行业归属**。
行业归属是会变的（重组、借壳、主业变更、申万分类改版），而公开接口
（东财/申万）几乎只给**当前**快照。把今天的行业贴到 2020 年的股票上，
等于用未来的信息做分组——这是最隐蔽的前视偏差：回测会变好看，
因为模型"提前知道"了哪些股票后来被归进强势行业。

所以本模块的做法是：
* 只承认带 ``asof`` 日期的快照，并**在读取时强制校验使用日期**；
* 早于 ``asof`` 的日期一律抛 `IndustryLookaheadError`，不做"尽力而为"的降级——
  静默降级正是前视偏差进入回测的通道；
* 想用于历史，只有一条路：**持续向前累计快照**（每天/每周存一份），
  攒够之后 ``asof`` 才会前移。这也是 `scripts/probe_industry_history.py`
  要回答的问题：能不能直接拿到历史成分变更？拿不到，就只能从现在开始攒。

数据格式（``data/industry_map.json``）
------------------------------------
::

    {
      "schema_version": 1,
      "asof": "2026-11-23",
      "source": "akshare:stock_board_industry_name_em+cons",
      "by_code": {"600000": "银行", "000001": "银行"},
      "note": "当前快照；仅可用于 asof 之后的日期"
    }

``by_code`` 只存行业名，不存层级——层级（一级/二级/三级）会随分类标准
变化，存进来反而制造"看起来很精确"的假象。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATH = ROOT / "data" / "industry_map.json"
SCHEMA_VERSION = 1


class IndustryLookaheadError(RuntimeError):
    """在快照生效日之前使用行业分类（前视偏差）。"""


def _parse_day(value: object) -> date:
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        raise ValueError("行业快照缺少 asof 日期")
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:  # noqa: TRY003 - 明确告诉调用方哪个值坏了
        raise ValueError(f"无法解析行业快照 asof={value!r}（需要 YYYY-MM-DD）") from exc


@dataclass(frozen=True)
class IndustryMap:
    """一份行业快照：``asof`` 当天各代码的行业归属。

    冻结（frozen）是刻意的：快照一旦建立就不该被原地修改，
    否则「同一份 JSON 两次跑出不同回测」会成为无法复现的黑洞。
    """

    asof: date
    by_code: Mapping[str, str] = field(default_factory=dict)
    source: str = ""
    note: str = ""

    # ---- 基本查询 -----------------------------------------------------
    def __len__(self) -> int:
        return len(self.by_code)

    @property
    def industries(self) -> tuple[str, ...]:
        """快照里出现过的行业名（去重、排序，便于稳定输出）。"""
        return tuple(sorted({v for v in self.by_code.values() if v}))

    def industry_of(self, code: str) -> str | None:
        return self.by_code.get(str(code or "").strip())

    def mapping(self, codes: Iterable[str]) -> dict[str, str]:
        """只取给定代码里能查到行业的那些（查不到的不编造）。"""
        out: dict[str, str] = {}
        for code in codes:
            value = self.industry_of(code)
            if value:
                out[str(code)] = value
        return out

    # ---- 前视闸门 -----------------------------------------------------
    def usable_on(self, day: date) -> bool:
        """快照能否用于 ``day``：只有 day >= asof 才可以。"""
        return _parse_day(day) >= self.asof

    def assert_usable(self, day: date) -> None:
        """不满足 PIT 条件时抛 `IndustryLookaheadError`，并给出可执行的修复方向。"""
        target = _parse_day(day)
        if target >= self.asof:
            return
        raise IndustryLookaheadError(
            f"行业快照 asof={self.asof.isoformat()} 不能用于 {target.isoformat()}："
            "那是未来信息。要么把回测区间限制在 asof 之后，要么积累历史快照"
            "（scripts/probe_industry_history.py 会报告当前数据源是否支持历史成分）。"
        )

    # ---- 落盘 / 读取 ---------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "asof": self.asof.isoformat(),
            "source": self.source,
            "by_code": dict(sorted(self.by_code.items())),
            "n_instruments": len(self.by_code),
            "note": self.note
            or "当前快照；仅可用于 asof 及之后的日期（更早日期会抛 IndustryLookaheadError）",
        }

    def save(self, path: Path | None = None) -> Path:
        target = path or DEFAULT_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return target

    @classmethod
    def from_dict(cls, payload: Mapping) -> IndustryMap:
        by_code = {
            str(code): str(name)
            for code, name in dict(payload.get("by_code") or {}).items()
            if str(name or "").strip()
        }
        return cls(
            asof=_parse_day(payload.get("asof")),
            by_code=by_code,
            source=str(payload.get("source") or ""),
            note=str(payload.get("note") or ""),
        )

    @classmethod
    def load(cls, path: Path | None = None) -> IndustryMap | None:
        """读取快照；文件不存在返回 None（调用方自己决定降级方式）。"""
        target = path or DEFAULT_PATH
        if not target.is_file():
            return None
        return cls.from_dict(json.loads(target.read_text(encoding="utf-8")))

    @classmethod
    def build(
        cls,
        by_code: Mapping[str, str],
        *,
        asof: date,
        source: str = "",
        note: str = "",
    ) -> IndustryMap:
        # 代码为空或行业名为空的行一律丢掉：留着只会让 `industries` 里多一个
        # 空字符串，看似"有分类"实则不可用。
        clean = {
            str(k).strip(): str(v).strip()
            for k, v in by_code.items()
            if str(k or "").strip() and str(v or "").strip()
        }
        return cls(asof=_parse_day(asof), by_code=clean, source=source, note=note)


def load_industry_map(path: Path | None = None) -> IndustryMap | None:
    """便捷入口：等价于 `IndustryMap.load`。"""
    return IndustryMap.load(path)


__all__ = [
    "DEFAULT_PATH",
    "SCHEMA_VERSION",
    "IndustryLookaheadError",
    "IndustryMap",
    "load_industry_map",
]
