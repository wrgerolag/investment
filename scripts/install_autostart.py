"""安装「开机自动追平」：登录即拉起服务（并让它把缺口补完），零点击。

为什么需要计划任务
------------------
用户明确说过：这台电脑不常开。项目的定时任务是**进程内**的
（`app.scheduler`，靠 apscheduler），进程不在就什么都不发生；而登录自启的
看板进程启动时会跑 `job_startup_backfill`，把行情/评分/模拟仓/纸面/计划/
台账对账全部按水位补齐——所以"登录"就是最可靠的追平时点。

Windows 上唯一能在登录后自动拉起程序、并且**错过还会补跑**的机制是计划任务
（`StartWhenAvailable`）。因此这里生成一个任务，两个触发器：

    1. 登录时触发（延迟 1 分钟，避开登录风暴）
    2. 每天 18:40 触发（电脑一直开着、但看板被关掉时兜底）

`StartWhenAvailable=true` 是关键：18:40 机器关着，下次开机后任务补跑一次。

用法::

    python scripts/install_autostart.py --dry-run     # 只看将写入什么
    python scripts/install_autostart.py --install     # 安装（不需要管理员）
    python scripts/install_autostart.py --status      # 看是否已安装/上次结果
    python scripts/install_autostart.py --remove      # 卸载

卸载只删计划任务，不删项目文件。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_NAME = "AFC-Autopilot"
DEFAULT_TIME = "18:40"
LAUNCH_ARGS = "--quiet --no-open --no-ask"


# ---------------------------------------------------------------------------
# 环境
# ---------------------------------------------------------------------------


def _decode(raw: bytes) -> str:
    """schtasks 的输出是 OEM 代码页（中文系统 936），逐个尝试而不是猜。"""
    for encoding in ("utf-8", "gbk", "cp936", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    except OSError as exc:
        return 1, f"无法执行 {cmd[0]}：{exc}"
    except subprocess.TimeoutExpired:
        return 1, f"{cmd[0]} 超时（60s）"
    out = (proc.stdout or b"") + (proc.stderr or b"")
    return proc.returncode, _decode(out).strip()


def pythonw_exe() -> Path:
    """优先用 pythonw.exe：由计划任务拉起的程序不该弹黑色控制台窗口。"""
    candidates: list[Path] = []
    venv = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if venv.exists():
        candidates.append(venv)
    exe = Path(sys.executable)
    sibling = exe.with_name("pythonw.exe")
    if sibling.exists():
        candidates.append(sibling)
    if candidates:
        return candidates[0]
    return exe


def _user_id() -> str:
    import getpass
    import os

    user = os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN") or ""
    return f"{domain}\\{user}" if domain else user


# ---------------------------------------------------------------------------
# 任务 XML
# ---------------------------------------------------------------------------


def build_xml(
    *,
    name: str = DEFAULT_NAME,
    launch_args: str = LAUNCH_ARGS,
    daily_time: str = DEFAULT_TIME,
    with_logon: bool = True,
    with_daily: bool = True,
    start_when_available: bool = True,
) -> str:
    """生成 Task Scheduler 的 XML（UTF-16 写盘，schtasks 只认这个编码）。"""
    exe = pythonw_exe()
    script = ROOT / "scripts" / "launch.py"
    if not script.exists():
        raise FileNotFoundError(f"找不到启动脚本：{script}")

    # 时间必须是 HH:MM（后面拼成 2026-01-01T18:40:00）
    try:
        hour, minute = (int(part) for part in daily_time.split(":", 1))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"时间格式应为 HH:MM，收到 {daily_time!r}") from exc
    stamp = f"2026-01-01T{hour:02d}:{minute:02d}:00"

    triggers: list[str] = []
    if with_logon:
        triggers.append(
            "    <LogonTrigger>\n"
            "      <Enabled>true</Enabled>\n"
            f"      <UserId>{_user_id()}</UserId>\n"
            "      <Delay>PT1M</Delay>\n"
            "    </LogonTrigger>\n"
        )
    if with_daily:
        triggers.append(
            "    <CalendarTrigger>\n"
            f"      <StartBoundary>{stamp}</StartBoundary>\n"
            "      <Enabled>true</Enabled>\n"
            "      <ScheduleByDay>\n"
            "        <DaysInterval>1</DaysInterval>\n"
            "      </ScheduleByDay>\n"
            "    </CalendarTrigger>\n"
        )

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>A股投资助手：登录后自动拉起本地看板，并把过期未跑的行情/评分/模拟仓/计划/日报/台账对账补齐。</Description>\n"
        f"    <URI>\\{name}</URI>\n"
        "  </RegistrationInfo>\n"
        f"  <Triggers>\n{''.join(triggers)}  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{_user_id()}</UserId>\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        f"    <StartWhenAvailable>{'true' if start_when_available else 'false'}</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{exe}</Command>\n"
        f'      <Arguments>"{script}" {launch_args}</Arguments>\n'
        f"      <WorkingDirectory>{ROOT}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


# ---------------------------------------------------------------------------
# 动作
# ---------------------------------------------------------------------------


def install(name: str = DEFAULT_NAME, *, xml: str, run_now: bool = False) -> int:
    with tempfile.TemporaryDirectory(prefix="afc-task-") as tmp:
        path = Path(tmp) / "task.xml"
        path.write_text(xml, encoding="utf-16")
        code, out = _run(["schtasks", "/Create", "/TN", name, "/XML", str(path), "/F"])
    if code != 0:
        print(f"✗ 安装失败（schtasks 退出码 {code}）：\n{out}")
        if "拒绝访问" in out or "Access is denied" in out:
            print(
                "\n提示：以管理员身份重开一次终端再执行 --install；"
                "或手动在「任务计划程序」里导入上面 --dry-run 打印的 XML。"
            )
        return 1
    print(f"✓ 已安装计划任务：{name}")
    if run_now:
        code, out = _run(["schtasks", "/Run", "/TN", name])
        print(f"{'✓ 已立即触发一次' if code == 0 else '✗ 触发失败'}：{out}")
    print(
        "\n从现在起：每次登录（延迟 1 分钟）会自动启动看板并补齐缺口；"
        "每天 18:40 若服务没在跑也会拉起一次。看板地址与手动启动完全相同。"
    )
    return 0


def remove(name: str = DEFAULT_NAME) -> int:
    code, out = _run(["schtasks", "/Delete", "/TN", name, "/F"])
    if code != 0:
        print(f"删除失败（可能本来就没安装）：{out}")
        return 1
    print(f"✓ 已删除计划任务：{name}")
    return 0


def status(name: str = DEFAULT_NAME) -> int:
    code, out = _run(["schtasks", "/Query", "/TN", name, "/FO", "LIST", "/V"])
    if code != 0:
        print(f"未安装（或查询失败）：{out}")
        print("安装： python scripts/install_autostart.py --install")
        return 1
    keep = ("TaskName", "任务名", "Next Run Time", "下次运行时间", "Last Run Time", "上次运行时间",
            "Last Result", "上次结果", "Status", "状态", "Scheduled Task State", "计划任务状态")
    print(f"=== 计划任务 {name} ===")
    for line in out.splitlines():
        if any(key in line for key in keep):
            print("  " + " ".join(str(line).split()))
    print(
        "\n判读：Scheduled Task State=Enabled / 状态=就绪 即正常；"
        "Last Result 0 表示上次成功。"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安装/检查「登录自动追平」的计划任务")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--install", action="store_true", help="安装计划任务")
    group.add_argument("--remove", action="store_true", help="删除计划任务")
    group.add_argument("--status", action="store_true", help="查看当前状态（默认动作）")
    group.add_argument("--dry-run", action="store_true", help="只打印将要写入的任务 XML")
    parser.add_argument("--name", default=DEFAULT_NAME, help=f"任务名（默认 {DEFAULT_NAME}）")
    parser.add_argument("--time", default=DEFAULT_TIME, help=f"每日兜底时间（默认 {DEFAULT_TIME}）")
    parser.add_argument("--no-login", action="store_true", help="不装登录触发器（只留每日）")
    parser.add_argument("--no-daily", action="store_true", help="不装每日触发器（只留登录）")
    parser.add_argument("--run-now", action="store_true", help="安装后立刻触发一次")
    args = parser.parse_args(argv)

    if sys.platform != "win32":
        print("这个脚本只适用于 Windows（用不到计划任务请忽略）。")
        return 1

    xml = build_xml(
        name=args.name,
        daily_time=args.time,
        with_logon=not args.no_login,
        with_daily=not args.no_daily,
    )

    if args.dry_run:
        print(f"# 解析到的解释器：{pythonw_exe()}")
        print(f"# 任务名：{args.name}")
        print(xml)
        print(f"# 安装： python scripts/install_autostart.py --install --time {args.time}")
        return 0
    if args.install:
        return install(args.name, xml=xml, run_now=args.run_now)
    if args.remove:
        return remove(args.name)
    return status(args.name)


if __name__ == "__main__":
    raise SystemExit(main())
