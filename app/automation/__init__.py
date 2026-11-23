"""一键追平：把「开机后该补的都补一遍」收敛成一次调用 + 一份人工清单。

为什么需要这一层
----------------
这台电脑**不常开**（用户 2026-11-23 明确说明）。所以本项目不能假设有常驻
守护进程：15:30 的行情同步、16:15 的模拟仓、16:20 的计划、18:10 的日报，
只要那一刻机器没开，就全部错过，而第二天开机后**没有任何人记得该补哪一步**。

项目里已有的补救是 `app.scheduler.jobs.job_startup_backfill`——网页拉起调度器
时会跑一次。但它有两个没覆盖到的地方：

1. 它之后还有两步"每天该有一次"的产物：纸面台账**对账**（reconcile）与
   **前向赛马榜**（leaderboard），以及每周一次的**公开战法基准盘**（B1）。
2. 它没有告诉用户"还剩哪些是程序补不了的"——于是用户仍然要翻遍页面自己找。

这一层的职责就两件，**不新写任何业务逻辑**，以免和第二处实现漂移：

    run(settings)     复用既有 job 把缺口补齐（幂等），并追加上面那三步产物
    plan(settings)    只探测水位、不干重活，回答"现在缺什么"
    digest(result)    把"必须人来做的"列成编号清单

调用点
------
* ``afc auto``：命令行 / 网页按钮之外的"手动但一键"路径（也可给远程/计划任务用）
* ``job_startup_backfill`` 末尾（``extras``）：登录自启的服务拉起后自动接上后三步

设计约束
--------
* **幂等**：所有步骤都可以重复跑；缺口为 0 时应该几秒钟返回。
* **不吞异常**：单步失败只记在 ``steps`` 里，不影响其它步骤，也绝不假装成功。
* **可解释**：状态写 ``data/automation/state.json``，日志写标准 logger，
  失败原因原样返回，不包装成"稍后重试"。
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.config import AppSettings

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent
DATA = ROOT / "data"
AUTOMATION_DIR = DATA / "automation"
STATE_PATH = AUTOMATION_DIR / "state.json"
SCHEMA_VERSION = 1

#: 基准盘多久重算一次。它只是"分母"，不会每天变；但数据补深后数字会变，
#: 超过一周还拿旧的分母去比较就是拿错尺子，所以按周刷新。
BASELINE_MAX_AGE_DAYS = 7

#: 咨询锁 key（ASCII "AUTO" → 0x4155544F）。
#: 为什么用 PostgreSQL 咨询锁而不是文件锁：会话级、进程崩溃/关机自动释放，
#: 不会留下"死锁导致以后永远跑不了"（与 `app.data.sync.DeepenLock` 同一理由）。
AUTO_ADVISORY_LOCK = 0x4155544F

#: 允许查 MAX(trade_date) 的表白名单（表名直接拼进 SQL，必须限制来源）
_DAY_TABLES = ("daily_bars", "market_score", "signals", "daily_reports", "sim_equity")

PANEL_PATH = DATA / "baseline_panel.json"
LEADERBOARD_PATH = DATA / "paper" / "leaderboard.json"

#: 这一层**不**自动补的数据源：全市场同步实测约 2 小时，塞进"登录即用"的路径
#: 会让人等两个小时才看到页面。它们只在 `afc auto --deep`（或网页「运维」页）
#: 里刷新，属于"空闲时做一次"的活。
RANKING_ONLY_SOURCES = ("同类排名",)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _as_date(value: Any) -> date | None:
    """把 SQL/JSON 里各种形态的日期统一成 ``date``（拿不到就 None）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


def _parse_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now()).isoformat(timespec="seconds")


def _max_day(settings: AppSettings, table: str) -> date | None:
    """某张表的 ``MAX(trade_date)``。查不出来返回 None（不抛，页面不能因此白屏）。"""
    if table not in _DAY_TABLES:
        raise ValueError(f"不允许查询的表：{table}")
    try:
        from sqlalchemy import text

        from app.db import get_engine

        with get_engine(settings).connect() as conn:
            value = conn.execute(text(f"SELECT MAX(trade_date) FROM {table}")).scalar()
    except Exception as exc:  # noqa: BLE001 - 探测水位失败不该让整条命令崩
        logger.debug(f"[automation] 读取 {table} 水位失败：{exc}")
        return None
    return _as_date(value)


def _has_report(settings: AppSettings, day: date) -> bool:
    """该交易日是否已有日报行。

    为什么要单独查：``_analysis_catch_up`` 的注释里踩过这个坑——
    「评分成功、日报失败」时 ``market_score`` 有行而 ``daily_reports`` 没有，
    只看 market_score 会误判成"都齐了"。
    """
    try:
        from sqlalchemy import text

        from app.db import get_engine

        with get_engine(settings).connect() as conn:
            count = conn.execute(
                text("SELECT COUNT(*) FROM daily_reports WHERE trade_date = :d"), {"d": day}
            ).scalar()
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[automation] 查日报存在性失败：{exc}")
        return False
    return bool(int(count or 0))


def _freshness(settings: AppSettings) -> dict[str, Any]:
    """数据新鲜度（排名层口径，与页面横幅完全相同）。"""
    try:
        from app.data.freshness import check_freshness

        return check_freshness(settings).to_dict()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[automation] 新鲜度检查失败：{exc}")
        return {"level": "unknown", "message": f"新鲜度检查失败：{exc}", "lag_trading_days": None}


def _paper_status(settings: AppSettings) -> dict[str, Any]:
    """纸面台账水位（落后几个交易日、可补几天）。"""
    try:
        from app.analysis import paper_tracking

        return paper_tracking.status(settings)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[automation] 纸面台账状态读取失败：{exc}")
        return {"note": f"读取失败：{exc}", "lag_trading_days": None, "pending_trading_days": None}


def _plan_due(settings: AppSettings, day: date | None) -> tuple[bool, str]:
    """计划是否该更新（与 16:20 的任务同一判据）。"""
    if day is None:
        return False, "没有行情数据"
    try:
        from app.analysis.trade_plan import should_update

        stock_due, stock_why = should_update(settings, "stock", as_of=day)
        fund_due, fund_why = should_update(settings, "fund", as_of=day)
    except Exception as exc:  # noqa: BLE001
        return False, f"判据不可用：{exc}"
    if stock_due or fund_due:
        return True, f"股票：{stock_why}；基金：{fund_why}"
    return False, f"股票：{stock_why}；基金：{fund_why}"


def _pending_overdue(settings: AppSettings) -> int | None:
    """过期未标记的计划条数——这是**唯一**程序替不了的人工动作。"""
    try:
        from app.analysis.plan_tracking import pending_overdue_count

        return int(pending_overdue_count(settings))
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[automation] 统计过期计划失败：{exc}")
        return None


def panel_age_days(path: Path = PANEL_PATH, *, now: datetime | None = None) -> float | None:
    """基准盘 JSON 的年龄（天）。文件不存在返回 None。"""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 损坏或不存在都按"没有"处理
        return None
    generated = _parse_ts(payload.get("generated_at"))
    if generated is None:
        # 没有时间戳就退回文件修改时间：宁可保守地认为它旧了
        try:
            generated = datetime.fromtimestamp(Path(path).stat().st_mtime)
        except Exception:  # noqa: BLE001
            return None
    return ((now or datetime.now()) - generated).total_seconds() / 86400.0


def baseline_stale(path: Path = PANEL_PATH, *, now: datetime | None = None) -> bool:
    age = panel_age_days(path, now=now)
    return age is None or age > BASELINE_MAX_AGE_DAYS


def _leaderboard_info(now: datetime | None = None) -> dict[str, Any]:
    """赛马榜文件状态（它每天都该重算，成本很低）。"""
    path = LEADERBOARD_PATH
    if not path.exists():
        return {"exists": False, "generated_at": None, "today": False}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"exists": True, "generated_at": None, "today": False}
    generated = _parse_ts(payload.get("generated_at"))
    today = (now or datetime.now()).date()
    return {
        "exists": True,
        "generated_at": None if generated is None else _iso(generated),
        "today": generated is not None and generated.date() == today,
    }


# ---------------------------------------------------------------------------
# plan：只探测，不干活
# ---------------------------------------------------------------------------


def _stage(
    key: str,
    label: str,
    *,
    done: bool,
    detail: str,
    human: str = "",
) -> dict[str, Any]:
    return {"key": key, "label": label, "done": bool(done), "detail": detail, "human": human}


def plan(settings: AppSettings, *, now: datetime | None = None) -> dict[str, Any]:
    """回答"现在缺什么"。只查水位，不跑任何重活。

    返回::

        {
          "as_of": "2026-11-23",
          "level": "ok|warn|stale|unknown",   # 排名层新鲜度
          "lag_trading_days": 0,
          "message": "...",                    # 新鲜度那句话
          "stages": [{key,label,done,detail,human}, ...],
          "human_actions": ["...", ...],       # 只含"程序补不了"的
          "pending_overdue": 3,
        }
    """
    at = now or datetime.now()
    today = at.date()

    fresh = _freshness(settings)
    bars = _max_day(settings, "daily_bars")
    score = _max_day(settings, "market_score")
    report = _max_day(settings, "daily_reports")
    sim = _max_day(settings, "sim_equity")
    paper = _paper_status(settings)
    lag = fresh.get("lag_trading_days")
    level = str(fresh.get("level") or "unknown")
    overdue = _pending_overdue(settings)

    stages: list[dict[str, Any]] = []

    # 1) 行情 + 各评分输入源
    #    注意：整体 level 取"最差的那个源"，但不同源的可补救路径完全不同——
    #    行情/收益快照/基金净值联网几分钟就能补，全市场排名快照要两个钟头。
    #    所以说清楚是哪一源落后，而不是笼统一句"行情没追平"。
    sources = fresh.get("sources") or {}
    lagging = [
        f"{name}（截至 {info.get('date')}，落后 {info.get('lag')} 个交易日）"
        for name, info in sources.items()
        if isinstance(info, dict) and info.get("level") not in (None, "ok")
    ]
    data_done = level == "ok"
    if lagging:
        data_detail = "落后源：" + "；".join(lagging)
    else:
        data_detail = str(fresh.get("message") or (f"行情截至 {bars}" if bars else "本地没有行情"))
    ranking_only = bool(lagging) and all(
        any(str(name).startswith(prefix) for prefix in RANKING_ONLY_SOURCES) for name in sources
        if isinstance(sources[name], dict) and sources[name].get("level") not in (None, "ok")
    )
    if data_done:
        data_human = ""
    elif ranking_only:
        data_human = (
            "排名快照落后（全市场同步约 2 小时，刻意不放进登录路径）："
            "空闲时执行一次 `afc auto --deep`，或在网页「运维」页点「全市场行情同步」"
        )
    else:
        data_human = "行情没追平：联网后重跑一次 `afc auto`（或打开看板等它自动补）"
    stages.append(
        _stage(
            "data",
            "行情与评分输入",
            done=data_done,
            detail=data_detail,
            human=data_human,
        )
    )

    # 2) 评分 + 日报（同一天要两者都在，才算补齐）
    analysis_done = bool(bars) and score == bars and bool(report) and report >= bars
    analysis_detail = []
    analysis_detail.append(f"评分截至 {score}" if score else "没有评分")
    analysis_detail.append(f"日报截至 {report}" if report else "没有日报")
    if bars and score == bars and report is not None and report < bars:
        analysis_detail.append("评分已到最新但日报落后——这正是「评分成功、日报失败」的形态")
    stages.append(
        _stage(
            "analysis",
            "市场评分与日报",
            done=analysis_done,
            detail="；".join(analysis_detail),
            human="" if analysis_done else "评分/日报没补齐：`afc auto`（会走同一条日流水线）",
        )
    )

    # 3) 模拟仓
    sim_detail = f"模拟仓权益截至 {sim}" if sim else "没有模拟仓权益记录"
    if bars and sim and sim < bars:
        sim_detail += f"（行情已到 {bars}，落后 {(bars - sim).days} 个自然日）"
    sim_done = bool(bars) and sim == bars
    stages.append(
        _stage(
            "sim",
            "多策略模拟仓",
            done=sim_done,
            detail=sim_detail,
            human="" if sim_done else "模拟仓没推进：`afc auto`（引擎拒绝用未确认行情结算，属正常保护）",
        )
    )

    # 4) 纸面台账
    paper_lag = paper.get("lag_trading_days")
    paper_pending = paper.get("pending_trading_days")
    paper_done = paper_lag == 0 and paper_pending == 0
    stages.append(
        _stage(
            "paper",
            "纸面台账（前向跟踪）",
            done=paper_done,
            detail=(
                str(paper.get("note") or "")
                if paper_lag is None
                else f"落后 {paper_lag} 个交易日，待补 {paper_pending} 天"
            ),
            human="" if paper_done else "纸面台账落后：`afc auto`（补完才能算前向命中率）",
        )
    )

    # 5) 交易计划
    due, due_why = _plan_due(settings, bars)
    stages.append(
        _stage(
            "plan",
            "交易计划（条件单/方案）",
            done=not due,
            detail=due_why,
            human="" if not due else "计划还没更新到今天：`afc auto` 会自动补（执行层行情落后时才会拒绝生成）",
        )
    )

    # 6) 基准盘（B1）
    age = panel_age_days(PANEL_PATH, now=at)
    panel_done = age is not None and age <= BASELINE_MAX_AGE_DAYS
    stages.append(
        _stage(
            "baseline",
            "公开战法基准盘（B1）",
            done=panel_done,
            detail=(
                "还没有基准盘"
                if age is None
                else f"{age:.1f} 天前生成（阈值 {BASELINE_MAX_AGE_DAYS} 天）"
            ),
            human="" if panel_done else "基准盘该重算了：`afc auto` 会自动跑（约 20 秒）",
        )
    )

    # 7) 赛马榜（B2）
    board = _leaderboard_info(at)
    stages.append(
        _stage(
            "leaderboard",
            "前向赛马榜（B2）",
            done=bool(board["today"]),
            detail=(
                "今天已生成"
                if board["today"]
                else (f"上次生成于 {board['generated_at']}" if board["exists"] else "还没有赛马榜")
            ),
            human="" if board["today"] else "赛马榜今天还没算：`afc auto`",
        )
    )

    human: list[str] = []
    for item in stages:
        if item["human"] and not item["done"]:
            human.append(item["human"])
    if overdue:
        human.append(
            f"有 {overdue} 条计划已过期或尚未标记——这是程序替不了的一步："
            "请在网页「计划」页按实际成交标记「已执行 / 已放弃」"
        )

    return {
        "as_of": str(today),
        "level": level,
        "lag_trading_days": lag,
        "message": str(fresh.get("message") or ""),
        "stages": stages,
        "human_actions": human,
        "pending_overdue": overdue,
    }


# ---------------------------------------------------------------------------
# run：真的补
# ---------------------------------------------------------------------------


class _AutoLock:
    """跨进程互斥：登录自启的任务与手敲的 ``afc auto`` 不能同时补。

    没抢到就**直接返回**而不是排队：两边跑的都是同一批幂等步骤，
    排队只会让第二个进程白等几分钟。
    """

    def __init__(self, settings: AppSettings) -> None:
        self._settings = settings
        self._conn: Any = None

    def acquire(self) -> tuple[bool, str]:
        try:
            from sqlalchemy import text

            from app.db import get_engine

            conn = get_engine(self._settings).connect()
            got = conn.execute(
                text("SELECT pg_try_advisory_lock(:k)"), {"k": AUTO_ADVISORY_LOCK}
            ).scalar()
            if not got:
                conn.close()
                return False, "已有一个自动补齐在运行（登录自启或另一个 afc auto），这次跳过。"
            self._conn = conn
            return True, "已获得自动补齐锁"
        except Exception as exc:  # noqa: BLE001
            return False, f"无法连接数据库：{exc}"

    def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            from sqlalchemy import text

            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": AUTO_ADVISORY_LOCK})
            conn.close()
        except Exception:  # noqa: BLE001 - 连接断了锁会自动释放
            pass


def _step(label: str, func: Callable[[], Any]) -> dict[str, Any]:
    """跑一步，把结果/异常都收到同一形状里（单步失败不影响其它步）。"""
    started = datetime.now()
    try:
        payload = func()
    except Exception as exc:  # noqa: BLE001 - 明确记录，绝不谎报成功
        logger.exception(f"[automation] 步骤失败：{label}")
        return {
            "label": label,
            "ok": False,
            "detail": f"{type(exc).__name__}: {exc}",
            "seconds": round((datetime.now() - started).total_seconds(), 1),
        }
    return {
        "label": label,
        "ok": True,
        "detail": _brief(payload),
        "seconds": round((datetime.now() - started).total_seconds(), 1),
        "payload": payload,
    }


def _brief(payload: Any, *, limit: int = 400) -> str:
    """把 job 返回的嵌套 dict 压成一行人话（存档要能读，不能整坨 JSON）。"""
    if payload is None:
        return "无需动作"
    if isinstance(payload, str):
        return payload[:limit]
    if isinstance(payload, dict):
        parts: list[str] = []
        for key, value in payload.items():
            if isinstance(value, dict):
                inner = "、".join(
                    f"{k}={v}" for k, v in list(value.items())[:4] if not isinstance(v, (dict, list))
                )
                parts.append(f"{key}（{inner}）" if inner else str(key))
            elif isinstance(value, (list, tuple)):
                parts.append(f"{key}×{len(value)}")
            else:
                parts.append(f"{key}={value}")
        text = "；".join(parts)
        return text[:limit]
    if isinstance(payload, (list, tuple)):
        return f"{len(payload)} 项"
    return str(payload)[:limit]


def _align(settings: AppSettings, *, allow_network: bool) -> Any:
    """补齐"业务数据与产出"：优先复用登录自启那条路径。"""
    if allow_network:
        from app.scheduler.jobs import job_startup_backfill

        return job_startup_backfill(settings)

    # 断网模式：只补不依赖网络的步骤（评分/日报 → 模拟仓 → 计划）。
    # 这里直接用同族私有函数是刻意的：它们就是 16:00/16:15/16:20 三个定时任务
    # 的实现体，另写一份必然漂移。
    from app.analysis import run_daily_pipeline
    from app.scheduler.jobs import _advance_simulation, _plan_catch_up

    summary: dict[str, Any] = {}
    summary["分析补全"] = _brief(run_daily_pipeline(settings, with_sync=False))
    summary["模拟仓"] = _advance_simulation(settings)
    summary["计划补全"] = _plan_catch_up(settings)
    return summary


def extras(settings: AppSettings) -> dict[str, Any]:
    """补齐"每天该有一次、但 job_startup_backfill 不管"的产物。

    * 纸面台账**对账**：只有对账完，前向命中率才是真的（快照本身由 backfill 采）
    * 前向赛马榜：按 Wilson 下界排序，样本不足时明确拒绝排名
    * 基准盘：超过 ``BASELINE_MAX_AGE_DAYS`` 天才重算（约 20 秒，不必每天跑）

    任何一步失败都只记录，不抛——它挂在登录自启链路的末尾，不能反过来阻断服务。
    """
    from app.analysis import paper_tracking

    out: dict[str, Any] = {}

    recon: Any = None
    try:
        recon = paper_tracking.reconcile(settings)
        orders = ((recon or {}).get("summary") or {}).get("5", {}).get("orders") or {}
        out["台账对账"] = (
            f"记录 {recon.get('n_records')} 条，5 日窗口 right/wrong/pending="
            f"{orders.get('right')}/{orders.get('wrong')}/{orders.get('pending')}"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[automation] 纸面台账对账失败：{exc}")
        out["台账对账"] = f"失败：{type(exc).__name__}: {exc}"

    try:
        board = paper_tracking.leaderboard(settings, recon=recon)
        rows = board.get("rows") or []
        eligible = [r for r in rows if r.get("verdict") == "可提交 admission 评审"]
        out["赛马榜"] = f"{len(rows)} 个账户，可提交评审 {len(eligible)} 个"
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[automation] 赛马榜生成失败：{exc}")
        out["赛马榜"] = f"失败：{type(exc).__name__}: {exc}"

    if baseline_stale():
        try:
            out["基准盘"] = _rebuild_panel()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[automation] 基准盘重算失败：{exc}")
            out["基准盘"] = f"失败：{type(exc).__name__}: {exc}"
    else:
        out["基准盘"] = "未到期，跳过"
    return out


def _rebuild_panel() -> str:
    """重算 B1 基准盘并写回 ``data/baseline_panel.json``。

    为什么要 importlib 加载 ``scripts/baseline_panel.py``：它是脚本而不是包
    （``scripts/`` 没有 ``__init__.py``，也不该为了这一处变成包）。
    逻辑只有一份，CLI 与自动化共用，不复制。
    """
    path = ROOT / "scripts" / "baseline_panel.py"
    spec = importlib.util.spec_from_file_location("afc_baseline_panel", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {path}")
    module = importlib.util.module_from_spec(spec)
    # 必须先登记到 sys.modules：该脚本用了 `from __future__ import annotations`，
    # dataclasses 处理注解时要去 sys.modules 里取模块，否则报 NoneType.__dict__。
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(spec.name, None)
        raise

    panel = module.build_panel()
    rows = panel.get("rows") or []
    if not rows:
        raise RuntimeError("基准盘没有任何结果（行情可能不全），保留旧文件")
    target = Path(module.OUTPUT)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(panel, ensure_ascii=False, indent=2), encoding="utf-8")
    typical = ((panel.get("summary") or {}).get("close") or {}).get("typical") or {}
    return (
        f"{len(rows)} 条明细，池内战法中位夏普 {typical.get('sharpe')}"
        f"（{typical.get('n_rows')} 条）→ {target.relative_to(ROOT)}"
    )


def deep_refresh(
    settings: AppSettings,
    *,
    steps: tuple[str, ...] = ("market", "universe_stock", "universe_fund", "peer_rank"),
    timeout: float = 7200.0,
    poll: float = 5.0,
) -> str:
    """前台跑完「全市场同步」（实测约 2 小时）。

    为什么默认不跑：它是**唯一**能补上「同类排名」那个源的办法，但两个钟头的
    等待不该发生"登录即用"的路径上。所以只在 ``afc auto --deep`` 或网页
    「运维」页里触发，而且复用网页那套四步逻辑（`app.web.refresh_all_job`），
    不另写一份同步实现。
    """
    import time

    from app.web.refresh_all_job import refresh_all_jobs

    ok, why = refresh_all_jobs.start(settings, steps=list(steps), trigger="afc auto --deep")
    if not ok:
        return f"未能启动：{why}"
    deadline = time.monotonic() + timeout
    try:
        while refresh_all_jobs.is_running():
            if time.monotonic() > deadline:
                refresh_all_jobs.cancel()
                return f"超时（{timeout / 60:.0f} 分钟）已请求停止，未完成部分留待下次"
            time.sleep(poll)
    except KeyboardInterrupt:
        refresh_all_jobs.cancel()
        raise
    status = refresh_all_jobs.status()
    return str(getattr(status, "message", "") or getattr(status, "error", "") or "已完成")


def _write_state(result: dict[str, Any], path: Path = STATE_PATH) -> str:
    """把本次结果落盘（只留最近一次：历史在 logs 里）。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(path)
    except Exception as exc:  # noqa: BLE001 - 写不了状态不影响本次补齐
        logger.warning(f"[automation] 写状态文件失败：{exc}")
        return ""


def load_state(path: Path = STATE_PATH) -> dict[str, Any] | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def run(
    settings: AppSettings,
    *,
    force: bool = False,
    allow_network: bool = True,
    deep: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """把缺口补齐，然后重新探测一次，返回"还剩什么"。

    返回::

        {"ok": bool, "reason": str|None, "started_at", "finished_at", "seconds",
         "steps": [{label, ok, detail, seconds, payload?}],
         "plan": {...}, "human_actions": [...], "state_path": "..."}
    """
    started = datetime.now()
    lock = _AutoLock(settings)
    ok, why = lock.acquire()
    if not ok:
        return {
            "ok": False,
            "reason": why,
            "started_at": _iso(started),
            "finished_at": _iso(),
            "seconds": 0.0,
            "steps": [],
            "plan": plan(settings, now=now),
            "human_actions": [],
            "state_path": "",
        }

    steps: list[dict[str, Any]] = []
    try:
        steps.append(_step("对齐：行情/消息面/评分/模拟仓/纸面快照/计划", lambda: _align(settings, allow_network=allow_network)))
        if deep:
            steps.append(_step("全市场同步（--deep，可能数十分钟）", lambda: deep_refresh(settings)))
        steps.append(_step("收尾：台账对账/赛马榜/基准盘", lambda: extras(settings)))
        if force and baseline_stale() is False:
            steps.append(_step("基准盘（--force 重算）", _rebuild_panel))
    finally:
        lock.release()

    after = plan(settings, now=now)
    result = {
        "ok": True,
        "reason": None,
        "started_at": _iso(started),
        "finished_at": _iso(),
        "seconds": round((datetime.now() - started).total_seconds(), 1),
        "steps": steps,
        "plan": after,
        "human_actions": after.get("human_actions") or [],
        "state_path": "",
    }
    result["state_path"] = _write_state(result)
    return result


def digest(result: dict[str, Any]) -> list[str]:
    """把一次 ``run`` 的结果压成给用户看的几行（按"要不要动手"排序）。"""
    lines: list[str] = []
    if not result.get("ok"):
        lines.append(f"❌ 这次没跑：{result.get('reason') or '未知原因'}")
        return lines

    steps = result.get("steps") or []
    failed = [s for s in steps if not s.get("ok")]
    if failed:
        for item in failed:
            lines.append(f"⚠️ {item.get('label')} 失败：{item.get('detail')}")
    else:
        lines.append(
            "✅ 补齐完成："
            + "；".join(f"{s.get('label')} {s.get('seconds')}s" for s in steps)
        )

    human = result.get("human_actions") or []
    if human:
        lines.append("")
        lines.append("需要你动手的（程序补不了）：")
        for index, item in enumerate(human, start=1):
            lines.append(f"  {index}. {item}")
    else:
        lines.append("✅ 没有需要你动手的步骤——可以关掉窗口了。")
    return lines


@dataclass(frozen=True)
class AutomationSummary:
    """给网页/日报用的极简摘要（只有结论，不塞整个 steps）。"""

    ok: bool
    headline: str
    human_actions: tuple[str, ...]

    @classmethod
    def of(cls, result: dict[str, Any]) -> AutomationSummary:
        lines = digest(result)
        return cls(
            ok=bool(result.get("ok")),
            headline=lines[0] if lines else "",
            human_actions=tuple(result.get("human_actions") or ()),
        )


__all__ = [
    "AutomationSummary",
    "BASELINE_MAX_AGE_DAYS",
    "LEADERBOARD_PATH",
    "PANEL_PATH",
    "STATE_PATH",
    "baseline_stale",
    "deep_refresh",
    "digest",
    "extras",
    "load_state",
    "panel_age_days",
    "plan",
    "run",
]
