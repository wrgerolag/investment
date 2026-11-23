"""标的身份（AssetKey）——判断「这是什么资产」的唯一入口。

问题
----
A 股、ETF、指数、场外基金的代码都是 6 位数字，**跨类型重码是真实存在的**：

* 000001 = 平安银行（stock） + 华夏成长混合（fund） + 上证指数（index）
* 000905 = 中证 500 指数（index，adjust=none） + 厦门港务（stock，adjust=qfq）

历史上每个调用方自己猜：config.yaml 的四张自选列表、instruments 名片、
「数据落在 daily_bars 还是 fund_nav」、内置 INDEX_NAMES，
四套证据各自的优先级不同，结果就出现过同一只标的在不同页面被判成不同类型
（详见 REFACTOR-DESIGN D1、036 迁移）。

约定
----
1. asset 表（036 迁移）是「存在哪些身份」的唯一出处；
2. 本模块是「给定 code 与可选线索，返回哪一条身份」的唯一入口；
3. **歧义不当成意外**：多身份时按固定优先级（stock > etf > index > fund）挑，
   并且 is_ambiguous() 让调用方能主动问一句——而不是拿到一个随机结果；
4. 查库失败不炸上层：resolve_asset(..., allow_unknown=True) 会给出
   按优先级的兜底身份，调用方自己决定是否继续。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import text

from app.config import AppSettings, normalize_code
from app.db import read_df

logger = logging.getLogger(__name__)

#: 同一代码存在多条身份时的固定优先级（顺序即语义，不要随便改）。
#: 位置靠前者更「像可交易标的」：读行情默认按股票口径比按基金口径更安全。
ASSET_TYPE_PRIORITY: tuple[str, ...] = ("stock", "etf", "index", "fund")

ASSET_TYPES: frozenset[str] = frozenset(ASSET_TYPE_PRIORITY)


class AssetError(LookupError):
    """身份解析失败。"""


class UnknownAsset(AssetError):
    """asset 表里没有这条身份（可能是未登记的新代码）。"""

    def __init__(self, code: str, asset_type: str | None = None) -> None:
        self.code = code
        self.asset_type = asset_type
        super().__init__(
            f"未登记的标的身份：{code}" + (f"（{asset_type}）" if asset_type else "")
        )


class AmbiguousAsset(AssetError):
    """同一代码有多条身份，且调用方没有给出足够线索。"""

    def __init__(self, code: str, candidates: Sequence[AssetKey]) -> None:
        self.code = code
        self.candidates = tuple(candidates)
        names = "、".join(str(item) for item in self.candidates)
        super().__init__(f"{code} 有 {len(self.candidates)} 条身份：{names}，请指定 asset_type")


@dataclass(frozen=True, order=True)
class AssetKey:
    """一条标的身份。排序稳定，可直接当字典键。"""

    asset_type: str
    code: str

    def __post_init__(self) -> None:
        # frozen dataclass 的字段校验只能在 __post_init__ 里做
        if self.asset_type not in ASSET_TYPES:
            raise ValueError(f"未知资产类型：{self.asset_type}（可选 {sorted(ASSET_TYPES)}）")

    @property
    def is_fund(self) -> bool:
        """场外基金（净值口径），这也是 ETF-only 迁移要撤掉的那类。"""
        return self.asset_type == "fund"

    def __str__(self) -> str:
        return f"{self.asset_type}:{self.code}"

    @classmethod
    def parse(cls, raw: str) -> AssetKey:
        """解析 "stock:000001" 或裸代码（默认按股票）。"""
        text_value = (raw or "").strip()
        if not text_value:
            raise ValueError("空的标的身份")
        if ":" in text_value:
            asset_type, code = text_value.split(":", 1)
            return cls(asset_type.strip().lower(), normalize_code(code))
        return cls("stock", normalize_code(text_value))


_CACHE: dict[str, tuple[AssetKey, ...]] = {}
_CACHE_LOCK = threading.Lock()

_CANDIDATE_SQL = """
    SELECT asset_type FROM asset
    WHERE code = :code AND asset_type = ANY(:types)
    ORDER BY array_position(CAST(:types AS text[]), asset_type)
"""


def _load_candidates(code: str) -> tuple[AssetKey, ...]:
    """从 asset 表读候选身份（按优先级排序）。失败返回空元组。"""
    try:
        frame = read_df(text(_CANDIDATE_SQL), {"code": code, "types": list(ASSET_TYPE_PRIORITY)})
    except Exception as exc:  # noqa: BLE001 - 036 未落地 / 查库失败都不该炸调用方
        logger.debug(f"[身份] 查询 {code} 的候选身份失败：{exc}")
        return ()
    if frame is None or frame.empty:
        return ()
    seen: list[AssetKey] = []
    for value in frame["asset_type"].tolist():
        asset_type = str(value or "").strip().lower()
        if asset_type in ASSET_TYPES and asset_type not in {item.asset_type for item in seen}:
            seen.append(AssetKey(asset_type, code))
    order = {name: index for index, name in enumerate(ASSET_TYPE_PRIORITY)}
    seen.sort(key=lambda item: order[item.asset_type])
    return tuple(seen)


def candidates_for(
    code: str,
    *,
    settings: AppSettings | None = None,
    use_cache: bool = True,
    candidates: Iterable[AssetKey] | None = None,
) -> tuple[AssetKey, ...]:
    """返回该代码在注册表里的全部身份（按优先级排序）。"""
    del settings  # 保留形参：调用方不必区分「需不需要 settings」
    if candidates is not None:
        keys = [
            item if isinstance(item, AssetKey) else AssetKey.parse(str(item))
            for item in candidates
        ]
        order = {name: index for index, name in enumerate(ASSET_TYPE_PRIORITY)}
        return tuple(sorted(dict.fromkeys(keys), key=lambda item: order[item.asset_type]))

    normalized = normalize_code(code)
    if use_cache:
        with _CACHE_LOCK:
            cached = _CACHE.get(normalized)
        if cached is not None:
            return cached
    loaded = _load_candidates(normalized)
    with _CACHE_LOCK:
        _CACHE[normalized] = loaded
    return loaded


def is_ambiguous(
    code: str,
    *,
    settings: AppSettings | None = None,
    candidates: Iterable[AssetKey] | None = None,
) -> bool:
    """同一代码是否有多个身份（重码）。用于日志与前端提示，不改变取值。"""
    return len(candidates_for(code, settings=settings, candidates=candidates)) > 1


def resolve_asset(
    code: str,
    *,
    asset_type: str | None = None,
    settings: AppSettings | None = None,
    allow_unknown: bool = False,
    priority: Sequence[str] = ASSET_TYPE_PRIORITY,
    candidates: Iterable[AssetKey] | None = None,
) -> AssetKey:
    """解析标的身份。

    Args:
        code: 六位代码（600866.SH 这类后缀会被归一化）。
        asset_type: 调用方已确定的类型（来自持仓行、配置声明等）。给了就以它为准，
            但**仍要在注册表里登记过**，否则视为未登记（除非 allow_unknown）。
        allow_unknown: 允许返回注册表里没有的身份（按 priority 第一条兜底）。
            读路径用 True 更稳：找不到不该炸掉整个页面；写路径用 False 更严。
        priority: 多身份时的挑选顺序。默认 stock > etf > index > fund。
        candidates: 直接给定候选（测试/离线用），跳过查库。

    Raises:
        UnknownAsset: 没有登记且未允许兜底，或显式类型不在候选里。
        AmbiguousAsset: 多身份且 priority 里没有匹配项。
    """
    normalized = normalize_code(code)
    wanted = (asset_type or "").strip().lower() or None
    if wanted is not None and wanted not in ASSET_TYPES:
        raise ValueError(f"未知资产类型：{asset_type}")

    known = candidates_for(normalized, settings=settings, candidates=candidates)

    if wanted is not None:
        if wanted in {item.asset_type for item in known}:
            return AssetKey(wanted, normalized)
        if allow_unknown:
            return AssetKey(wanted, normalized)
        raise UnknownAsset(normalized, wanted)

    if not known:
        if allow_unknown:
            first = next((name for name in priority if name in ASSET_TYPES), "stock")
            return AssetKey(first, normalized)
        raise UnknownAsset(normalized)

    for name in priority:
        for item in known:
            if item.asset_type == name:
                return item
    raise AmbiguousAsset(normalized, known)


def resolve_asset_or_none(
    code: str,
    *,
    settings: AppSettings | None = None,
    candidates: Iterable[AssetKey] | None = None,
) -> AssetKey | None:
    """解析失败时返回 None 的宽松版本（读路径常用）。"""
    try:
        return resolve_asset(code, settings=settings, allow_unknown=False, candidates=candidates)
    except (AssetError, ValueError) as exc:
        logger.debug(f"[身份] 解析 {code} 身份失败：{exc}")
        return None


def clear_cache(code: str | None = None) -> int:
    """清空身份缓存（登记新标的、切换类型后应调用）。"""
    with _CACHE_LOCK:
        if code is None:
            count = len(_CACHE)
            _CACHE.clear()
            return count
        return 1 if _CACHE.pop(normalize_code(code), None) is not None else 0
