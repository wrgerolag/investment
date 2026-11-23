"""双击桌面快捷方式的入口：启动仪表盘并自动打开浏览器。

为什么需要这个脚本来"启动"，而不是直接 `python -m app.cli web`
==============================================================
1. **已经在跑就不要重复启动**。`uvicorn` 遇到端口占用会直接报错退出，
   而用户双击第二次时只想"再打开一次页面"，不想看到报错。
   所以先探端口：通了就只开浏览器。

2. **不能弹黑框**。快捷方式指向 `pythonw.exe`（无控制台），
   所以任何报错都看不见。因此：
     * 日志写文件（`logs/launch.log`），出问题能回头查
     * 启动失败时弹一个 Windows 消息框，而不是静默死掉
     * 子进程的 stdout/stderr 落 `logs/server.log`（原先是 DEVNULL，
       起不来时连 traceback 都没有，等于瞎猜）

3. **等待就绪再开浏览器**。服务器起得来要几秒，直接开浏览器会看到
   "无法连接"。这里轮询 `/api/health` 直到真的能响应（最多 90 秒）。

4. **服务要能活过这个脚本**。用 `CREATE_NO_WINDOW | DETACHED_PROCESS`
   启动子进程，脚本自己退出后服务继续跑（否则关掉启动器等于关掉服务）。

5. **端口通着不等于"我的服务在跑"**。可能是改代码之前的旧进程
   （没有 `/api/freshness`），也可能是别的程序。旧进程表现为
   "双击后页面 404"，这里会明确提示并支持一键重启。

6. **连点两下不能起两个进程**。用命名互斥体（named mutex）串行化。

7. **服务要能停下来**。快捷方式启动的是脱离终端的后台进程，关掉浏览器
   并不会结束它。`--stop` 找出监听端口的进程、确认是 python 服务后结束，
   供桌面「退出投资助手」快捷方式和 `afc stop` 调用。

用法：::

    pythonw scripts/launch.py                 # 双击快捷方式走的就是这条
    pythonw scripts/launch.py --stop          # 桌面「退出投资助手」走的就是这条
    python scripts/launch.py --restart        # 强制重启（会结束旧进程）
    python scripts/launch.py --no-open        # 只启动，不开浏览器
    python scripts/launch.py --open /         # 打开旧看板而不是新 SPA
"""

from __future__ import annotations

import argparse
import ctypes
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

#: 项目根目录（scripts/ 的上一级）
ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "logs"
LAUNCH_LOG = LOG_DIR / "launch.log"
SERVER_LOG = LOG_DIR / "server.log"

#: 等服务器就绪的最长时间（秒）。首次启动要加载交易日历等，留足余量。
READY_TIMEOUT_SECONDS = 90
#: 判定"已有服务在跑"时最多等多久（秒）
PROBE_TIMEOUT_SECONDS = 12
#: 日志超过这个大小就轮转成 .1
LOG_MAX_BYTES = 2 * 1024 * 1024

#: 新前端（SPA）路径。旧进程没有这个路由，会 404。
SPA_PATH = "/app/"

_IS_WIN = sys.platform == "win32"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if _IS_WIN else 0
_MUTEX_HANDLE: int | None = None

#: 无人值守模式（`--quiet`）：绝不弹消息框，也绝不等输入。
#:
#: 为什么必须有：这个启动器会被计划任务在**登录时**自动拉起（见
#: `scripts/install_autostart.py`）。那时没有人在看屏幕，旧版本遇到"端口上跑着
#: 旧进程"会弹一个 MessageBoX 问要不要重启——没人点，任务就永远挂着，
#: 后台也就永远补不上数据。无人值守时只能：记日志、自己决定、继续往下走。
#:
#: 由 `main()` 设置成模块级变量，供 `notify` / `confirm` 读取。
QUIET = False

#: 不走系统代理：本机地址过代理会莫名其妙超时
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------------------
# 日志与用户可见提示
# ---------------------------------------------------------------------------


def _rotate(path: Path) -> None:
    """日志超过阈值就换成 .1，避免无限增长。"""
    try:
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            backup = path.with_suffix(path.suffix + ".1")
            backup.unlink(missing_ok=True)
            path.replace(backup)
    except OSError:
        pass


def log(message: str) -> None:
    """写日志到文件（pythonw 没有控制台，只能落盘）。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with LAUNCH_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except Exception:  # noqa: BLE001 - 日志失败不能影响启动
        pass


def _has_console() -> bool:
    """有可用控制台时用 print，否则只能弹消息框。

    环境变量 ``AFC_CLI=1`` 可强制走命令行模式（自动化脚本、无桌面排错时用，
    避免弹框把人卡住）。
    """
    if os.environ.get("AFC_CLI") and sys.stderr is not None:
        return True
    try:
        return bool(sys.stderr) and sys.stderr.isatty()
    except Exception:  # noqa: BLE001
        return False


def notify(title: str, message: str, *, error: bool = True) -> None:
    """把错误告诉用户：有控制台就打印，没有就弹消息框。"""
    if error:
        log(f"ERROR {title}: {message}")
    if QUIET:
        # 无人值守：日志已经记下了，弹框只会让计划任务挂在那里等人点。
        return
    if _has_console():
        print(f"\n{title}\n{message}\n", file=sys.stderr if error else sys.stdout)
        return
    try:
        icon = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, message, title, icon | 0x1000)
    except Exception:  # noqa: BLE001
        pass


def confirm(title: str, message: str) -> bool:
    """问用户是/否。有控制台走 input，没有走消息框。"""
    if QUIET:
        # 无人值守时没有人可以回答，只能取"继续"这个安全默认：
        # 唯一调用点是"旧进程要不要重启"，而重启正是我们想要的（加载新代码）。
        log(f"无人值守模式，跳过确认（默认「是」）：{title} - {message}")
        return True
    if _has_console():
        print(f"\n{title}\n{message}")
        try:
            answer = input("继续？[Y/n] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return answer in ("", "y", "yes")
    try:
        # MB_YESNO | MB_ICONQUESTION | MB_SETFOREGROUND，返回 6 = IDYES
        return ctypes.windll.user32.MessageBoxW(None, message, title, 0x04 | 0x20 | 0x1000) == 6
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 网络探测
# ---------------------------------------------------------------------------


def port_is_open(host: str, port: int) -> bool:
    """判断端口是否已经有服务在监听。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.6)
        return sock.connect_ex((host, port)) == 0


def http_status(url: str, timeout: float = 3.0) -> int | None:
    """取 HTTP 状态码；连不上返回 None。4xx/5xx 也返回真实码（要区分 404）。"""
    try:
        with _OPENER.open(url, timeout=timeout) as resp:  # noqa: S310 - 固定本机地址
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, OSError):
        return None


def read_endpoint() -> tuple[str, int]:
    """从配置读监听地址与端口；读不到就用默认值。"""
    host, port = "127.0.0.1", 8848
    try:
        sys.path.insert(0, str(ROOT))
        from app.config import load_settings

        settings = load_settings()
        host = settings.web.host or host
        port = int(settings.web.port or port)
    except Exception as exc:  # noqa: BLE001 - 配置坏了也要能给出可读错误
        log(f"读取配置失败，使用默认 {host}:{port}：{exc}")
    return host, port


def detect(base: str, host: str, port: int) -> str:
    """判断端口现状。

    * ``down``     —— 没人在听
    * ``foreign``  —— 端口被别的程序占了（不是本程序）
    * ``stale``    —— 是本程序，但跑的是旧代码（没有 /api/freshness）
    * ``up``       —— 本程序新代码，直接开页面
    """
    if not port_is_open(host, port):
        return "down"
    if http_status(f"{base}/api/health") != 200:
        return "foreign"
    if http_status(f"{base}/api/freshness") == 200:
        return "up"
    return "stale"


# ---------------------------------------------------------------------------
# 进程处理（诊断旧进程 / 结束旧进程）
# ---------------------------------------------------------------------------


def _run(cmd: list[str], timeout: int = 15) -> tuple[int, str]:
    """跑一个系统命令，返回 (返回码, 输出)。中文系统输出是 GBK，用 mbcs 解。"""
    try:
        proc = subprocess.run(  # noqa: S603,S607 - 命令由本脚本构造，无外部输入
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="mbcs",
            errors="replace",
            creationflags=_NO_WINDOW,
        )
        return proc.returncode, f"{proc.stdout or ''}{proc.stderr or ''}"
    except Exception as exc:  # noqa: BLE001
        return -1, str(exc)


def find_pid_by_port(port: int) -> int | None:
    """从 netstat 里找出监听该端口的 PID。"""
    _, out = _run(["netstat", "-ano", "-p", "TCP"])
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(f":{port}"):
            try:
                return int(parts[4])
            except ValueError:
                continue
    return None


def process_image(pid: int) -> str:
    """取进程映像名（tasklist 的 CSV 第一列）。"""
    _, out = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
    first = out.strip().splitlines()[0] if out.strip() else ""
    if first.startswith('"'):
        return first.split('","')[0].strip('"')
    return first.strip()


def stop_service(pid: int) -> bool:
    """结束服务进程。**只结束 python 进程**，防止误杀别人的程序。"""
    image = process_image(pid).lower()
    if not image.startswith("python"):
        log(f"拒绝结束非 Python 进程：PID {pid} = {image or '未知'}")
        return False
    code, out = _run(["taskkill", "/PID", str(pid), "/F"])
    log(f"已尝试结束 PID {pid}（{image}），返回码 {code}：{out.strip()}")
    return code == 0


def wait_port_closed(host: str, port: int, timeout: float = 10.0) -> bool:
    """等端口释放（kill 之后内核回收需要一点点时间）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not port_is_open(host, port):
            return True
        time.sleep(0.3)
    return False


def run_stop(base: str, host: str, port: int) -> int:
    """停止本程序的服务（桌面「退出投资助手」/`afc stop` 调用）。

    只结束监听端口的 python 进程：端口被别的程序占用时明确拒绝，
    避免误杀用户的其它程序。
    """
    state = detect(base, host, port)
    log(f"退出请求：状态 {state}")

    if state == "down":
        notify(
            "投资助手未在运行",
            f"{base} 上没有正在运行的服务，无需退出。",
            error=False,
        )
        return 0

    if state == "foreign":
        pid = find_pid_by_port(port)
        who = f"PID {pid}（{process_image(pid) or '未知'}）" if pid else "未知进程"
        notify(
            "无法退出：端口被其它程序占用",
            f"{base} 正被 {who} 占用，不是投资助手，未做任何操作。",
        )
        return 1

    pid = find_pid_by_port(port)
    if pid is None:
        notify(
            "退出失败",
            f"找不到监听 {base} 的进程。\n\n"
            f"请用任务管理器结束 python/pythonw 进程。\n\n日志：{LAUNCH_LOG}",
        )
        return 1

    if not stop_service(pid):
        notify(
            "退出失败",
            f"没能结束服务进程（PID {pid}）。\n\n"
            f"请用任务管理器手动结束 python/pythonw 进程。\n\n日志：{LAUNCH_LOG}",
        )
        return 1

    if not wait_port_closed(host, port):
        notify(
            "退出可能未完成",
            f"已请求结束 PID {pid}，但 {base} 仍在监听。\n\n"
            f"请稍后再试，或用任务管理器确认进程已结束。\n\n日志：{LAUNCH_LOG}",
        )
        return 1

    notify(
        "已退出",
        f"投资助手本地服务已停止（{base}）。\n\n"
        "后台线程已结束，可以关闭浏览器页面。\n再次双击桌面快捷方式即可重新启动。",
        error=False,
    )
    return 0


# ---------------------------------------------------------------------------
# 启动服务
# ---------------------------------------------------------------------------


def start_server(host: str, port: int) -> subprocess.Popen | None:
    """在后台启动 `app.cli web`（不弹窗口、脱离本进程、输出落日志）。"""
    python = Path(sys.executable)
    # 用 pythonw 启动，避免子进程又弹一个控制台窗口
    pythonw = python.with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else python

    cmd = [str(exe), "-m", "app.cli", "web", "--host", host, "--port", str(port)]
    log(f"启动服务：{' '.join(cmd)}（cwd={ROOT}）")

    creationflags = 0
    if _IS_WIN:
        # CREATE_NO_WINDOW：不弹控制台
        # DETACHED_PROCESS：脱离父进程，启动器退出后服务继续活
        creationflags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS

    _rotate(SERVER_LOG)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handle = SERVER_LOG.open("ab")
    except OSError:
        handle = None

    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    try:
        return subprocess.Popen(  # noqa: S603 - 命令由本脚本构造，无外部输入
            cmd,
            cwd=str(ROOT),
            stdout=handle or subprocess.DEVNULL,
            stderr=subprocess.STDOUT if handle else subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=creationflags,
        )
    except OSError as exc:
        log(f"启动子进程失败：{exc}")
        return None


def wait_ready(host: str, port: int, proc: subprocess.Popen | None, timeout: float) -> bool:
    """等 HTTP 真的能响应（不只是端口开着）。"""
    url = f"http://{host}:{port}/api/health"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if http_status(url, timeout=2.0) == 200:
            return True
        if proc is not None and proc.poll() is not None:
            # 子进程已经退出 -> 多半是起不来（缺依赖 / 数据库连不上）
            log(f"服务进程提前退出，返回码 {proc.returncode}")
            return False
        time.sleep(0.8)
    log("等待服务就绪超时")
    return False


def tail_server_log(lines: int = 20) -> str:
    """取服务日志尾部，报错时一起展示（否则用户只能看到"失败"两个字）。"""
    try:
        text = SERVER_LOG.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "（没有服务日志）"
    rows = [row for row in text.splitlines() if row.strip()]
    return "\n".join(rows[-lines:]) if rows else "（服务日志为空）"


def acquire_mutex(port: int) -> bool:
    """单实例：连点两下时只让第一个启动器干活。"""
    global _MUTEX_HANDLE
    if not _IS_WIN:
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _MUTEX_HANDLE = kernel32.CreateMutexW(None, False, f"Local\\AFC-Launcher-{port}")
        return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    except Exception:  # noqa: BLE001
        return True


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def open_page(base: str, target: str | None) -> None:
    """打开页面：默认新 SPA，构建产物缺失时退回旧看板。"""
    if target is None:
        target = SPA_PATH if http_status(f"{base}{SPA_PATH}") == 200 else "/"
    url = f"{base}{target}"
    try:
        webbrowser.open(url)
        log(f"已打开浏览器：{url}")
    except Exception as exc:  # noqa: BLE001
        log(f"打开浏览器失败：{exc}")


def failure_text(base: str) -> str:
    return (
        f"无法在 {base} 启动服务。\n\n"
        f"常见原因：\n"
        f"  · 缺少依赖（在项目目录执行：pip install -r requirements.txt）\n"
        f"  · PostgreSQL 没启动或密码不对（检查 config.yaml 的 database 段）\n"
        f"  · 端口被别的程序占用\n\n"
        f"服务日志末尾：\n{tail_server_log()}\n\n"
        f"完整日志：{SERVER_LOG}\n启动日志：{LAUNCH_LOG}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动投资助手仪表盘")
    parser.add_argument("--open", default=None, help="启动后打开的路径（默认 /app/，不可用则 /）")
    parser.add_argument("--no-open", action="store_true", help="只启动，不打开浏览器")
    parser.add_argument("--restart", action="store_true", help="服务已在跑也强制重启")
    parser.add_argument("--stop", action="store_true", help="停止正在运行的服务（桌面退出快捷方式用）")
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="无人值守：不弹任何对话框、不等输入（计划任务/登录自启用）",
    )
    parser.add_argument(
        "--no-ask",
        action="store_true",
        help="遇到旧进程直接重启，不询问（--quiet 已隐含此项）",
    )
    args = parser.parse_args(argv)

    global QUIET
    QUIET = bool(args.quiet)
    host, port = read_endpoint()
    base = f"http://{host}:{port}"

    if args.stop:
        log(f"退出器开始：{base}")
        return run_stop(base, host, port)

    log(f"启动器开始：{base}")

    if not acquire_mutex(port):
        # 另一个启动器正在跑：等它把服务拉起来再开页面
        log("检测到另一个启动器在运行，等待服务就绪")
        if wait_ready(host, port, None, PROBE_TIMEOUT_SECONDS):
            open_page(base, args.open)
            return 0
        log("另一个启动器未在超时内拉起服务，放弃")
        return 1

    state = detect(base, host, port)
    log(f"初始状态：{state}")

    if state == "foreign":
        pid = find_pid_by_port(port)
        who = f"PID {pid}（{process_image(pid) or '未知'}）" if pid else "未知进程"
        log(f"端口被占用：{who}")
        notify(
            "端口被占用",
            f"{base} 已被其它程序占用：{who}\n\n"
            f"要么结束该程序，要么改 config.yaml 里 database/web 段的 web.port 换一个端口。\n\n"
            f"日志：{LAUNCH_LOG}",
        )
        return 1

    if state == "stale":
        pid = find_pid_by_port(port)
        log(f"发现旧版本服务：PID {pid}")
        should_restart = args.restart or args.no_ask or confirm(
            "需要重启服务",
            f"{base} 上跑的是改动之前的旧进程"
            + (f"（PID {pid}）" if pid else "")
            + "，没有新的 /app 页面和 /api/freshness 接口。\n\n"
            "结束时只结束该 python 进程，不影响其它程序。\n\n"
            "现在重启以加载最新代码？\n（选「否」则只打开旧看板）",
        )
        if not should_restart:
            log("用户选择不重启，打开旧看板")
            open_page(base, "/")
            return 0
        if pid is None or not stop_service(pid):
            notify(
                "无法结束旧进程",
                f"没能结束 {base} 上的旧服务"
                + (f"（PID {pid}）" if pid else "（找不到监听进程）")
                + "。\n\n请打开任务管理器手动结束 python/pythonw 进程后重试。\n\n"
                f"日志：{LAUNCH_LOG}",
            )
            return 1
        if not wait_port_closed(host, port):
            log("端口未在预期时间内释放")
        state = "down"

    if state == "up" and args.restart:
        pid = find_pid_by_port(port)
        log(f"--restart：结束 PID {pid}")
        if pid is None or not stop_service(pid) or not wait_port_closed(host, port):
            notify("重启失败", f"没能结束 {base} 上的服务。\n\n日志：{LAUNCH_LOG}")
            return 1
        state = "down"

    if state == "down":
        proc = start_server(host, port)
        if proc is None or not wait_ready(host, port, proc, READY_TIMEOUT_SECONDS):
            notify("仪表盘启动失败", failure_text(base))
            return 1
        log("服务已就绪")
    else:
        log("服务已在运行（新版本），直接打开页面")
        wait_ready(host, port, None, PROBE_TIMEOUT_SECONDS)

    if QUIET:
        # 登录自启时突然弹出浏览器很打扰；地址固定，用户自己点桌面快捷方式即可。
        log("无人值守模式：不自动打开浏览器")
    elif not args.no_open:
        open_page(base, args.open)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
