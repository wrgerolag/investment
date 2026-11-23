"""在桌面创建「投资助手」启动/退出快捷方式。

为什么要有这个脚本，而不是手工在文件资源管理器里新建快捷方式
==========================================================
手工建的话，路径全是绝对地址，**换机器 / 换 Python 版本 / 移动项目目录就失效**。
这里每次运行都重新解析当前的真实路径，所以：

    · 换了 Python 版本 -> 重跑一次本脚本
    · 移动了项目目录   -> 重跑一次本脚本

快捷方式指向 `pythonw.exe` + `scripts/launch.py`：
`pythonw` 无控制台窗口，双击不会弹黑框；起不来时 `launch.py` 会弹消息框说明原因。

退出快捷方式带 `--stop` 参数：只结束监听本机端口的 python 服务，
不会影响其它程序。**关掉浏览器不会结束服务，需要退出时用它**。

用法：

    python scripts/install_shortcut.py                  # 同时创建启动 + 退出
    python scripts/install_shortcut.py --name 投研      # 「投研」+「退出投研」
    python scripts/install_shortcut.py --exit-only --exit-name 退出投资助手
    python scripts/install_shortcut.py --no-exit        # 只创建启动快捷方式
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

#: 项目根目录（scripts/ 的上一级）
ROOT = Path(__file__).resolve().parent.parent

#: 默认快捷方式名（不含 .lnk）
DEFAULT_NAME = "投资助手"

#: 判断解释器能不能真的把服务跑起来的依赖（缺一个都白搭）
REQUIRED_MODULES = "fastapi, uvicorn, typer"

APP_DESCRIPTION = "A股/基金投资研究仪表盘（本地运行，不含券商下单接口）"
EXIT_DESCRIPTION = "停止投资助手本地后台服务（关闭页面不会结束服务）"


def _imports_ok(python: Path) -> bool:
    """探测解释器是否装了 Web 依赖。"""
    try:
        proc = subprocess.run(  # noqa: S603 - 路径来自本机探测，无外部输入
            [str(python), "-c", f"import {REQUIRED_MODULES}"],
            capture_output=True,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _candidates() -> list[Path]:
    """可能装好了依赖的 Python 解释器，按优先级排列。"""
    found: list[Path] = []
    for exe in (Path(sys.executable), Path(sys.executable).with_name("python.exe")):
        found.append(exe)

    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    for version in ("313", "312", "311"):
        found.append(local / "Programs" / "Python" / f"Python{version}" / "python.exe")

    on_path = shutil.which("python")
    if on_path:
        found.append(Path(on_path))

    unique: list[Path] = []
    for path in found:
        if path.exists() and path not in unique:
            unique.append(path)
    return unique


def pythonw_path() -> Path:
    """挑一个真的装了 Web 依赖的解释器，并优先返回它的 pythonw.exe（无控制台）。

    为什么不能直接用 `sys.executable`：本脚本可能被另一个 Python 跑起来
    （比如没有 fastapi 的 3.13），那样建出来的快捷方式双击必然起不来。
    """
    fallback: Path | None = None
    for python in _candidates():
        if not _imports_ok(python):
            fallback = fallback or python
            continue
        candidate = python.with_name("pythonw.exe")
        return candidate if candidate.exists() else python

    raise SystemExit(
        "找不到装了 Web 依赖的 Python。请先在项目目录执行： pip install -r requirements.txt"
        + (f"\n（最后尝试过：{fallback}）" if fallback else "")
    )


def desktop_dir() -> Path:
    """取当前用户桌面路径（兼容 OneDrive 重定向与中文「桌面」）。"""
    # 用 Windows 的 shell 文件夹 API，比自己拼 %USERPROFILE%\\Desktop 可靠
    try:
        import ctypes
        from ctypes import wintypes

        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        # CSIDL_DESKTOPDIRECTORY = 0x0010
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0:
            return Path(buf.value)
    except Exception:  # noqa: BLE001 - 非 Windows 或 API 不可用时退回默认
        pass
    return Path.home() / "Desktop"


def _shortcut_specs(
    name: str,
    *,
    with_main: bool = True,
    with_exit: bool = True,
    exit_name: str | None = None,
) -> list[dict[str, str]]:
    """要创建的快捷方式定义（真正的路径在创建时再解析）。"""
    launcher = ROOT / "scripts" / "launch.py"
    if not launcher.exists():
        raise SystemExit(f"找不到启动器：{launcher}")

    specs: list[dict[str, str]] = []
    if with_main:
        specs.append(
            {
                "name": name,
                "arguments": f'"{launcher}"',
                "description": APP_DESCRIPTION,
                "icon": r"%SystemRoot%\System32\shell32.dll,14",
            }
        )
    if with_exit:
        specs.append(
            {
                "name": exit_name or f"退出{name}",
                "arguments": f'"{launcher}" --stop',
                "description": EXIT_DESCRIPTION,
                "icon": r"%SystemRoot%\System32\shell32.dll,27",
            }
        )
    return specs


def _create_with_com(specs: list[dict[str, str]]) -> list[Path]:
    """优先走 pywin32；没有安装时由调用方退回 PowerShell。"""
    import win32com.client  # type: ignore[import-not-found]  # noqa: PLC0415

    target = pythonw_path()
    shell = win32com.client.Dispatch("WScript.Shell")
    created: list[Path] = []
    for spec in specs:
        lnk = desktop_dir() / f"{spec['name']}.lnk"
        sc = shell.CreateShortcut(str(lnk))
        sc.TargetPath = str(target)
        sc.Arguments = spec["arguments"]
        sc.WorkingDirectory = str(ROOT)  # 关键：相对路径（config.yaml、logs/）都靠它
        sc.Description = spec["description"]
        sc.IconLocation = spec["icon"]
        sc.WindowStyle = 1
        sc.Save()
        created.append(lnk)
    return created


def _ps_quote(value: str) -> str:
    """把字符串包成 PowerShell 双引号字符串（内部双引号用反引号转义）。"""
    return '"' + value.replace('"', '`"') + '"'


def _create_with_powershell(specs: list[dict[str, str]]) -> list[Path]:
    """没有 pywin32 时的退路：直接调 PowerShell 的 COM 接口。"""
    target = pythonw_path()
    created: list[Path] = []
    lines = ["$ws = New-Object -ComObject WScript.Shell"]
    for spec in specs:
        lnk = desktop_dir() / f"{spec['name']}.lnk"
        created.append(lnk)
        lines.extend(
            [
                f"$sc = $ws.CreateShortcut({_ps_quote(str(lnk))})",
                f"$sc.TargetPath = {_ps_quote(str(target))}",
                f"$sc.Arguments = {_ps_quote(spec['arguments'])}",
                f"$sc.WorkingDirectory = {_ps_quote(str(ROOT))}",
                f"$sc.Description = {_ps_quote(spec['description'])}",
                f"$sc.IconLocation = {_ps_quote(spec['icon'])}",
                "$sc.Save()",
            ]
        )
    subprocess.run(  # noqa: S603,S607 - 命令由本脚本构造，无外部输入
        ["powershell", "-NoProfile", "-Command", "\n".join(lines)],
        check=True,
    )
    return created


def create_shortcuts(
    name: str,
    *,
    with_main: bool = True,
    with_exit: bool = True,
    exit_name: str | None = None,
) -> list[Path]:
    """创建（或覆盖）快捷方式，返回 .lnk 路径列表。"""
    if sys.platform != "win32":
        raise SystemExit("本脚本只支持 Windows（创建 .lnk 需要 WScript.Shell）。")

    specs = _shortcut_specs(name, with_main=with_main, with_exit=with_exit, exit_name=exit_name)
    try:
        return _create_with_com(specs)
    except ImportError:
        return _create_with_powershell(specs)


def main() -> int:
    parser = argparse.ArgumentParser(description="创建桌面快捷方式")
    parser.add_argument("--name", default=DEFAULT_NAME, help=f"启动快捷方式名（默认 {DEFAULT_NAME}）")
    parser.add_argument(
        "--exit-name",
        default=None,
        help=f"退出快捷方式名（默认「退出{DEFAULT_NAME}」；传了 --name 时默认随主名称变化）",
    )
    parser.add_argument("--no-exit", action="store_true", help="只创建启动快捷方式")
    parser.add_argument(
        "--exit-only",
        action="store_true",
        help="只创建退出快捷方式（不改动已有的启动快捷方式）",
    )
    args = parser.parse_args()
    if args.no_exit and args.exit_only:
        parser.error("--no-exit 与 --exit-only 不能同时使用")

    lnks = create_shortcuts(
        args.name,
        with_main=not args.exit_only,
        with_exit=not args.no_exit,
        exit_name=args.exit_name,
    )

    print("已创建桌面快捷方式：")
    for lnk in lnks:
        print(f"  {lnk}")
    print(f"  目标：{pythonw_path()}")
    print(f"  参数：\"{ROOT / 'scripts' / 'launch.py'}\"")
    print(f"  工作目录：{ROOT}")
    print("\n双击启动图标打开仪表盘；双击退出图标停止后台服务。")
    print("移动项目目录或换 Python 版本后重跑本脚本即可。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
