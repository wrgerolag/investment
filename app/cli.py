"""命令行入口（Typer）。

用法::

    python -m app.cli init-db
    python -m app.cli doctor
    python -m app.cli add-stock 000001
    python -m app.cli sync
    python -m app.cli score
    python -m app.cli report
    python -m app.cli web

所有命令的公共行为：
* `--config` 指定配置文件（默认自动查找 config.yaml）
* 自动初始化日志（按天滚动到 ./logs/）
* 数据库命令会先确保库/表就绪，缺表时给出可照做的提示
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

import typer
from loguru import logger

from app import __version__
from app.config import AppSettings, ConfigError, find_config_file, load_settings, normalize_code
from app.utils.logger import setup_logger

app = typer.Typer(
    name="afc",
    help="A股 / ETF 的个人投资研究与组合管理工具（本地运行，不接券商实盘）",
    no_args_is_help=True,
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)

#: 全局状态：由 main() 填充（Typer 回调里初始化）
STATE: dict[str, object] = {}


# ---------------------------------------------------------------------------
# 公共工具
# ---------------------------------------------------------------------------


def _settings(config: Path | None = None, *, require: bool = True) -> AppSettings:
    """加载配置（带缓存）。

    显式传 `config` 时会把它写进环境变量 `AFC_CONFIG_FILE`，
    这样下游（数据同步、分析、日报）即使自己调用 `load_settings()`
    也会读到同一个文件，不会出现「命令用 A 配置、内部用 B 配置」的错乱。
    """
    if config is not None:
        STATE["settings"] = None  # 显式指定配置时丢弃旧缓存
        os.environ["AFC_CONFIG_FILE"] = str(config)

    cached = STATE.get("settings")
    if cached is not None and config is None:
        return cached  # type: ignore[return-value]

    try:
        settings = load_settings(config, require=require)
    except ConfigError as exc:
        typer.secho(f"\n[配置错误] {exc}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    setup_logger(settings.logs_dir, str(STATE.get("log_level") or "INFO"))
    STATE["settings"] = settings
    return settings


def _engine(settings: AppSettings | None = None, *, long_task: bool = False):
    """取引擎，连不上时打印排查建议后退出。"""
    from app.db import DatabaseUnavailable, get_engine

    settings = settings or _settings()
    try:
        return get_engine(settings, for_long_task=long_task)
    except DatabaseUnavailable as exc:
        typer.secho(f"\n[数据库不可用]\n{exc}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=3) from exc


def _ensure_schema(settings: AppSettings, engine=None) -> None:
    """确保迁移已应用（缺表时自动补跑迁移）。"""
    from app.db import MigrationError, run_migrations, table_exists

    engine = engine or _engine(settings)
    if not table_exists("daily_bars", engine=engine):
        typer.secho("检测到数据库尚未初始化，正在自动执行迁移…", fg=typer.colors.YELLOW)
    try:
        run_migrations(engine, settings=settings)
    except MigrationError as exc:
        typer.secho(f"\n[迁移失败] {exc}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=4) from exc


def _print_table(rows: list[dict], columns: list[str] | None = None, title: str = "") -> None:
    """极简表格输出（不引入 pandas 表格格式化，避免编码问题）。"""
    if not rows:
        typer.echo("（无数据）")
        return
    columns = columns or list(rows[0].keys())
    widths = {c: max(len(str(c)), *(len(str(r.get(c, ""))) for r in rows)) for c in columns}
    widths = {c: min(w, 28) for c, w in widths.items()}
    line = "  ".join(str(c).ljust(widths[c]) for c in columns)
    if title:
        typer.secho(title, fg=typer.colors.CYAN, bold=True)
    typer.secho(line, fg=typer.colors.WHITE, bold=True)
    typer.echo("-" * len(line))
    for row in rows:
        typer.echo("  ".join(str(row.get(c, ""))[: widths[c]].ljust(widths[c]) for c in columns))


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: Annotated[bool, typer.Option("--version", "-V", help="显示版本号，然后退出")] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="配置文件路径（等价于环境变量 AFC_CONFIG_FILE）"),
    ] = None,
    log_level: Annotated[str, typer.Option("--log-level", help="日志级别")] = "INFO",
) -> None:
    """全局选项。

    这里**只做轻量初始化**（版本号、日志、配置路径），
    不在这里强制加载配置或连接数据库——这样 `--help`、`--version`
    以及参数报错都能快速返回，也不会因为数据库不可用而卡住。
    """
    if version:
        typer.echo(f"ashare-fund-copilot {__version__}")
        raise typer.Exit(code=0)

    if ctx.invoked_subcommand is None:
        # 没有子命令时不报「Missing command」，直接展示帮助
        typer.echo(ctx.get_help())
        raise typer.Exit(code=0)

    STATE["log_level"] = log_level
    if config is not None:
        os.environ["AFC_CONFIG_FILE"] = str(config)

    log_dir = Path("./logs")
    try:
        path = find_config_file(config)
        if path is not None:
            os.environ.setdefault("AFC_CONFIG_FILE", str(path))
            logs_setting = _peek_logs_dir(path)
            if logs_setting:
                log_dir = logs_setting
    except ConfigError:
        pass  # 配置有问题时留给具体命令给出完整报错
    setup_logger(log_dir, log_level)


def _peek_logs_dir(path: Path) -> Path | None:
    """从 YAML 里读 logs 目录（没有该字段就用默认 ./logs）。"""
    import yaml

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return None
    if isinstance(data, dict):
        value = data.get("log_dir") or data.get("logs_dir")
        if value:
            return Path(str(value))
    return None


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------


@app.command("init-db")
def init_db(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config", "-c", help="配置文件路径（也可用环境变量 AFC_CONFIG_FILE）", envvar="AFC_CONFIG_FILE"
        ),
    ] = None,
    no_migrate: Annotated[bool, typer.Option("--no-migrate", help="只建库不建表")] = False,
) -> None:
    """初始化数据库：自动创建 database 并执行全部迁移（幂等，可重复运行）。"""
    from app.db import DatabaseUnavailable, bootstrap

    settings = _settings(config)
    typer.echo(f"配置：{settings.config_path or '(内置默认值)'}")
    typer.echo(f"目标库：{settings.database.safe_dsn()}")
    try:
        engine = bootstrap(settings, run_migration=not no_migrate)
    except DatabaseUnavailable as exc:
        typer.secho(f"\n[数据库不可用]\n{exc}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=3) from exc

    from app.db import applied_versions, table_exists
    from app.models import ALL_TABLES

    names = sorted(n for n in ALL_TABLES if table_exists(n, engine=engine))
    typer.secho(f"\n初始化完成：已就绪 {len(names)} 张表", fg=typer.colors.GREEN, bold=True)
    typer.echo("  表：" + ", ".join(names))
    typer.echo("  迁移：" + (", ".join(sorted(applied_versions(engine))) or "（无）"))
    typer.echo("\n下一步： python -m app.cli sync   # 拉取自选池从 start_date 到今天的行情")


@app.command("migrate")
def migrate(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="只列出待执行的迁移")] = False,
) -> None:
    """执行未应用的迁移脚本（每个文件一个事务，幂等）。"""
    from app.db import run_migrations

    settings = _settings(config)
    engine = _engine(settings)
    applied = run_migrations(engine, settings=settings, dry_run=dry_run)
    if applied:
        typer.secho(f"已应用/待应用迁移：{', '.join(applied)}", fg=typer.colors.GREEN)
    else:
        typer.echo("没有需要应用的迁移（数据库已是最新）。")


@app.command("doctor")
def doctor(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config", "-c", help="配置文件路径（也可用环境变量 AFC_CONFIG_FILE）", envvar="AFC_CONFIG_FILE"
        ),
    ] = None,
) -> None:
    """环境自检：配置、Python 依赖、数据库连通性、各数据源可用性、连接池。"""
    settings = _settings(config, require=False)
    typer.secho("=== 配置文件 ===", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"路径：{settings.config_path or '(未找到 config.yaml，使用内置默认值)'}")
    typer.echo(f"start_date：{settings.start_date}   时区：{settings.timezone}")
    typer.echo(f"连接串：{settings.database.safe_dsn()}")

    typer.secho("\n=== 数据源依赖 ===", fg=typer.colors.CYAN, bold=True)
    from app.data.sources import build_registry

    registry = build_registry(
        settings.data_sources.priority,
        priority_by_asset=settings.data_sources.priority_by_asset,
        adjust=settings.strategy.adjust,
    )
    for source in registry.sources:
        mark = "可用" if source.is_available() else "未安装（将被自动跳过）"
        color = typer.colors.GREEN if source.is_available() else typer.colors.YELLOW
        typer.secho(f"  {source.name:10s} {source.label:22s} {mark}", fg=color)

    typer.secho("\n=== 数据库 ===", fg=typer.colors.CYAN, bold=True)
    from app.db import DatabaseUnavailable, ensure_database, test_connection

    try:
        created = ensure_database(settings.database)
        typer.secho(
            f"  数据库 {'已新建' if created else '已存在'}：{settings.database.database}",
            fg=typer.colors.GREEN,
        )
        info = test_connection(settings=settings)
        typer.echo(
            f"  PostgreSQL：{info['server_version']}   当前用户：{info['user']}   库：{info['database']}"
        )
        typer.echo(f"  连接池：{info['pool']}")
        from app.db import applied_versions, table_exists

        engine = _engine(settings)
        existing = [
            t
            for t in ("instruments", "daily_bars", "sync_state")
            if table_exists(t, engine=engine)
        ]
        typer.echo(f"  业务表：{'、'.join(existing) if existing else '尚未建表（请运行 init-db）'}")
        typer.echo(f"  迁移版本：{', '.join(sorted(applied_versions(engine))) or '（无）'}")
    except DatabaseUnavailable as exc:
        typer.secho("  连接失败：", fg=typer.colors.RED, bold=True, err=True)
        typer.secho(f"{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=3) from exc

    typer.secho("\n=== 交易日历 ===", fg=typer.colors.CYAN, bold=True)
    from app.data.calendar import TradingCalendar

    try:
        calendar = TradingCalendar.from_first_available()
        typer.echo(
            f"  来源：{calendar.source}  交易日 {len(calendar)} 天  范围 {calendar.min_date} ~ {calendar.max_date}"
        )
        today = date.today()
        typer.echo(f"  今天（{today}）是否交易日：{'是' if calendar.is_trading_day(today) else '否'}")
        typer.echo(f"  最近交易日：{calendar.latest_open_on_or_before(today)}")
    except Exception as exc:  # noqa: BLE001
        typer.secho(f"  日历获取失败：{exc}", fg=typer.colors.YELLOW)

    typer.secho("\n=== 参数一致性 ===", fg=typer.colors.CYAN, bold=True)
    from app.analysis.param_guard import check_param_consistency

    try:
        guard = check_param_consistency(settings)
        color = {
            "ok": typer.colors.GREEN,
            "expected": typer.colors.YELLOW,
            "unknown": typer.colors.YELLOW,
            "blocking": typer.colors.RED,
        }.get(guard.severity, typer.colors.YELLOW)
        typer.secho(
            f"  准入结论：{guard.admission_label or '（无准入报告）'}", fg=color
        )
        typer.echo(
            f"  训练段参数：{guard.n_mismatches} 处未回接生产"
            f"（严重度 {guard.severity}）"
        )
        for row in guard.mismatches:
            typer.echo(
                f"    - {row.get('account')}.{row.get('param')}: "
                f"selected={row.get('selected')} config={row.get('config')}"
            )
        for warning in guard.pool_warnings:
            typer.secho(f"    ! {warning.to_dict()['message']}", fg=typer.colors.YELLOW)
        for note in guard.notes:
            typer.echo(f"    · {note}")
    except Exception as exc:  # noqa: BLE001
        typer.secho(f"  检查失败：{exc}", fg=typer.colors.YELLOW)


@app.command("param-check")
def param_check(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config", "-c", help="配置文件路径（也可用环境变量 AFC_CONFIG_FILE）", envvar="AFC_CONFIG_FILE"
        ),
    ] = None,
) -> None:
    """参数一致性闸门：准入结论 vs 生产配置 vs 标的池充足度（只读，不改配置）。

    退出码：0 = 一致或未准入属预期；4 = 已验证通过却未回接生产（必须处理）。
    """
    from app.analysis.param_guard import check_param_consistency, format_report_text

    settings = _settings(config, require=False)
    report = check_param_consistency(settings)
    typer.echo(format_report_text(report))
    if report.severity == "blocking":
        typer.secho(
            "已被准入验证的参数未在生产生效：请回接 config.yaml，或说明不生效的理由。",
            fg=typer.colors.RED,
            bold=True,
            err=True,
        )
        raise typer.Exit(code=4)


# ---------------------------------------------------------------------------
# 自选池
# ---------------------------------------------------------------------------


def _add_codes(group: str, codes: list[str]) -> None:
    """把代码写入 config.yaml 的 watchlist（**保留原文件的注释与格式**）。

    ⚠️ **必须用 `ruamel.yaml` 而不是 `PyYAML`**
    ------------------------------------------
    早先这里是 `yaml.safe_load` + `yaml.safe_dump` 全量重写。后果是
    **整个 config.yaml 的所有注释都被抹掉**——实测已经发生过一次：
    用户在配置里写的解释（回撤推导、调度顺序依赖、为什么用 127.0.0.1
    而不是 localhost 等）**全部丢失**，而**没有任何报错或提示**。

    `ruamel.yaml` 的 round-trip 模式保留注释、键顺序与引号风格，
    只改动被赋值的那几个键。这是处理"用户手写配置文件"的正确工具。
    """
    from ruamel.yaml import YAML

    settings = _settings()
    path = Path(settings.config_path) if settings.config_path else Path.cwd() / "config.yaml"
    if not path.exists():
        example = Path(__file__).resolve().parent.parent / "config.example.yaml"
        path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        typer.secho(f"已从模板生成 {path}", fg=typer.colors.YELLOW)

    yaml_rt = YAML()  # round-trip 模式：保留注释与格式
    yaml_rt.preserve_quotes = True
    yaml_rt.indent(mapping=2, sequence=4, offset=2)
    with path.open(encoding="utf-8") as fh:
        data = yaml_rt.load(fh) or {}
    watchlist = data.setdefault("watchlist", {})
    current = list(watchlist.get(group) or [])

    added: list[str] = []
    for raw in codes:
        code = normalize_code(raw)
        if not code:
            continue
        if code in current:
            continue
        current.append(code)
        added.append(code)

    if not added:
        typer.echo("没有新增标的。")
        return
    watchlist[group] = current

    # **给 HH:MM 时间字段强制加引号**。
    #
    # YAML 1.1（PyYAML 用的就是 1.1）把**未加引号**的 `15:30` 解析成
    # **六十进制整数** `15*60+30 = 930`。而 `ruamel.yaml` round-trip 写出时
    # 不会主动加引号——实测踩到：配置被写成 `update_time: 930`，
    # 于是 `load_settings` 直接校验失败 6 个字段。
    #
    # 这里显式写成 `SingleQuotedScalarString`，保证无论谁读都是字符串。
    from ruamel.yaml.scalarstring import SingleQuotedScalarString

    schedule = data.get("schedule")
    if schedule is not None:
        for time_key in (
            "update_time",
            "news_time",
            "score_time",
            "sim_time",
            "plan_time",
            "report_time",
        ):
            value = schedule.get(time_key)
            if value is None:
                continue
            # 已经是整数 = 之前被六十进制吃掉的，先还原再引号
            if isinstance(value, int):
                hh, mm = divmod(value, 60)
                value = f"{hh:02d}:{mm:02d}"
            schedule[time_key] = SingleQuotedScalarString(str(value))

    with path.open("w", encoding="utf-8") as fh:
        yaml_rt.dump(data, fh)
    preview = "、".join(added[:8]) + ("" if len(added) <= 8 else f" 等 {len(added)} 只")
    typer.secho(f"已写入 {path}：{group} += {preview}", fg=typer.colors.GREEN)

    # 登记到 instruments 表并补全中文名（这一步会联网，只在这里做一次）
    try:
        from app.data.sync import DataSynchronizer
        from app.db import get_engine

        asset_type = {"stocks": "stock", "etfs": "etf", "indices": "index"}[group]
        synchronizer = DataSynchronizer(settings, engine=get_engine(settings))
        # **一次拉该类名录，再从映射里取名**。
        # 早先是逐只调用 `_lookup_name`，每次都会重新拉一遍全量名录
        # （baostock 5000+ 条）——给 80 只股票取名要 20 分钟以上，
        # 而拉一次只要约 1 秒。这里改成拉一次、查 N 次。
        #
        # 并且**只拉这一类**：A 股与基金代码都是 6 位数字会冲突
        # （`000001` 既是平安银行也是华夏成长混合），
        # 合并多类名录会让名字互相覆盖。
        names = synchronizer.registry.name_map(asset_type)
        missing = [code for code in added if not names.get(code)]
        for code in added:
            typer.echo(f"  {code}（{asset_type}） -> {names.get(code) or '（名录里没有，稍后同步时再补）'}")
        # 按类型传入，避免跨类型串名
        synchronizer.register_instruments(names_by_type={asset_type: names}, fetch_names=False)
        if missing:
            typer.secho(
                f"  提示：{len(missing)} 只未在名录中找到名称，不影响登记与同步。",
                fg=typer.colors.YELLOW,
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"登记标的时出错（不影响自选池写入）：{exc}")

    typer.echo("\n下一步： python -m app.cli sync")


@app.command("add-stock")
def add_stock(
    codes: Annotated[list[str], typer.Argument(help="股票代码，可写多个")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """添加自选股票到 config.yaml。"""
    _settings(config)
    _add_codes("stocks", list(codes))


@app.command("add-etf")
def add_etf(
    codes: Annotated[list[str], typer.Argument(help="ETF 代码，可写多个")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """添加自选 ETF 到 config.yaml。"""
    _settings(config)
    _add_codes("etfs", list(codes))



@app.command("add-index")
def add_index(
    codes: Annotated[list[str], typer.Argument(help="指数代码，如 000300")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """添加自选指数到 config.yaml。"""
    _settings(config)
    _add_codes("indices", list(codes))


@app.command("watchlist")
def show_watchlist(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """查看当前自选池。"""
    settings = _settings(config, require=False)
    watch = settings.watchlist
    rows = []
    for asset_type, codes in (
        ("stock", watch.stocks),
        ("etf", watch.etfs),
        ("index", watch.indices),
    ):
        for code in codes:
            rows.append({"资产类型": asset_type, "代码": code})
    _print_table(rows, ["资产类型", "代码"], title=f"自选池（{len(rows)} 个标的）")


@app.command("register")
def register_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    fetch_names: Annotated[bool, typer.Option("--names", help="联网补全中文名（拉一次名录，很快）")] = True,
) -> None:
    """把自选池**登记进 `instruments`**（幂等，可反复执行）。

    为什么需要单独一个命令
    ----------------------
    登记原先只在 `add-stock` 等命令里做，而那一步**只在真的有新增代码时才执行**。
    于是两种情况下 `instruments` 会落后于 config.yaml：

      * 写 config 成功、登记前中断（实测扩池 82 只时就踩到了）；
      * 手工编辑 config.yaml 加了标的。

    后果很严重：`instruments` 是读路径解析资产类型与复权口径的**唯一权威**
    （见 `app/analysis/prices.resolve_asset_type`）。它缺记录时，
    因子会静默退化——实测股票只登记了 2 只时，
    量能（权重 20%）与情绪（权重 15%）两个因子合计 35% 的权重直接空缺。

    这个命令保证"config 里有 = instruments 里有"，随时可补。
    """
    from sqlalchemy import text

    from app.data.sync import DataSynchronizer
    from app.db import get_engine, read_df

    settings = _settings(config)
    engine = get_engine(settings)
    _ensure_schema(settings, engine)

    watch = settings.watchlist
    total = len(watch.stocks) + len(watch.etfs) + len(watch.indices)
    typer.secho(f"\n自选池共 {total} 个标的，开始登记……", fg=typer.colors.CYAN)

    synchronizer = DataSynchronizer(settings, engine=engine)
    # **按资产类型分开取名称**。A 股、ETF 与指数都是 6 位数字代码，可能撞车，
    # 合并成一个 dict 会让后拉的那类覆盖前一类（历史实测：平安银行被写成过
    # 000001 的旧场外基金名）。
    names_by_type: dict[str, dict[str, str]] = {}
    if fetch_names:
        # 拉一次名录，覆盖全部资产类型（每类只拉一次，见 SourceRegistry.name_map）
        for asset_type in ("stock", "etf"):
            try:
                names_by_type[asset_type] = synchronizer.registry.name_map(asset_type)
            except Exception as exc:  # noqa: BLE001 - 名称拿不到也要登记
                typer.secho(
                    f"  ⚠️ {asset_type} 名录拉取失败（仍会登记，只是没名字）：{exc}",
                    fg=typer.colors.YELLOW,
                )
        total_names = sum(len(v) for v in names_by_type.values())
        typer.echo(
            f"  名录共取到 {total_names} 个名称"
            f"（{'、'.join(f'{k} {len(v)}' for k, v in names_by_type.items())}）"
        )

    synchronizer.register_instruments(names_by_type=names_by_type, fetch_names=False)

    # **跨类型名称冲突自检**：A 股、ETF 与指数共用 6 位数字代码，会撞车。
    # 一旦某类的名字被另一类覆盖，用户会看到"名字与代码对不上"——
    # 这种数据错误比缺数据更糟。
    _check_name_collisions(engine)

    frame = read_df(
        text("SELECT asset_type, count(*) AS n FROM instruments GROUP BY asset_type ORDER BY n DESC"),
        engine=engine,
    )
    typer.secho("\n登记后 instruments 分布：", fg=typer.colors.GREEN)
    for row in frame.to_dict("records"):
        typer.echo(f"  {row['asset_type']:6s} {int(row['n']):5d}")
    stocks = int(frame[frame["asset_type"] == "stock"]["n"].iloc[0]) if not frame.empty else 0
    if stocks < 50:
        typer.secho(
            f"\n  ⚠️ 股票只有 {stocks} 只，量能与情绪因子仍不会生效"
            "（分别需要 ≥50 / ≥20 只）。执行 `python -m app.cli expand-sample --write`",
            fg=typer.colors.YELLOW,
        )
    else:
        typer.secho(
            f"\n  ✓ 股票 {stocks} 只，量能与情绪因子可以生效了。下一步 `python -m app.cli sync` 抓行情。",
            fg=typer.colors.GREEN,
        )


def _board_of(code: str) -> str:
    """判断 A 股代码属于哪个板块。

    为什么需要区分板块
    ------------------
    不只是"标注一下"，而是因为**涨跌停幅度和投资者门槛都不同**：
        主板 ±10%、创业板/科创板 ±20%（科创板还需 50 万门槛）、北交所 ±30%
    选股与风控都必须知道这一点（见 `app.analysis.indicators.a_share_price_limits`）。
    """
    code = normalize_code(code)
    if code.startswith(("688", "689")):
        return "科创板"
    if code.startswith(("300", "301")):
        return "创业板"
    if code.startswith(("600", "601", "603", "605")):
        return "沪市主板"
    if code.startswith(("000", "001", "002", "003")):
        return "深市主板"
    if code.startswith(("4", "8", "920")):
        return "北交所"
    if code.startswith(("5", "1")):
        return "ETF"
    return "其他"


#: 各板块在股票池里的目标占比。
#:
#: 依据是 A 股**实际市值与家数结构**（沪市主板约三成、深市主板约两成、
#: 创业板约两成、科创板约一成半），但**刻意给创业板/科创板留了足够权重**：
#: 用户的策略是趋势/动量类，成长板块是主要机会来源，全按市值配比会让
#: 池子过于偏重大盘蓝筹，选出清一色的银行电力——实测就是这样。
BOARD_MIX: dict[str, float] = {
    "沪市主板": 0.32,
    "深市主板": 0.26,
    "创业板": 0.26,
    "科创板": 0.14,
    "北交所": 0.02,
}


def _pick_stocks_by_board(items: Iterable[Any], *, top: int) -> list[str]:
    """**按板块分层**抽取股票，而不是按名录顺序取前 N 个。

    为什么要分层
    ------------
    名录是按代码排序的，`600000, 600004, 600006 ...`。
    直接取前 300 只的结果是**全部落在沪市主板**，
    深市、创业板、科创板一个都进不来。

    后果不只是"看起来不够全"：
        * 量能/情绪因子只反映沪市主板，**代表性不足**
        * 选股范围缺掉成长板块，推荐结果系统性偏重大盘蓝筹
          （实测选出来的是华能国际、上港集团、华电国际——清一色公用事业）

    Args:
        top: 要多少只。**`top <= 0` 表示"全部"** ——
            这时不需要配额，按板块顺序把每类的全部标的都收下。

    做法：按 `BOARD_MIX` 给每个板块分配名额，板块内按名录顺序取
    （名录自带代码顺序，等价于板块内随机且稳定），不足的名额回填给其他板块。
    """
    buckets: dict[str, list[str]] = {name: [] for name in BOARD_MIX}
    seen: set[str] = set()
    for item in items:
        code = normalize_code(getattr(item, "code", "") or "")
        if not code or code in seen:
            continue
        seen.add(code)
        board = _board_of(code)
        if board in buckets:
            buckets[board].append(code)

    # 「全部」模式：不设配额，板块之间的顺序无关紧要
    if top <= 0:
        return [code for board in BOARD_MIX for code in buckets[board]]

    picks: list[str] = []
    taken = 0
    for board, ratio in BOARD_MIX.items():
        quota = max(1, int(round(top * ratio))) if buckets[board] else 0
        chunk = buckets[board][:quota]
        picks.extend(chunk)
        taken += len(chunk)

    # 名额没用完（某板块家数不足）时，按剩余板块顺序回填，保证总数达到 top
    if taken < top:
        for board in BOARD_MIX:
            if taken >= top:
                break
            for code in buckets[board]:
                if taken >= top:
                    break
                if code in picks:
                    continue
                picks.append(code)
                taken += 1
    return picks[:top]


def _check_name_collisions(engine: object) -> None:
    """自检：同一代码在 `instruments` 与 `universe` 里的名字是否矛盾。

    为什么需要
    ----------
    A 股、ETF 与指数共用 6 位数字代码，跨类型可能重名。如果取名时把
    两类名录合并成一个 dict，后拉的那类就会覆盖前一类——**实测把平安银行
    写成了旧场外基金名录里的名字**。

    这种错误很隐蔽：页面照常显示，只是名字错了。所以登记后主动查一次，
    把矛盾列出来让用户知道，而不是等他自己发现。
    """
    from sqlalchemy import text as _text

    from app.db import read_df as _read_df

    try:
        frame = _read_df(
            _text(
                """
                SELECT i.code, i.name AS 登记名, u.name AS 池中名, i.asset_type
                FROM instruments i
                JOIN universe u ON u.code = i.code AND u.asset_type = i.asset_type
                WHERE i.name IS NOT NULL AND u.name IS NOT NULL
                  AND i.name <> u.name
                ORDER BY i.code
                LIMIT 20
                """
            ),
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 自检失败不影响主流程
        logger.debug(f"名称冲突自检跳过：{exc}")
        return

    if frame.empty:
        typer.secho("  ✓ 名称一致性自检通过（instruments 与 universe 无矛盾）", fg=typer.colors.GREEN)
        return
    typer.secho(
        f"\n  ⚠️ 发现 {len(frame)} 个代码的名称在两张表里不一致：",
        fg=typer.colors.YELLOW,
        bold=True,
    )
    for row in frame.to_dict("records"):
        typer.echo(
            f"    {row['code']}（{row['asset_type']}）"
            f"  instruments=「{row['登记名']}」 vs universe=「{row['池中名']}」"
        )
    typer.echo(
        "    这通常是**代码跨类型撞车**（A 股、ETF 与指数共用 6 位数字代码）。"
        "修正：`python -m app.cli sync --codes <代码>` 会按资产类型重新取名。"
    )


# ---------------------------------------------------------------------------
# 同步
# ---------------------------------------------------------------------------


def _parse_codes(value: str | None) -> list[str] | None:
    if not value:
        return None
    return [normalize_code(c) for c in value.split(",") if c.strip()]


@app.command("sync")
def sync(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config", "-c", help="配置文件路径（也可用环境变量 AFC_CONFIG_FILE）", envvar="AFC_CONFIG_FILE"
        ),
    ] = None,
    only: Annotated[str | None, typer.Option("--only", help="只同步 stock/etf/index")] = None,
    codes: Annotated[str | None, typer.Option("--codes", help="只同步指定代码，逗号分隔")] = None,
    as_of: Annotated[str | None, typer.Option("--as-of", help="模拟日期 YYYY-MM-DD（测试用）")] = None,
    register: Annotated[bool, typer.Option("--register/--no-register", help="同步前登记标的名称")] = True,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            help="历史起点下限 YYYY-MM-DD（只影响从未同步过的标的；批量扩池时用它压到 2 年）",
        ),
    ] = None,
    all_stocks: Annotated[
        bool,
        typer.Option(
            "--all-stocks",
            help="同步 instruments 表里的**全部 A 股**（不只是 config 的 watchlist）",
        ),
    ] = False,
) -> None:
    """增量同步：只补上次运行到现在的缺失交易日（启动补全就靠它）。

    `--since` 是**批量扩池的关键**：全 A 股 5,500 只 × 8.5 年会要 11+ 小时，
    而选股只用近 1 年窗口（`权益主动` = ret_3m/6m/1y）。压到 2 年约 4 小时，
    就能让全部标的先"可筛"；之后对入围的少数标的再加深历史。

    `--all-stocks` 从 `instruments` 取全市场名录，**不需要把 5,500 个代码
    写进 config.yaml**（那会把配置文件撑到几万行，并冲掉所有注释）。

        # 全 A 股首次铺底（约 4 小时，可断点续跑）
        python -m app.cli register-all-stocks
        python -m app.cli sync --all-stocks --since 2024-10-01

        # 日常增量（只跑 watchlist，很快）
        python -m app.cli sync
    """
    from app.data.sync import sync_watchlist

    settings = _settings(config)
    # 先做参数解析：参数写错就立刻报错，不必先去连数据库
    target = _parse_date(as_of)
    since_day = _parse_date(since)
    parsed_codes = _parse_codes(codes)
    _ensure_schema(settings)
    report = sync_watchlist(
        settings,
        as_of=target,
        only=only,
        codes=parsed_codes,
        register=register,
        since=since_day,
        all_instruments=all_stocks,
    )
    _print_sync_report(report)
    if report.failed:
        raise typer.Exit(code=1)


@app.command("factor-sync")
def factor_sync(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    days: Annotated[int, typer.Option("--days", help="最多补多少个工作日（默认 30）")] = 30,
    end: Annotated[str | None, typer.Option("--end", help="截止日 YYYY-MM-DD（默认今天）")] = None,
) -> None:
    """补齐全市场的除权除息阶梯因子（方案 A：前复权在读取层现算）。

    每个工作日调用一次 baostock 的全市场接口（`query_daily_adjust_factor`），
    水位记在 sync_state（code=__adj_factor__）。某天失败时水位不推进，重跑即续。
    """
    import json as _json

    settings = _settings(config)
    target = _parse_date(end)
    _ensure_schema(settings)
    from app.data.factor import logout_source, maintain_daily_factors
    from app.db import get_engine

    try:
        summary = maintain_daily_factors(get_engine(settings), end=target, max_days=days)
    finally:
        logout_source()
    typer.echo(_json.dumps(summary, ensure_ascii=False, default=str, indent=2))
    if summary.get("errors"):
        raise typer.Exit(code=1)


@app.command("data-fill")
def data_fill(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    day: Annotated[str | None, typer.Option("--date", help="补哪一天（只能是当天）")] = None,
    force: Annotated[bool, typer.Option("--force", help="收盘前也落库（会写入未收盘价）")] = False,
    skip_etf: Annotated[bool, typer.Option("--skip-etf", help="跳过 ETF 缺口补数")] = False,
    skip_index: Annotated[bool, typer.Option("--skip-index", help="跳过指数缺口补数")] = False,
    skip_factor: Annotated[bool, typer.Option("--skip-factor", help="跳过复权因子日更")] = False,
    skip_lifecycle: Annotated[bool, typer.Option("--skip-lifecycle", help="跳过生命周期刷新")] = False,
) -> None:
    """收盘后全市场补数：股票快照 + ETF/指数缺口 + 复权因子 + 生命周期。

    与 `afc sync` 的分工：sync 逐只请求，负责历史缺口与自选池；data-fill 用一次
    全市场快照覆盖当日行情，10 分钟内跑完，是**每天**的常规增量（15:30 定时任务）。
    重复跑幂等，upsert 不会造出重复行。
    """
    import json as _json

    from app.data.daily_fill import fill_day

    settings = _settings(config)
    target = _parse_date(day)
    summary = fill_day(
        settings,
        target,
        force=force,
        etf=not skip_etf,
        index=not skip_index,
        factors=not skip_factor,
        lifecycle=not skip_lifecycle,
    )
    typer.echo(_json.dumps(summary, ensure_ascii=False, default=str, indent=2))
    if summary.get("status") == "partial":
        raise typer.Exit(code=1)


@app.command("data-health")
def data_health(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    since_days: Annotated[int, typer.Option("--since-days", help="价格异常回看天数（默认 60）")] = 60,
    out_dir: Annotated[Path | None, typer.Option("--out-dir", help="报告目录（默认 data/reports）")] = None,
    json_only: Annotated[bool, typer.Option("--json-only", help="只打印 JSON")] = False,
) -> None:
    """数据体检（只读）：覆盖率、缺口、价格异常、因子与快照台账。

    六项检查见 docs/design/data-gap-fill-and-daily-refresh.md §2.6；结果写
    `data/reports/data_health_<stamp>.md/.json`。结论 fail 时退出码 2，供定时任务告警。
    """
    import json as _json

    from app.data.health import collect, write_report

    settings = _settings(config)
    summary = collect(settings, since_days=since_days)
    md_path, json_path = write_report(summary, out_dir=out_dir)
    if json_only:
        typer.echo(_json.dumps(summary, ensure_ascii=False, default=str, indent=2))
    else:
        typer.echo(f"结论：{summary['verdict']}（{summary['elapsed_seconds']}s）")
        for issue in summary["issues"]:
            typer.echo(f"- {issue}")
        typer.echo(f"报告：{md_path} / {json_path}")
    if summary["verdict"] == "fail":
        raise typer.Exit(code=2)


@app.command("update")
def update(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    only: Annotated[str | None, typer.Option("--only")] = None,
) -> None:
    """收盘后更新：增量同步 + 市场评分 + 信号 + 日报（定时任务的等价手动触发）。"""
    from app.analysis import run_daily_pipeline

    settings = _settings(config)
    _ensure_schema(settings)
    result = run_daily_pipeline(settings, with_sync=True, only=only)
    _print_sync_report(result.get("sync"))
    _print_score(result.get("score"))
    _print_signals(result.get("signals") or [])
    typer.secho(f"\n日报已生成：{result.get('report_date')}", fg=typer.colors.GREEN, bold=True)


@app.command("backfill")
def backfill_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    start: Annotated[
        str | None, typer.Option("--start", help="起始日期 YYYY-MM-DD，默认用配置的 start_date")
    ] = None,
    end: Annotated[str | None, typer.Option("--end", help="结束日期 YYYY-MM-DD，默认最近交易日")] = None,
    only: Annotated[str | None, typer.Option("--only")] = None,
    codes: Annotated[str | None, typer.Option("--codes", help="只回补指定代码，逗号分隔")] = None,
) -> None:
    """全量回补：忽略已有水位，从 start 重新拉取（首次运行/修复历史数据用）。"""
    from app.data.sync import backfill

    settings = _settings(config)
    _ensure_schema(settings)
    report = backfill(
        settings,
        start=_parse_date(start),
        end=_parse_date(end),
        only=only,
        codes=_parse_codes(codes),
    )
    _print_sync_report(report)
    if report.failed:
        raise typer.Exit(code=1)


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise typer.BadParameter(f"日期格式应为 YYYY-MM-DD，收到 {value!r}") from exc


def _as_date(value: object) -> date | None:
    """把回测结果里的起止日转成 date（可能是 date、datetime 或 ISO 字符串）。

    回测结果来自不同策略实现，类型不统一；这里只做归一化，转不出来就返回
    None——宁可不做 holdout 判定，也不因为类型问题把整条命令打挂。
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.strptime(value.strip()[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
    return None


def _print_sync_report(report) -> None:
    """打印同步简报（对应需求「每次补全后生成简报」）。"""
    if report is None:
        return
    summary = report.summary()
    typer.secho("\n=== 同步简报 ===", fg=typer.colors.CYAN, bold=True)
    for key, value in summary.items():
        typer.echo(f"  {key}：{value}")

    if report.no_data:
        typer.secho("\n无数据（本轮未写入任何行情）：", fg=typer.colors.YELLOW)
        for item in report.no_data[:20]:
            typer.echo(
                f"  {item.code} ({item.data_type})：{(item.error or '')[:100]}{item.watermark_note()}"
            )
    if report.failed:
        typer.secho("\n失败列表：", fg=typer.colors.RED)
        for item in report.failed[:20]:
            typer.echo(f"  {item.code} ({item.data_type})：{(item.error or '')[:140]}")


# ---------------------------------------------------------------------------
# 数据查看与质量
# ---------------------------------------------------------------------------


@app.command("register-all-stocks")
def register_all_stocks_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """把**全部 A 股名录**登记进 `instruments`（不动 config.yaml）。

    为什么要单独一条命令
    --------------------
    用户要"扩池到全部 A 股"（约 5,500 只）。有两条路：

        1. 写进 `config.yaml` 的 `watchlist.stocks`
           ❌ 配置文件撑到几万行、没法手改；而且 `_add_codes` 用
              `yaml.safe_dump` **重写整份文件**，会**冲掉所有注释**
              （实测已经发生过一次，解释性注释全部丢失）。

        2. 名录进数据库
           ✅ 本命令。`watchlist` 继续只放"我关注的"，
              `instruments` 放全市场名录，同步时用 `sync --all-stocks` 取。

    登记完接着跑（约 4 小时，可中断续跑）：

        python -m app.cli sync --all-stocks --since 2024-10-01
    """
    from app.data.sync import register_all_stocks

    settings = _settings(config)
    _ensure_schema(settings)
    typer.secho("\n正在获取全部 A 股名录……", fg=typer.colors.CYAN)
    try:
        count = register_all_stocks(settings)
    except Exception as exc:  # noqa: BLE001
        typer.secho(f"✗ 登记失败：{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from None
    if not count:
        typer.secho("✗ 数据源返回空名录。", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    typer.secho(f"\n✓ 已登记 {count} 只股票到 instruments", fg=typer.colors.GREEN, bold=True)
    typer.echo("  下一步： python -m app.cli sync --all-stocks --since 2024-10-01")


@app.command("status")
def status(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    limit: Annotated[int, typer.Option("--limit", help="显示条数")] = 30,
) -> None:
    """查看同步水位（各标的已同步到哪一天、有无错误）。"""
    from sqlalchemy import select

    from app.models import sync_state

    settings = _settings(config)
    engine = _engine(settings)
    _ensure_schema(settings, engine)
    with engine.connect() as conn:
        rows = (
            conn.execute(
                select(
                    sync_state.c.code,
                    sync_state.c.data_type,
                    sync_state.c.adjust,
                    sync_state.c.last_date,
                    sync_state.c.last_success_at,
                    sync_state.c.retry_count,
                    sync_state.c.last_error,
                ).order_by(sync_state.c.data_type, sync_state.c.code)
            )
            .mappings()
            .all()
        )
    table = [
        {
            "代码": r["code"],
            "类型": r["data_type"],
            "复权": r["adjust"],
            "已同步至": r["last_date"] or "-",
            "上次成功": (r["last_success_at"].strftime("%m-%d %H:%M") if r["last_success_at"] else "-"),
            "重试": r["retry_count"],
            "最近错误": (r["last_error"] or "")[:40],
        }
        for r in rows[:limit]
    ]
    _print_table(table, title=f"同步水位（共 {len(rows)} 条）")


@app.command("expand-sample")
def expand_sample_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    top: Annotated[int, typer.Option("--top", "-n", help="扩充到多少只股票（--all 时忽略）")] = 300,
    all_stocks: Annotated[
        bool,
        typer.Option("--all", help="扩到**全部 A 股**（约 5,400 只，忽略 --top）"),
    ] = False,
    min_stocks: Annotated[int, typer.Option("--min", help="低于此数量才提示扩池")] = 50,
    write: Annotated[bool, typer.Option("--write", help="真的写入 config.yaml（默认只预览）")] = False,
    do_sync: Annotated[bool, typer.Option("--sync", help="写完后立刻同步历史（慢，受限流）")] = False,
    force: Annotated[bool, typer.Option("--force", help="忽略「已够用」判断，按 --top 强制扩池")] = False,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            help="配合 --sync：历史起点下限 YYYY-MM-DD（全量扩池建议只拉 2 年）",
        ),
    ] = None,
) -> None:
    """扩充**因子样本池**：把更多股票加入自选池。

    三个用途，别混用
    ----------------
    1. **让因子生效**（`--min`）：量能因子（权重 20%）需要 ≥50 只股票才能
       代表全市场量能，情绪因子（15%）统计涨跌家数。库里只有 2 只股票时，
       两者合计 **35% 的权重空缺**，温度会系统性偏低。程序会正确地把它们
       排除出加权（不给假分数），但温度的**可信度**就是打了折的。

    2. **扩大选股范围**（`--top`）：推荐质量直接取决于池子大小。
       在 82 只里"自主选股"和在 500 只里选，结论完全不同。

    3. **全市场选股**（`--all`）：扩到全部 A 股（约 5,400 只）。
       这是**唯一能真正"自主选股"**的做法——池子里的都是可选项。
       但配套的行情同步会很久，见下面的说明。

    ⚠️ **早先这两个用途被混在一个门槛里，导致 `--top 300` 被静默忽略**：
       只要已有 82 只（≥`--min` 50）就直接 return，用户明确要求扩到 300
       却什么都没发生，而且**不报错**。现在按 `--top` 判断目标，
       `--min` 只用于"是否需要提醒"。

    ⚠️ **全量扩池的代价（必须提前知道）**
       实测 baostock 单只拉取耗时**由数据量决定**：
           400 个交易日（~1.6 年）  2.3 秒
          2130 个交易日（~8.5 年）  7.8 秒
       于是 5,400 只：
          全历史 ≈ 5,400 × 7.8s ≈ **11.7 小时**
          只拉 2 年 ≈ 5,400 × 2.3s ≈ **3.5 小时**

       而**选股只用近 1 年窗口**（`权益主动` 要求 ret_3m/6m/1y）。
       所以推荐两级推进::

           python -m app.cli expand-sample --all --write
           python -m app.cli sync --since 2024-10-01   # 先让全部可筛（~3.5h）
           # 之后对入围的少数标的再加深：
           python -m app.cli backfill --codes 600519,000001

    默认只**预览**（列出将入选的代码与数量），加 `--write` 才改 config.yaml。
    这一步会联网；全量模式建议放后台跑。
    """
    settings = _settings(config)
    engine = _engine(settings)
    _ensure_schema(settings, engine)

    current = list(settings.watchlist.stocks)
    effective_top = 0 if all_stocks else top

    # 非全量模式可以先按目标数早退（省一次联网取名录）
    if not all_stocks and len(current) >= top and not force:
        typer.secho(
            f"自选股票已有 {len(current)} 只（≥ 目标 {top}），无需扩池。"
            f"想继续扩大请提高 --top，加 --all 扩到全部 A 股，或加 --force。",
            fg=typer.colors.GREEN,
        )
        return
    if len(current) >= min_stocks:
        target_text = "全部 A 股" if all_stocks else f"{top} 只"
        typer.secho(
            f"（提示：已有 {len(current)} 只，两个因子已可生效；本次是为**扩大选股范围**扩到 {target_text}）",
            fg=typer.colors.CYAN,
        )

    typer.secho(f"\n当前自选股票 {len(current)} 只；准备取股票名录……", fg=typer.colors.CYAN)
    try:
        from app.data.sync import DataSynchronizer
        from app.db import get_engine

        synchronizer = DataSynchronizer(settings, engine=get_engine(settings))
        items = synchronizer.registry.fetch_instruments("stock")
    except Exception as exc:  # noqa: BLE001 - 联网失败要说清楚而不是堆栈
        typer.secho(f"✗ 无法获取股票名录：{exc}", fg=typer.colors.RED, err=True)
        typer.echo("  检查网络或数据源配置（python -m app.cli doctor）。")
        raise typer.Exit(code=2) from None

    if not items:
        typer.secho("✗ 数据源返回空名录。", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    picks = _pick_stocks_by_board(items, top=effective_top)
    if all_stocks and len(current) >= len(picks) and not force:
        typer.secho(
            f"自选股票已有 {len(current)} 只，名录里可用的共 {len(picks)} 只，无需扩池。",
            fg=typer.colors.GREEN,
        )
        return

    typer.echo(f"  名录共 {len(items)} 只；本次选出 {len(picks)} 只")
    board_count: dict[str, int] = {}
    board_sample: dict[str, list[str]] = {}
    for code in picks:
        board = _board_of(code)
        board_count[board] = board_count.get(board, 0) + 1
        board_sample.setdefault(board, [])
        if len(board_sample[board]) < 3:
            board_sample[board].append(code)
    typer.echo("  板块分布：" + "、".join(f"{k} {v}" for k, v in sorted(board_count.items())))
    for board in BOARD_MIX:
        if board_sample.get(board):
            typer.echo(f"    {board}：{', '.join(board_sample[board])} …")
    typer.secho(
        "\n  说明：**按板块分层抽取**，不是按名录顺序取前 N 个。\n"
        "  名录是按代码排序的，直接取前 300 只会全是 600xxx（沪市主板），\n"
        "  深市、创业板、科创板一个都进不来——因子和选股都会**系统性偏差**。",
        fg=typer.colors.YELLOW,
    )

    if not write:
        typer.secho(
            "\n[预览] 未修改 config.yaml。确认后加 --write 写入，再执行 sync。",
            fg=typer.colors.YELLOW,
        )
        return

    if all_stocks:
        # **全量模式不写 config.yaml**：5,576 个代码会把配置文件撑到几万行，
        # 而且 `_add_codes` 用 yaml.safe_dump 重写整份文件会冲掉所有注释。
        # 全市场名录进数据库，`watchlist` 继续只放"我关注的"。
        from app.data.sync import register_all_stocks

        typer.secho("\n正在登记全部 A 股名录到 instruments（不动 config.yaml）……", fg=typer.colors.CYAN)
        count = register_all_stocks(settings)
        typer.secho(f"✓ 已登记 {count} 只", fg=typer.colors.GREEN, bold=True)
        if do_sync:
            from app.data.sync import DataSynchronizer

            typer.secho("\n开始同步历史行情（可能很久）……", fg=typer.colors.CYAN)
            synchronizer = DataSynchronizer(settings, engine=get_engine(settings))
            report = synchronizer.sync_all(since=_parse_date(since), all_instruments=True, only="stock")
            _print_sync_report(report)
        else:
            typer.echo(f"  下一步： python -m app.cli sync --all-stocks --since {since or '2024-10-01'}")
        return

    # 复用 add-stock 的写入路径（写 config.yaml + 登记 instruments + 补中文名）
    _add_codes("stocks", picks)
    if do_sync:
        typer.secho("\n开始同步历史行情（可能很久）……", fg=typer.colors.CYAN)
        from app.data.sync import DataSynchronizer

        synchronizer = DataSynchronizer(settings, engine=get_engine(settings))
        report = synchronizer.sync_all(since=_parse_date(since))
        _print_sync_report(report)
    else:
        typer.echo("  下一步： python -m app.cli sync       # 抓取行情（较慢）")
        typer.echo("          python -m app.cli quality    # 再看因子覆盖是否已生效")


@app.command("deepen")
def deepen_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    start: Annotated[
        str | None, typer.Option("--start", help="目标起点 YYYY-MM-DD，默认配置的 start_date")
    ] = None,
    codes: Annotated[str | None, typer.Option("--codes", help="只补指定代码，逗号分隔")] = None,
    limit: Annotated[int | None, typer.Option("--limit", help="本次最多补多少只（分批跑用）")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="只统计待补深数量，不联网")] = False,
) -> None:
    """把股票的日线**向前补深**（默认到 2018-01-01）。

    为什么需要它
    ------------
    增量同步的水位是**向前**的（"已同步到 2026-10-16"），永远不会回头补更早的数据。
    扩全 A 股时为省时间用了 `--since 2024-10-01`，于是每只只有约 2 年。

    而**周期股需要更长历史**：钢铁、煤炭、航运的完整周期约 5-8 年。
    只给 2 年，可能整段都落在同一个周期位置——选出来的"强势股"只是周期高位。

    **拉全历史不额外花时间（实测）**
    -------------------------------
    早先以为"历史越长越慢"，按数据量线性估时——那是**错的**。
    一次 HTTP 请求无论返回 2,000 行还是 6,000 行，瓶颈都在网络往返：

        600519 茅台  全历史 6,022 根 8.9 秒  |  2018起 2,130 根 9.0 秒
        600019 宝钢  全历史 6,108 根 9.4 秒  |  2018起 2,130 根 8.3 秒
        601088 神华  全历史 4,544 根 8.7 秒  |  2018起 2,120 根 9.3 秒

    所以默认直接拉到**有数据以来**（1990-01-01）。代价只是数据库体积
    （约 860 万行 → 2,600 万行，1.9 GB → 5-6 GB）。

    建议后台跑，且**可断点续跑**：

        python -m app.cli deepen --dry-run      # 先看要补多少只（不联网）
        python -m app.cli deepen                # 全量补深（后台跑，约 13 小时）
        python -m app.cli deepen --limit 500    # 分批补，每次约 1.2 小时

    幂等性：补完的股票会写一条「已尝试补深至 <目标>」标记，
    上市晚的股票不会被反复重抓。想往更早推就传更早的 `--start`。
    """
    from app.data.sync import FULL_HISTORY_START, DeepenLock, deepen_stock_history

    settings = _settings(config)
    _ensure_schema(settings)
    target = _parse_date(start) or FULL_HISTORY_START

    if dry_run:
        # **复用同一份判据**，避免"预览说 2,115 只、实跑却是 5,233 只"
        todo, _ = deepen_stock_history(
            settings,
            target_start=target,
            codes=_parse_codes(codes),
            limit=limit,
            dry_run=True,
        )
        typer.echo(f"\n  目标起点：{target}{'（有数据以来）' if target == FULL_HISTORY_START else ''}")
        typer.echo(f"  待补深：{len(todo)} 只")
        typer.echo(f"  预计耗时：约 {len(todo) * 9 / 3600:.1f} 小时（单只 9 秒）")
        if todo:
            typer.echo("  前 5 只：" + "、".join(todo[:5]))
        return

    # **抢跨进程互斥锁**：网页设置页的「继续补全扩池」按钮走同一把锁。
    # 不加的话，命令行和网页同时点会重复抓同一批股票、互相拖慢。
    lock = DeepenLock(settings)
    ok, why = lock.acquire()
    if not ok:
        typer.secho(f"✗ {why}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    try:
        typer.secho(f"\n开始向前补深至 {target}（可能很久，可中断重跑）……", fg=typer.colors.CYAN)
        todo, report = deepen_stock_history(
            settings,
            target_start=target,
            codes=_parse_codes(codes),
            limit=limit,
        )
    finally:
        lock.release()

    if not todo:
        typer.secho(f"✓ 没有需要补深的股票（日线起点都早于 {target}）", fg=typer.colors.GREEN)
        return
    typer.secho(f"本次补深 {len(todo)} 只", fg=typer.colors.GREEN)
    _print_sync_report(report)
    if report is not None and report.failed:
        raise typer.Exit(code=1)


@app.command("quality")
def quality(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    code: Annotated[str | None, typer.Option("--code", help="只检查指定代码")] = None,
) -> None:
    """数据质量检查：重复记录、异常价格、缺失交易日。"""
    from app.db import check_data_quality

    settings = _settings(config)
    engine = _engine(settings)
    _ensure_schema(settings, engine)
    report = check_data_quality(normalize_code(code) if code else None, engine=engine)

    typer.secho("=== 数据质量检查 ===", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  行情概览：{report.get('行情概览')}")
    for key in ("重复记录", "异常价格", "缺失交易日"):
        items = report.get(key) or []
        color = typer.colors.RED if items else typer.colors.GREEN
        typer.secho(f"\n  {key}：{len(items)} 条", fg=color, bold=True)
        for item in items[:10]:
            typer.echo(f"    {item}")
    healthy = report.get("是否健康")
    typer.secho(
        f"\n结论：{'数据健康' if healthy else '存在需要关注的问题'}",
        fg=typer.colors.GREEN if healthy else typer.colors.YELLOW,
        bold=True,
    )
    _report_factor_coverage(settings, engine)


def _report_factor_coverage(settings: object, engine: object) -> None:
    """报告市场温度各因子的**样本覆盖**。

    为什么单独报这一项
    ------------------
    因子样本不足时程序会**正确地退出加权**（不给假分数），但用户看不到
    "为什么温度只有 31.5"——真实原因是量能与情绪两个因子没数据，
    而不是市场真的很冷。不报出来，用户会误读温度。

    实测缺口：库里有 300 只股票的行情时，量能因子（权重 0.20）与
    情绪因子（权重 0.15）才有意义；只有 2 只股票时两者合计 **35% 的权重空缺**。
    """
    from sqlalchemy import text as _text

    from app.analysis.market_score import SENTIMENT_MIN_STOCKS, VOLUME_MIN_STOCKS
    from app.db import read_df as _read_df

    try:
        frame = _read_df(
            _text(
                """
                SELECT count(*) FILTER (WHERE asset_type = 'stock') AS stocks,
                       count(*) AS total
                FROM instruments
                """
            ),
            engine=engine,
        )
        stocks = int(frame.iloc[0]["stocks"]) if not frame.empty else 0
        total = int(frame.iloc[0]["total"]) if not frame.empty else 0
    except Exception as exc:  # noqa: BLE001 - 覆盖报告失败不影响主流程
        typer.echo(f"\n  （因子覆盖检查跳过：{exc}）")
        return

    typer.secho("\n=== 市场温度因子的样本覆盖 ===", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  已登记标的 {total} 个，其中**股票 {stocks} 只**")
    volume_ok = stocks >= VOLUME_MIN_STOCKS
    sentiment_ok = stocks >= SENTIMENT_MIN_STOCKS
    for name, weight, need, ok in (
        ("量能", 0.20, VOLUME_MIN_STOCKS, volume_ok),
        ("情绪", 0.15, SENTIMENT_MIN_STOCKS, sentiment_ok),
    ):
        mark = "✓ 生效" if ok else "⚠️ 未生效（样本不足，已退出加权）"
        typer.secho(
            f"  {name}因子（权重 {weight:.0%}，需要 ≥{need} 只股票）：{mark}",
            fg=typer.colors.GREEN if ok else typer.colors.YELLOW,
        )
    if not (volume_ok and sentiment_ok):
        missing = 0.0 + (0.20 if not volume_ok else 0.0) + (0.15 if not sentiment_ok else 0.0)
        typer.secho(
            f"\n  ⚠️ 合计 {missing:.0%} 的权重当前空缺——**温度值会偏低或不稳**，不要把它当成完整口径的结论。",
            fg=typer.colors.YELLOW,
        )
        typer.echo(
            "  补充样本：把更多股票加入自选池后执行 `python -m app.cli sync`，\n"
            "  或直接扩池（这会联网抓取，受限流约束，耗时较长）。"
        )


@app.command("bars")
def show_bars(
    code: Annotated[str, typer.Argument(help="标的代码")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 10,
) -> None:
    """查看某标的最近若干天日线（从本地库读）。"""
    from sqlalchemy import select

    from app.models import daily_bars, instruments

    settings = _settings(config)
    engine = _engine(settings)
    _ensure_schema(settings, engine)
    code_norm = normalize_code(code)
    with engine.connect() as conn:
        name = conn.execute(select(instruments.c.name).where(instruments.c.code == code_norm)).scalar()
        rows = (
            conn.execute(
                select(
                    daily_bars.c.trade_date,
                    daily_bars.c.open,
                    daily_bars.c.high,
                    daily_bars.c.low,
                    daily_bars.c.close,
                    daily_bars.c.volume,
                    daily_bars.c.adjust,
                    daily_bars.c.source,
                )
                .where(daily_bars.c.code == code_norm)
                .order_by(daily_bars.c.trade_date.desc())
                .limit(limit)
            )
            .mappings()
            .all()
        )
    typer.secho(f"{code_norm} {name or ''} 最近 {len(rows)} 个交易日：", fg=typer.colors.CYAN, bold=True)
    _print_table([dict(r) for r in rows])


# ---------------------------------------------------------------------------
# 分析：评分 / 信号 / 持仓
# ---------------------------------------------------------------------------


def _print_score(score) -> None:
    if score is None:
        return
    typer.secho(f"\n=== 市场温度（{score.trade_date}） ===", fg=typer.colors.CYAN, bold=True)
    total = float(score.total_score)
    color = typer.colors.RED if total >= 70 else (typer.colors.YELLOW if total >= 40 else typer.colors.GREEN)
    typer.secho(f"  综合评分：{total:.1f} / 100   仓位建议：{score.position_advice}", fg=color, bold=True)
    # 权重与是否退出加权一律以 `factors` 的**实际状态**为准（H-3）——
    # 早先这里按配置权重硬编码，页面/CLI 显示"已退出加权"而数字
    # 其实还在参与计算，两边对不上。
    by_name = {f.name: f for f in (score.factors or [])}
    rows = []
    for name in ("趋势", "量能", "估值", "资金", "情绪"):
        factor = by_name.get(name)
        if factor is None:
            rows.append({"因子": name, "得分": _fmt_num(getattr(score, _SCORE_FIELD[name], None)),
                         "权重": "-", "状态": ""})
            continue
        mark = "未计入总分" if factor.excluded else ""
        rows.append(
            {
                "因子": name,
                "得分": _fmt_num(factor.score),
                "权重": f"{factor.weight:.0%}",
                "状态": mark,
            }
        )
    _print_table(rows, ["因子", "得分", "权重", "状态"])
    excluded = [f.name for f in (score.factors or []) if f.excluded]
    if excluded:
        typer.secho(
            f"  ⚠️ {'、'.join(excluded)} 因子样本不足，**未计入总分**"
            "（中性分只是占位，不参与加权）——温度不是完整口径的结论。",
            fg=typer.colors.YELLOW,
        )


#: 因子名 -> MarketScoreSchema 上的分数字段（factors 缺失时的兜底）
_SCORE_FIELD = {
    "趋势": "trend_score",
    "量能": "volume_score",
    "估值": "valuation_score",
    "资金": "capital_score",
    "情绪": "sentiment_score",
}


def _fmt_num(value) -> str:
    return "-" if value is None else f"{float(value):.1f}"


def _print_signals(signals: list) -> None:
    if not signals:
        typer.echo("\n（无新信号）")
        return
    typer.secho(f"\n=== 信号（{len(signals)} 条） ===", fg=typer.colors.CYAN, bold=True)
    rows = [
        {
            "日期": s.trade_date,
            "代码": s.code,
            "类型": s.signal_type,
            "评分": _fmt_num(s.score),
            "策略": s.strategy,
            "理由": (s.reason or "")[:60],
        }
        for s in signals[:40]
    ]
    _print_table(rows)


@app.command("score")
def score_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    as_of: Annotated[str | None, typer.Option("--as-of", help="指定交易日 YYYY-MM-DD")] = None,
    signals: Annotated[bool, typer.Option("--signals/--no-signals", help="同时生成策略信号")] = True,
) -> None:
    """计算市场温度评分（0-100）并可选生成信号。"""
    _settings(config)
    from app.analysis import compute_market_score, generate_signals

    settings = _settings(config)
    _ensure_schema(settings)
    target = _parse_date(as_of)
    result = compute_market_score(settings, trade_date=target)
    _print_score(result)
    if result is None:
        typer.secho("评分失败：数据不足，请先运行 sync", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)
    if signals:
        _print_signals(generate_signals(settings, trade_date=target, market=result))


@app.command("report")
def report_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    as_of: Annotated[str | None, typer.Option("--as-of", help="指定交易日 YYYY-MM-DD")] = None,
    show: Annotated[bool, typer.Option("--show/--no-show", help="在终端打印 Markdown")] = True,
    out: Annotated[Path | None, typer.Option("--out", help="同时导出 Markdown 文件")] = None,
    narrate: Annotated[
        bool, typer.Option("--narrate/--no-narrate", help="写「今日要点」（覆盖 llm.narrative_in_report）")
    ] = False,
) -> None:
    """生成每日报告（含市场温度、信号、组合建议、同步简报）。"""
    _settings(config)
    from app.analysis import build_daily_report

    settings = _settings(config)
    _ensure_schema(settings)
    report = build_daily_report(
        settings,
        trade_date=_parse_date(as_of),
        with_narrative=True if narrate else None,
    )
    if show:
        typer.echo("\n" + report.content_md)
    if out:
        out.write_text(report.content_md, encoding="utf-8")
        typer.secho(f"\n已导出：{out}", fg=typer.colors.GREEN)
    typer.secho(f"日报已入库：{report.trade_date}", fg=typer.colors.GREEN, bold=True)


@app.command("portfolio")
def portfolio_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """查看持仓、市值、盈亏与仓位分布。"""
    _settings(config)
    from app.analysis import position_views

    settings = _settings(config)
    _ensure_schema(settings)
    views, total = position_views(settings)
    if not views:
        typer.echo("当前没有持仓记录。可用 Python API 或 `afc buy` 录入，例如：")
        typer.echo("  python -m app.cli buy 000001 --shares 1000 --price 12.5")
        return
    typer.secho(f"\n=== 持仓（总市值 {total:,.2f} 元） ===", fg=typer.colors.CYAN, bold=True)
    rows = [
        {
            "代码": v.code,
            "名称": (v.name or "")[:10],
            "类型": v.asset_type,
            "份额": f"{v.shares:g}",
            "成本": f"{v.cost_price:.4f}",
            "现价": f"{v.price:.4f}" if v.price else "-",
            "价格来源": v.price_source,
            "市值": f"{v.market_value:,.2f}",
            "盈亏": f"{v.profit:,.2f}",
            "盈亏%": f"{v.profit_pct:.2f}",
            "权重%": f"{v.weight * 100:.2f}",
        }
        for v in views
    ]
    _print_table(rows)


@app.command("advice")
def advice_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """生成组合调整建议（只建议，不自动下单）。"""
    _settings(config)
    from app.analysis import build_portfolio_advice

    settings = _settings(config)
    _ensure_schema(settings)
    advice = build_portfolio_advice(settings)
    if advice is None:
        typer.secho("无法生成建议：缺少市场评分或持仓数据。", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)
    typer.secho(f"\n=== 组合调整建议（{advice.trade_date}） ===", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  市场温度：{float(advice.total_score):.1f}   建议：{advice.advice}")
    typer.echo(
        f"  目标仓位：权益类（股票+权益基金）{advice.target_stock_weight * 100:.0f}%"
        f"  固收类（债券/货币）{advice.target_fund_weight * 100:.0f}%"
    )
    typer.echo(
        f"  当前仓位：权益类 {advice.current_stock_weight * 100:.0f}%"
        f"  固收类 {advice.current_fund_weight * 100:.0f}%"
    )
    if advice.rebalance_triggered:
        typer.secho(f"  触发再平衡：{advice.trigger_reason}", fg=typer.colors.YELLOW)
    _print_table(
        [
            {
                "操作": s.action,
                "代码": s.code,
                "名称": (s.name or "")[:10],
                "当前%": f"{s.current_weight * 100:.2f}",
                "目标%": f"{s.target_weight * 100:.2f}",
                "差额%": f"{s.weight_gap * 100:+.2f}",
                "金额": f"{s.amount:,.0f}",
                "理由": (s.reason or "")[:40],
            }
            for s in advice.suggestions
        ]
    )
    if advice.risks:
        typer.secho("\n  风险提示：", fg=typer.colors.RED, bold=True)
        for risk in advice.risks:
            typer.echo(f"    - {risk}")
    typer.secho("\n  注意：本建议仅供研究参考，程序不会自动下单。", fg=typer.colors.YELLOW)


@app.command("buy")
def buy_cmd(
    code: Annotated[str, typer.Argument(help="标的代码")],
    shares: Annotated[float, typer.Option("--shares", "-s", help="份额/股数")],
    price: Annotated[float, typer.Option("--price", "-p", help="成交价")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    trade_date: Annotated[str | None, typer.Option("--date", help="成交日期 YYYY-MM-DD")] = None,
    fee: Annotated[float, typer.Option("--fee", help="手续费")] = 0.0,
    asset_type: Annotated[str | None, typer.Option("--type", help="stock/etf/index")] = None,
    notes: Annotated[str | None, typer.Option("--notes")] = None,
) -> None:
    """录入一笔买入（写入 trades 并按加权成本更新 portfolio）。"""
    _record_trade(code, shares, price, "buy", config, trade_date, fee, asset_type, notes)


@app.command("sell")
def sell_cmd(
    code: Annotated[str, typer.Argument(help="标的代码")],
    shares: Annotated[float, typer.Option("--shares", "-s", help="份额/股数")],
    price: Annotated[float, typer.Option("--price", "-p", help="成交价")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    trade_date: Annotated[str | None, typer.Option("--date", help="成交日期 YYYY-MM-DD")] = None,
    fee: Annotated[float, typer.Option("--fee", help="手续费")] = 0.0,
    asset_type: Annotated[str | None, typer.Option("--type", help="stock/etf/index")] = None,
    notes: Annotated[str | None, typer.Option("--notes")] = None,
) -> None:
    """录入一笔卖出（写入 trades 并扣减 portfolio）。"""
    _record_trade(code, shares, price, "sell", config, trade_date, fee, asset_type, notes)


holdings_app = typer.Typer(help="持仓元数据：锁定期与建仓日（影响可执行性判断）")
app.add_typer(holdings_app, name="holdings")


@holdings_app.command("lock")
def holdings_lock_cmd(
    code: Annotated[str, typer.Argument(help="标的代码")],
    days: Annotated[int, typer.Option("--days", "-d", help="最短持有天数，0 表示随时可赎回")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    buy_date: Annotated[str | None, typer.Option("--buy-date", help="建仓日期 YYYY-MM-DD")] = None,
    asset_type: Annotated[str | None, typer.Option("--type", help="stock/etf/index")] = None,
) -> None:
    """设置某持仓的**最短持有期**（锁定期内无法卖出）。

    为什么必须设置：锁定期内**根本卖不出去**，程序若照常给"减仓"建议，
    用户执行不了，方案就是废的。设置后建议会自动降级为"止持"并给出可卖日。
    """
    from typing import Any as _Any

    from app.analysis.prices import resolve_asset_type
    from app.db import transaction
    from app.models import portfolio

    settings = _settings(config)
    engine = _engine(settings)
    _ensure_schema(settings, engine)
    code_norm = normalize_code(code)
    kind = asset_type or resolve_asset_type(settings, code_norm)

    values: dict[str, _Any] = {"min_holding_days": int(days)}
    if buy_date:
        values["buy_date"] = _parse_date(buy_date)
    with transaction(engine) as conn:
        result = conn.execute(
            portfolio.update()
            .where((portfolio.c.code == code_norm) & (portfolio.c.asset_type == kind))
            .values(**values)
        )
    if not result.rowcount:
        typer.secho(
            f"✗ 没有找到持仓 {code_norm}（类型 {kind}）。先用 `python -m app.cli buy` 或导入脚本录入持仓。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    if days > 0:
        typer.secho(
            f"✓ {code_norm} 最短持有期设为 {days} 天"
            + (f"，建仓日 {buy_date}" if buy_date else "（未填建仓日，无法算可赎回日）"),
            fg=typer.colors.GREEN,
        )
    else:
        typer.secho(f"✓ {code_norm} 已取消最短持有期限制（随时可赎回）", fg=typer.colors.GREEN)


@holdings_app.command("list")
def holdings_list_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    as_of: Annotated[str | None, typer.Option("--as-of", help="以哪天为准 YYYY-MM-DD")] = None,
) -> None:
    """列出持仓及其锁定期状态。"""
    from typing import Any as _Any

    from app.analysis.portfolio import position_views

    settings = _settings(config)
    _ensure_schema(settings, _engine(settings))
    views, total = position_views(settings)
    if not views:
        typer.secho("当前没有持仓记录。", fg=typer.colors.YELLOW)
        return
    day = _parse_date(as_of) or date.today()

    def _status(v: _Any) -> str:
        """锁定期状态。缺建仓日时是**未知**，不能说成「可赎回」。"""
        if not v.min_holding_days:
            # L-13：名称像持有期产品但解析不出天数 -> 未知，不是可赎回。
            # 不用 emoji：Windows GBK 终端会因 ⚠ 直接 UnicodeEncodeError。
            if v.lock_note:
                return "未知（名称含锁定词，未解析出天数）"
            return "可赎回"
        if not v.buy_date:
            return "未知（缺建仓日）"
        if v.is_locked(day):
            return f"锁定中（{v.days_until_unlock(day)}天）"
        return "已过锁定期"

    rows = []
    for v in views:
        rows.append(
            {
                "代码": v.code,
                "名称": (v.name or "")[:16],
                "市值": f"{v.market_value:,.0f}",
                "权重%": f"{v.weight * 100:.2f}",
                "建仓日": str(v.buy_date) if v.buy_date else "—",
                "锁定期": f"{v.min_holding_days}天" if v.min_holding_days else "—",
                "状态": _status(v),
            }
        )
    typer.echo()
    _print_table(rows)
    typer.echo(f"\n  合计市值 {total:,.2f} 元")
    locked_value = sum(v.market_value for v in views if v.is_locked(day))
    if locked_value:
        typer.secho(
            f"  🔒 锁定中市值 {locked_value:,.2f} 元"
            f"（占 {locked_value / total * 100:.1f}%）——这部分**不能用于调仓**",
            fg=typer.colors.YELLOW,
        )
    typer.echo("\n  设置锁定期： python -m app.cli holdings lock 018846 --days 180 --buy-date 2026-05-01")


def _record_trade(
    code: str,
    shares: float,
    price: float,
    side: str,
    config: Path | None,
    trade_date: str | None,
    fee: float,
    asset_type: str | None,
    notes: str | None,
) -> None:
    from app.analysis import record_trade
    from app.analysis.prices import resolve_asset_type

    settings = _settings(config)
    engine = _engine(settings)
    _ensure_schema(settings, engine)
    code_norm = normalize_code(code)
    when = _parse_date(trade_date) or date.today()
    # 与 record_trade 内部用同一个解析器（查 instruments 优先）。
    # 早先这里只看 config.yaml，会对不在自选池里的代码判成 stock，
    # 从而**算出错误的费用**（多收印花税与 5 元最低佣金）。
    kind = asset_type or resolve_asset_type(settings, code_norm)
    result = record_trade(
        settings,
        code=code_norm,
        side=side,
        shares=shares,
        price=price,
        trade_date=when,
        fee=fee,
        asset_type=kind,
        notes=notes,
    )
    typer.secho(
        f"已记录：{when} {side} {code_norm} {shares:g} @ {price:g}（金额 {result['amount']:,.2f}，手续费 {fee:g}）",
        fg=typer.colors.GREEN,
    )
    typer.echo(
        f"持仓更新：{result['shares_after']:g} 份，成本价 {result['cost_price_after']:.4f}"
        + ("（已清仓）" if result["shares_after"] <= 0 else "")
    )


# ---------------------------------------------------------------------------
# 回测
# ---------------------------------------------------------------------------


@app.command("backtest")
def backtest_cmd(
    code: Annotated[str, typer.Argument(help="标的代码")],
    strategy: Annotated[
        str, typer.Option("--strategy", "-s", help="策略：dual-ma / grid / dip-buy")
    ] = "dual-ma",
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    start: Annotated[str | None, typer.Option("--start", help="起始日期")] = None,
    end: Annotated[str | None, typer.Option("--end", help="结束日期")] = None,
    cash: Annotated[float | None, typer.Option("--cash", help="初始资金")] = None,
    fast: Annotated[int | None, typer.Option("--fast", help="快线周期")] = None,
    slow: Annotated[int | None, typer.Option("--slow", help="慢线周期")] = None,
    fill: Annotated[
        str,
        typer.Option("--fill", help="成交口径：close 次日收盘 / next_open 次日开盘（保守对照）"),
    ] = "close",
    allow_holdout: Annotated[
        bool,
        typer.Option(
            "--allow-holdout",
            help="显式放行与 holdout（2025-01-01~2026-10-15）重叠的区间；会写 data/holdout_access.log 并盖章",
        ),
    ] = False,
    purpose: Annotated[
        str, typer.Option("--purpose", help="进入 holdout 的用途，写进访问日志（放行时才用）")
    ] = "回测展示",
) -> None:
    """回测单个标的（支持双均线、定投、网格）。

    **样本外边界（R9）**：

    * 不传 --start/--end = 看历史曲线，照常跑，但区间含 holdout 时头部会
      明确写「不构成样本外证据」；
    * 显式给了区间 = 当作调参/评估用途，与 holdout 有交集就**直接拒绝**，
      除非 --allow-holdout（放行即写 data/holdout_access.log 并盖章）；
    * 每次运行都登记 data/trials.jsonl：显式区间计 param_trial（计入族规模），
      默认区间计 evaluation（不计数）。
    """
    if fill not in ("close", "next_open"):
        typer.secho("--fill 只能是 close 或 next_open", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    from app.analysis import run_backtest

    settings = _settings(config)
    _ensure_schema(settings)
    result = run_backtest(
        settings,
        code=normalize_code(code),
        strategy=strategy,
        start=_parse_date(start),
        end=_parse_date(end),
        initial_cash=cash,
        fast=fast,
        slow=slow,
        fill_mode=fill,
    )
    if result is None:
        typer.secho("回测失败：本地没有足够的历史数据，请先 sync / backfill。", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)

    from app.analysis import holdout, trials

    window_start = _as_date(result.start)
    window_end = _as_date(result.end)
    # 显式给区间 = 调参/评估用途；不给 = 看曲线。两种用途对 holdout 的态度不同，
    # 所以这里不是「一律拒绝」也不是「一律放行」，而是按用途分流。
    explicit_window = start is not None or end is not None
    overlap = bool(
        window_start and window_end and holdout.overlaps_holdout(window_start, window_end)
    )
    if overlap and explicit_window and not allow_holdout:
        typer.secho(
            "拒绝：本次显式区间与 holdout（2025-01-01~2026-10-15）重叠。\n"
            "  样本外区间只能评估一次，用来调参数就等于把它变成训练集。\n"
            "  要评估请加 --allow-holdout --purpose <用途>（会写访问日志并盖章）；\n"
            "  要调参数请把区间收在 2020-01-02~2024-12-31。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    if overlap and allow_holdout and window_start and window_end:
        holdout.guard_range(
            window_start,
            window_end,
            allow_holdout=True,
            purpose=purpose,
            caller="afc backtest",
            params={"strategy": strategy, "code": result.code, "fast": fast, "slow": slow, "fill": fill},
        )

    typer.secho(
        f"\n=== 回测结果 {result.code} {result.name} ({result.strategy}) ===", fg=typer.colors.CYAN, bold=True
    )
    typer.echo(f"  区间：{result.start} ~ {result.end}（{result.trade_count} 笔交易）")
    if overlap:
        typer.secho(
            "  ! 区间含 holdout（2025-01-01~2026-10-15）：本次结果不构成样本外证据",
            fg=typer.colors.YELLOW,
            bold=True,
        )
    typer.echo(f"  初始资金：{result.initial_cash:,.2f}   期末：{result.final_value:,.2f}")
    def _pct(value: float | None) -> str:
        return f"{value * 100:.2f}%" if value is not None else "—（样本不足）"

    typer.echo(f"  总收益：{result.total_return * 100:.2f}%   年化：{_pct(result.annual_return)}")
    typer.echo(f"  最大回撤：{result.max_drawdown * 100:.2f}%   波动率：{_pct(result.volatility)}")
    typer.echo(f"  夏普：{f'{result.sharpe:.2f}' if result.sharpe is not None else '—'}   胜率：{result.win_rate * 100:.2f}%")
    typer.echo(f"  基准（买入持有）：{result.benchmark_return * 100:.2f}%")
    for note in result.notes:
        typer.secho(f"  注：{note}", fg=typer.colors.YELLOW)

    # 每次回测都进登记簿：不登记就没人知道这套参数被试过多少次（多重检验）。
    # 显式区间 = param_trial（计入族规模）；默认区间 = evaluation（不计入）。
    trials.record_trial(
        script="afc backtest",
        kind=trials.KIND_PARAM_TRIAL if explicit_window else trials.KIND_EVALUATION,
        family=strategy,
        account=result.code,
        strategy=strategy,
        params={"fast": fast, "slow": slow, "fill": fill, "start": start, "end": end},
        window=[str(result.start), str(result.end)],
        metrics={
            "total_return": result.total_return,
            "annual_return": result.annual_return,
            "max_drawdown": result.max_drawdown,
            "sharpe": result.sharpe,
            "trade_count": result.trade_count,
            "benchmark_return": result.benchmark_return,
        },
        note=f"purpose={purpose}; holdout_overlap={overlap}",
    )



# ---------------------------------------------------------------------------
# 调度与 Web
# ---------------------------------------------------------------------------


@app.command("auto")
def auto_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="只报缺什么，不动手")] = False,
    json_out: Annotated[bool, typer.Option("--json", help="输出 JSON（给脚本/计划任务解析）")] = False,
    force: Annotated[bool, typer.Option("--force", help="连基准盘也强制重算")] = False,
    no_network: Annotated[bool, typer.Option("--no-network", help="不联网：只补评分/模拟仓/计划")] = False,
    deep: Annotated[bool, typer.Option("--deep", help="连「全市场同步」也跑（约 2 小时，补同类排名）")] = False,
) -> None:
    """一键追平：把过期没跑的那几步补齐，并列出仍需人工做的事。

    适用「电脑不常开」的用法：开机/登录后跑一次，之后打开看板就是最新的。
    所有步骤都复用定时任务的实现（幂等），重复跑没有副作用。

    退出码：0 = 补齐完成（可能仍有人工项）；1 = 没跑成（库连不上/另一处在跑）。
    """
    import json as _json

    from app.automation import digest
    from app.automation import plan as auto_plan
    from app.automation import run as auto_run

    settings = _settings(config)
    _ensure_schema(settings)

    if dry_run:
        payload = auto_plan(settings)
        if json_out:
            typer.echo(_json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        else:
            _print_auto_plan(payload)
        return

    result = auto_run(settings, force=force, allow_network=not no_network, deep=deep)
    if json_out:
        typer.echo(_json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        for line in digest(result):
            _echo_tolerant(line)
        if result.get("ok"):
            typer.echo("")
            _print_auto_plan(result.get("plan") or {})
        else:
            typer.secho(
                "数据库或锁不可用，本次未执行。详情见 logs/。", fg=typer.colors.RED
            )
    if not result.get("ok"):
        raise typer.Exit(code=1)


def _echo_tolerant(text: str, *, fg: Any = None, bold: bool = False) -> None:
    """写不出去也要写完：cp936 管道（重定向/被其它进程接管）承受不了 ✅/⚠️。

    控制台本身走 `WriteConsoleW`，emoji 没问题；但 `afc auto > log.txt` 或
    `| head` 时 stdout 是 cp936 文本管道，直接 echo 会抛 `UnicodeEncodeError`
    并把整条命令变成 traceback——这一行本来只是进度提示，不值得崩。
    """
    try:
        if fg is not None or bold:
            typer.secho(text, fg=fg, bold=bold)
        else:
            typer.echo(text)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        typer.echo(text.encode(encoding, "replace").decode(encoding, "replace"))


def _print_auto_plan(payload: dict[str, Any]) -> None:
    """打印 plan 的七行水位表 + 人工清单。"""
    stages = payload.get("stages") or []
    typer.secho(f"\n=== 自动补齐水位（{payload.get('as_of', '')}）===", fg=typer.colors.CYAN, bold=True)
    for item in stages:
        mark = "✅" if item.get("done") else "⏳"
        _echo_tolerant(f"  {mark} {item.get('label')}：{item.get('detail')}")
    human = payload.get("human_actions") or []
    if human:
        typer.secho("\n需要你动手的：", fg=typer.colors.YELLOW, bold=True)
        for index, item in enumerate(human, start=1):
            _echo_tolerant(f"  {index}. {item}")
    else:
        _echo_tolerant("\n✅ 没有需要你动手的步骤。", fg=typer.colors.GREEN)


@app.command("scheduler")
def scheduler_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    run_now: Annotated[bool, typer.Option("--run-now/--no-run-now", help="启动时立即补全一次")] = True,
    once: Annotated[bool, typer.Option("--once", help="只跑一次补全后退出（不常驻）")] = False,
) -> None:
    """启动定时任务：启动补全 + 每交易日 15:30/16:00/18:10 自动执行。"""
    from app.scheduler.jobs import run_scheduler

    settings = _settings(config)
    _ensure_schema(settings)
    if not settings.schedule.enabled:
        typer.secho("配置里 schedule.enabled=false，定时任务已禁用。", fg=typer.colors.YELLOW)
        if not once:
            raise typer.Exit(code=0)
    run_scheduler(settings, run_on_start=run_now, once=once)


@app.command("web")
def web_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    host: Annotated[str | None, typer.Option("--host")] = None,
    port: Annotated[int | None, typer.Option("--port", "-p")] = None,
    reload: Annotated[bool, typer.Option("--reload", help="代码改动自动重载（开发用）")] = False,
) -> None:
    """启动本地 Web 仪表盘。"""
    settings = _settings(config)
    _ensure_schema(settings)
    try:
        import uvicorn
    except ImportError as exc:
        typer.secho(
            "未安装 Web 依赖。请执行： pip install 'fastapi' 'uvicorn[standard]' 'Jinja2'",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=5) from exc

    from app.web.app import create_app

    bind_host = host or settings.web.host
    bind_port = port or settings.web.port
    if bind_host not in {"127.0.0.1", "localhost", "::1"} and (
        settings.web.access_token is None or len(settings.web.access_token.get_secret_value()) < 24
    ):
        typer.secho("远程监听要求至少 24 字符的 AFC_WEB__ACCESS_TOKEN，并应通过 HTTPS 反向代理访问。", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    typer.secho(f"仪表盘地址： http://{bind_host}:{bind_port}", fg=typer.colors.GREEN, bold=True)
    typer.echo("（仅监听本机，数据不出本地；Ctrl+C 或页面「退出服务」结束）")

    web_app = create_app(settings)
    uvicorn_options = {
        "host": bind_host,
        "port": bind_port,
        "log_level": "info",
        # 页面退出时 SSE 等长连接最多再拖 3 秒，否则进程会挂到连接超时
        "timeout_graceful_shutdown": 3,
    }
    if reload:
        # --reload 由 uvicorn 自己管理子进程，拿不到 Server 实例，页面退出不可用
        uvicorn.run(web_app, reload=True, **uvicorn_options)
        return
    server = uvicorn.Server(uvicorn.Config(web_app, **uvicorn_options))
    web_app.state.uvicorn_server = server
    server.run()


# ---------------------------------------------------------------------------
# 多策略模拟仓
# ---------------------------------------------------------------------------

sim_app = typer.Typer(help="多策略模拟仓：并行测试、断点续跑、绩效对比", no_args_is_help=True)
app.add_typer(sim_app, name="sim")


def _sim_runner(config: Path | None, *, require_db: bool = True):
    from app.sim.runner import SimRunner

    settings = _settings(config, require=require_db)
    if require_db:
        _ensure_schema(settings)
    return SimRunner(settings)


def _ensure_universe_for_pick(settings: AppSettings, asset_types: list[str] | None = None) -> None:
    """CLI 生产路径的全量池闸门：同步补齐，补不齐就退出。

    绝不降级为旧池 / 自选子集继续跑。退出码 2 表示「数据未就绪」。
    """
    from app.data.universe_gate import UniverseNotReady, ensure_universe_ready

    try:
        ensure_universe_ready(
            settings,
            asset_types=asset_types,
            wait=True,
            trigger="manual",
            progress=lambda message: typer.echo(f"  {message}"),
        )
    except UniverseNotReady as exc:
        typer.secho(
            "\n全量池未就绪，已停止（不会用旧池 / 子集出结果）：",
            fg=typer.colors.RED,
            bold=True,
        )
        typer.echo(f"  {exc.readiness.message}")
        for gap in exc.readiness.gaps:
            typer.echo(f"  · [{gap.get('asset_type', 'all')}] {gap.get('message', '')}")
        for key, text in (exc.readiness.estimates or {}).items():
            typer.echo(f"  预计 {key}：{text}")
        raise typer.Exit(code=2) from None


@app.command("plan")
def plan_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    stocks: Annotated[int, typer.Option("--stocks", help="股票推荐条数")] = 5,
    risk: Annotated[float, typer.Option("--risk", help="单笔风险占权益比例（默认 0.02）")] = 0.02,
    as_of: Annotated[str | None, typer.Option("--as-of", help="指定交易日 YYYY-MM-DD")] = None,
    save: Annotated[bool, typer.Option("--save/--no-save", help="是否落库")] = True,
    force: Annotated[bool, typer.Option("--force", help="忽略频率限制，强制重算")] = False,
) -> None:
    """**可执行交易计划**：带买入触发价 / 止损 / 止盈 / 数量的推荐。

    这是回答"什么价格买入、什么价格卖出"的命令。每条推荐都给全
    **可直接抄进券商条件单**的参数：

        ① 入场触发价 + 建议委托价（默认回调限价，不追突破）
        ② 止损价（ATR 倍数，且已检查 A 股跌停约束）
        ③ 止盈阶梯（+2ATR / +4ATR 分批）+ 跟踪止盈
        ④ 数量与金额（**由风险预算反推**，不是拍脑袋的固定金额）

    同时会给出**现有持仓的调仓建议**（含减仓份额），
    以及组合风险预算检查（全部止损打掉会亏多少，是否超出你的容忍度）。

    频率：股票每天更新（`--force` 可强制重算）；场外基金已停用（ETF-only）。
    """
    from app.analysis.trade_plan import build_trade_plan, save_trade_plan, should_update

    settings = _settings(config)
    _ensure_schema(settings)
    _ensure_universe_for_pick(settings)
    day = _parse_date(as_of)

    n_stocks = stocks
    if not force and as_of is None:
        stock_due, stock_why = should_update(settings, "stock")
        if not stock_due:
            typer.secho(f"  跳过股票推荐：{stock_why}（--force 可强制重算）", fg=typer.colors.YELLOW)
            n_stocks = 0
        if n_stocks == 0:
            typer.echo("  持仓调仓建议仍会重算（温度变了就该调仓）。")

    # F09 / P0-E：CLI 是生产路径，新鲜度必须传进去。
    # 硬闸锚定执行层（stale/unknown 冻结新开仓），排名层落后只披露。
    try:
        from app.data.freshness import check_execution_freshness, check_freshness

        freshness = check_freshness(settings).to_dict()
        execution = check_execution_freshness(settings).to_dict()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"数据新鲜度检查失败，按 unknown 处理：{exc}")
        freshness = {"level": "unknown", "message": f"检查失败：{exc}"}
        execution = freshness

    report = build_trade_plan(
        settings,
        as_of=day,
        stock_picks=n_stocks,
        fund_picks=0,
        risk_per_trade=risk,
        freshness=freshness,
        execution_freshness=execution,
    )
    typer.echo("\n" + report.render_text())
    if save:
        typer.secho(f"\n已落库 {save_trade_plan(settings, report)} 条", fg=typer.colors.GREEN)




@app.command("track")
def track_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    days: Annotated[int, typer.Option("--days", help="回溯多少个自然日")] = 90,
    kind: Annotated[str | None, typer.Option("--kind", help="只看 stock / fund / etf")] = None,
    write: Annotated[bool, typer.Option("--write/--no-write", help="是否回写到库里")] = True,
    source: Annotated[
        str,
        typer.Option("--source", help="actual 实盘执行 / replay 行情回放 / both 两轨对照"),
    ] = "actual",
) -> None:
    """**推荐兑现追踪**：把已落库的推荐按后续行情回放，看它到底能不能执行。

    回答几个只有回放才能回答的问题：

        * 我按这个价格挂单，**成交了吗**？（触发价没到就是没成交，不是亏损）
        * 挂了 N 条，**有几条真能买到**？（成交率）
        * 止损被打掉几次、止盈几次？（胜率，**未成交不计入分母**）
        * 止损被打掉后价格是继续跌（止损有效）还是涨回去了（**ATR 倍数偏紧**）？

    最后一条是"ATR 倍数选得对不对"的**唯一证据**——
    2×ATR 太紧会被反复扫损，太松则单笔亏太多，只有真实行情能告诉你。
    """
    from app.analysis.plan_tracking import actual_outcomes, track_plans

    settings = _settings(config)
    _ensure_schema(settings)
    if kind and kind not in ("stock", "fund", "etf"):
        typer.secho("--kind 只能是 stock / fund / etf", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    if source not in ("actual", "replay", "both"):
        typer.secho("--source 只能是 actual / replay / both", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    # D1 双轨：默认看**真实成交**。回放成绩不是实盘成绩，不能混为一谈。
    reports = []
    if source in ("actual", "both"):
        reports.append(actual_outcomes(settings, days=days))
    if source in ("replay", "both"):
        reports.append(track_plans(settings, days=days, kind=kind, write=write))

    printed = False
    for report in reports:
        if report.total == 0:
            if report.source == "actual":
                typer.echo(
                    f"最近 {days} 天没有可归因的真实成交"
                    f"（无法归因 {report.unattributed} 条）。"
                    "**不会用回放数据补空**——要看回放请加 `--source replay`。"
                )
            else:
                typer.echo(f"最近 {days} 天没有落库的推荐。先跑 `python -m app.cli plan`。")
            continue
        printed = True
        for line in report.render_lines():
            typer.echo(line)
        typer.echo("")
        for o in report.outcomes:
            # closed_actual 用空心圆：真实成交已平仓，但了结机制未知，
            # 打 ✓ 会让亏钱平仓看起来像止盈成功（盈亏一律看后面的收益率）。
            flag = {
                "stopped": "✗",
                "taken_profit": "✓",
                "not_filled": "·",
                "closed_actual": "○",
            }.get(o.outcome, "…")
            trigger = f"{o.entry_trigger:g}" if o.entry_trigger else "—"
            line = (
                f"  {flag} {o.plan_date} {o.kind:5s} {o.code} {o.name[:12]:14s} "
                f"触发 {trigger} -> {o.outcome}"
            )
            if o.return_pct is not None:
                line += f"  {o.return_pct:+.2%}（持有 {o.holding_days} 天）"
            if o.is_floating:
                line += "  [浮动]"
            typer.echo(line)
            if o.note:
                typer.echo(f"      {o.note}")
        typer.echo("")
    if not printed:
        typer.echo("提示：`--source both` 可同时看实盘与回放两轨。")


@sim_app.command("journal")
def sim_journal(
    account: Annotated[str | None, typer.Option("--account", "-a", help="账户 id，默认全部")] = None,
    code: Annotated[str | None, typer.Option("--code", help="只看某个标的")] = None,
    days: Annotated[int, typer.Option("--days", "-n", help="最近多少个交易日")] = 20,
    only_traded: Annotated[bool, typer.Option("--traded", help="只显示有成交的日子（跳过纯持有日）")] = True,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """**每日操作台账**：逐日看当天成交了什么、为什么有些单没成交。

    这是回答"我的模拟仓每天都在干什么"的命令。除了成交，它会把
    **被拒绝的订单及原因**一起列出来——只看成交表会漏掉最关键的一半：

        不足 1 手（100 份）  目标金额买不到最小单位（高价指数对小账户）
        T+1 不可卖           当日买入当日不能卖
        现金不足             目标权重要买但钱不够
        涨跌停 / 停牌        撮合规则限制
    """
    from app.sim.journal import journal_stats, load_journal

    runner = _sim_runner(config)
    settings = runner.settings
    account_ids = [account] if account else [a.id for a in runner.accounts()]
    if not account_ids:
        typer.secho("没有启用的模拟仓账户。先运行 python -m app.cli sim init", fg=typer.colors.YELLOW)
        return

    for account_id in account_ids:
        journals = load_journal(settings, account_id, code=code, limit_days=max(1, days))
        if not journals:
            typer.secho(f"\n{account_id}：没有记录。", fg=typer.colors.YELLOW)
            continue
        stats = journal_stats(journals)
        typer.secho(
            f"\n=== {account_id} 每日操作台账（最近 {stats['天数']} 个交易日）===",
            fg=typer.colors.CYAN,
            bold=True,
        )
        typer.echo(
            f"  有操作 {stats['有操作天数']} 天 ｜ 成交 {stats['成交笔数']} 笔"
            f"（买 {stats['买入笔数']} / 卖 {stats['卖出笔数']}）"
            f" ｜ 费用 {stats['费用合计']:.2f} ｜ 被拒 {stats['跳过笔数']} 笔"
        )
        if stats["跳过原因"]:
            typer.secho("  被拒原因归类：", fg=typer.colors.YELLOW)
            for reason, count in stats["跳过原因"]:
                typer.echo(f"    {count:5d} 笔  {reason}")

        shown = 0
        for j in journals:
            if only_traded and not j.traded:
                continue
            shown += 1
            head = f"\n  {j.trade_date}"
            if j.regime:
                head += f"  [{j.regime}]"
            if j.equity is not None:
                head += f"  权益 {j.equity:,.2f}"
            if j.drawdown is not None:
                head += f"  回撤 {j.drawdown:+.2%}"
            head += f"  持仓 {j.position_count} 个"
            typer.secho(head, fg=typer.colors.GREEN if j.traded else None, bold=j.traded)
            for t in j.trades:
                side = "买入" if t.side == "buy" else "卖出"
                typer.echo(
                    f"      {side} {t.code} {t.name[:14]:16s} "
                    f"{t.shares:>10.2f} @ {t.price:.4f} = {t.amount:>10.2f}  "
                    f"费 {t.total_fee:.4f}  现金 {t.net_cash:+,.2f}"
                )
                if t.reason:
                    typer.echo(f"          理由：{t.reason}")
            if j.skipped:
                for reason, count in j.skipped_summary():
                    typer.secho(f"      ✗ 被拒 x{count}：{reason}", fg=typer.colors.YELLOW)
            if j.notes:
                typer.echo(f"      策略自述：{j.notes}")
        if only_traded and shown == 0:
            typer.secho("  （区间内没有成交，加 --no-traded 可看纯持有日）", fg=typer.colors.YELLOW)


@sim_app.command("position")
def sim_position(
    code: Annotated[str, typer.Argument(help="标的代码")],
    account: Annotated[str | None, typer.Option("--account", "-a", help="账户 id，默认全部")] = None,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """**标的详情**：某账户持有某标的的仓位、收益拆解与完整交易史。"""
    from app.sim.journal import load_position_detail

    runner = _sim_runner(config)
    settings = runner.settings
    account_ids = [account] if account else [a.id for a in runner.accounts()]
    found = False
    for account_id in account_ids:
        detail = load_position_detail(settings, account_id, code)
        if detail is None:
            continue
        found = True
        typer.secho(
            f"\n=== {account_id} / {detail.code} {detail.name}（{detail.asset_type}）===",
            fg=typer.colors.CYAN,
            bold=True,
        )
        typer.echo(f"  份额 {detail.shares:,.2f}    成本单价 {detail.cost_price:.4f}")
        if detail.last_price:
            typer.echo(f"  最新价 {detail.last_price:.4f}")
        typer.echo(f"  市值 {detail.market_value:,.2f}    成本额 {detail.cost_amount:,.2f}")
        colour = typer.colors.RED if detail.unrealized >= 0 else typer.colors.GREEN
        typer.secho(f"  浮动盈亏 {detail.unrealized:+,.2f}（{detail.unrealized_pct:+.2%}）", fg=colour)
        typer.echo(f"  已实现 {detail.realized:+,.2f}    累计（含已实现）{detail.total_pnl:+,.2f}")
        typer.echo(
            f"  累计买入 {detail.bought_amount:,.2f} ｜ 累计卖出 {detail.sold_amount:,.2f}"
            f" ｜ 费用合计 {detail.total_fee:.2f}"
        )
        typer.echo(
            f"  净投入 ≈ {detail.bought_amount - detail.sold_amount:,.2f}（双边累计，同一笔钱可能反复进出）"
        )

        rows = []
        for t in detail.trades:
            rows.append(
                {
                    "日期": str(t.trade_date),
                    "方向": "买入" if t.side == "buy" else "卖出",
                    "成交价": f"{t.price:.4f}",
                    "份额": f"{t.shares:,.2f}",
                    "成交额": f"{t.amount:,.2f}",
                    "费用": f"{t.total_fee:.4f}",
                    "现金变动": f"{t.net_cash:+,.2f}",
                    "本笔盈亏": f"{t.pnl:+,.2f}" if t.pnl is not None else "—",
                    "理由": (t.reason or "")[:26],
                }
            )
        if rows:
            _print_table(rows, title=f"完整交易史（{len(rows)} 笔）")
    if not found:
        typer.secho(
            f"没有找到 {code} 在任何模拟仓里的记录。用 python -m app.cli sim status 看各账户当前持仓。",
            fg=typer.colors.YELLOW,
        )


def _print_plans(plans: list) -> None:
    typer.secho("\n补跑计划（缺哪些天由数据库水位 + 交易日历算出，不依赖进程常驻）", fg=typer.colors.CYAN)
    if not plans:
        typer.echo("  （配置里没有启用的模拟仓账户）")
        return
    for plan in plans:
        if plan.count:
            typer.echo(
                f"  {plan.account_id:16s} {plan.strategy:14s} "
                f"水位 {plan.last_settle or '（首次）'} -> 需补 {plan.count} 个交易日"
                f"（{plan.start} ~ {plan.end}）"
            )
        else:
            typer.echo(f"  {plan.account_id:16s} {plan.strategy:14s} 已是最新 — {plan.reason}")


@sim_app.command("init")
def sim_init(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    cash: Annotated[float | None, typer.Option("--cash", help="每个策略的资金配额")] = None,
    reset: Annotated[bool, typer.Option("--reset", help="先清空已有模拟仓数据")] = False,
) -> None:
    """初始化模拟仓账户（每个策略一份独立资金配额）。"""
    runner = _sim_runner(config)
    accounts = runner.accounts()
    if not accounts:
        typer.secho("配置里没有启用的模拟仓账户", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    if reset:
        runner.reset_accounts()
        typer.secho("已清空原有模拟仓数据（不影响真实持仓）", fg=typer.colors.YELLOW)

    typer.secho(f"\n模拟仓账户（共 {len(accounts)} 个，资金互相隔离）", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"{'账户':18s} {'策略':16s} {'初始资金':>10s}  标的池")
    typer.echo("-" * 92)
    for account in accounts:
        money = cash or account.initial_cash
        universe = runner.universe_of(account)
        typer.echo(f"{account.id:18s} {account.strategy:16s} {money:>10,.0f}  {', '.join(universe)}")

    typer.secho("\n下一步： python -m app.cli sim run --backtest    # 全历史回测", fg=typer.colors.GREEN)
    typer.echo("        python -m app.cli sim compare            # 绩效对比")


@sim_app.command("run")
def sim_run(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    backtest: Annotated[bool, typer.Option("--backtest", help="全历史回测（从配置起点重放）")] = False,
    start: Annotated[str | None, typer.Option("--start", help="回测起点 YYYY-MM-DD")] = None,
    end: Annotated[str | None, typer.Option("--end", help="回测终点 YYYY-MM-DD")] = None,
    force: Annotated[bool, typer.Option("--force", help="补跑天数超过上限时强制执行")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="只算补跑计划，不执行")] = False,
    reset: Annotated[bool, typer.Option("--reset", help="回测前清空历史数据")] = False,
    account: Annotated[
        str | None,
        typer.Option("--account", "-a", help="只跑指定账户（逗号分隔）；不传 = 全部启用账户"),
    ] = None,
) -> None:
    """运行模拟仓。

    不带 --backtest 时是**增量补跑**：从每个账户上次结算日的下一个交易日补到今天。
    这是日常用法——程序开了就跑一次，跳过几天也没关系。
    """
    runner = _sim_runner(config)

    if dry_run:
        _print_plans(runner.plan_catchup())
        typer.echo("\n（--dry-run：未执行任何交易）")
        return

    if backtest:
        begin = _parse_date(start)
        finish = _parse_date(end)
        account_ids = (
            [part.strip() for part in account.split(",") if part.strip()] if account else None
        )
        typer.secho(
            f"\n开始全历史回测：{begin or runner.settings_start()} ~ {finish or date.today()}"
            + (f"（账户：{', '.join(account_ids)}）" if account_ids else ""),
            fg=typer.colors.CYAN,
        )
        try:
            report = runner.run_backtest(
                start=begin, end=finish, reset=reset, account_ids=account_ids
            )
        except RuntimeError as exc:
            # 幂等守卫的提示是给人看的，不该变成堆栈——
            # 用户看到"请加 --reset"比看 traceback 有用得多。
            typer.secho(f"\n✗ {exc}", fg=typer.colors.YELLOW, err=True)
            typer.echo("  示例： python -m app.cli sim run --backtest --reset")
            raise typer.Exit(code=2) from None
    else:
        _print_plans(runner.plan_catchup())
        report = runner.run_incremental(as_of=_parse_date(end), force=force)

    typer.echo()
    typer.echo(report.render())
    if report.metrics:
        typer.secho(
            "\n注意：以上为模拟撮合结果，已计佣金/印花税/过户费/滑点与 T+1/涨跌停/停牌。"
            "历史回测不代表未来收益。",
            fg=typer.colors.YELLOW,
        )


@sim_app.command("status")
def sim_status(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="显示持仓明细")] = False,
) -> None:
    """查看模拟仓当前状态与待补跑天数（不执行交易）。"""
    runner = _sim_runner(config)
    status = runner.status()

    _print_plans(runner.plan_catchup())

    accounts = status["accounts"]
    typer.secho(f"\n账户状态（{len(accounts)} 个）", fg=typer.colors.CYAN, bold=True)
    if not accounts:
        typer.echo("  还没有模拟仓账户。运行： python -m app.cli sim init")
        return
    typer.echo(
        f"{'账户':18s} {'策略':14s} {'现金':>10s} {'权益':>10s} {'峰值':>10s} "
        f"{'回撤':>8s} {'状态':>8s} {'结算到':>12s}"
    )
    typer.echo("-" * 118)
    for item in accounts:
        equity = item.get("equity") or 0.0
        peak = item.get("peak_equity") or 0.0
        dd = (equity / peak - 1.0) if peak else 0.0
        from app.strategies.regime import REGIME_LABELS

        regime = REGIME_LABELS.get(str(item.get("regime")), str(item.get("regime") or "-"))
        typer.echo(
            f"{str(item['id'])[:18]:18s} {str(item['strategy'])[:14]:14s} "
            f"{float(item.get('cash') or 0):>10,.2f} {equity:>10,.2f} {peak:>10,.2f} "
            f"{dd * 100:>7.2f}% {regime:>8s} {str(item.get('last_settle_date') or '-'):>12s}"
        )
        if verbose:
            for pos in item.get("positions", []):
                typer.echo(
                    f"    └ {pos['code']:8s} {str(pos.get('name') or '')[:16]:18s} "
                    f"份额 {float(pos['shares']):>10,.2f} 可卖 {float(pos['sellable']):>10,.2f} "
                    f"成本 {float(pos['cost_price']):>8.4f}"
                )

    if status["metrics"]:
        from app.sim.metrics import format_comparison

        typer.secho("\n绩效对比", fg=typer.colors.CYAN, bold=True)
        typer.echo(format_comparison([_dict_to_metrics(m) for m in status["metrics"]]))


def _dict_to_metrics(item: dict):
    """把 status() 里的 dict 还原成 PerformanceMetrics（只用于排版）。"""
    from app.sim.metrics import PerformanceMetrics

    metrics = PerformanceMetrics()
    for key, value in item.items():
        if hasattr(metrics, key) and key not in ("start", "end"):
            setattr(metrics, key, value)
    return metrics


@sim_app.command("pool")
def sim_pool(
    account: Annotated[str, typer.Option("--account", "-a", help="账户 id（池化账户）")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    as_of: Annotated[str | None, typer.Option("--as-of", help="按指定日期重建池子（YYYY-MM-DD）")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="最多显示多少只")] = 80,
) -> None:
    """查看某个账户的候选池：默认用已冻结的快照，没有才现建。"""
    from datetime import date as _date

    from app.sim.pool import account_start, build_account_pool, pool_from_account

    runner = _sim_runner(config)
    target = next((a for a in runner.accounts() if str(getattr(a, "id", "")) == account), None)
    if target is None:
        typer.secho(f"没有找到账户 {account}", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if pool_from_account(target) is None:
        typer.secho(f"{account} 没有配置 pool，是手写标的的账户", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)

    if as_of:
        pool = build_account_pool(runner.settings, target, as_of=_date.fromisoformat(as_of))
    else:
        pool = runner.pool_of(target)
    if pool is None:
        typer.secho("建池失败：没有可用的池子", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    typer.secho(
        f"\n{account} 候选池（{len(pool.codes)} 只，source={pool.spec.source}，"
        f"冻结日 {pool.as_of}）",
        fg=typer.colors.CYAN,
        bold=True,
    )
    if as_of:
        typer.secho("  （本次按 --as-of 重建，未使用落库快照）", fg=typer.colors.YELLOW)
    typer.echo(
        f"{'代码':8s} {'名称':20s} {'类型':5s} {'类别':10s} {'日均成交额(亿)':>12s} "
        f"{'日线/净值条数':>10s} {'来源':4s}"
    )
    typer.echo("-" * 92)
    for member in pool.members[:limit]:
        typer.echo(
            f"{member.code:8s} {str(member.name or '')[:20]:20s} {member.asset_type:5s} "
            f"{str(member.category or '-'):10s} {member.amount_avg / 1e8:>12,.2f} "
            f"{member.bars:>10d} {member.source:4s}"
        )
    if len(pool.members) > limit:
        typer.echo(f"… 其余 {len(pool.members) - limit} 只略（--limit 调整）")
    typer.echo("\n统计：")
    for key, value in pool.stats.items():
        typer.echo(f"  {key}: {value}")
    start = account_start(target)
    if start:
        typer.echo(f"  账户起点: {start}")


@sim_app.command("compare")
def sim_compare(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    json_out: Annotated[Path | None, typer.Option("--json", help="同时导出 JSON 到文件")] = None,
) -> None:
    """三个（或更多）模拟仓的绩效对比。"""
    from app.sim.metrics import compare_accounts, format_comparison

    runner = _sim_runner(config)
    metrics = compare_accounts(runner.settings)
    if not metrics:
        typer.secho("没有可对比的数据。先运行： python -m app.cli sim run --backtest", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)

    typer.secho("\n模拟仓绩效对比（按总收益排序）", fg=typer.colors.CYAN, bold=True)
    typer.echo(format_comparison(metrics))

    typer.echo("\n说明：")
    typer.echo("  · 年化与夏普在样本不足 60 个交易日时不计算——短期表现年化会严重夸大")
    typer.echo("  · 胜率按**平仓交易**统计；另有按天统计的口径，两者含义不同")
    typer.echo("  · 换手率是年化双边换手，数值越大说明成本侵蚀越严重")
    typer.echo("  · 决策日 D 收盘产生信号、D+1 成交，已计入 T+1 / 涨跌停 / 停牌 / 滑点")
    typer.secho("  · 历史回测不代表未来收益；模拟仓仅用于研究", fg=typer.colors.YELLOW)

    if json_out:
        import json as _json

        payload = [m.to_dict() for m in metrics]
        json_out.write_text(_json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        typer.secho(f"\n已导出 JSON： {json_out}", fg=typer.colors.GREEN)


@sim_app.command("trades")
def sim_trades(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    account: Annotated[str | None, typer.Option("--account", "-a", help="只看某个账户")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 30,
) -> None:
    """查看模拟仓成交流水（含费用明细与决策理由）。"""
    from sqlalchemy import text as _text

    from app.db import read_df

    runner = _sim_runner(config)
    engine = _engine(runner.settings)
    where = "WHERE account_id = :aid" if account else ""
    params = {"aid": account, "limit": limit} if account else {"limit": limit}
    frame = read_df(
        _text(
            f"""
            SELECT trade_date, account_id, code, side, price, shares, amount,
                   total_fee, pnl, regime, left(coalesce(reason,''), 40) AS reason
            FROM sim_trade {where}
            ORDER BY trade_date DESC, id DESC LIMIT :limit
            """
        ),
        params,
        engine=engine,
    )
    if frame.empty:
        typer.secho("还没有成交记录。先运行： python -m app.cli sim run --backtest", fg=typer.colors.YELLOW)
        return
    typer.secho(f"\n最近 {len(frame)} 笔模拟成交", fg=typer.colors.CYAN, bold=True)
    typer.echo(frame.to_string(index=False))


@sim_app.command("decisions")
def sim_decisions(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    account: Annotated[str | None, typer.Option("--account", "-a")] = None,
    days: Annotated[int, typer.Option("--days", "-d", help="只看最近几天")] = 5,
) -> None:
    """查看决策台账：市场状态、目标权重、被拒订单与自适应说明。"""
    from sqlalchemy import text as _text

    from app.db import read_df

    runner = _sim_runner(config)
    engine = _engine(runner.settings)
    where = "WHERE account_id = :aid" if account else "WHERE 1=1"
    params: dict = {"limit": days * 4}
    if account:
        params["aid"] = account
    frame = read_df(
        _text(
            f"""
            SELECT trade_date, account_id, regime, equity, drawdown,
                   left(coalesce(notes,''), 90) AS notes
            FROM sim_decision {where}
            ORDER BY trade_date DESC, account_id LIMIT :limit
            """
        ),
        params,
        engine=engine,
    )
    if frame.empty:
        typer.secho("还没有决策记录。先运行： python -m app.cli sim run --backtest", fg=typer.colors.YELLOW)
        return
    typer.secho(f"\n决策台账（最近 {len(frame)} 条）", fg=typer.colors.CYAN, bold=True)
    for row in frame.to_dict("records"):
        typer.echo(
            f"\n{row['trade_date']}  {row['account_id']}  "
            f"[{row['regime']}]  权益 {float(row['equity'] or 0):,.2f}  "
            f"回撤 {float(row['drawdown'] or 0) * 100:.2f}%"
        )
        typer.echo(f"   {row['notes']}")


@sim_app.command("audit")
def sim_audit(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    days: Annotated[int, typer.Option("--days", "-d", help="审计最近多少天")] = 30,
) -> None:
    """审计「策略说要做的」与「实际做的」是否一致（意图 vs 成交）。"""
    from app.analysis.decision_audit import KIND_LABELS, audit_range

    settings = _settings(config)
    _ensure_schema(settings)
    findings = audit_range(settings, days=days)
    if not findings:
        typer.secho(
            f"\n最近 {days} 天没有发现「意图与成交矛盾」。\n"
            "  注意：这只能证明台账与成交一致，不能证明策略本身有效。",
            fg=typer.colors.GREEN,
        )
        return

    typer.secho(f"\n决策一致性审计（最近 {days} 天，{len(findings)} 条）", fg=typer.colors.CYAN, bold=True)
    for finding in findings:
        typer.secho(
            f"\n  {finding.trade_date}  {finding.account_id}  {finding.code}  【{finding.label}】",
            fg=typer.colors.YELLOW,
            bold=True,
        )
        typer.echo(f"    {finding.detail}")

    counts: dict[str, int] = {}
    for finding in findings:
        counts[finding.kind] = counts.get(finding.kind, 0) + 1
    typer.secho("\n  汇总：", fg=typer.colors.CYAN)
    for kind, count in sorted(counts.items(), key=lambda pair: -pair[1]):
        typer.echo(f"    {count:>3}  {KIND_LABELS.get(kind, kind)}")
    typer.echo(
        "\n  说明：第三类（目标上调却无动作且无拒绝原因）最值得查——它不是市场原因，是程序或策略自己的问题。"
    )


@sim_app.command("advice")
def sim_advice(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    account: Annotated[str, typer.Option("--account", "-a", help="账户 ID，默认 E 条件单跟单账户")] = "",
    notes: Annotated[bool, typer.Option("--notes/--no-notes", help="是否逐单打印说明")] = True,
) -> None:
    """E 账户「条件单跟单」诊断：推荐能不能成交、成交后赚不赚、策略哪里不足。"""
    from app.sim.advice import advice_report

    settings = _settings(config)
    _ensure_schema(settings)
    report = advice_report(settings, account.strip() or None)
    info = report["account"]
    cfg = report["config"]
    diag = report["diagnostics"]
    labels = report["labels"]

    typer.secho(f"\n=== 条件单跟单诊断（{info.get('id')}） ===", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  账户：{info.get('name')}   水位 {info.get('last_settle_date') or '（首次）'}")
    equity, initial = info.get("equity"), info.get("initial_cash")
    if equity is not None and initial:
        typer.echo(
            f"  权益 {float(equity):,.2f} / 初始 {float(initial):,.2f}"
            f"（{float(equity) / float(initial) - 1:+.2%}）   现金 {float(info.get('cash') or 0):,.2f}"
        )
    typer.echo(
        f"  开关：{'启用' if cfg.get('enabled') else '未启用'}   "
        f"自动采纳：{'开' if cfg.get('auto_adopt') else '关'}   "
        f"持仓上限 {cfg.get('max_positions')}   单标的上限 {float(cfg.get('per_position_cap') or 0):.0%}   "
        f"总仓位上限 {float(cfg.get('max_invested') or 0):.0%}"
    )
    if not cfg.get("enabled"):
        typer.secho(
            "  未启用：simulation.advice_follow.enabled=false，本账户不装配、不采纳、不撮合。",
            fg=typer.colors.YELLOW,
        )

    typer.secho("\n  单据流转", fg=typer.colors.CYAN)
    typer.echo(
        f"    采纳 {diag['adopted']} → 在挂 {diag['pending']} / 持仓中 {diag['open']} / "
        f"已平仓 {diag['closed']} / 过期作废 {diag['expired_not_filled']} / 撤销 {diag['cancelled']}"
    )
    fill_rate = diag.get("fill_rate")
    if fill_rate is not None:
        typer.echo(
            f"    触发率 {float(fill_rate):.1%}"
            f"（{diag['closed'] + diag['open']}/{diag['closed'] + diag['open'] + diag['expired_not_filled']} 成交；"
            "过期未触发不计入胜率分母）"
        )

    typer.secho(f"\n  已平仓样本（{diag['closed']} 条）", fg=typer.colors.CYAN)
    win_rate, pf = diag.get("win_rate"), diag.get("profit_factor")
    expectancy = diag.get("expectancy")
    typer.echo(
        f"    胜率 {'—' if win_rate is None else f'{float(win_rate):.1%}'}   "
        f"盈亏因子 {'—' if pf is None else f'{float(pf):.2f}'}   "
        f"期望收益率 {'—' if expectancy is None else f'{float(expectancy):+.2%}'}"
    )
    avg_win, avg_loss = diag.get("avg_win"), diag.get("avg_loss")
    typer.echo(
        f"    平均盈利 {'—' if avg_win is None else f'{float(avg_win):+.2%}'}   "
        f"平均亏损 {'—' if avg_loss is None else f'{float(avg_loss):.2%}'}"
    )
    typer.echo(
        f"    已实现盈亏 {float(diag.get('realized_amount') or 0):+,.2f} 元"
        f"（毛盈亏 {float(diag.get('gross_realized') or 0):+,.2f} 元 − 费用 {float(diag.get('fees_paid') or 0):,.2f} 元）"
    )
    fee_drag = diag.get("fee_drag")
    typer.echo(
        f"    换手 {float(diag.get('turnover') or 0):,.2f} 元   "
        f"费用占比 {'—' if fee_drag is None else f'{float(fee_drag):.2%}'}"
    )
    if diag.get("sample_warning"):
        typer.secho(f"    ⚠ {diag['sample_warning']}", fg=typer.colors.YELLOW)

    rejects = diag.get("rejects") or {}
    if rejects.get("total"):
        typer.secho(f"\n  拒单 {rejects['total']} 次（执行不了，不是没执行）", fg=typer.colors.CYAN)
        for key, count in sorted((rejects.get("by_class") or {}).items(), key=lambda pair: -pair[1]):
            typer.echo(f"    {count:>3}  {(rejects.get('labels') or {}).get(key, key)}")

    positions = (diag.get("open_positions") or {}).get("positions") or []
    if positions:
        typer.secho(f"\n  持仓中浮盈（{len(positions)} 个标的，不与已平仓混算）", fg=typer.colors.CYAN)
        for pos in positions:
            pct = pos.get("unrealized_pct")
            latest = pos.get("price")
            latest_text = "—" if latest is None else f"{float(latest):.4f}"
            pct_text = "—（拿不到最新价）" if pct is None else f"{float(pct):+.2%}"
            typer.echo(
                f"    {pos.get('code')} {pos.get('name')}   "
                f"成本 {float(pos.get('cost_price') or 0):.4f}   "
                f"最新 {latest_text}   浮盈 {pct_text}"
            )

    weaknesses = diag.get("weaknesses") or []
    if weaknesses:
        kinds = diag.get("weakness_kinds") or {}
        typer.secho(f"\n  策略短板（{len(weaknesses)} 条，按显式规则判定）", fg=typer.colors.YELLOW, bold=True)
        for item in weaknesses:
            typer.secho(
                f"    【{kinds.get(item.get('kind'), item.get('kind'))}】{item.get('label')}",
                fg=typer.colors.YELLOW,
            )
            typer.echo(f"      {item.get('detail')}")

    orders = report.get("orders") or []
    if orders:
        typer.echo("")
        _print_table(
            [
                {
                    "推荐日": o.get("plan_date"),
                    "代码": o.get("code"),
                    "名称": (o.get("name") or "")[:12],
                    "状态": (labels.get("status") or {}).get(o.get("status"), o.get("status")),
                    "结局": (labels.get("outcome") or {}).get(o.get("outcome"), o.get("outcome") or "—"),
                    "触发价": o.get("entry_trigger"),
                    "成交日": o.get("fill_date") or "—",
                    "成交价": o.get("fill_price") if o.get("fill_price") is not None else "—",
                    "已实现": "—" if o.get("realized_pct") is None else f"{float(o['realized_pct']):+.2%}",
                    "拒单": o.get("reject_count") or 0,
                }
                for o in orders
            ],
            title=f"  单据台账（{len(orders)} 条，参数在推荐当日冻结）",
        )
        if notes:
            typer.secho("\n  逐单说明", fg=typer.colors.CYAN)
            for order in orders:
                typer.echo(f"    {order.get('code')} {order.get('name')}")
                typer.echo(f"      {order.get('notes') or '（无）'}")
                if order.get("last_reject_reason"):
                    typer.echo(
                        f"      最近拒单（{order.get('reject_class_label') or '未分类'}）："
                        f"{order['last_reject_reason']}"
                    )

    typer.secho("\n  口径说明", fg=typer.colors.CYAN)
    for note in diag.get("notes") or []:
        typer.echo(f"    - {note}")
    typer.echo(
        "\n  注意：以上为本地模拟撮合，不向券商下单。结构性短板是小样本也成立的机制问题；"
        "统计结论需已平仓 >= 30 条才输出。历史模拟不代表未来收益。"
    )


# ---------------------------------------------------------------------------
# 消息面
# ---------------------------------------------------------------------------
news_app = typer.Typer(help="消息面：每日新闻抓取、存档与查看", no_args_is_help=True)
app.add_typer(news_app, name="news")


@news_app.command("fetch")
def news_fetch(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    day: Annotated[str | None, typer.Option("--date", "-d", help="归属日期，默认今天")] = None,
    max_items: Annotated[int | None, typer.Option("--max", "-n", help="保留条数上限")] = None,
) -> None:
    """抓取当日新闻并入库（多源自动降级；重复运行不产生重复数据）。"""
    from app.data.news import fetch_and_save

    settings = _settings(config)
    _ensure_schema(settings)
    report = fetch_and_save(settings, trade_date=_parse_date(day), max_items=max_items)

    typer.secho(f"\n消息面抓取（{report.trade_date}）", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  抓到 {report.fetched} 条，保留 {len(report.top)} 条")
    if report.written:
        typer.echo(f"  新增 {report.written} 条（按写前/写后行数求差，只算真新增）")
    else:
        typer.secho(
            "  本次新增 0 条：这些新闻已在库且内容一致（幂等设计——重复抓取不会产生重复数据，不是失败）",
            fg=typer.colors.YELLOW,
        )
    typer.echo(f"  成功源：{', '.join(report.sources_ok) or '无'}")
    if report.sources_failed:
        for key, why in report.sources_failed.items():
            typer.secho(f"  失败源 {key}：{why[:70]}", fg=typer.colors.YELLOW)

    if report.top:
        typer.secho("\n  重要消息（关键词规则打分，非语义理解）", fg=typer.colors.CYAN)
        for item in report.top[:12]:
            typer.echo(f"    [{item.importance:>3d}] [{item.category}] {item.title[:66]}")


@news_app.command("backfill")
def news_backfill(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    days: Annotated[int, typer.Option("--days", "-d", help="回溯多少天")] = 400,
    source: Annotated[str, typer.Option("--source", help="归档源：cjzc（东财财经早餐）")] = "cjzc",
) -> None:
    """回溯历史新闻并按**发布日期**入库（只有归档源支持）。"""
    from app.data.news import ARCHIVE_SOURCES, backfill_archive

    settings = _settings(config)
    _ensure_schema(settings)
    if source not in ARCHIVE_SOURCES:
        typer.secho(f"不支持的归档源 {source!r}。可用：", fg=typer.colors.YELLOW)
        for key, note in ARCHIVE_SOURCES.items():
            typer.echo(f"  {key}：{note}")
        raise typer.Exit(code=2)

    result = backfill_archive(settings, days=days, source=source)
    typer.secho(f"\n历史新闻回溯（{source}，最近 {days} 天）", fg=typer.colors.CYAN, bold=True)
    typer.echo(
        f"  抓到 {result['fetched']} 条，覆盖 {result['dates']} 天"
        f"（{result.get('first')} ~ {result.get('last')}）"
    )
    typer.echo(f"  新增 {result['written']} 条（幂等：重复运行不会重复入库）")
    if result["dates"]:
        typer.echo("\n  下一步：python -m app.cli llm news-extract --days 400   # 抽取需要花钱，先看条数")


@news_app.command("show")
def news_show(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    day: Annotated[str | None, typer.Option("--date", "-d")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
    min_importance: Annotated[int, typer.Option("--min", help="最低重要度")] = 0,
) -> None:
    """查看已存档的新闻。"""
    from app.data.news import load_news

    settings = _settings(config)
    items = load_news(settings, day=_parse_date(day), min_importance=min_importance, limit=limit)
    if not items:
        typer.secho("本地没有存档。先运行： python -m app.cli news fetch", fg=typer.colors.YELLOW)
        return
    typer.secho(f"\n消息面（{len(items)} 条，按重要度排序）", fg=typer.colors.CYAN, bold=True)
    for item in items:
        typer.echo(
            f"  [{item['importance']:>3d}] {item['news_date']} [{item['category']}] "
            f"[{item['source']}] {item['title'][:70]}"
        )


# ---------------------------------------------------------------------------
# 大模型（证据层，默认关闭）
# ---------------------------------------------------------------------------

llm_app = typer.Typer(
    help="大模型证据层：自检 / 事件抽取 / 评估 / 调用统计（默认关闭，见 docs/LLM_PRD.md）",
    no_args_is_help=True,
)
app.add_typer(llm_app, name="llm")


def _llm_db_counts(settings: AppSettings) -> tuple[str, int, float]:
    """读审计表概要（不抛错：数据库没建好时 doctor 也要能跑完）。"""
    from sqlalchemy import text as sql_text

    from app.db import fetch_one, get_engine

    try:
        row = fetch_one(
            sql_text(
                "SELECT COUNT(*) AS n, COALESCE(SUM(cost_cny), 0) AS c,"
                " COUNT(*) FILTER (WHERE fallback) AS f FROM llm_call"
            ),
            engine=get_engine(settings),
        )
    except Exception as exc:  # noqa: BLE001 - 诊断命令不得因为库不可用而崩溃
        return f"不可用（{type(exc).__name__}），先运行 init-db", 0, 0.0

    if not row:
        return "0 条记录", 0, 0.0
    total = int(row["n"] or 0)
    fallback = int(row["f"] or 0)
    rate = (fallback / total * 100.0) if total else 0.0
    return f"{total} 条（降级 {fallback} 条，{rate:.1f}%）", total, float(row["c"] or 0.0)


@llm_app.command("doctor")
def llm_doctor(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    ping: Annotated[
        bool,
        typer.Option("--ping", help="发起一次真实探针调用（会联网、会产生费用）"),
    ] = False,
) -> None:
    """大模型层自检：配置、密钥、预算、缓存、审计与已注册任务（默认不联网）。"""
    from app.llm import LLMGateway, describe_prompts, mask_secret

    settings = _settings(config, require=False)
    cfg = settings.llm

    typer.secho("\n=== 大模型（证据层）===", fg=typer.colors.CYAN, bold=True)
    if cfg.enabled:
        typer.secho("  状态：已启用", fg=typer.colors.GREEN, bold=True)
    else:
        typer.secho("  状态：未启用（默认）", fg=typer.colors.YELLOW, bold=True)
        typer.echo("       打开方式：config.yaml 里 llm.enabled: true，")
        typer.echo("       并把密钥放进 .env：AFC_LLM__API_KEY=sk-xxx（不要写进 YAML）")

    typer.echo(f"  provider：{cfg.provider}")
    typer.echo(f"  base_url：{cfg.base_url}")
    typer.echo(f"  model：{cfg.model}    temperature：{cfg.temperature}    max_tokens：{cfg.max_tokens}")
    typer.echo(
        f"  超时：{cfg.timeout_seconds}s    重试：{cfg.max_retries} 次    JSON 模式：{cfg.use_json_mode}"
    )
    if cfg.extra_body:
        typer.echo(f"  extra_body：{cfg.extra_body}")
    key_state = mask_secret(cfg.api_key_value) if cfg.has_api_key else "未配置（AFC_LLM__API_KEY）"
    key_color = typer.colors.GREEN if cfg.has_api_key else typer.colors.YELLOW
    typer.secho(f"  密钥：{key_state}", fg=key_color)
    typer.echo(
        f"  预算：{'不限' if cfg.daily_cost_cap_cny <= 0 else f'{cfg.daily_cost_cap_cny:.2f} 元/日'}"
        f"    单价：{cfg.price_in_per_1k_cny}/千输入、{cfg.price_out_per_1k_cny}/千输出（估算）"
    )
    typer.echo(f"  缓存：{'开' if cfg.cache_enabled else '关'}    回放模式：{'开' if cfg.replay else '关'}")
    from app.llm.peak import describe as describe_peak

    window_policy = "只在谷时调用" if cfg.off_peak_only else "不限时段"
    typer.echo(f"  时段：{describe_peak(settings)}    {window_policy}")
    typer.echo(
        "  定时抽取：" + ("开" if cfg.auto_extract else "关（因子未通过否决线，定时任务不再自动花钱）")
    )

    summary, _total, spent = _llm_db_counts(settings)
    typer.echo(f"  审计：{summary}    累计估算成本：{spent:.4f} 元")

    typer.secho("\n  已注册任务：", fg=typer.colors.CYAN)
    for item in describe_prompts():
        flags = []
        if item["expects_json"]:
            flags.append("JSON")
        if not item["cacheable"]:
            flags.append("不缓存")
        typer.echo(
            f"    {item['name']}@{item['version']}  {item['description']}"
            + (f"  [{'/'.join(flags)}]" if flags else "")
        )

    # 常见配置错误的就地提示（只提示，不修改任何配置）
    problems: list[str] = []
    if cfg.enabled and not cfg.has_api_key:
        problems.append("已启用但没有密钥：把 AFC_LLM__API_KEY 放进 .env")
    if cfg.enabled and cfg.provider == "none":
        problems.append("provider=none：所有任务都会直接降级，启用也没有意义")
    if cfg.replay and not cfg.cache_enabled:
        problems.append("replay=true 但 cache_enabled=false：回放必然缺缓存而报错")
    if problems:
        typer.secho("\n  需要注意：", fg=typer.colors.YELLOW, bold=True)
        for item in problems:
            typer.secho(f"    - {item}", fg=typer.colors.YELLOW)

    if not ping:
        typer.echo("\n  提示：加 --ping 可发起一次真实调用，验证端点与密钥（会产生少量费用）。")
        return

    if not cfg.enabled:
        typer.secho(
            "\n  未启用：跳过探针（关闭状态下不会偷偷发请求）。先改 llm.enabled: true 再说。",
            fg=typer.colors.YELLOW,
        )
        return

    typer.secho("\n=== 探针（真实调用）===", fg=typer.colors.CYAN, bold=True)
    gateway = LLMGateway(settings)
    result = gateway.complete("ping", {"nonce": datetime.now().strftime("%Y%m%d%H%M%S")})
    if result.ok:
        typer.secho(
            f"  成功：{result.text[:40]}    延迟 {result.latency_ms}ms"
            f"    tokens {result.tokens_in}/{result.tokens_out}    成本 {result.cost_cny:.6f} 元",
            fg=typer.colors.GREEN,
        )
    else:
        typer.secho(f"  失败/降级：{result.error}", fg=typer.colors.RED)


@llm_app.command("ping")
def llm_ping(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """发起一次真实探针调用，验证 base_url / 密钥 / 超时是否可用（会产生少量费用）。"""
    from app.llm import LLMGateway

    settings = _settings(config, require=False)
    if not settings.llm.enabled:
        typer.secho(
            "大模型未启用（llm.enabled: false）。这是默认状态——打开它需要改配置并提供密钥。",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)

    result = LLMGateway(settings).complete("ping", {"nonce": datetime.now().strftime("%Y%m%d%H%M%S")})
    if result.ok:
        typer.secho(f"OK  {result.model}", fg=typer.colors.GREEN, bold=True)
        typer.echo(
            f"  延迟 {result.latency_ms}ms    tokens {result.tokens_in}/{result.tokens_out}"
            f"    成本 {result.cost_cny:.6f} 元    回复：{result.text[:40]}"
        )
    else:
        typer.secho(f"失败/降级：{result.error}", fg=typer.colors.RED)
        raise typer.Exit(code=1)


@llm_app.command("stats")
def llm_stats(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    days: Annotated[int, typer.Option("--days", "-d", help="统计最近多少天")] = 7,
) -> None:
    """按任务统计调用数、缓存命中率、降级率与估算成本（读 llm_call 审计表）。"""
    from app.llm.store import DbLLMStore

    settings = _settings(config)
    store = DbLLMStore(settings=settings)
    try:
        rows = store.summary(days=days)
    except Exception as exc:  # noqa: BLE001
        typer.secho(
            f"\n读取审计失败（数据库尚未初始化？先运行 init-db）：{type(exc).__name__}: {exc}\n",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=3) from exc

    if not rows:
        typer.secho(
            f"\n最近 {days} 天没有大模型调用记录。\n"
            f"  如果 llm.enabled 是 false，这是正常的（默认关闭，不产生任何调用）。\n",
            fg=typer.colors.YELLOW,
        )
        return

    table = []
    for row in rows:
        calls = row["calls"] or 0
        table.append(
            {
                "任务": row["task"],
                "调用": calls,
                "缓存命中": f"{row['cache_hits']}({(row['cache_hits'] / calls * 100 if calls else 0):.0f}%)",
                "降级": f"{row['fallbacks']}({(row['fallbacks'] / calls * 100 if calls else 0):.0f}%)",
                "成本(元)": f"{row['cost_cny']:.4f}",
                "最近": str(row["last_called_at"] or "")[:19],
            }
        )
    typer.secho(f"\n最近 {days} 天大模型调用（按任务）", fg=typer.colors.CYAN, bold=True)
    _print_table(table)
    total_cost = sum(r["cost_cny"] for r in rows)
    total_calls = sum(r["calls"] for r in rows)
    typer.echo(f"\n合计：{total_calls} 次调用，估算成本 {total_cost:.4f} 元")



# ---------------------------------------------------------------------------
# 新闻事件抽取与评估（L1）
# ---------------------------------------------------------------------------


def _print_extract_summary(reports: list, prompt_label: str, span_text: str) -> None:
    from app.data.news_event import aggregate_reports

    total = aggregate_reports(reports)
    typer.secho(f"\n新闻事件抽取 {span_text}（提示词 {prompt_label}）", fg=typer.colors.CYAN, bold=True)
    for report in reports:
        if not report.candidates:
            continue
        typer.echo(
            f"  {report.trade_date}  候选 {report.candidates:>3}  采纳 {report.accepted:>3}"
            f"  丢弃 {report.rejected:>2}  降级 {report.fallback:>2}"
            f"  入库 {report.written:>3}  映射到代码 {report.codes_mapped:>2}"
        )
    if not total["candidates"]:
        typer.secho(
            "  没有待抽取的新闻：要么已经抽过（幂等），要么当天还没抓新闻"
            "（先运行 python -m app.cli news fetch）。",
            fg=typer.colors.YELLOW,
        )
        return

    typer.echo(
        f"\n  合计：候选 {total['candidates']}，采纳 {total['accepted']}，"
        f"丢弃 {total['rejected']}，降级 {total['fallback']}，入库 {total['written']}"
    )
    reasons: dict[str, int] = {}
    for report in reports:
        for key, count in report.reject_reasons.items():
            reasons[key] = reasons.get(key, 0) + count
    if reasons:
        typer.secho("  丢弃原因（引用对不上原文的不会入库）：", fg=typer.colors.YELLOW)
        for key, count in sorted(reasons.items(), key=lambda item: -item[1]):
            typer.echo(f"    {count:>3}  {key}")
    fallbacks: dict[str, int] = {}
    for report in reports:
        for key, count in report.fallback_reasons.items():
            fallbacks[key] = fallbacks.get(key, 0) + count
    if fallbacks:
        typer.secho("  降级原因（模型没给出可用结果）：", fg=typer.colors.YELLOW)
        for key, count in sorted(fallbacks.items(), key=lambda item: -item[1]):
            typer.echo(f"    {count:>3}  {key}")


def _require_off_peak(settings: AppSettings, *, force: bool, action: str) -> None:
    """高峰时段拦下**花钱多**的命令（缓存命中不算）。"""
    if force or not settings.llm.off_peak_only:
        return
    from app.llm.peak import current_window_end, is_peak

    if not is_peak(settings):
        return
    end = current_window_end(settings)
    hint = f"，{end.strftime('%H:%M')} 之后再来" if end else ""
    typer.secho(
        f"\n现在是高峰时段：{action} 会按两倍价格计费{hint}。\n"
        "  config.yaml 里 llm.off_peak_only: true 时只在谷时调用；"
        "确认现在就跑请加 --force。",
        fg=typer.colors.YELLOW,
    )
    raise typer.Exit(code=2)


@llm_app.command("news-extract")
def llm_news_extract(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    days: Annotated[int, typer.Option("--days", "-d", help="回溯天数（含今天）")] = 7,
    day: Annotated[str | None, typer.Option("--date", help="只处理某一天（YYYY-MM-DD）")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="每天最多处理多少条（成本保护）")] = 40,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="只算不写库")] = False,
    force: Annotated[bool, typer.Option("--force", help="高峰时段也执行（价格翻倍）")] = False,
) -> None:
    """把新闻抽成结构化事件（幂等：已抽过的不会重复调用模型）。"""
    from app.data.news_event import NEWS_EVENT_PROMPT, extract_day, extract_range

    settings = _settings(config)
    if not settings.llm.enabled:
        typer.secho(
            "大模型未启用（llm.enabled: false），事件抽取不会发生。",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)

    _ensure_schema(settings)
    _require_off_peak(settings, force=force, action="事件抽取")
    prompt_label = f"{NEWS_EVENT_PROMPT.name}@{NEWS_EVENT_PROMPT.version}"
    single = _parse_date(day)
    if single is not None:
        reports = [extract_day(settings, day=single, limit=limit, dry_run=dry_run)]
        span_text = single.isoformat()
    else:
        end = date.today()
        start = end - timedelta(days=max(0, days - 1))
        reports = extract_range(settings, start=start, end=end, limit=limit, dry_run=dry_run)
        span_text = f"{start} ~ {end}"

    _print_extract_summary(reports, prompt_label, span_text)
    if dry_run:
        typer.secho("\n  --dry-run：以上结果没有写入数据库。", fg=typer.colors.YELLOW)
        return

    # 抽完就地物化因子：聚合是确定性的、不花钱，没有这一步消息面页会停在
    # "新闻已入库、因子还没有"，用户付了钱却看不到任何东西。
    from app.analysis.news_factor import build_factors

    days = [report.trade_date for report in reports if report.accepted]
    if not days:
        typer.echo("\n  没有新事件入库，因子无需重算。")
        return
    factor = build_factors(
        settings,
        start=min(days),
        end=max(days),
        prompt_version=NEWS_EVENT_PROMPT.version,
    )
    typer.echo(
        f"\n  因子已物化：{factor.days} 天（参与事件 {factor.events} 条，"
        f"剔除 {factor.skipped_days} 天：当天事件不足 2 条不成因子）"
    )
    typer.echo("  下一步：python -m app.cli llm eval --record   # 过不了否决线，D 账户不会启动")


@llm_app.command("eval")
def llm_eval(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    start: Annotated[
        str | None, typer.Option("--from", help="评估区间起点（默认：有事件的最早一天）")
    ] = None,
    end: Annotated[str | None, typer.Option("--to", help="评估区间终点（默认：今天）")] = None,
    horizon: Annotated[int, typer.Option("--horizon", help="前视天数（1/5/20/60）")] = 5,
    prompt_version: Annotated[str | None, typer.Option("--version", help="只用某个提示词版本的事件")] = None,
    record: Annotated[
        bool,
        typer.Option("--record", help="把本次结论登记进 research_trial（登记过的结论才算数）"),
    ] = False,
) -> None:
    """评估事件因子：时序 IC、近似显著性，并按 PRD 事先写死的否决线判定。"""
    from app.analysis.event_eval import evaluate_event_factor, record_trial
    from app.data.news_event import NEWS_EVENT_PROMPT

    settings = _settings(config)
    _ensure_schema(settings)
    version = prompt_version or NEWS_EVENT_PROMPT.version
    evaluation = evaluate_event_factor(
        settings,
        start=_parse_date(start),
        end=_parse_date(end),
        horizon=horizon,
        prompt_version=version,
    )
    result = evaluation.to_dict()

    color = {
        "pass": typer.colors.GREEN,
        "fail": typer.colors.RED,
        "inconclusive": typer.colors.YELLOW,
    }.get(evaluation.verdict, typer.colors.WHITE)
    typer.secho(f"\n事件因子评估（news_event@{version}，前视 {horizon} 天）", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  样本天数：{evaluation.n_days}（事件 {evaluation.n_events} 条）")
    ic_text = "算不出" if evaluation.ic is None else f"{evaluation.ic:.4f}"
    typer.echo(f"  IC（时序）：{ic_text}    t={evaluation.t}    p（近似）={evaluation.p}")
    if evaluation.hit_rate is not None:
        typer.echo(
            f"  方向命中率：{evaluation.hit_rate:.1%}"
            f"（有方向 {evaluation.hit_days} 天，中性 {evaluation.neutral_days} 天不计入）"
        )
    typer.secho(f"  判定：{evaluation.verdict}", fg=color, bold=True)
    for reason in evaluation.reasons:
        typer.echo(f"    - {reason}")

    if evaluation.n_days < 30:
        typer.secho(
            "\n  ⚠️ 样本不足 30 天：这个数字只能用来发现明显错误，不能当结论。",
            fg=typer.colors.YELLOW,
        )
    if record:
        trial_id = record_trial(
            settings,
            hypothesis=f"事件因子（news_event@{version}）对 T+{horizon} 基准收益有正向 IC（≥ 0.03）",
            subject="news_event",
            config={"prompt_version": version, "horizon": horizon, "from": start, "to": end},
            result=result,
            verdict=evaluation.verdict,
        )
        typer.secho(f"\n  已登记试验 #{trial_id}（verdict={evaluation.verdict}）", fg=typer.colors.GREEN)
    elif evaluation.verdict != "inconclusive":
        typer.secho(
            "\n  提示：结论只有在登记后才算数（加 --record）。"
            "否则下次你会忘记这次试过什么——这正是多重检验失控的起点。",
            fg=typer.colors.YELLOW,
        )


@llm_app.command("narrate")
def llm_narrate(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    day: Annotated[str | None, typer.Option("--date", help="归属交易日（默认最近一份日报）")] = None,
    save: Annotated[bool, typer.Option("--save", help="写回日报（默认只打印）")] = False,
    force: Annotated[bool, typer.Option("--force", help="已有叙述时仍重算（默认复用，不重复花钱）")] = False,
) -> None:
    """把当天的结构化日报写成中文（数字守卫不通过就**整段作废**）。

    加 `--save` 才写回日报；不加则只在终端打印——
    「看完就算了」和「进日报存档」是两件事，不该由同一个默认行为决定。
    """
    from app.llm.narrative import latest_report_day, narrate, narrate_and_save

    settings = _settings(config)
    _ensure_schema(settings)
    target = _parse_date(day) or latest_report_day(settings)
    if target is None:
        typer.secho("还没有结构化日报。先运行：python -m app.cli report", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)

    if not save:
        result = narrate(settings, target)
        typer.secho(f"\n当日说明（{target}）", fg=typer.colors.CYAN, bold=True)
        if result.ok:
            typer.echo(result.text)
            typer.secho("\n  ✓ 数字守卫通过：输出里没有输入之外的数字", fg=typer.colors.GREEN)
            typer.echo("  这只是一次预览：加 --save 才会写进日报。")
            return

        typer.secho(f"  未生成：{result.reason}", fg=typer.colors.RED)
        if result.violations:
            typer.secho(f"  违规数字：{', '.join(result.violations[:10])}", fg=typer.colors.YELLOW)
            typer.echo("\n  这段文字不会被采用（数字对不上，宁可不要）。")
        else:
            typer.echo("\n  模型不可用或未启用；日报本身不受影响（模板文本照常生成）。")
        raise typer.Exit(code=1)

    outcome = narrate_and_save(settings, target, force=force)
    status = str(outcome.get("status") or "")
    record = outcome.get("record") or {}
    typer.secho(f"\n当日说明（{target}）→ {status}", fg=typer.colors.CYAN, bold=True)
    if status == "saved":
        typer.echo(record.get("text") or "")
        typer.secho(
            "\n  ✓ 已写进日报正文「今日要点」，并在 daily_reports 留了记录（模型 / 提示词版本 / 事实指纹）。",
            fg=typer.colors.GREEN,
        )
        return
    if status == "unchanged":
        typer.echo(record.get("text") or "")
        typer.secho(
            "\n  复用已有叙述：事实指纹一致，没有重复调用模型。（数据变了会自动重算；要强制重算加 --force）",
            fg=typer.colors.GREEN,
        )
        return
    if status == "kept_previous":
        typer.echo(record.get("text") or "")
        typer.secho(
            f"\n  这次没生成（{record.get('last_error') or '未知原因'}），保留了上一次通过的叙述。",
            fg=typer.colors.YELLOW,
        )
        return

    if status == "no_report":
        typer.secho("  这天没有结构化日报，先运行：python -m app.cli report", fg=typer.colors.YELLOW)
    else:
        typer.secho(
            f"  未写入：{record.get('reason') or outcome.get('reason') or status}", fg=typer.colors.RED
        )
        violations = record.get("violations") or []
        if violations:
            typer.secho(f"  违规数字：{', '.join(map(str, violations[:10]))}", fg=typer.colors.YELLOW)
            typer.echo("  这段文字不会进日报（数字对不上，宁可不要）。")
        else:
            typer.echo("  模型不可用或未启用；日报本身不受影响。")
    raise typer.Exit(code=1)


llm_factor_app = typer.Typer(help="事件因子：物化 / 查看过线状态（L4 前置）", no_args_is_help=True)
llm_app.add_typer(llm_factor_app, name="factor")


@llm_factor_app.command("build")
def llm_factor_build(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    start: Annotated[str | None, typer.Option("--from")] = None,
    end: Annotated[str | None, typer.Option("--to")] = None,
    version: Annotated[
        str | None, typer.Option("--version", help="事件提示词版本（默认当前版本 NEWS_EVENT_PROMPT.version）")
    ] = None,
) -> None:
    """把事件聚合成每日因子并入库（确定性聚合，不是模型直接给数）。"""
    from app.analysis.news_factor import build_factors

    settings = _settings(config)
    _ensure_schema(settings)
    report = build_factors(
        settings,
        start=_parse_date(start),
        end=_parse_date(end),
        prompt_version=version,
    )
    typer.secho("\n事件因子物化", fg=typer.colors.CYAN, bold=True)
    for key, value in report.summary().items():
        typer.echo(f"  {key}：{value}")
    if report.days == 0:
        typer.secho(
            "  没有物化出任何一天：先运行 python -m app.cli llm news-extract 抽取事件。",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)
    typer.echo("\n  下一步：python -m app.cli llm eval --record   # 过不了否决线，D 账户不会启动")


@llm_factor_app.command("show")
def llm_factor_show(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="显示最近多少天")] = 10,
) -> None:
    """查看因子序列与"是否通过否决线"（D 账户的启用前提）。"""
    from sqlalchemy import text

    from app.analysis.news_factor import FACTOR_MARKET_DIR, gate_status, latest_source_version, sample_days
    from app.db import read_df

    settings = _settings(config)
    _ensure_schema(settings)
    version = latest_source_version(settings)
    gate = gate_status(settings)

    typer.secho("\n事件因子状态", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  来源版本：{version or '（还没有物化过）'}")
    # 与页面 KPI、闸门同一个数（只算当前版本且当天 ≥2 条事件的天）
    typer.echo(f"  有事件的天数：{sample_days(settings)} 天（阈值 30 天，未满则结论不可用）")
    counts = gate.get("counts") or {}
    typer.echo(f"  试验记录：{counts or '（无）'}")
    color = typer.colors.GREEN if gate["approved"] else typer.colors.YELLOW
    typer.secho(f"  过线：{'是' if gate['approved'] else '否'} —— {gate['reason']}", fg=color, bold=True)

    if not version:
        typer.echo("\n  先运行：python -m app.cli llm factor build")
        return

    frame = read_df(
        text(
            """
            SELECT trade_date, value, n_events FROM news_factor
            WHERE factor = :factor AND source_version = :version
            ORDER BY trade_date DESC LIMIT :limit
            """
        ),
        {"factor": FACTOR_MARKET_DIR, "version": version, "limit": max(1, int(limit))},
    )
    if frame.empty:
        typer.echo("  该版本还没有因子数据。")
        return
    typer.secho(f"\n  最近 {len(frame)} 天（因子 -1 ~ 1）", fg=typer.colors.CYAN)
    for row in frame.to_dict("records"):
        value = float(row["value"])
        bar = "█" * max(1, int(abs(value) * 10))
        sign = "正" if value > 0 else ("负" if value < 0 else "中")
        typer.echo(f"    {row['trade_date']}  {value:+.3f}  {bar:<10} {sign}  事件 {row['n_events']} 条")


llm_labels_app = typer.Typer(help="人工标注：导出模板 / 计算命中率", no_args_is_help=True)
llm_app.add_typer(llm_labels_app, name="labels")


@llm_labels_app.command("init")
def llm_labels_init(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    days: Annotated[int, typer.Option("--days", "-d", help="从最近多少天的新闻里取样")] = 60,
    n: Annotated[int, typer.Option("--n", help="取多少条（PRD 目标是 200）")] = 200,
    out: Annotated[str | None, typer.Option("--out", help="输出 CSV 路径")] = None,
    start: Annotated[str | None, typer.Option("--from")] = None,
    end: Annotated[str | None, typer.Option("--to")] = None,
) -> None:
    """导出待人工标注的 CSV（标注列留空，按重要度取样）。"""
    from app.analysis.event_eval import LABEL_FIELDS, write_label_template

    settings = _settings(config)
    _ensure_schema(settings)
    start_day = _parse_date(start) or (date.today() - timedelta(days=max(1, days)))
    end_day = _parse_date(end) or date.today()
    path = Path(out) if out else Path("data") / "news_event_labels.csv"
    count = write_label_template(settings, start=start_day, end=end_day, limit=n, path=path)

    typer.secho(f"\n已导出 {count} 条待标注新闻 -> {path}", fg=typer.colors.GREEN, bold=True)
    typer.echo(f"  需要人工填写的列：{', '.join(LABEL_FIELDS[4:])}")
    typer.echo("  填完后运行：python -m app.cli llm labels score --file " + str(path))
    typer.secho(
        "\n  注意：标注必须**独立**完成（不要先看模型输出再改标签），"
        "否则测出来的不是模型的准确率，而是你自己的锚定偏差。",
        fg=typer.colors.YELLOW,
    )
    if count < 200:
        typer.secho(
            f"  当前只取到 {count} 条（PRD 要求 200 条），可加大 --days 或 --n。", fg=typer.colors.YELLOW
        )


@llm_labels_app.command("score")
def llm_labels_score(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    file: Annotated[Path, typer.Option("--file", "-f", help="已标注的 CSV")] = Path(
        "data/news_event_labels.csv"
    ),
    limit: Annotated[int, typer.Option("--limit", "-n", help="最多评估多少条（成本保护，0=全部）")] = 0,
    force: Annotated[bool, typer.Option("--force", help="高峰时段也执行（价格翻倍）")] = False,
) -> None:
    """对标注集跑一遍模型，算命中率（需要启用大模型；不写库）。"""
    from app.analysis.event_eval import read_labels, score_labels

    settings = _settings(config)
    if not settings.llm.enabled:
        typer.secho("大模型未启用（llm.enabled: false），无法评分。", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)
    _require_off_peak(settings, force=force, action="标注集评分")
    if not file.is_file():
        typer.secho(f"标注文件不存在：{file}（先运行 llm labels init）", fg=typer.colors.RED)
        raise typer.Exit(code=2)

    rows = read_labels(file)
    if not rows:
        typer.secho(
            f"{file} 里没有填完整标注的行"
            f"（需要 {', '.join(['event_type', 'direction', 'magnitude', 'certainty', 'horizon_days'])}），先填写再评分。",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=2)

    metrics = score_labels(settings, rows, limit=limit or None)
    color = {
        "pass": typer.colors.GREEN,
        "fail": typer.colors.RED,
        "inconclusive": typer.colors.YELLOW,
    }.get(metrics["verdict"], typer.colors.WHITE)

    typer.secho(f"\n事件抽取命中率（{metrics['n']} 条可比样本）", fg=typer.colors.CYAN, bold=True)
    typer.echo(
        f"  事件命中率（类型 ∧ 方向）：{metrics['precision']}"
        f"    类型 {metrics['type_accuracy']}    方向 {metrics['direction_accuracy']}"
    )
    typer.echo(
        f"  量级一致 {metrics['magnitude_agreement']}    确定性一致 {metrics['certainty_agreement']}"
        f"    引用合格率 {metrics['evidence_rate']}"
    )
    typer.echo(f"  降级 {metrics['fallbacks']} 条，结构不合法 {metrics['invalid']} 条")
    typer.secho(f"  判定：{metrics['verdict']}", fg=color, bold=True)
    for reason in metrics["reasons"]:
        typer.echo(f"    - {reason}")

    mismatches = [item for item in metrics["details"] if not (item["type"] and item["direction"])]
    if mismatches:
        typer.secho("\n  不一致样例（最多 10 条）：", fg=typer.colors.YELLOW)
        for item in mismatches[:10]:
            typer.echo(f"    [人工] {item['gold']}  [模型] {item['pred']}  {item['title']}")


# ---------------------------------------------------------------------------
# 研究试验登记（防多重检验被忽略）
# ---------------------------------------------------------------------------

research_app = typer.Typer(
    help="研究试验登记：每试一个新因子/新提示词都记一笔，否则多重检验会失控",
    no_args_is_help=True,
)
app.add_typer(research_app, name="research")


@research_app.command("add")
def research_add(
    hypothesis: Annotated[str, typer.Argument(help="假设：你打算验证什么")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    verdict: Annotated[str, typer.Option("--verdict", help="pending/pass/fail/inconclusive")] = "pending",
    notes: Annotated[str | None, typer.Option("--notes", help="备注")] = None,
) -> None:
    """手工登记一次试验（自动评估请用 llm eval --record）。"""
    from app.analysis.event_eval import record_trial

    settings = _settings(config)
    _ensure_schema(settings)
    trial_id = record_trial(
        settings,
        hypothesis=hypothesis,
        config={},
        result={},
        verdict=verdict,
        notes=notes or "",
    )
    typer.secho(f"已登记试验 #{trial_id}（verdict={verdict}）", fg=typer.colors.GREEN)


@research_app.command("list")
def research_list(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
) -> None:
    """查看已登记的试验（最新在前）。"""
    from sqlalchemy import text

    from app.db import read_df

    settings = _settings(config)
    _ensure_schema(settings)
    frame = read_df(
        text(
            """
            SELECT id, created_at, verdict, hypothesis
            FROM research_trial ORDER BY id DESC LIMIT :limit
            """
        ),
        {"limit": max(1, int(limit))},
    )
    if frame.empty:
        typer.secho(
            "还没有登记过试验。\n  这本身不是好事：说明你在用感觉调参，而不是用可追溯的实验。",
            fg=typer.colors.YELLOW,
        )
        return
    rows = [
        {
            "id": int(row["id"]),
            "时间": str(row["created_at"])[:19],
            "结论": row["verdict"],
            "假设": str(row["hypothesis"])[:60],
        }
        for row in frame.to_dict("records")
    ]
    typer.secho(f"\n已登记试验（最近 {len(rows)} 条）", fg=typer.colors.CYAN, bold=True)
    _print_table(rows)


# ---------------------------------------------------------------------------
# 策略信息
# ---------------------------------------------------------------------------

strategy_app = typer.Typer(help="策略清单与说明", no_args_is_help=True)
app.add_typer(strategy_app, name="strategy")


@strategy_app.command("list")
def strategy_list() -> None:
    """列出所有已注册的策略（含参数与来源说明）。"""
    from app.strategies import describe_strategies

    typer.secho("\n已注册策略", fg=typer.colors.CYAN, bold=True)
    for item in describe_strategies():
        typer.secho(f"\n● {item['label']}  (key: {item['name']})", fg=typer.colors.GREEN, bold=True)
        typer.echo(f"  {item['description']}")
        typer.echo(f"  参数（{len(item['params'])} 个）：{item['params']}")
        typer.echo(f"  来源与改造：{item['source_note']}")


@strategy_app.command("regime")
def strategy_regime(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    days: Annotated[int, typer.Option("--days", "-d", help="回看天数，展示最近的状态变化")] = 250,
) -> None:
    """展示基准指数最近的市场状态识别结果（只看不交易）。"""
    from app.analysis.prices import load_price_frame
    from app.strategies.regime import REGIME_LABELS, RegimeConfig, detect_series

    settings = _settings(config)
    frame = load_price_frame(settings, settings.simulation.benchmark, days=days + 300)
    if frame is None or frame.empty:
        typer.secho("取不到基准指数行情，请先 sync", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    closes = frame.set_index("trade_date")["close"].astype(float).tail(days)
    states = detect_series(closes, config=RegimeConfig())

    typer.secho(
        f"\n市场状态识别（基准 {settings.simulation.benchmark}，{len(states)} 个交易日）",
        fg=typer.colors.CYAN,
        bold=True,
    )
    counts: dict[str, int] = {}
    for state in states:
        counts[state.regime] = counts.get(state.regime, 0) + 1
    typer.echo(
        "  分布："
        + "  ".join(f"{REGIME_LABELS[k]} {v}天({v / len(states) * 100:.0f}%)" for k, v in counts.items())
    )

    typer.secho("\n  状态切换记录", fg=typer.colors.CYAN)
    previous = None
    for state in states:
        if state.regime != previous:
            typer.echo(
                f"    {state.trade_date}  -> {REGIME_LABELS[state.regime]:6s}  "
                f"偏离均线 {state.above_ma * 100:+6.2f}%  斜率 {state.ma_slope * 100:+5.2f}%  "
                f"波动分位 {state.vol_percentile * 100:3.0f}%  回撤 {state.drawdown * 100:6.2f}%"
            )
            previous = state.regime

    if states:
        last = states[-1]
        typer.secho(f"\n  当前状态：{REGIME_LABELS[last.regime]}", fg=typer.colors.GREEN, bold=True)
        for reason in last.reasons:
            typer.echo(f"    · {reason}")


# ---------------------------------------------------------------------------
# 自主选股 与 可执行方案
# ---------------------------------------------------------------------------

pick_app = typer.Typer(
    help="自主选股：全市场标的池、筛选候选、生成建仓/定投/止盈方案",
    no_args_is_help=True,
)
app.add_typer(pick_app, name="pick")


@pick_app.command("refresh")
def pick_refresh(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    stock_limit: Annotated[int, typer.Option("--stocks", help="纳入多少只指数成分股")] = 300,
    no_stocks: Annotated[bool, typer.Option("--no-stocks", help="不纳入股票")] = False,
) -> None:
    """刷新全市场标的池（股票 + ETF + 指数成分股 + 新闻事件）。

    这是自主选股的第一步：**先知道全市场有什么**。
    约 3 万个标的，一次请求拿下名录与排行，成本很低。
    """
    from app.data.universe import build_universe

    settings = _settings(config)
    _ensure_schema(settings)
    typer.secho("\n正在刷新全市场标的池……", fg=typer.colors.CYAN, bold=True)
    report = build_universe(settings, include_stocks=not no_stocks, stock_limit=stock_limit)

    typer.echo("\n抓取情况：")
    for key, count in report.fetched.items():
        typer.echo(f"  {key:16s} {count:>7,d} 条")
    typer.echo("\n按资产类型：")
    for key, count in sorted(report.by_asset.items(), key=lambda x: -x[1]):
        typer.echo(f"  {key:16s} {count:>7,d} 个")
    typer.echo("\n按大类：")
    for key, count in sorted(report.by_category.items(), key=lambda x: -x[1]):
        typer.echo(f"  {key:16s} {count:>7,d} 个")

    if report.rejected_returns:
        typer.secho(
            f"\n⚠ 数据质量闸门拦下 {report.rejected_returns} 条异常收益"
            f"（排行接口存在净值重置等脏数据，不拦会把第一名让给错误品种）",
            fg=typer.colors.YELLOW,
        )
        for example in report.rejected_examples[:3]:
            typer.echo(f"    {example}")
    for note in report.notes:
        typer.secho(f"  说明：{note}", fg=typer.colors.YELLOW)

    typer.secho("\n下一步： python -m app.cli pick screen", fg=typer.colors.GREEN)


@pick_app.command("screen")
def pick_screen(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    categories: Annotated[
        str, typer.Option("--categories", help="逗号分隔，如 权益指数,固收,商品,货币")
    ] = "权益指数,固收,商品,货币",
    no_nav: Annotated[bool, typer.Option("--no-nav", help="跳过 NAV 精算（快，但无风险指标）")] = False,
    top: Annotated[int, typer.Option("--top", help="每类展示前几名")] = 6,
) -> None:
    """自主筛选候选（漏斗：名录粗筛 → 排行细筛 → NAV 精算）。

    反追涨已内置：近 1 年涨幅超过阈值的品种会被**扣分**而不是加分，
    避免把历史涨幅最高的品种当建仓首选。
    """
    from app.analysis.screener import InstrumentScreener, ScreenSettings

    settings = _settings(config)
    _ensure_schema(settings)
    _ensure_universe_for_pick(settings)
    wanted = [c.strip() for c in categories.split(",") if c.strip()]

    typer.secho(f"\n自主筛选（类别：{'、'.join(wanted)}）", fg=typer.colors.CYAN, bold=True)
    report = InstrumentScreener(settings, ScreenSettings()).run(categories=wanted, with_nav=not no_nav)
    typer.echo(f"  通过粗筛 {report.scanned} 个，精算后保留 {report.priced} 个")

    for category, items in report.candidates.items():
        if not items:
            typer.secho(f"\n  【{category}】暂无可投标的", fg=typer.colors.YELLOW)
            continue
        typer.secho(f"\n  【{category}】{len(items)} 个候选", fg=typer.colors.GREEN, bold=True)
        for i, cand in enumerate(items[:top], 1):
            metrics = ""
            if cand.max_drawdown is not None:
                metrics = f" 回撤 {cand.max_drawdown:>7.1%} 夏普 {cand.sharpe or 0:>5.2f}"
            typer.echo(f"    {i}. {cand.code} {cand.name[:30]:32s} 得分 {cand.score:>6.1f}{metrics}")
            for reason in cand.reasons[:2]:
                typer.echo(f"         优点：{reason[:76]}")
            for risk in cand.risks[:2]:
                typer.secho(f"         ⚠ 风险：{risk[:76]}", fg=typer.colors.YELLOW)

    if report.rejected_reasons:
        typer.secho("\n  剔除原因统计：", fg=typer.colors.YELLOW)
        for reason, count in sorted(report.rejected_reasons.items(), key=lambda x: -x[1])[:6]:
            typer.echo(f"    {count:>4d} 个：{reason[:70]}")

    typer.secho("\n下一步： python -m app.cli pick plan", fg=typer.colors.GREEN)


@pick_app.command("plan")
def pick_plan(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    size: Annotated[float, typer.Option("--size", help="你的组合规模（元）")] = 200000.0,
    categories: Annotated[str, typer.Option("--categories")] = "权益指数,固收,商品,货币",
    no_nav: Annotated[bool, typer.Option("--no-nav")] = False,
    save: Annotated[bool, typer.Option("--save", help="把方案落库，便于跟踪执行")] = True,
) -> None:
    """生成可执行的建仓 / 定投 / 止盈方案。

    **仓位预算由市场温度决定，不由筛选器决定**——否则会全押当下最热的类别，
    那就是追涨。筛选器只在预算内挑品种。
    """
    from app.analysis.action_plan import (
        ActionPlanBuilder,
        ActionSettings,
        save_action_plan,
    )
    from app.analysis.screener import InstrumentScreener, ScreenSettings

    settings = _settings(config)
    _ensure_schema(settings)
    _ensure_universe_for_pick(settings)
    wanted = [c.strip() for c in categories.split(",") if c.strip()]

    # 019：按业务线分别生成，避免全市场精算把股票全部剔除。
    from app.web.plan_job import MODE_ASSET_TYPES

    saved_by_kind: dict[str, int] = {}
    plan = None
    for _mode, _types in MODE_ASSET_TYPES.items():
        report = InstrumentScreener(settings, ScreenSettings()).run(
            categories=wanted, with_nav=not no_nav,
            asset_types=_types, use_cache=False,
        )
        plan = ActionPlanBuilder(settings, ActionSettings(portfolio_size=size)).run(
            candidates=report.candidates, asset_types=_types
        )
        saved_by_kind[_mode] = save_action_plan(
            settings, plan,
            score_basis="screen_nav" if not no_nav else "screen_coarse",
        )
    typer.echo("  分业务线落库：" + "、".join(f"{k} {v} 条" for k, v in saved_by_kind.items()))

    typer.secho(f"\n可执行方案（{plan.plan_date}）", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  市场温度 {plan.market_score:.1f} -> 仓位建议「{plan.position_advice}」")
    typer.echo("  类别预算：" + "  ".join(f"{k} {v:.0%}" for k, v in plan.budget.items()))
    typer.echo(f"  （金额按组合规模 {size:,.0f} 元计算，请按实际资金等比缩放）")

    for label, action in (
        ("建仓（首笔）", "open"),
        ("定投计划", "dca"),
        ("止盈", "take_profit"),
        ("持有", "hold"),
        ("观察", "watch"),
    ):
        items = plan.by_action(action)
        if not items:
            continue
        typer.secho(f"\n  ── {label}（{len(items)} 条）", fg=typer.colors.GREEN, bold=True)
        for item in items:
            typer.echo(f"     {item.render()}")
            if item.reason:
                typer.echo(f"       理由：{item.reason[:110]}")
            if item.risk:
                typer.secho(f"       风险：{item.risk[:110]}", fg=typer.colors.YELLOW)

    typer.secho("\n  说明：", fg=typer.colors.CYAN)
    for note in plan.notes:
        typer.echo(f"    · {note}")
    typer.secho("\n  风险提示：", fg=typer.colors.YELLOW)
    for risk in plan.risks:
        typer.echo(f"    · {risk}")

    if save:
        written = save_action_plan(settings, plan)
        typer.secho(
            f"\n已落库 {written} 条方案（重复生成同一天不会产生重复记录）",
            fg=typer.colors.GREEN,
        )
        typer.echo("查看： python -m app.cli pick actions")


@pick_app.command("actions")
def pick_actions(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    days: Annotated[int, typer.Option("--days", "-d", help="看最近几天的方案")] = 7,
    action: Annotated[str | None, typer.Option("--action", "-a", help="只看某类动作")] = None,
) -> None:
    """查看已落库的可执行方案（便于逐条跟踪执行）。"""
    from sqlalchemy import text as _text

    from app.db import read_df
    from app.utils.numbers import finite as amount_of

    settings = _settings(config)
    _ensure_schema(settings)
    engine = _engine(settings)

    where = "WHERE plan_date >= current_date - :days"
    params: dict = {"days": days}
    if action:
        where += " AND action = :action"
        params["action"] = action
    frame = read_df(
        _text(
            f"""
            SELECT plan_date, action, code, name, amount, dca_amount, dca_times,
                   trigger_value, stop_loss, priority, left(coalesce(reason,''), 60) AS reason
            FROM action_plan {where}
            ORDER BY plan_date DESC, priority DESC, code
            """
        ),
        params,
        engine=engine,
    )
    if frame.empty:
        typer.secho("还没有落库的方案。运行： python -m app.cli pick plan", fg=typer.colors.YELLOW)
        return
    typer.secho(f"\n最近 {days} 天的方案（{len(frame)} 条）", fg=typer.colors.CYAN, bold=True)
    labels = {
        "open": "建仓",
        "dca": "定投",
        "take_profit": "止盈",
        "reduce": "减仓",
        "hold": "持有",
        "watch": "观察",
    }
    for row in frame.to_dict("records"):
        label = labels.get(str(row["action"]), str(row["action"]))
        # 注意：库里的 NULL 经 pandas 会变成 NaN，而 bool(nan) 为 True，
        # 所以不能用 `if row["amount"]` 判断有没有值，必须过 finite()。
        amount = f"{amount_of(row['amount']):,.0f} 元" if amount_of(row["amount"]) else ""
        dca_part = ""
        if amount_of(row["dca_amount"]):
            times = amount_of(row["dca_times"]) or 0
            dca_part = f"定投 {amount_of(row['dca_amount']):,.0f}×{times:.0f} 期"
        trigger = f"触发 +{amount_of(row['trigger_value']):.0%}" if amount_of(row["trigger_value"]) else ""
        stop = f"止损 {amount_of(row['stop_loss']):.0%}" if amount_of(row["stop_loss"]) else ""
        parts = " ｜ ".join(p for p in (amount, dca_part, trigger, stop) if p)
        typer.echo(f"  {row['plan_date']} 【{label}】{row['code']} {str(row['name'] or '')[:22]}")
        if parts:
            typer.echo(f"      {parts}")



@app.command("etf-returns")
def etf_returns_command(
    config: str = typer.Option("", "--config", help="配置文件路径"),
    limit: int = typer.Option(0, "--limit", help="只处理前 N 只（0 = 全部）"),
    force: bool = typer.Option(False, "--force", help="覆盖已有收益数据"),
    sync_limit: int = typer.Option(
        0, "--sync", help="联网补全 N 只缺收益 ETF 的日线（分批执行，可断点续跑）"
    ),
) -> None:
    """从本地 qfq 日线回填 ETF 区间收益，或分批联网补日线后再回填。

    019 / H-6：`universe` 里 1687 只 ETF 只有 13 只有 ret_1y，shortlist()
    硬要求 ret_1y IS NOT NULL，99.2% 的 ETF 因此在 SQL 阶段被静默挡掉。

    注意：`afc sync --only etf` **只同步 config.yaml 里 watchlist.etfs 的 2 只**，
    不能用来补全市场 ETF。本命令的 ``--sync N`` 才是批量路径：把缺收益的
    ETF 登记进 instruments，再用 sync_watchlist(codes=...) 分批补日线。
    全量 1687 只需要多轮执行，且受数据源限流约束。
    """
    from sqlalchemy import text as _text

    from app.data.etf_backfill import backfill_etf_returns, etf_return_coverage
    from app.db import get_engine, read_df, upsert
    from app.models import instruments

    settings = _settings(config)
    if sync_limit:
        engine = get_engine(settings)
        try:
            pending = read_df(
                _text(
                    "SELECT code, name FROM universe "
                    "WHERE asset_type = 'etf' AND ret_1y IS NULL "
                    "ORDER BY code LIMIT :n"
                ),
                {"n": sync_limit},
                engine=engine,
            )
        except Exception as exc:  # noqa: BLE001
            typer.echo(f"读取待补 ETF 失败：{type(exc).__name__}: {exc}")
            raise typer.Exit(code=1) from exc
        codes = [str(c) for c in pending.get("code", [])] if not pending.empty else []
        if not codes:
            typer.echo("没有待补的 ETF。")
        else:
            rows = [
                {"code": code, "name": str(name or ""), "asset_type": "etf", "status": "active"}
                for code, name in zip(
                    codes, pending.get("name", [""] * len(codes)), strict=False
                )
            ]
            with engine.begin() as conn:
                upsert(instruments, rows, ["code", "asset_type"], ["name"], conn=conn)
            from app.data.sync import sync_watchlist

            report = sync_watchlist(settings, codes=codes, only="etf")
            typer.echo(
                f"本批登记 {len(codes)} 只，同步成功 {len(report.succeeded)} 只，"
                f"失败 {len(report.failed)} 只"
            )

    result = backfill_etf_returns(
        settings, only_missing=not force, limit=limit or None
    )
    typer.echo(
        f"扫描 {result['scanned']} 只，写回 {result['updated']} 只，"
        f"失败 {result['failed']} 只"
    )
    coverage = etf_return_coverage(settings)
    typer.echo(
        f"ETF 收益覆盖：{coverage.get('有收益数据的')} / {coverage.get('总数')}"
    )
    if result["failed"]:
        typer.echo(
            f"提示：{result['failed']} 只 ETF 仍算不出近 1 年收益。实测新同步的"
            " ETF 数据源只给近 2~3 个月日线（约 51~57 根），不足 1 年窗口；"
            "这是数据源历史深度限制，不是回填失败。"
        )
    if result["updated"] == 0 and not sync_limit:
        typer.echo(
            "提示：本地 daily_bars 只覆盖少量 ETF（实测 13 只），其余标的没有日线"
            "就无法从本地算区间收益。用 `--sync N` 分批联网补日线后再跑本命令。"
        )


# ---------------------------------------------------------------------------
# 离线数据包导入（迁移 037）
# ---------------------------------------------------------------------------


def _parse_years(value: str | None) -> list[int] | None:
    """解析 --years：`2000-2026`、`2020,2021` 或 `2020`；None 表示全部。"""
    if not value:
        return None
    text_value = value.strip().replace("，", ",")
    if "," not in text_value and text_value.count("-") == 1:
        start_text, end_text = text_value.split("-", 1)
        start_year, end_year = int(start_text), int(end_text)
        if start_year > end_year:
            raise typer.BadParameter(f"--years 区间反了：{value}")
        return list(range(start_year, end_year + 1))
    years = sorted({int(part) for part in text_value.split(",") if part.strip()})
    if not years:
        raise typer.BadParameter(f"--years 解析不出年份：{value}")
    return years


@app.command("import-package")
def import_package(
    kind: Annotated[
        str,
        typer.Option("--kind", help="导入种类：stock-daily / etf-daily / stock-factor / etf-factor"),
    ],
    root: Annotated[Path, typer.Option("--root", help="数据包根目录（含 全A日K/ 或 ETF日线/）")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    years: Annotated[str | None, typer.Option("--years", help="股票日K年份：2000-2026 或 2020,2021")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="只解析计数，不写库")] = False,
    limit: Annotated[int | None, typer.Option("--limit", help="最多读取/写入多少行（冒烟用）")] = None,
    force: Annotated[bool, typer.Option("--force", help="忽略 import_run 已完成记录，重跑同一源")] = False,
    jobs: Annotated[int, typer.Option("--jobs", help="并发处理多少个源文件（写库时每线程独立连接）")] = 1,
    verify: Annotated[bool, typer.Option("--verify", help="导入结束后立即跑十条校验")] = False,
) -> None:
    """导入离线数据包（全A日K / ETF 日线 / 后复权因子）。

    写入口径（设计 §4，写死）：只写不复权价（adjust='none'，src='pkg:...'）+ 后复权
    累计因子；厂商前复权因子文件一律拒绝，前复权价由读取层现算。

    每个源文件一个事务：失败的源整体回滚并记 import_run，不静默跳过；已完成的源
    默认跳过（--force 重跑）。
    """
    from app.data.import_pkg import KINDS, run, verify_all

    if kind not in KINDS:
        raise typer.BadParameter(f"--kind 只能是：{', '.join(KINDS)}")
    settings = _settings(config)
    _ensure_schema(settings)
    wanted_years = _parse_years(years)
    if not root.exists():
        typer.secho(f"\n[路径不存在] {root}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    typer.secho(
        f"\n=== 导入数据包 ({kind}) ===",
        fg=typer.colors.CYAN,
        bold=True,
    )
    typer.echo(f"  root={root}  years={wanted_years or '全部'}  dry_run={dry_run}  limit={limit or '不限'}")
    report = run(
        kind,
        root,
        years=wanted_years,
        dry_run=dry_run,
        limit=limit,
        force=force,
        jobs=max(1, jobs),
        settings=settings,
    )
    payload = report.as_dict()
    typer.echo(
        f"  读取 {payload['rows_read']} 行，写入 {payload['rows_written']} 行，"
        f"跳过 {payload['skipped']} 行，状态 {payload['status']}"
    )
    for part in payload.get("parts") or []:
        typer.echo(
            f"    - {part['kind']}: read={part['rows_read']} written={part['rows_written']} "
            f"status={part['status']} {part['elapsed_seconds']}s"
        )
        for message in part.get("error_samples") or []:
            typer.secho(f"      ! {message}", fg=typer.colors.YELLOW)
        for row in (part.get("detail") or {}).get("samples") or []:
            typer.echo(f"      样例 {row}")
    if dry_run:
        typer.secho("\n  dry_run：未写库。去掉 --dry-run 才会真正导入。", fg=typer.colors.YELLOW)

    if verify:
        checks = verify_all(settings)
        typer.secho("\n=== 十条校验 ===", fg=typer.colors.CYAN, bold=True)
        failed = 0
        for check in checks:
            typer.secho(f"  {check.format()}", fg=typer.colors.GREEN if check.ok else typer.colors.RED)
            failed += 0 if check.ok else 1
        summary = "全部通过" if not failed else f"{failed} 条未通过"
        typer.secho(
            f"\n结论：{summary}（共 {len(checks)} 条）",
            fg=typer.colors.GREEN if not failed else typer.colors.YELLOW,
            bold=True,
        )
        if failed:
            raise typer.Exit(code=1)


@app.command("calendar-backfill")
def calendar_backfill(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    since: Annotated[str, typer.Option("--since", help="补齐起点（含），默认 2000-01-01")] = "2000-01-01",
    until: Annotated[str, typer.Option("--until", help="补齐终点（含），默认 2017-12-31")] = "2017-12-31",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="只统计不写入")] = False,
) -> None:
    """把交易日历补到数据包起点（现有日历只有 2018-01-01 之后）。

    is_open 的判据是「库内该日有没有 adjust='none' 的行情」——即数据包实际出现过的
    交易日。所以**必须先导入行情再补日历**；包内没有 1990 年代数据，1999 年及更早
    仍不支持，这里不猜节假日。
    """
    from sqlalchemy import text as _text

    from app.db import fetch_all, transaction

    settings = _settings(config)
    _ensure_schema(settings)
    try:
        start_day = date.fromisoformat(since)
        end_day = date.fromisoformat(until)
    except ValueError as exc:
        raise typer.BadParameter(f"日期格式应为 YYYY-MM-DD：{exc}") from exc
    if start_day > end_day:
        raise typer.BadParameter("--since 晚于 --until")

    engine = _engine(settings)
    have = fetch_all(
        _text("SELECT count(*) AS n FROM daily_bars WHERE adjust = 'none'"),
        {},
        engine=engine,
    )[0]["n"]
    if int(have) == 0:
        typer.secho(
            "\n库内没有 adjust='none' 的数据包行情，先跑：\n"
            "  python -m app.cli import-package --kind stock-daily --root <包根目录>\n",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    sql = _text(
        """
        WITH days AS (
            SELECT d::date AS trade_date
            FROM generate_series(CAST(:since AS date), CAST(:until AS date), INTERVAL '1 day') AS d
        ), marked AS (
            SELECT days.trade_date,
                   EXISTS (
                       SELECT 1 FROM daily_bars b
                       WHERE b.trade_date = days.trade_date AND b.adjust = 'none'
                   ) AS is_open
            FROM days
        )
        INSERT INTO trade_calendar (trade_date, is_open, source, updated_at)
        SELECT trade_date, is_open, 'pkg', now() FROM marked
        ON CONFLICT (trade_date) DO NOTHING
        """
    )
    params = {"since": start_day, "until": end_day}
    if dry_run:
        rows = fetch_all(
            _text(
                """
                WITH days AS (
                    SELECT d::date AS trade_date
                    FROM generate_series(CAST(:since AS date), CAST(:until AS date), INTERVAL '1 day') AS d
                )
                SELECT count(*) AS days,
                       count(*) FILTER (
                           WHERE EXISTS (SELECT 1 FROM daily_bars b
                                         WHERE b.trade_date = days.trade_date AND b.adjust = 'none')
                       ) AS open_days
                FROM days
                """
            ),
            params,
            engine=engine,
        )[0]
        typer.echo(f"dry_run：{rows['days']} 天，其中 {rows['open_days']} 天有数据（未写库）")
        return

    with transaction(settings=settings) as conn:
        result = conn.execute(sql, params)
        inserted = int(result.rowcount or 0)
    total = fetch_all(
        _text("SELECT count(*) AS n FROM trade_calendar WHERE is_open"),
        {},
        engine=engine,
    )[0]["n"]
    typer.secho(
        f"补齐 {inserted} 天（{start_day} ~ {end_day}，已存在的日期保持原值）；"
        f"当前 is_open 共 {total} 天",
        fg=typer.colors.GREEN,
        bold=True,
    )


# ---------------------------------------------------------------------------
# sim-lab：模拟仓实验臂（预注册 -> 建臂 -> 跑 -> 统一评估 -> 只读回放）
# 设计见 docs/design/sim-experiment-lab.md；表由 038_sim_experiment.sql 建。
# ---------------------------------------------------------------------------

lab_app = typer.Typer(
    help="模拟仓策略试验场：预注册实验、按参数建臂、统一评估（038）",
    no_args_is_help=True,
)
app.add_typer(lab_app, name="sim-lab")


def _lab_params(pairs: list[str] | None) -> dict:
    """把 --param key=value 解析成 dict（数字尽量转成 int/float）。"""
    import json as _json

    out: dict = {}
    for pair in pairs or []:
        text = str(pair or "").strip()
        if not text:
            continue
        if "=" not in text:
            raise typer.BadParameter(f"--param 需要 key=value：{text}")
        key, raw = text.split("=", 1)
        key = key.strip()
        raw = raw.strip()
        try:
            value = _json.loads(raw)
        except ValueError:
            value = raw
        out[key] = value
    return out


def _lab_pct(value: object, digits: int = 2) -> str:
    if value is None:
        return "   —  "
    try:
        return f"{float(value) * 100:+.{digits}f}%"
    except (TypeError, ValueError):
        return "   —  "


def _lab_num(value: object, digits: int = 3) -> str:
    if value is None:
        return "   —  "
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "   —  "


@lab_app.command("new")
def sim_lab_new(
    experiment_id: Annotated[str, typer.Option("--id", help="实验 id，如 EXP-20261123-01")],
    name: Annotated[str, typer.Option("--name", help="实验名")],
    strategy: Annotated[str, typer.Option("--strategy", "-s", help="策略名（策略注册表里的名字）")],
    start: Annotated[str, typer.Option("--start", help="窗口起 YYYY-MM-DD")],
    end: Annotated[str, typer.Option("--end", help="窗口止 YYYY-MM-DD")],
    universe: Annotated[list[str] | None, typer.Option("--universe", "-u", help="标的代码，可重复；缺省用配置池")] = None,
    cash: Annotated[float | None, typer.Option("--cash", help="初始资金；缺省取 config 的 cash_per_strategy")] = None,
    hypothesis: Annotated[str, typer.Option("--hypothesis", "-H", help="可证伪假设（先写死，跑完不许改）")] = "",
    kpi: Annotated[str, typer.Option("--kpi", help="预注册主指标，缺省 excess_return")] = "",
    rule: Annotated[str, typer.Option("--rule", help="判定规则（什么算成功/失败）")] = "",
    notes: Annotated[str, typer.Option("--notes", help="备注")] = "",
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """预登记一个实验（status=draft）。**先登记再跑**，否则等于事后挑结果。"""
    from app.sim.lab import DEFAULT_DECISION_RULE, DEFAULT_KPI, ExperimentSpec, create_experiment

    settings = _settings(config)
    try:
        result = create_experiment(
            settings,
            ExperimentSpec(
                key=experiment_id,
                name=name,
                strategy=strategy,
                universe=list(universe or []),
                params={},
                start=start,
                end=end,
                notes=notes,
                initial_cash=cash,
                hypothesis=hypothesis,
                kpi=kpi or DEFAULT_KPI,
                decision_rule=rule or DEFAULT_DECISION_RULE,
            ),
        )
    except ValueError as exc:
        typer.secho(f"\n[实验登记失败] {exc}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    typer.secho(f"\n已登记实验 {result.get('experiment_id')}", fg=typer.colors.GREEN, bold=True)
    typer.echo(f"  窗口: {result.get('window_start')} ~ {result.get('window_end')}")
    typer.echo(f"  策略: {strategy}  初始资金: {result.get('initial_cash')}")
    typer.echo(f"  主指标: {kpi or DEFAULT_KPI}")
    if result.get("sample_out"):
        typer.secho(
            "  ! 该窗口与 holdout 重叠：结论只能进 observe，不能进 accept（设计 §11）",
            fg=typer.colors.YELLOW,
        )
    typer.echo("\n下一步： python -m app.cli sim-lab arm " + str(experiment_id) + " --param k=v")


@lab_app.command("arm")
def sim_lab_arm(
    experiment_id: Annotated[str, typer.Argument(help="实验 id")],
    param: Annotated[list[str] | None, typer.Option("--param", "-p", help="参数 key=value，可重复")] = None,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """给实验加一个参数臂：建 sim_account(kind=experiment) + sim_experiment_arm。"""
    from app.sim.lab import add_arm

    settings = _settings(config)
    params = _lab_params(param)
    try:
        result = add_arm(settings, experiment_id, params)
    except ValueError as exc:
        typer.secho(f"\n[建臂失败] {exc}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    typer.secho(f"\n已加臂 {result.get('account_id')}", fg=typer.colors.GREEN, bold=True)
    typer.echo(f"  param_hash: {result.get('param_hash')}")
    typer.echo(f"  参数: {params}")


@lab_app.command("run")
def sim_lab_run(
    experiment_id: Annotated[str, typer.Argument(help="实验 id")],
    max_arms: Annotated[int | None, typer.Option("--max-arms", help="最多跑几个臂（硬闸）")] = None,
    max_seconds: Annotated[int | None, typer.Option("--max-seconds", help="最多跑多少秒")] = None,
    fail_fast: Annotated[bool, typer.Option("--fail-fast", help="某臂失败就整体停")] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """把还没 done 的臂逐个重放（幂等：已 done 的跳过，重跑不翻倍）。"""
    from app.sim.lab import run_experiment

    settings = _settings(config)
    try:
        result = run_experiment(
            settings,
            experiment_id,
            max_arms=max_arms,
            max_seconds=max_seconds,
            fail_fast=fail_fast,
        )
    except (ValueError, RuntimeError) as exc:
        typer.secho(f"\n[运行失败] {exc}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    typer.secho(
        f"\n实验 {experiment_id}：status={result.get('status')}，"
        f"跑 {result.get('n_ran')} / 跳过 {result.get('n_skipped')} / 失败 {result.get('n_failed')}，"
        f"用时 {result.get('elapsed_seconds')}s",
        fg=typer.colors.CYAN,
        bold=True,
    )
    for record in result.get("ran") or []:
        mark = "OK " if record.get("status") == "done" else "!! "
        typer.echo(f"  {mark}{record.get('account_id')}  {record.get('status')}  {record.get('reason') or ''}")
    for record in result.get("skipped") or []:
        typer.echo(f"  -- {record.get('account_id')}  skipped: {record.get('reason') or ''}")
    for note in result.get("notes") or []:
        typer.secho(f"  {note}", fg=typer.colors.YELLOW)
    typer.echo("\n下一步： python -m app.cli sim-lab evaluate " + str(experiment_id))


@lab_app.command("evaluate")
def sim_lab_evaluate(
    experiment_id: Annotated[str, typer.Argument(help="实验 id")],
    register: Annotated[bool, typer.Option("--register", help="把 done 臂写进 data/trials.jsonl")] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """统一评估（基准/超额/IR/DSR/缺口），写 sim_arm_metrics；可选登记登记册。"""
    from app.analysis import trials as trials_mod
    from app.sim.lab import evaluate_experiment, show_experiment

    settings = _settings(config)
    try:
        result = evaluate_experiment(settings, experiment_id)
    except ValueError as exc:
        typer.secho(f"\n[评估失败] {exc}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    summary = result.get("summary") or {}
    typer.secho(f"\n实验 {experiment_id} 统一评估", fg=typer.colors.CYAN, bold=True)
    typer.echo(
        f"  基准: {summary.get('benchmark_code') or '无'}  "
        f"族规模: {summary.get('family_size')}（历史 {summary.get('n_historical')} + 本实验臂）"
    )
    header = f"{'账户':28s} {'状态':8s} {'总收益':>9s} {'基准':>9s} {'超额':>9s} {'夏普':>7s} {'DSR':>7s} {'回撤':>9s} {'缺口':>5s}  三态"
    typer.echo(header)
    typer.echo("-" * len(header))
    for record in result.get("arms") or []:
        if record.get("metrics_written"):
            line = (
                f"{str(record.get('account_id'))[:28]:28s} {'done':8s} "
                f"{_lab_pct(record.get('total_return')):>9s} "
                f"{_lab_pct(record.get('benchmark_return')):>9s} "
                f"{_lab_pct(record.get('excess_return')):>9s} "
                f"{_lab_num(record.get('sharpe')):>7s} "
                f"{_lab_num(record.get('dsr')):>7s} "
                f"{_lab_pct(record.get('max_drawdown')):>9s} "
                f"{str(record.get('gap_days') if record.get('gap_days') is not None else '—'):>5s}  "
                f"{str(record.get('verdict') or '')}"
            )
        else:
            line = (
                f"{str(record.get('account_id'))[:28]:28s} {str(record.get('status')):8s}"
                f"  {record.get('reason') or '未写入指标'}"
            )
        typer.echo(line)

    if register:
        view = show_experiment(settings, experiment_id, include_equity=False)
        brief = {str(arm.get("account_id")): arm for arm in view.get("arms") or []}
        created = 0
        for record in result.get("arms") or []:
            if not record.get("metrics_written"):
                continue
            arm = brief.get(str(record.get("account_id"))) or {}
            _row, is_new = trials_mod.record_trial(
                script="app.cli sim-lab",
                kind=trials_mod.KIND_SIM_EXPERIMENT,
                family=experiment_id,
                account=str(record.get("account_id")),
                strategy=str(arm.get("strategy") or ""),
                params=arm.get("params") or {},
                window=[str(view.get("window_start")), str(view.get("window_end"))],
                metrics={
                    key: record.get(key)
                    for key in (
                        "total_return",
                        "benchmark_return",
                        "excess_return",
                        "sharpe",
                        "dsr",
                        "max_drawdown",
                        "ir",
                        "gap_days",
                        "verdict",
                    )
                },
                n_obs=record.get("n_years"),
                note="sim-lab evaluate 登记",
            )
            created += int(is_new)
        typer.secho(f"\n登记册新增 {created} 条（kind=sim_experiment）", fg=typer.colors.GREEN)
        counts = trials_mod.cumulative_family_size()
        typer.echo(f"  当前累计族规模 N={counts.get('n_total')}（SR0/DSR 的分母）")

    typer.secho("\n下一步： python -m app.cli sim-lab show " + str(experiment_id), fg=typer.colors.CYAN)


@lab_app.command("show")
def sim_lab_show(
    experiment_id: Annotated[str, typer.Argument(help="实验 id")],
    no_equity: Annotated[bool, typer.Option("--no-equity", help="不打印净值曲线")] = False,
    json_out: Annotated[Path | None, typer.Option("--json", help="导出 JSON 到文件")] = None,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """只读回放：实验 -> 臂 -> 净值曲线 -> 指标 -> 交易。不写任何表。"""
    import json as _json

    from app.sim.lab import show_experiment

    settings = _settings(config)
    try:
        view = show_experiment(settings, experiment_id, include_equity=not no_equity)
    except ValueError as exc:
        typer.secho(f"\n[读取失败] {exc}\n", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    typer.secho(f"\n{view.get('name')}（{view.get('experiment_id')}）", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  假设: {view.get('hypothesis')}")
    typer.echo(f"  主指标: {view.get('kpi')}  判定: {view.get('decision_rule')}")
    typer.echo(f"  窗口: {view.get('window_start')} ~ {view.get('window_end')}  初始资金: {view.get('initial_cash')}")
    summary = view.get("summary") or {}
    typer.echo(
        f"  臂: {summary.get('n_arms')}（done {summary.get('n_done')} / failed {summary.get('n_failed')}"
        f" / pending {summary.get('n_pending')} / skipped {summary.get('n_skipped')}）"
        f"  有指标 {summary.get('n_with_metrics')}  最大缺口 {summary.get('max_gap_days')}"
    )
    for arm in view.get("arms") or []:
        metric = arm.get("metrics") or {}
        typer.echo("")
        typer.echo(f"  [{arm.get('account_id')}] {arm.get('strategy')} {arm.get('params')} status={arm.get('status')}")
        if metric:
            typer.echo(
                f"    收益 {_lab_pct(metric.get('total_return'))}  基准 {_lab_pct(metric.get('benchmark_return'))}"
                f"  超额 {_lab_pct(metric.get('excess_return'))}  夏普 {_lab_num(metric.get('sharpe'))}"
                f"  DSR {_lab_num(metric.get('dsr'))}  回撤 {_lab_pct(metric.get('max_drawdown'))}"
                f"  IR {_lab_num(metric.get('ir'))}  缺口 {metric.get('gap_days')}"
            )
        if arm.get("fail_reason"):
            typer.secho(f"    失败原因: {arm.get('fail_reason')}", fg=typer.colors.RED)
        equity = arm.get("equity") or []
        if equity:
            first, last = equity[0], equity[-1]
            typer.echo(f"    净值: {len(equity)} 天 {first.get('date')} {first.get('equity')} -> {last.get('date')} {last.get('equity')}")

    if json_out:
        json_out.write_text(_json.dumps(view, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        typer.secho(f"\n已导出 JSON： {json_out}", fg=typer.colors.GREEN)


bt_app = typer.Typer(help="全市场资本驱动回测：给初始资金，程序自主选标的、定权重、下单")
app.add_typer(bt_app, name="bt")


@bt_app.command("run")
def bt_run_cmd(
    start: Annotated[str, typer.Option("--start", help="回测起始日 YYYY-MM-DD")],
    end: Annotated[str, typer.Option("--end", help="回测结束日 YYYY-MM-DD")],
    cash: Annotated[float | None, typer.Option("--cash", help="初始资金")] = None,
    etf_plan_defaults: Annotated[bool, typer.Option("--etf-plan-defaults", help="使用现行 ETF 计划参数和券商费率")] = False,
    initial_entry: Annotated[bool, typer.Option("--initial-entry", help="用首个决策日评估首次 ETF 建仓")] = False,
    policy: Annotated[
        str, typer.Option("--policy", help="etf_rotation / stock_momentum / mixed_risk_budget")
    ] = "etf_rotation",
    params: Annotated[str, typer.Option("--params", help="策略参数 JSON，例如 {\"top_k\": 5}")] = "",
    benchmark: Annotated[str, typer.Option("--benchmark", help="基准代码，空串表示不挂基准")] = "510300",
    name: Annotated[str, typer.Option("--name", help="运行名")] = "",
    run_id: Annotated[str, typer.Option("--run-id", help="续跑时指定已有 run_id")] = "",
    resume: Annotated[bool, typer.Option("--resume", help="从上次断点续跑")] = False,
    participation: Annotated[float, typer.Option("--participation", help="单日单只成交占 ADV20 上限")] = 0.05,
    allow_holdout: Annotated[bool, typer.Option("--allow-holdout", help="放行与 holdout 重叠的区间并写 data/holdout_access.log")] = False,
    purpose: Annotated[str, typer.Option("--purpose", help="显式放行 holdout 的用途（写进访问日志）")] = "",
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """跑全市场回测：程序按策略自主选标的、定权重、下单。

    与 afc backtest 的区别：afc backtest 是单标的固定规则；bt 是资本驱动——
    输入只有一个初始资金，选多少只、选什么、怎么调仓全由策略决定。
    """
    import json as _json

    from app.analysis.etf_plan import DEFAULT_PARAMS, DEFAULT_POLICY, effective_equity
    from app.bt.engine import run_backtest
    from app.bt.policy import POLICIES
    from app.db import get_engine

    if etf_plan_defaults:
        policy = DEFAULT_POLICY
    if initial_entry and not etf_plan_defaults:
        typer.secho("--initial-entry 需要 --etf-plan-defaults", err=True, fg=typer.colors.RED)
        raise typer.Exit(2)

    if policy not in POLICIES:
        typer.secho(
            f"未知策略 {policy}，可选：{', '.join(sorted(POLICIES))}", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(code=2)
    parsed_params: dict[str, Any] = {}
    if params.strip():
        try:
            parsed_params = _json.loads(params)
        except ValueError as exc:
            typer.secho(f"--params 不是合法 JSON：{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
    if not isinstance(parsed_params, dict):
        typer.secho("--params 必须是一个 JSON 对象", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    if etf_plan_defaults:
        parsed_params = {**DEFAULT_PARAMS, **parsed_params}
    start_day = _parse_date(start)
    end_day = _parse_date(end)
    if start_day is None or end_day is None:
        typer.secho("--start 与 --end 必须是 YYYY-MM-DD", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    if end_day < start_day:
        typer.secho("--end 不能早于 --start", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    from app.bt.research import register_result, validate_request

    settings = _settings(config)
    if cash is None:
        cash = effective_equity(settings) if etf_plan_defaults else 1_000_000.0

    try:
        holdout_record = validate_request(
            start_day,
            end_day,
            allow_holdout=allow_holdout,
            purpose=purpose,
            caller="afc bt run",
            params=parsed_params, cash=cash, policy=policy, participation=participation,
        )
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    if holdout_record.get("holdout_overlap"):
        typer.secho(
            f"样本外盖章 {holdout_record.get('stamp')}（用途：{purpose or '未填写'}）",
            fg=typer.colors.YELLOW,
        )
    _ensure_schema(settings)

    def _progress(done: int, total: int, equity: float) -> None:
        if done == 1 or done % 20 == 0 or done == total:
            typer.echo(f"  [{done}/{total}] 权益 {equity:,.2f}")

    typer.secho(f"回测 {policy} {start_day} ~ {end_day} 初始资金 {cash:,.0f}", fg=typer.colors.CYAN)
    result = run_backtest(
        settings,
        cash=cash,
        start=start_day,
        end=end_day,
        policy=policy,
        params=parsed_params,
        costs=settings.trading.to_cost_settings(),
        conditional=etf_plan_defaults,
        initial_entry=initial_entry,
        benchmark=benchmark,
        name=name,
        participation=participation,
        run_id=run_id or None,
        resume=resume,
        progress=_progress,
        engine=get_engine(settings),
    )
    summary = result.summary or {}
    typer.echo("")
    typer.secho(f"完成 {result.run_id}（{result.days} 个交易日）", fg=typer.colors.GREEN, bold=True)
    typer.echo(
        f"  期末权益 {result.equity_final:,.2f}  累计 {_lab_pct(result.total_return)}"
        f"  CAGR {_lab_pct(summary.get('cagr'))}  夏普 {_lab_num(summary.get('sharpe'))}"
        f"  回撤 {_lab_pct(summary.get('max_drawdown'))}  成交 {summary.get('n_trades')} 笔"
    )
    typer.echo(f"  出报告： python -m app.cli bt report {result.run_id}")

    trial, created = register_result(result, policy, parsed_params, holdout_record, caller="afc bt run")
    if created:
        typer.echo(f"  试验已登记： {trial['trial_id']}")


@bt_app.command("replay-etf")
def bt_replay_etf(
    batch_id: Annotated[int, typer.Argument(help="归档的真实 ETF 批次编号")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """用归档票据复核实际日线能支持的纸面成交。"""
    import json

    from app.bt.paper_etf import replay_batch

    try:
        result = replay_batch(_settings(config), batch_id)
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc
    typer.echo(json.dumps(result, ensure_ascii=False, default=str, indent=2))


@bt_app.command("report")
def bt_report_cmd(
    run_id: Annotated[str, typer.Argument(help="回测 run_id")],
    out_dir: Annotated[Path, typer.Option("--out-dir", help="报告目录")] = Path("data/reports"),
    json_only: Annotated[bool, typer.Option("--json-only", help="只导出 JSON")] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """导出一次回测的三件套报告（Markdown / JSON / CSV）。"""
    from app.bt.report import write_report
    from app.db import get_engine

    settings = _settings(config)
    _ensure_schema(settings)
    try:
        files = write_report(get_engine(settings), run_id, out_dir=out_dir, json_only=json_only)
    except KeyError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.secho(f"报告已导出（{run_id}）", fg=typer.colors.GREEN, bold=True)
    for label, path in files.items():
        typer.echo(f"  {label}: {path}")


@bt_app.command("compare")
def bt_compare_cmd(
    run_ids: Annotated[list[str] | None, typer.Argument(help="要对比的 run_id，省略取最近几次")] = None,
    limit: Annotated[int, typer.Option("--limit", help="省略 run_id 时取最近几次")] = 8,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """把多次回测的核心指标拼成一张对比表。"""
    from app.bt.report import compare_runs
    from app.db import get_engine

    settings = _settings(config)
    _ensure_schema(settings)
    frame = compare_runs(get_engine(settings), run_ids or None, limit=limit)
    if frame.empty:
        typer.secho("还没有任何回测运行", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)
    typer.echo(frame.to_string(index=False))


@bt_app.command("list")
def bt_list_cmd(
    limit: Annotated[int, typer.Option("--limit", help="列出最近几次")] = 20,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """列出最近的回测运行。"""
    from app.bt.report import list_runs
    from app.db import get_engine

    settings = _settings(config)
    _ensure_schema(settings)
    frame = list_runs(get_engine(settings), limit=limit)
    if frame.empty:
        typer.secho("还没有任何回测运行", fg=typer.colors.YELLOW)
        return
    columns = ["run_id", "name", "policy", "start_date", "end_date", "status", "cash_start"]
    typer.echo(frame[[c for c in columns if c in frame.columns]].to_string(index=False))



@bt_app.command("admit")
def bt_admit_cmd(
    run_id: Annotated[str, typer.Argument(help="回测 run_id（afc bt list 可查）")],
    family: Annotated[str | None, typer.Option("--family", help="试验族名，默认 bt:<policy>")] = None,
    n_trials: Annotated[
        int | None, typer.Option("--n-trials", help="覆盖族规模，默认累计口径")
    ] = None,
    scope: Annotated[
        str, typer.Option("--scope", help="族口径 auto/family/cumulative")
    ] = "auto",
    record: Annotated[
        bool, typer.Option("--record", help="把判定登记为 evaluation 试验（不计入族规模）")
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """用准入门槛（DSR / 三态）评估一次回测。"""
    import json as _json

    from app.analysis.bt_admission import evaluate_run
    from app.db import get_engine

    settings = _settings(config)
    _ensure_schema(settings)
    try:
        result = evaluate_run(
            run_id,
            settings,
            family=family,
            n_trials=n_trials,
            family_scope=scope,
            record=record,
            engine=get_engine(settings),
        )
    except ValueError as error:
        typer.secho(str(error), fg=typer.colors.RED)
        raise typer.Exit(code=1) from error
    if as_json:
        typer.echo(_json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return

    def _fmt(value: object, digits: int = 3) -> str:
        if value is None:
            return "—"
        if isinstance(value, (int, float)):
            return f"{value:.{digits}f}"
        return str(value)

    color = {
        "pass": typer.colors.GREEN,
        "insufficient": typer.colors.YELLOW,
        "reject": typer.colors.RED,
    }.get(str(result.get("verdict")), typer.colors.WHITE)
    typer.secho(str(result.get("verdict_label") or result.get("verdict")), fg=color, bold=True)
    typer.echo(
        f"运行 {run_id}｜策略 {result.get('policy')}｜"
        f"{result.get('start')} ~ {result.get('end')}（{_fmt(result.get('n_years'), 2)} 年）"
    )
    typer.echo(
        f"夏普 {_fmt(result.get('sharpe'))}｜CAGR {_fmt(result.get('cagr'))}｜"
        f"最大回撤 {_fmt(result.get('max_drawdown'))}"
    )
    typer.echo(
        f"噪声基准 SR0 {_fmt(result.get('sr0'))}｜DSR {_fmt(result.get('dsr'))}"
        f"（门槛 {result.get('thresholds', {}).get('accept_dsr')}）"
    )
    typer.echo(
        f"族规模 N={result.get('n_trials')}（{result.get('n_trials_source')}）｜"
        f"跨试验夏普 sd {_fmt(result.get('sharpe_sd'))}（n={result.get('n_dispersion')}）"
    )
    for reason in result.get("reasons") or []:
        typer.echo(f"  · {reason}")
    power = result.get("power") or {}
    if power.get("underpowered"):
        typer.secho(
            f"  ! 样本功效不足：可检测夏普下限 {power.get('min_detectable_sharpe')}",
            fg=typer.colors.YELLOW,
        )
    if result.get("trial"):
        typer.echo(f"试验记录：{result['trial']['trial_id']}（新建={result['trial']['created']}）")

@bt_app.command("reconcile")
def bt_reconcile_cmd(
    run_id: Annotated[str, typer.Argument(help="回测 run_id")],
    tolerance: Annotated[float, typer.Option("--tolerance", help="逐日差异容忍度（元）")] = 1e-6,
    json_out: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """与 SimEngine 逐日对账（验收红线①，Level A 成交重放）。"""
    import json as _json

    from app.bt.reconcile import reconcile_run

    settings = _settings(config)
    _ensure_schema(settings)
    try:
        result = reconcile_run(settings, run_id, tolerance=tolerance)
    except (KeyError, ValueError) as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    if json_out:
        typer.echo(_json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        labels = {"exact": "逐日精确一致", "rounding": "差异在 6 位小数舍入预算内", "fail": "存在无法解释的差异"}
        typer.echo(f"对账 {result['run_id'][:8]}  {result['start']} ~ {result['end']}  {result['days']} 天")
        typer.echo(f"重放成交 {result['fills_replayed']} 笔")
        typer.echo(
            f"最大权益差 {result['max_abs_equity_diff']:.8f}  最大现金差 "
            f"{result['max_abs_cash_diff']:.8f}  股数差 {result['max_abs_shares_diff']:.8f}"
        )
        typer.echo(
            f"逐笔成交额差 {result['max_abs_amount_diff']:.8f}  费用差 "
            f"{result['max_abs_fee_diff']:.8f}  舍入预算 {result['rounding_budget']:.8f}"
        )
        typer.echo(f"判定：{result['status']}（{labels.get(result['status'], result['status'])}）")
        if result["errors"]:
            typer.echo(f"错误 {len(result['errors'])} 条：{result['errors'][0]}")
    if result["status"] == "fail":
        raise typer.Exit(code=1)


@bt_app.command("levelb")
def bt_levelb_cmd(
    strategy: Annotated[
        str, typer.Option("--strategy", help="app.strategies 策略名，例如 inv-vol / trend-guard")
    ] = "inv-vol",
    codes: Annotated[
        str, typer.Option("--codes", help="标的池，逗号分隔（两套引擎使用同一只池）")
    ] = "510300,510500,511010,518880",
    start: Annotated[str, typer.Option("--start", help="回测起始日 YYYY-MM-DD")] = "2024-01-01",
    end: Annotated[str, typer.Option("--end", help="回测结束日 YYYY-MM-DD")] = "2024-12-31",
    cash: Annotated[float, typer.Option("--cash", help="初始资金（两套引擎各自都用它）")] = 20_000.0,
    benchmark: Annotated[str, typer.Option("--benchmark", help="基准代码，两套引擎的 regime 都按它算")] = "000300",
    band: Annotated[
        float, typer.Option("--band", help="再平衡死区（占权益比例），默认 0.004 对齐 bt 的成交门限")
    ] = 0.004,
    participation: Annotated[float, typer.Option("--participation", help="bt 侧单日单只成交占 ADV20 上限")] = 0.10,
    params: Annotated[str, typer.Option("--params", help='策略参数 JSON，例如 {"vol_window": 60}')] = "",
    tolerance: Annotated[float, typer.Option("--tolerance", help="决策层/逐日差异容忍度")] = 1e-6,
    ablations: Annotated[
        bool, typer.Option("--ablations/--no-ablations", help="是否跑价格时点/滑点口径对照组")
    ] = True,
    json_out: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """同一策略同一标的池，两套引擎各自决策+执行后逐日对账（验收红线①，Level B）。"""
    import json as _json

    from app.bt.sim_bridge import reconcile_level_b

    settings = _settings(config)
    _ensure_schema(settings)
    parsed_params: dict[str, Any] = {}
    if params.strip():
        try:
            parsed_params = _json.loads(params)
        except ValueError as exc:
            typer.secho(f"--params 不是合法 JSON：{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
    start_day = _parse_date(start)
    end_day = _parse_date(end)
    if start_day is None or end_day is None:
        typer.secho("--start 与 --end 必须是 YYYY-MM-DD", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    if end_day < start_day:
        typer.secho("--end 不能早于 --start", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    pool = [item.strip() for item in codes.split(",") if item.strip()]
    if not pool:
        typer.secho("--codes 不能为空", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    try:
        result = reconcile_level_b(
            settings,
            strategy=strategy,
            codes=pool,
            start=start_day,
            end=end_day,
            cash=cash,
            params=parsed_params,
            benchmark=benchmark,
            band=band,
            participation=participation,
            tolerance=tolerance,
            ablations=ablations,
        )
    except (KeyError, ValueError, RuntimeError) as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    if json_out:
        typer.echo(_json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        npv = result["npv"]
        decisions = result["decisions"]
        trades = result["trades"]
        labels = {
            "exact": "逐日精确一致",
            "explained": "有差异但已归因",
            "fail": "决策层不一致",
        }
        typer.echo(
            f"Level B 对账 {result['bt']['run_id'][:8]}  {result['config']['start']} ~ "
            f"{result['config']['end']}  {npv['days']} 天"
        )
        typer.echo(
            f"策略 {result['config']['strategy']}  池 {','.join(result['config']['codes'])}  "
            f"初始资金 {cash:,.2f}  基准 {result['config']['benchmark']}"
        )
        typer.echo(
            f"决策层 max|Δw| {decisions['max_abs_weight_diff']:.10f}  不一致日 "
            f"{decisions['n_mismatch_days']} → {decisions['status']}"
        )
        typer.echo(
            f"执行层 sim {trades['sim_trades']} 笔 / bt {trades['bt_trades']} 笔  未匹配 "
            f"{trades['n_unmatched_sim']}/{trades['n_unmatched_bt']}  股数差 "
            f"{trades['max_abs_shares_diff']:.4f}  成交额差 {trades['max_abs_amount_diff']:.4f}"
        )
        typer.echo(
            f"净值层 max|Δequity| {npv['max_abs_equity_diff']:.6f}  max|Δcash| "
            f"{npv['max_abs_cash_diff']:.6f}  首差日 {npv['first_diff_date'] or '无'}"
        )
        typer.echo(
            f"期末权益 sim {result['sim']['final_equity']:.2f} / bt {result['bt']['final_equity']:.2f}"
        )
        typer.echo(f"判定：{result['status']}（{labels.get(result['status'], result['status'])}）")
        typer.echo(f"报告：{result['report_path']}")
        for note in (result["notes"] or [])[:5]:
            typer.echo(f"  · {note}")
    if result["status"] == "fail":
        raise typer.Exit(code=1)





@bt_app.command("pbo")
def bt_pbo_cmd(
    policy: Annotated[
        str | None, typer.Option("--policy", help="只看该策略；默认取运行数最多的策略")
    ] = None,
    start: Annotated[str | None, typer.Option("--start", help="窗口起点 YYYY-MM-DD")] = None,
    end: Annotated[str | None, typer.Option("--end", help="窗口终点 YYYY-MM-DD")] = None,
    n_blocks: Annotated[int, typer.Option("--blocks", help="CSCV 切分段数（偶数）")] = 10,
    limit: Annotated[int, typer.Option("--limit", help="最多取多少次运行")] = 200,
    json_out: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """用同窗口的一批回测计算过拟合概率（PBO，CSCV）。"""
    import json as _json

    import pandas as pd

    from app.analysis.overfit import cscv_pbo
    from app.bt.report import list_runs, load_run
    from app.db import get_engine

    settings = _settings(config)
    _ensure_schema(settings)
    engine = get_engine(settings)
    frame = list_runs(engine, limit=limit)
    if frame.empty:
        typer.secho("还没有任何回测运行", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)
    frame = frame[frame["status"] == "done"].copy()
    frame["start_day"] = pd.to_datetime(frame["start_date"]).dt.strftime("%Y-%m-%d")
    frame["end_day"] = pd.to_datetime(frame["end_date"]).dt.strftime("%Y-%m-%d")
    if policy:
        frame = frame[frame["policy"] == policy]
    if start:
        frame = frame[frame["start_day"] == start]
    if end:
        frame = frame[frame["end_day"] == end]
    if frame.empty:
        typer.secho("没有匹配的回测运行", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)
    groups = frame.groupby(["policy", "start_day", "end_day"])
    key, group = max(groups, key=lambda item: len(item[1]))
    if len(group) < 2:
        typer.secho("同窗口只有 1 次运行，无法做 CSCV（至少需要 2 个候选）", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    series = {}
    for _, row in group.iterrows():
        try:
            _, equity, _, _ = load_run(engine, str(row["run_id"]))
        except KeyError:
            continue
        if equity.empty:
            continue
        curve = equity.set_index(pd.to_datetime(equity["trade_date"]))["equity"].astype(float)
        series[str(row["run_id"])[:8]] = curve.pct_change()
    if len(series) < 2:
        typer.secho("可用净值曲线不足 2 条", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    returns = pd.DataFrame(series).sort_index()
    try:
        result = cscv_pbo(returns, n_blocks=n_blocks)
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    result["policy"] = key[0]
    result["window"] = [key[1], key[2]]
    if json_out:
        typer.echo(_json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return
    typer.secho(f'PBO {result["pbo"]:.3f}｜{result["pbo_label"]}', bold=True)
    typer.echo(
        f'策略 {key[0]}｜{key[1]} ~ {key[2]}｜候选 {result["n_variants"]} 个｜'
        f'组合 {result["n_combos"]} 个（{result["n_blocks"]} 段）'
    )
    typer.echo(
        f'样本内最优夏普均值 {result["mean_is_sharpe"]:.3f}｜'
        f'样本外 {result["mean_oos_sharpe"]:.3f}｜退化 {result["sharpe_degradation"]:.3f}'
    )
    typer.echo(
        f'样本外中位排名 {result["median_oos_rank"]}｜'
        f'落进前 1/4 的比例 {result["top_quartile_share"]:.1%}'
    )

@bt_app.command("sweep")
def bt_sweep_cmd(
    start: Annotated[str, typer.Option("--start", help="回测起始日 YYYY-MM-DD")],
    end: Annotated[str, typer.Option("--end", help="回测结束日 YYYY-MM-DD")],
    policy: Annotated[
        str, typer.Option("--policy", help="etf_rotation / stock_momentum / mixed_risk_budget")
    ] = "etf_rotation",
    grid: Annotated[
        str, typer.Option("--grid", help="参数网格 JSON，例如 {\"top_k\": [2, 3, 5]}")
    ] = "",
    params: Annotated[str, typer.Option("--params", help="基座参数 JSON，被网格同名键覆盖")] = "",
    cash: Annotated[float, typer.Option("--cash", help="初始资金")] = 1_000_000.0,
    folds: Annotated[int, typer.Option("--folds", help="walk-forward 折数，0 表示只做参数扫描")] = 0,
    select: Annotated[str, typer.Option("--select", help="选参指标：sharpe / cagr / total_return")] = "sharpe",
    benchmark: Annotated[str, typer.Option("--benchmark", help="基准代码，空串表示不挂基准")] = "510300",
    participation: Annotated[float, typer.Option("--participation", help="单日单只成交占 ADV20 上限")] = 0.05,
    out_dir: Annotated[Path, typer.Option("--out-dir", help="报告目录")] = Path("data/reports"),
    register: Annotated[bool, typer.Option("--register/--no-register", help="登记进 trials 试验簿")] = True,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """参数扫描 / walk-forward：回答「换一组参数、换一段时间还赚不赚」。

    只做参数扫描时（--folds 0）输出各组参数的排名表；给 --folds 时先按训练窗
    选参，再到紧随的测试窗实测，测试窗结果不参与选参。
    """
    import json as _json

    from app.bt import sweep as sweep_mod
    from app.bt.policy import POLICIES
    from app.db import get_engine

    if policy not in POLICIES:
        typer.secho(
            f"未知策略 {policy}，可选：{', '.join(sorted(POLICIES))}", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(code=2)
    parsed_grid: dict[str, list[Any]] = {}
    if grid.strip():
        try:
            loaded = _json.loads(grid)
        except ValueError as exc:
            typer.secho(f"--grid 不是合法 JSON：{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
        if not isinstance(loaded, dict):
            typer.secho("--grid 必须是 {参数: [取值, ...]} 形式", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2)
        for key, value in loaded.items():
            parsed_grid[str(key)] = list(value) if isinstance(value, list) else [value]
    base_params: dict[str, Any] = {}
    if params.strip():
        try:
            base_params = _json.loads(params)
        except ValueError as exc:
            typer.secho(f"--params 不是合法 JSON：{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
    start_day = _parse_date(start)
    end_day = _parse_date(end)
    if start_day is None or end_day is None or end_day < start_day:
        typer.secho("--start/--end 必须是 YYYY-MM-DD 且 end 不早于 start", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    from app.analysis import holdout as holdout_mod

    try:
        holdout_mod.guard_range(
            start_day,
            end_day,
            caller="afc bt sweep",
            params=base_params,
        )
    except holdout_mod.HoldoutViolation as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    combos = sweep_mod.expand_grid(parsed_grid)
    settings = _settings(config)
    _ensure_schema(settings)
    engine = get_engine(settings)

    def _progress(done: int, total: int, combo: dict[str, Any], metrics: dict[str, Any]) -> None:
        typer.echo(
            f"  [{done}/{total}] {combo} 累计 {_lab_pct(metrics.get('total_return'))}"
            f" 夏普 {_lab_num(metrics.get('sharpe'))}"
        )

    if folds > 0:
        typer.secho(
            f"walk-forward {policy} {start_day} ~ {end_day} 折数 {folds} 组合 {len(combos)}",
            fg=typer.colors.CYAN,
        )
        payload = sweep_mod.walk_forward(
            settings,
            start=start_day,
            end=end_day,
            policy=policy,
            grid=parsed_grid,
            params=base_params,
            folds=folds,
            select=select,
            cash=cash,
            benchmark=benchmark,
            participation=participation,
            engine=engine,
            progress=_progress,
            register=register,
        )
        markdown = sweep_mod.walk_forward_markdown(payload)
        files = sweep_mod.write_outputs(
            payload, markdown=markdown, prefix=f"bt_wf_{policy}", out_dir=out_dir
        )
    else:
        typer.secho(
            f"参数扫描 {policy} {start_day} ~ {end_day} 共 {len(combos)} 组", fg=typer.colors.CYAN
        )
        rows = sweep_mod.run_grid(
            settings,
            start=start_day,
            end=end_day,
            policy=policy,
            grid=parsed_grid,
            params=base_params,
            cash=cash,
            benchmark=benchmark,
            participation=participation,
            engine=engine,
            progress=_progress,
            register=register,
        )
        markdown = sweep_mod.grid_markdown(
            rows, title=f"参数扫描 {policy} {start_day} ~ {end_day}", key=select
        )
        payload = {
            "policy": policy,
            "start": start_day.isoformat(),
            "end": end_day.isoformat(),
            "select": select,
            "rows": rows,
        }
        files = sweep_mod.write_outputs(
            payload, markdown=markdown, prefix=f"bt_sweep_{policy}", out_dir=out_dir
        )
    typer.echo("")
    typer.echo(markdown)
    typer.secho("报告已导出", fg=typer.colors.GREEN, bold=True)
    for label, path in files.items():
        typer.echo(f"  {label}: {path}")


@bt_app.command("capacity")
def bt_capacity_cmd(
    start: Annotated[str, typer.Option("--start", help="回测起始日 YYYY-MM-DD")],
    end: Annotated[str, typer.Option("--end", help="回测结束日 YYYY-MM-DD")],
    policy: Annotated[
        str, typer.Option("--policy", help="etf_rotation / stock_momentum / mixed_risk_budget")
    ] = "etf_rotation",
    cash_levels: Annotated[
        str, typer.Option("--cash-levels", help="逗号分隔的资金档位")
    ] = "1000000,10000000,100000000",
    params: Annotated[str, typer.Option("--params", help="策略参数 JSON")] = "",
    benchmark: Annotated[str, typer.Option("--benchmark", help="基准代码")] = "510300",
    participation: Annotated[float, typer.Option("--participation", help="单日单只成交占 ADV20 上限")] = 0.05,
    out_dir: Annotated[Path, typer.Option("--out-dir", help="报告目录")] = Path("data/reports"),
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """容量曲线：同一策略只改初始资金，看收益与未成交笔数怎么衰减。"""
    import json as _json

    from app.bt import sweep as sweep_mod
    from app.bt.policy import POLICIES
    from app.db import get_engine

    if policy not in POLICIES:
        typer.secho(
            f"未知策略 {policy}，可选：{', '.join(sorted(POLICIES))}", fg=typer.colors.RED, err=True
        )
        raise typer.Exit(code=2)
    try:
        levels = [float(part.replace(",", "")) for part in cash_levels.split(",") if part.strip()]
    except ValueError as exc:
        typer.secho(f"--cash-levels 解析失败：{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    if not levels:
        typer.secho("--cash-levels 至少给一档", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    base_params: dict[str, Any] = {}
    if params.strip():
        try:
            base_params = _json.loads(params)
        except ValueError as exc:
            typer.secho(f"--params 不是合法 JSON：{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
    start_day = _parse_date(start)
    end_day = _parse_date(end)
    if start_day is None or end_day is None or end_day < start_day:
        typer.secho("--start/--end 必须是 YYYY-MM-DD 且 end 不早于 start", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    from app.analysis import holdout as holdout_mod

    try:
        holdout_mod.guard_range(
            start_day,
            end_day,
            caller="afc bt capacity",
            params=base_params,
        )
    except holdout_mod.HoldoutViolation as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    settings = _settings(config)
    _ensure_schema(settings)
    engine = get_engine(settings)

    def _progress(done: int, total: int, combo: dict[str, Any], metrics: dict[str, Any]) -> None:
        typer.echo(
            f"  [{done}/{total}] 资金 {combo.get('cash', 0):,.0f}"
            f" 累计 {_lab_pct(metrics.get('total_return'))} 未成交 {metrics.get('n_rejected')}"
        )

    typer.secho(f"容量曲线 {policy} {start_day} ~ {end_day} 档位 {len(levels)}", fg=typer.colors.CYAN)
    rows = sweep_mod.capacity_curve(
        settings,
        start=start_day,
        end=end_day,
        policy=policy,
        cash_levels=levels,
        params=base_params,
        benchmark=benchmark,
        participation=participation,
        engine=engine,
        progress=_progress,
    )
    markdown = sweep_mod.capacity_markdown(rows, policy=policy)
    payload = {
        "policy": policy,
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
        "rows": rows,
    }
    files = sweep_mod.write_outputs(
        payload, markdown=markdown, prefix=f"bt_capacity_{policy}", out_dir=out_dir
    )
    typer.echo("")
    typer.echo(markdown)
    typer.secho("报告已导出", fg=typer.colors.GREEN, bold=True)
    for label, path in files.items():
        typer.echo(f"  {label}: {path}")

etf_app = typer.Typer(help="ETF 组合：模型组合状态与条件单计划（只出报告，不自动下单）")
app.add_typer(etf_app, name="etf")

# 真实账本：交割单导入、日终对账、真实收益与归因（见 app/ledger/、docs/design/real-ledger.md）
from app.ledger.cli import register as _register_ledger  # noqa: E402

_register_ledger(app)



@etf_app.command("plan")
def etf_plan_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    as_of: Annotated[str | None, typer.Option("--as-of", help="决策日（YYYY-MM-DD，默认最近交易日）")] = None,
    equity: Annotated[
        float | None,
        typer.Option("--equity", help="组合权益（元）；默认取状态文件，没有则取设置页的 ETF 预算"),
    ] = None,
    cash: Annotated[float | None, typer.Option("--cash", help="可用现金（元），默认按权益减持仓市值推算")] = None,
    policy: Annotated[
        str, typer.Option("--policy", help="策略名（默认 etf_rotation_dynamic）")
    ] = "etf_rotation_dynamic",
    params: Annotated[str | None, typer.Option("--params", help="策略参数 JSON")] = None,
    state: Annotated[Path | None, typer.Option("--state", help="模型组合状态文件")] = None,
    save: Annotated[bool, typer.Option("--save/--no-save", help="写入 trade_plan(kind=etf)")] = False,
    commit: Annotated[bool, typer.Option("--commit", help="把本次目标写回状态文件（确认要按计划调仓）")] = False,
    json_out: Annotated[Path | None, typer.Option("--json", help="导出 JSON 到文件")] = None,
    out: Annotated[Path | None, typer.Option("--out", help="导出文本报告到文件")] = None,
) -> None:
    """生成 ETF 组合条件单：目标权重、整手股数、触发/限价/止损与理由。

    信号用决策日收盘，成交按次日开盘（与回测同一假设）。默认只打印；
    --save 写入统一台账，--commit 才更新模型组合状态（会覆盖旧状态）。
    """
    import json as _json
    from datetime import date as _date

    from app.analysis import etf_plan as etf_mod

    parsed: dict | None = None
    if params:
        try:
            parsed = _json.loads(params)
        except _json.JSONDecodeError as exc:
            typer.secho(f"--params 不是合法 JSON：{exc}", fg=typer.colors.RED)
            raise typer.Exit(code=2) from exc
        if not isinstance(parsed, dict):
            typer.secho("--params 必须是 JSON 对象", fg=typer.colors.RED)
            raise typer.Exit(code=2)

    settings = _settings(config)
    _ensure_schema(settings)
    try:
        report = etf_mod.build_etf_plan(
            settings,
            as_of=_date.fromisoformat(as_of) if as_of else None,
            # 不传 --equity 时按「已有状态 → 预算 → 默认」取，避免首次运行
            # 落到默认 10 万、算出一组 2 万账户买不起的股数。
            equity=equity or etf_mod.effective_equity(settings, state_path=state),
            cash=cash,
            policy=policy,
            params=parsed,
            state_path=state,
        )
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc

    text = "\n".join(etf_mod.render_report(report))
    typer.echo("")
    typer.echo(text)

    if save:
        count = etf_mod.save_etf_plan(settings, report)
        typer.secho(f"\n已写入 trade_plan(kind=etf)：{count} 条", fg=typer.colors.GREEN)
    if commit:
        path = etf_mod.commit_state(report, state_path=state)
        typer.secho(f"模型组合状态已更新：{path}", fg=typer.colors.GREEN)
    if json_out:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(
            _json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        typer.secho(f"JSON 已导出：{json_out}", fg=typer.colors.GREEN)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
        typer.secho(f"报告已导出：{out}", fg=typer.colors.GREEN)


@etf_app.command("daily")
def etf_daily_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    as_of: Annotated[str | None, typer.Option("--as-of", help="决策日（YYYY-MM-DD，默认最近交易日）")] = None,
    equity: Annotated[
        float | None,
        typer.Option("--equity", help="组合权益（元）；默认取状态文件，没有则取设置页的 ETF 预算"),
    ] = None,
    cash: Annotated[float | None, typer.Option("--cash", help="可用现金（元），默认按权益减持仓市值推算")] = None,
    policy: Annotated[
        str, typer.Option("--policy", help="策略名（默认 etf_rotation_dynamic）")
    ] = "etf_rotation_dynamic",
    params: Annotated[str | None, typer.Option("--params", help="策略参数 JSON")] = None,
    state: Annotated[Path | None, typer.Option("--state", help="模型组合状态文件")] = None,
    save: Annotated[bool, typer.Option("--save/--no-save", help="有买卖动作时写入 trade_plan(kind=etf)")] = True,
    commit: Annotated[bool, typer.Option("--commit", help="把本次目标写回状态文件（确认要按计划调仓）")] = False,
    write: Annotated[bool, typer.Option("--write/--no-write", help="写 data/reports/etf_daily_<日期>.md")] = True,
    out_dir: Annotated[Path, typer.Option("--out-dir", help="每日报告目录")] = Path("data/reports"),
    json_out: Annotated[Path | None, typer.Option("--json", help="导出 JSON 到文件")] = None,
) -> None:
    """**每日操作报告**：今天该挂什么单，或明确「今日无操作」。

    与 plan 的区别：plan 无论哪天都按当日信号重算；daily 严格按回测口径，
    只在周频调仓日产生买卖，非调仓日只维护持仓与保护止损，并写「今日无操作」。
    每天收盘后跑一次即可（也可由调度任务自动生成）。
    """
    import json as _json
    from datetime import date as _date

    from app.analysis import etf_plan as etf_mod

    parsed: dict | None = None
    if params:
        try:
            parsed = _json.loads(params)
        except _json.JSONDecodeError as exc:
            typer.secho(f"--params 不是合法 JSON：{exc}", fg=typer.colors.RED)
            raise typer.Exit(code=2) from exc
        if not isinstance(parsed, dict):
            typer.secho("--params 必须是 JSON 对象", fg=typer.colors.RED)
            raise typer.Exit(code=2)

    settings = _settings(config)
    _ensure_schema(settings)
    try:
        report = etf_mod.build_etf_plan(
            settings,
            as_of=_date.fromisoformat(as_of) if as_of else None,
            equity=equity or etf_mod.effective_equity(settings, state_path=state),
            cash=cash,
            policy=policy,
            params=parsed,
            state_path=state,
            daily=True,
        )
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc

    typer.echo("")
    typer.echo("\n".join(etf_mod.render_report(report)))
    color = typer.colors.GREEN if not report.no_action_today else typer.colors.CYAN
    typer.secho("\n" + report.headline, fg=color, bold=True)

    if write:
        report_path = etf_mod.write_daily_report(report, out_dir=out_dir)
        typer.secho(f"每日报告已写入：{report_path}", fg=typer.colors.GREEN)
    if save:
        count = etf_mod.save_etf_plan(settings, report)
        typer.secho(f"已归档 ETF 日报，交易计划行数：{count}", fg=typer.colors.GREEN)
    if commit:
        state_path = etf_mod.commit_state(report, state_path=state)
        typer.secho(f"模型组合状态已更新：{state_path}", fg=typer.colors.GREEN)
    if json_out:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(
            _json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        typer.secho(f"JSON 已导出：{json_out}", fg=typer.colors.GREEN)


@etf_app.command("state")
def etf_state_cmd(
    state: Annotated[Path | None, typer.Option("--state", help="模型组合状态文件")] = None,
    json_out: Annotated[Path | None, typer.Option("--json", help="导出 JSON 到文件")] = None,
) -> None:
    """查看模型组合状态（权益、现金、持仓与建仓价）。"""
    import json as _json

    from app.analysis.etf_plan import STATE_PATH, ModelState

    path = state or STATE_PATH
    model = ModelState.load(path)
    if model.equity <= 0 and not model.holdings:
        typer.secho(
            f"还没有模型组合状态：{path}\n"
            "  先运行： python -m app.cli etf plan --equity 100000 --commit",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)
    typer.secho(f"\n模型组合状态 {path}", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  决策日 {model.as_of}   更新于 {model.updated_at}")
    typer.echo(f"  权益 {model.equity:,.2f} 元   现金 {model.cash:,.2f} 元")
    if model.holdings:
        typer.echo("\n  " + f"{'代码':8s} {'股数':>8s} {'建仓日':>12s} {'成本价':>8s} {'评分':>6s}")
        typer.echo("  " + "-" * 48)
        for code, holding in sorted(model.holdings.items()):
            typer.echo(
                f"  {code:8s} {holding.shares:>8d} {holding.entry_date.isoformat():>12s} "
                f"{holding.entry_price:>8.3f} {holding.score:>6.2f}"
            )
    else:
        typer.echo("  当前空仓")
    if json_out:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(
            _json.dumps(model.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        typer.secho(f"JSON 已导出：{json_out}", fg=typer.colors.GREEN)


reports_app = typer.Typer(help="ETF 与股票的每日收盘操作报告")
app.add_typer(reports_app, name="closing")


@reports_app.command("report")
def closing_report_cmd(
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    day: Annotated[str | None, typer.Option("--day", help="日报日期 YYYY-MM-DD")] = None,
    catch_up: Annotated[bool, typer.Option("--catch-up", help="按日程补记缺失日报及重试当天")] = False,
    asset: Annotated[Literal["etf", "stock"] | None, typer.Option("--asset", help="ETF 或股票独立日报")] = None,
) -> None:
    from datetime import date

    from app.analysis.closing_report import deliver, render, scheduled_tick, scoped_settings, tick

    settings = _settings(config)
    if catch_up and not asset:
        scheduled_tick(settings)
        return
    settings = scoped_settings(settings, asset)
    try:
        result = tick(settings, asset=asset) if catch_up else deliver(
            settings, date.fromisoformat(day) if day else None, recover=bool(asset), asset=asset)
    except (ValueError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    if result:
        typer.echo(render(result))


@reports_app.command("stock-replay")
def closing_stock_replay_cmd(
    start: Annotated[str, typer.Option("--start")],
    end: Annotated[str, typer.Option("--end")],
    cash: Annotated[float, typer.Option("--cash")] = 20_000,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    purpose: Annotated[str, typer.Option("--purpose", help="访问验证区间的预登记依据")] = "",
) -> None:
    import json
    from datetime import date

    from app.bt.closing_stock import replay

    try:
        result = replay(_settings(config), date.fromisoformat(start), date.fromisoformat(end), cash, purpose)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        app()
    except KeyboardInterrupt:
        typer.echo("\n已中断。")
        sys.exit(130)
