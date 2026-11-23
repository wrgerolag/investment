"""探测**真实运行中**的 Web 服务：哪些 GET 接口 500 / 超时 / 很慢。

为什么需要它
------------
单测用 TestClient + 内存镜像，覆盖的是"逻辑对不对"；但有两类问题它抓不到：

* 序列化 / 框架版本问题（实测 `JSONResponse(payload, default=str)` → 每次 500）；
* 全表扫描导致的超时（实测 `/api/quality` 60 秒不返回，页面一直转圈）。

这两类都是"代码看起来有实现、页面上永远失败"，只有**真的发请求**才能发现。

用法::

    # 先启动服务（另开一个终端）
    py -3.12 -m app.cli web --port 8899
    # 再探测
    py -3.12 scripts/audit_api.py --base http://127.0.0.1:8899

判定：
    * 5xx / 连接失败 → 失败
    * 耗时 > --slow 秒 → 告警（默认 5 秒）
    * SSE (`/api/events`) 跳过：它是长连接，不能当普通 GET 读到底。

退出码：有失败项返回 1，只有慢接口返回 0。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

#: 路径参数 / 必填查询参数的示例值（按参数名匹配，匹配不到用 "1"）
SAMPLE: dict[str, str] = {
    "trade_date": "2026-11-16",
    "date": "2026-11-16",
    "code": "510300",
    "account": "A-trend-guard",
    "id": "20",
    "plan_id": "20",
    "kind": "stock",
    "name": "x",
}

#: 不能当普通 GET 探测的路径（SSE 长连接）
SKIP_SUFFIXES = ("/events",)


def _fill(path: str, op: dict[str, Any]) -> str:
    url = path
    for param in op.get("parameters", []):
        if param.get("in") == "path":
            url = url.replace("{" + param["name"] + "}", SAMPLE.get(param["name"], "1"))
    query = [
        f"{param['name']}={SAMPLE.get(param['name'], '1')}"
        for param in op.get("parameters", [])
        if param.get("in") == "query" and param.get("required")
    ]
    if query:
        url += ("&" if "?" in url else "?") + "&".join(query)
    return url


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="探测运行中服务的 GET 接口")
    parser.add_argument("--base", default="http://127.0.0.1:8899")
    parser.add_argument("--slow", type=float, default=5.0, help="超过多少秒算慢接口")
    parser.add_argument("--out", default=str(ROOT / "logs" / "api_audit.json"))
    args = parser.parse_args(argv)
    base = args.base.rstrip("/")

    try:
        spec = json.load(urllib.request.urlopen(base + "/openapi.json", timeout=15))
    except Exception as exc:  # noqa: BLE001
        print(f"无法读取 {base}/openapi.json：{exc}（服务是否已启动？）")
        return 1

    results: list[dict[str, Any]] = []
    total = 0
    for path, ops in spec.get("paths", {}).items():
        for method, op in ops.items():
            if method.lower() != "get" or path.endswith(SKIP_SUFFIXES):
                continue
            total += 1
            url = _fill(path, op)
            started = time.time()
            status, size, error = 0, 0, ""
            try:
                response = urllib.request.urlopen(base + url, timeout=30)
                body = response.read()
                status, size = response.status, len(body)
            except urllib.error.HTTPError as exc:
                status, size = exc.code, len(exc.read())
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
            elapsed = time.time() - started
            results.append(
                {"method": "GET", "url": url, "status": status, "seconds": round(elapsed, 3),
                 "bytes": size, "error": error}
            )
            sys.stdout.write(".")
            sys.stdout.flush()

    print()
    results.sort(key=lambda item: (0 if item["status"] >= 500 or item["status"] == 0 else 1, -item["seconds"]))
    failures = [item for item in results if item["status"] >= 500 or item["status"] == 0]
    slow = [item for item in results if item["seconds"] > args.slow and item not in failures]

    print(f"共探测 {total} 个 GET 接口：失败 {len(failures)} 个、慢于 {args.slow:g}s 的 {len(slow)} 个")
    print(f"{'status':>6} {'sec':>7} {'bytes':>9}  url")
    for item in results:
        flag = ""
        if item in failures:
            flag = "  <<< 失败"
        elif item in slow:
            flag = "  <<< 慢"
        print(
            f"{item['status']:>6} {item['seconds']:>7.2f} {item['bytes']:>9}  "
            f"{item['method']} {item['url']}{flag}{('  ' + item['error']) if item['error'] else ''}"
        )

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"明细已写入 {args.out}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
