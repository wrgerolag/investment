"""全仓库编码自检：确认所有源文件都是干净的 UTF-8，且没有 BOM 或乱码。

为什么需要它：
    Windows PowerShell 5.1 的 `Get-Content` / `Set-Content` 默认按系统 ANSI
    代码页（中文系统 GBK）读写，用它改写含中文的 UTF-8 文件会**静默**产生乱码
    （读成 GBK 再写回 UTF-8），并可能带上 BOM。本项目已被这个坑坑过两次，
    所以把它固化成一条可重复执行的检查。

用法::

    python scripts/check_encoding.py          # 只报告
    python scripts/check_encoding.py --fix    # 去掉 BOM（乱码无法自动还原，只报告）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 只检查这些后缀（二进制与缓存目录跳过）
SUFFIXES = {".py", ".md", ".yaml", ".yml", ".sql", ".txt", ".html", ".css", ".toml", ".cfg", ".ini", ".json"}

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".ruff_cache", ".venv", "venv", "logs", "build", "dist"}

#: 本文件自身与「故意包含乱码样本」的测试文件需要豁免，
#: 否则检查器会把自己的检测样本报成问题（自指误报）。
SELF_EXEMPT = {"scripts/check_encoding.py", "tests/test_config_cli.py"}

#: UTF-8 文本被按 GBK 解码后再编码所产生的典型「乱码词」。
#:
#: 注意两点：
#: 1. 不能逐字符判断 —— 好多字在正常中文里也存在，必须用多字组合；
#: 2. 这里用 \\uXXXX 转义书写而不是直接写字面量 —— 本文件会被自己扫描，
#:    直接写出来会造成自指误报。
MOJIBAKE_WORDS: tuple[str, ...] = (
    "\u951f\u65a4\u62f7",  # 经典乱码三连
    "\u93c1\u7248\u636e",
    "\u749e\u5267\u7586",
    "\u6bf6\u66c4\u7957",
    "\u9470\u2033\u57cd",
    "\u93b9\u5154\u5f4e",
    "\u9452\u4e2d\u6b3f",
    "\u93b4\u621d\u7957",
)

#: 替换字符（解码失败留下的痕迹）
REPLACEMENT_CHAR = "\ufffd"


def iter_files(root: Path):
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() not in SUFFIXES:
            continue
        yield path


def check(path: Path) -> tuple[list[str], bool]:
    """返回 (问题列表, 是否含 BOM)。"""
    problems: list[str] = []
    raw = path.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    if has_bom:
        problems.append("含 UTF-8 BOM（Python 能容忍，但会让 diff/工具困惑）")

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        problems.append(f"不是合法 UTF-8：{exc}")
        return problems, has_bom

    if REPLACEMENT_CHAR in text:
        problems.append("含替换字符 U+FFFD（解码失败痕迹）")

    hits = [w for w in MOJIBAKE_WORDS if w in text]
    if hits:
        problems.append(f"含乱码片段：{hits}")

    return problems, has_bom


def strip_bom(path: Path) -> bool:
    """去掉 BOM，返回是否有改动。"""
    raw = path.read_bytes()
    if not raw.startswith(b"\xef\xbb\xbf"):
        return False
    path.write_bytes(raw[3:])
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="检查（并可选修复）仓库文件的 UTF-8 编码")
    parser.add_argument("--fix", action="store_true", help="去掉 BOM（乱码不会自动还原）")
    parser.add_argument("--root", default=str(ROOT), help="检查根目录")
    args = parser.parse_args()

    root = Path(args.root)
    bad: list[tuple[Path, list[str]]] = []
    bom_fixed = 0

    for path in iter_files(root):
        rel = path.relative_to(root).as_posix()
        if rel in SELF_EXEMPT:
            continue  # 故意包含乱码样本的文件，跳过
        problems, has_bom = check(path)
        if has_bom and args.fix:
            if strip_bom(path):
                bom_fixed += 1
            problems = [p for p in problems if "BOM" not in p]
        if problems:
            bad.append((path.relative_to(root), problems))

    print(f"检查完成：扫描 {len(list(iter_files(root)))} 个文件")
    if bom_fixed:
        print(f"已去除 BOM：{bom_fixed} 个")
    if not bad:
        print("结果：全部为干净的 UTF-8，无乱码 ✓")
        return 0

    print(f"结果：{len(bad)} 个文件有问题")
    for path, problems in bad:
        print(f"  {path}")
        for item in problems:
            print(f"      - {item}")
    print("\n提示：乱码无法自动还原，请用编辑器以 UTF-8 重新保存该文件；")
    print("      以后改配置文件请用 `python scripts/make_config.py`，不要用 PowerShell 的 Set-Content。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
