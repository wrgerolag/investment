"""从 config.example.yaml 生成 config.yaml（UTF-8 安全，规避 PowerShell 的 ANSI 编码坑）。

为什么需要这个脚本：
    Windows PowerShell 5.1 的 `Get-Content -Raw` / `Set-Content` 默认按系统 ANSI
    代码页（中文系统是 GBK）读写，用它去改写含中文的 UTF-8 文件会把中文变成乱码，
    而且是**静默**的。所以凡是改配置文件，都用本脚本或 Python 处理。

用法：
    python scripts/make_config.py                  # 生成 config.yaml
    python scripts/make_config.py --force          # 覆盖已存在的 config.yaml
    python scripts/make_config.py --db-host 127.0.0.1
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config.example.yaml"
TARGET = ROOT / "config.yaml"


def main() -> int:
    parser = argparse.ArgumentParser(description="从模板生成 config.yaml（UTF-8）")
    parser.add_argument("--force", action="store_true", help="已存在时覆盖")
    parser.add_argument("--db-host", default="127.0.0.1", help="数据库主机（默认 127.0.0.1）")
    parser.add_argument("--out", default=str(TARGET), help="输出路径")
    args = parser.parse_args()

    out = Path(args.out)
    if out.exists() and not args.force:
        print(f"{out} 已存在，未改动（加 --force 覆盖）")
        return 0
    if not EXAMPLE.is_file():
        print(f"缺少模板文件：{EXAMPLE}")
        return 1

    # 一律显式 UTF-8：读和写都指定编码，绝不依赖系统默认代码页
    text = EXAMPLE.read_text(encoding="utf-8")
    if args.db_host != "localhost":
        text = text.replace("host: localhost", f"host: {args.db_host}")
    out.write_text(text, encoding="utf-8")

    # 校验一遍：确保写出来的中文没被破坏
    from app.config import load_settings  # noqa: PLC0415

    settings = load_settings(out)
    title_ok = "驾驶舱" in settings.web.title
    print(f"已生成 {out}")
    print(f"  数据库：{settings.database.safe_dsn()}")
    print(f"  自选池：{len(settings.watchlist.all_codes())} 个标的")
    print(f"  中文编码自检：{'正常' if title_ok else '异常（文件可能不是 UTF-8）'}")
    if not title_ok:
        print("  提示：请确认编辑器以 UTF-8 保存该文件")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
