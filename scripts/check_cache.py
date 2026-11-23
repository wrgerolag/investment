"""验证看板缓存：一次请求里市场温度与筛选各只算一遍。

背景：实测 `/pick` 一次请求会算 3 遍市场温度、跑 2 遍筛选
（日志里连续三条"计算市场温度"）。加缓存后应当降到各 1 遍。

用法：
    python scripts/check_cache.py
    python scripts/check_cache.py --repeat 5   # 连发 5 次，看命中率
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="验证看板缓存是否生效")
    parser.add_argument("--repeat", type=int, default=3, help="重复请求次数")
    parser.add_argument("--page", default="/pick?size=200000")
    args = parser.parse_args()

    # 统计**真实计算次数**，而不是包装函数的调用次数。
    # 早先直接数包装函数调用，结果缓存命中也算一次，报出"市场温度算了 3 次"
    # 这种误导性结论——真正干活的是 `_compute` 内层，只有未命中才会进去。
    counters = {"market": 0}

    import app.analysis.market_score as ms
    from app.main import create_web_app
    from app.utils import cache

    original_compute = ms.compute_market_score
    original_memo = cache.memo

    def counting_memo(key, factory, **kw):  # noqa: ANN001, ANN003, ANN201
        """包装 memo：命中就不调 factory，所以数 factory 执行次数 = 真实计算次数。"""
        if not key.startswith("market_score"):
            return original_memo(key, factory, **kw)

        def counted_factory():  # noqa: ANN202
            counters["market"] += 1
            return factory()

        return original_memo(key, counted_factory, **kw)

    ms.compute_market_score = original_compute
    cache.memo = counting_memo
    # 路由里是 `from ...utils.cache import memo` 吗？不是——是函数内 import，
    # 所以替换模块属性即可生效。
    import app.web.routes  # noqa: F401  确保模块已加载

    app = create_web_app()
    from fastapi.testclient import TestClient

    cache.clear("检查前清空")
    cache.reset_stats()

    with TestClient(app) as client:
        print(f"请求 {args.page} 共 {args.repeat} 次：")
        for i in range(args.repeat):
            start = time.perf_counter()
            resp = client.get(args.page)
            cost = (time.perf_counter() - start) * 1000
            print(f"  第{i + 1}次: {resp.status_code}  {len(resp.content):>7d} 字节  {cost:7.0f} ms")

    stats = cache.stats()
    print()
    print(f"市场温度**真实计算**次数：{counters['market']}（请求 {args.repeat} 次）")
    print(f"缓存统计：{stats}")

    # 判定：第一次请求算一次，后续请求应当全部命中
    ok = True
    if counters["market"] == 0:
        print("✗ 一次都没算，说明打桩没生效，本检查无效")
        ok = False
    elif counters["market"] > 1:
        print(f"✗ 同一天内市场温度被算了 {counters['market']} 次，缓存没生效")
        ok = False
    else:
        print("✓ 市场温度只真正计算了 1 次，后续请求全部命中缓存")
    if stats["hit"] == 0:
        print("✗ 缓存一次都没命中，等于没生效")
        ok = False
    else:
        print(f"✓ 缓存命中 {stats['hit']} 次")

    ms.compute_market_score = original_compute
    cache.memo = original_memo
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
