"""配置加载 / CLI / Web 冒烟测试。

覆盖：连接串拼接规则、环境变量覆盖、配置校验、CLI 命令可用性、
数据库连不上时的报错是否「可照做」、以及 Web 应用能否构建。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml

from app.config import (
    AppSettings,
    ConfigError,
    DatabaseSettings,
    find_config_file,
    load_settings,
    normalize_code,
)

# ---------------------------------------------------------------------------
# 连接串
# ---------------------------------------------------------------------------


class TestDsn:
    def test_dsn_format_matches_spec(self) -> None:
        """需求指定的格式：postgresql+psycopg://user:pass@host:port/db"""
        db = DatabaseSettings(host="localhost", port=5432, user="postgres", password="secret", database="ashare_fund")
        dsn = db.dsn()
        assert dsn.startswith("postgresql+psycopg://postgres:secret@localhost:5432/ashare_fund")

    def test_password_is_url_encoded(self) -> None:
        """口令里含 @ : / 等字符时必须转义，否则连接串会被解析错。"""
        db = DatabaseSettings(user="u", password="p@ss:w/rd", database="d")
        dsn = db.dsn()
        assert "p%40ss%3Aw%2Frd" in dsn
        assert "@localhost" in dsn

    def test_maintenance_dsn_uses_postgres_db(self) -> None:
        db = DatabaseSettings(database="ashare_fund", maintenance_db="postgres")
        assert "/postgres" in db.maintenance_dsn()

    def test_safe_dsn_masks_password(self) -> None:
        db = DatabaseSettings(user="postgres", password="supersecret", database="ashare_fund")
        assert "supersecret" not in db.safe_dsn()
        assert "***" in db.safe_dsn()

    def test_empty_user_rejected(self) -> None:
        with pytest.raises(ConfigError):
            DatabaseSettings(user="", password="x").dsn()


# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------


class TestSettingsLoading:
    def test_loads_from_yaml(self, tmp_path: Path) -> None:
        config = tmp_path / "config.yaml"
        config.write_text(
            yaml.safe_dump(
                {
                    "start_date": "2020-06-01",
                    "database": {"host": "127.0.0.1", "port": 5433, "user": "me", "password": "pw", "database": "db1"},
                    "watchlist": {"stocks": ["1", "600519.SH"], "funds": ["110022"]},
                    "data_sources": {"priority": ["baostock"], "request_interval_seconds": 1.5},
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        settings = load_settings(config)
        assert settings.start_date == "2020-06-01"
        assert settings.database.port == 5433
        assert settings.database.database == "db1"
        # 代码会被归一化成 6 位
        assert settings.watchlist.stocks == ["000001", "600519"]
        assert settings.data_sources.priority == ["baostock"]
        assert settings.data_sources.request_interval_seconds == 1.5
        assert settings.config_path == str(config)

    def test_missing_explicit_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="不存在"):
            load_settings(tmp_path / "nope.yaml")

    def test_require_true_without_file(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("AFC_CONFIG_FILE", raising=False)
        # 仓库根的 config.yaml 会被找到，因此把候选目录指到空目录
        monkeypatch.setattr("app.config.PROJECT_ROOT", tmp_path)
        with pytest.raises(ConfigError, match="config.example.yaml"):
            load_settings(None, require=True, cwd=tmp_path)

    def test_invalid_yaml_raises(self, tmp_path: Path) -> None:
        config = tmp_path / "bad.yaml"
        config.write_text("start_date: [unclosed\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="YAML"):
            load_settings(config)

    def test_non_mapping_yaml_raises(self, tmp_path: Path) -> None:
        config = tmp_path / "list.yaml"
        config.write_text("- a\n- b\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="映射"):
            load_settings(config)

    def test_start_date_must_be_iso(self, tmp_path: Path) -> None:
        config = tmp_path / "config.yaml"
        config.write_text(yaml.safe_dump({"start_date": "2020/06/01"}), encoding="utf-8")
        with pytest.raises(ConfigError, match="start_date"):
            load_settings(config)

    def test_start_date_cannot_be_future(self, tmp_path: Path) -> None:
        config = tmp_path / "config.yaml"
        config.write_text(yaml.safe_dump({"start_date": "2099-01-01"}), encoding="utf-8")
        with pytest.raises(ConfigError, match="不能晚于今天"):
            load_settings(config)

    def test_schedule_time_validation(self) -> None:
        from app.config import ScheduleSettings

        with pytest.raises(ValueError):
            ScheduleSettings(update_time="25:00")
        with pytest.raises(ValueError):
            ScheduleSettings(score_time="1600")
        # 顺带验证 "9:5" 这种松散写法会被规范化成 09:05。
        # 注意用 update_time 而不是 report_time：report_time 有"必须晚于
        # 行情同步/评分/模拟仓"的顺序约束，设成 9:05 会被顺序校验拦下
        # （那是**正确**行为，见 test_schedule_order_is_enforced）。
        assert ScheduleSettings(update_time="9:5").at("update") == (9, 5)

    def test_schedule_order_is_enforced(self) -> None:
        """任务顺序写错必须被拦住。

        为什么这条重要：模拟仓推进若早于市场评分，它每天都在用**昨天**的
        市场状态做决策，而且不会报错——只是结果悄悄变错。
        这种错最难发现，所以配置层直接拦住。
        """
        from app.config import ScheduleSettings

        # 模拟仓早于评分 -> 拒绝
        with pytest.raises(ValueError, match="顺序"):
            ScheduleSettings(sim_time="15:00")
        # 行情同步晚于评分 -> 拒绝
        with pytest.raises(ValueError, match="顺序"):
            ScheduleSettings(update_time="16:30")
        # 消息面晚于日报 -> 拒绝（日报默认 18:10，取 19:00 才会越过它）
        with pytest.raises(ValueError, match="消息面"):
            ScheduleSettings(news_time="19:00")
        # 合法顺序 -> 通过
        ok = ScheduleSettings(
            update_time="15:30", score_time="16:00",
            news_time="16:05", sim_time="16:15", report_time="18:10",
        )
        assert ok.at("sim") == (16, 15)

    def test_defaults_are_sane(self) -> None:
        settings = AppSettings()
        assert settings.start_date == "2018-01-01"
        assert settings.timezone == "Asia/Shanghai"
        assert settings.database.pool_size == 5
        assert settings.database.max_overflow == 10
        assert settings.scoring.attack_threshold == 70
        assert settings.scoring.defend_threshold == 40
        assert settings.strategy.rebalance_every_trading_days == 20
        assert settings.strategy.rebalance_drift_threshold == 0.15
        assert settings.web.host == "127.0.0.1"  # 只监听本机

    def test_execution_defaults_are_conservative(self) -> None:
        """F02/F06：出场与闸门的默认值必须偏保守（回退开关都在配置里）。"""
        settings = AppSettings()
        assert settings.execution.min_risk_reward == 1.5
        assert settings.execution.take_profit_ladder == [(3.0, 0.33), (6.0, 0.33)]
        assert settings.execution.stop_atr_multiple["stock"] == 1.5
        assert settings.execution.stop_atr_multiple["long_term_fund"] == 6.0
        assert settings.execution.trend_gate_enabled is True
        assert settings.execution.overheat_action == "reject"
        # 温度硬闸门在有效性验证通过前默认关闭（F08-5）
        assert settings.execution.temperature_gate_enabled is False
        # 三档现金预算合计必须能与权益/固收凑成 1
        assert settings.scoring.cash_by_regime["defend"] == 0.25
        assert settings.risk_budget.max_positions == 12
        assert settings.simulation.cash_annual_yield == 0.0

    def test_daily_report_runs_after_1800(self) -> None:
        """用户要求：日报 18 点后才产出（默认配置与示例配置都要守住）。"""
        from app.config import AppSettings, ScheduleSettings

        assert AppSettings().schedule.at("report") >= (18, 0)
        assert ScheduleSettings().at("report") >= (18, 0)

    def test_watchlist_asset_type_lookup(self) -> None:
        from app.config import WatchlistSettings

        watch = WatchlistSettings(stocks=["000001"], etfs=["510300"], funds=["110022"], indices=["000300"])
        assert watch.asset_type_of("000001") == "stock"
        assert watch.asset_type_of("510300") == "etf"
        assert watch.asset_type_of("110022") == "fund"
        assert watch.asset_type_of("000300") == "index"
        assert watch.all_codes() == ["000001", "510300", "110022", "000300"]

    def test_find_config_file_prefers_explicit(self, tmp_path: Path) -> None:
        explicit = tmp_path / "custom.yaml"
        explicit.write_text("start_date: '2020-01-01'\n", encoding="utf-8")
        assert find_config_file(explicit) == explicit


class TestAdjustRule:
    """复权口径必须在「写库」和「读库」两边一致（曾经因为不一致导致 ETF 回测静默失败）。"""

    def test_index_is_never_adjusted(self) -> None:
        from app.config import adjust_for_asset

        # 指数没有分红，none 是唯一正确口径
        assert adjust_for_asset("index", "qfq") == "none"
        assert adjust_for_asset("index", "hfq") == "none"

    def test_etf_follows_configured_value(self) -> None:
        """M-12：ETF 有年度分红，按配置走复权（早先是与指数一起强制 none）。"""
        from app.config import adjust_for_asset

        assert adjust_for_asset("etf", "qfq") == "qfq"
        assert adjust_for_asset("etf", "hfq") == "hfq"
        assert adjust_for_asset("etf", "none") == "none"

    def test_stock_and_fund_use_configured_value(self) -> None:
        from app.config import adjust_for_asset

        assert adjust_for_asset("stock", "qfq") == "qfq"
        assert adjust_for_asset("stock", "hfq") == "hfq"
        assert adjust_for_asset("stock", "none") == "none"
        assert adjust_for_asset("fund", "qfq") == "qfq"

    def test_every_watchlist_asset_has_a_defined_adjust(self, settings) -> None:
        """自选池里每个标的都能推导出明确口径（防止新增资产类型时漏配）。"""
        from app.config import adjust_for_asset

        # M-12：ETF(510300) 从 none 改为按配置（默认 qfq）；指数(000300) 仍为 none
        expected = {"000001": "qfq", "600519": "qfq", "510300": "qfq", "000300": "none"}
        for code, want in expected.items():
            asset_type = settings.watchlist.asset_type_of(code)
            assert adjust_for_asset(asset_type, settings.strategy.adjust) == want, code


class TestEnvironmentOverride:
    def test_env_overrides_password(self, tmp_path: Path, monkeypatch) -> None:
        """口令不写进 YAML，改用环境变量提供（推荐做法）。"""
        config = tmp_path / "config.yaml"
        config.write_text(
            yaml.safe_dump({"database": {"user": "postgres", "password": "", "database": "ashare_fund"}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("AFC_DATABASE__PASSWORD", "from-env")
        settings = load_settings(config)
        assert settings.database.password == "from-env"
        assert "from-env" in settings.database.dsn()

    def test_env_overrides_nested_list(self, tmp_path: Path, monkeypatch) -> None:
        config = tmp_path / "config.yaml"
        config.write_text(yaml.safe_dump({"data_sources": {"priority": ["akshare"]}}), encoding="utf-8")
        monkeypatch.setenv("AFC_DATA_SOURCES__PRIORITY", '["baostock","akshare"]')
        settings = load_settings(config)
        assert settings.data_sources.priority == ["baostock", "akshare"]

    def test_explicit_override_beats_yaml(self, tmp_path: Path) -> None:
        config = tmp_path / "config.yaml"
        config.write_text(yaml.safe_dump({"start_date": "2018-01-01"}), encoding="utf-8")
        settings = load_settings(config, start_date="2019-05-05")
        assert settings.start_date == "2019-05-05"


# ---------------------------------------------------------------------------
# 示例配置文件
# ---------------------------------------------------------------------------


class TestExampleConfig:
    def test_example_config_is_valid(self) -> None:
        """config.example.yaml 必须能被真实加载（避免模板与代码脱节）。"""
        example = Path(__file__).resolve().parent.parent / "config.example.yaml"
        assert example.is_file(), "缺少 config.example.yaml"
        settings = load_settings(example)
        assert settings.database.database == "ashare_fund"
        assert settings.watchlist.stocks, "示例里应有股票"
        assert settings.watchlist.funds, "示例里应有基金"
        assert settings.data_sources.priority
        assert settings.schedule.update_time == "15:30"
        assert settings.schedule.score_time == "16:00"
        assert settings.schedule.report_time == "18:10"

    def test_example_config_has_no_real_password(self) -> None:
        example = Path(__file__).resolve().parent.parent / "config.example.yaml"
        data = yaml.safe_load(example.read_text(encoding="utf-8"))
        assert not data["database"].get("password"), "模板里不能预置真实口令"


# ---------------------------------------------------------------------------
# 迁移脚本
# ---------------------------------------------------------------------------


class TestMigrations:
    def test_discover_migrations_ordered(self) -> None:
        from app.db import discover_migrations

        migrations = discover_migrations()
        assert migrations, "migrations 目录下应有脚本"
        versions = [v for v, _ in migrations]
        assert versions[0] == "001_init"
        assert versions == sorted(versions)

    def test_init_sql_contains_all_required_tables(self) -> None:
        sql = (Path(__file__).resolve().parent.parent / "migrations" / "001_init.sql").read_text(encoding="utf-8")
        for table in (
            "instruments",
            "trade_calendar",
            "daily_bars",
            "fund_nav",
            "sync_state",
            "portfolio",
            "trades",
            "signals",
            "market_score",
            "daily_reports",
            "schema_version",
        ):
            assert f"CREATE TABLE IF NOT EXISTS {table}" in sql, f"缺少建表语句：{table}"
        # 金额/净值必须是 NUMERIC，不能用浮点
        assert "NUMERIC(20,6)" in sql
        assert "FLOAT" not in sql.upper().replace("FLOATING", "")
        # 主键类型
        assert "BIGINT GENERATED BY DEFAULT AS IDENTITY" in sql

    def test_sql_statement_splitter(self) -> None:
        from app.db import _split_sql_statements

        sql = """
        -- 注释里的分号 ; 不应切开
        CREATE TABLE t (a INT, b TEXT DEFAULT 'x;y');
        INSERT INTO t VALUES (1, 'a''b');
        """
        statements = _split_sql_statements(sql)
        assert len(statements) == 2
        assert statements[0].startswith("CREATE TABLE t")
        assert "'a''b'" in statements[1]

    def test_splitter_handles_trailing_statement_without_semicolon(self) -> None:
        from app.db import _split_sql_statements

        assert _split_sql_statements("SELECT 1") == ["SELECT 1"]
        assert _split_sql_statements("") == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCli:
    def test_help_works(self) -> None:
        from typer.testing import CliRunner

        from app.cli import app

        result = CliRunner().invoke(app, ["--help"])
        assert result.exit_code == 0
        for command in (
            "init-db",
            "migrate",
            "doctor",
            "add-stock",
            # ETF-only（2026-11-23）：add-fund / fund-screen / fund-test 已删，
            # 新增 add-etf / add-index 两个场内标的登记命令。
            "add-etf",
            "add-index",
            "sync",
            "backfill",
            "update",
            "score",
            "report",
            "web",
            "backtest",
            "status",
            "quality",
            "portfolio",
            "advice",
            "buy",
            "sell",
            "scheduler",
            "watchlist",
        ):
            assert command in result.stdout, f"CLI 缺少命令：{command}"

    def test_version(self) -> None:
        from typer.testing import CliRunner

        from app.cli import app

        result = CliRunner().invoke(app, ["--version"])
        assert result.exit_code == 0
        assert "ashare-fund-copilot" in result.stdout

    def test_db_failure_message_is_actionable(self, tmp_path: Path, monkeypatch) -> None:
        """连不上数据库时，报错要带驱动、排查建议，且**绝不能泄露口令**。"""
        from typer.testing import CliRunner

        from app.cli import app

        config = tmp_path / "config.yaml"
        config.write_text(
            yaml.safe_dump(
                {
                    "database": {
                        "host": "127.0.0.1",
                        "port": 1,  # 该端口不会有 PostgreSQL
                        "user": "nobody",
                        "password": "super-secret-pw",
                        "database": "ashare_fund",
                        "connect_timeout": 2,
                    }
                }
            ),
            encoding="utf-8",
        )
        # CLI 把 --config 写进**进程级** AFC_CONFIG_FILE（app/cli.py:61/147，产品行为）。
        # 先经 monkeypatch 登记原值，teardown 才还原；否则这个 port=1 的临时配置会
        # 留给后续所有 load_settings()（引擎缓存被 dispose() 清空后必然踩到）。
        monkeypatch.setenv("AFC_CONFIG_FILE", str(config))
        result = CliRunner().invoke(app, ["doctor", "--config", str(config)])
        output = result.stdout + (result.stderr if result.stderr_bytes else "")

        assert result.exit_code != 0, "连不上数据库时不应报告成功"
        assert "postgresql+psycopg" in output, "必须写出使用的驱动/方言"
        assert "排查建议" in output, "必须给出可照做的排查步骤"
        assert "AFC_DATABASE__PASSWORD" in output, "应提示可用环境变量提供口令"
        assert "super-secret-pw" not in output, "口令绝不能出现在任何输出里"
        assert "***" in output, "连接串里的口令必须脱敏"

    def test_bad_date_argument(self, tmp_path: Path, monkeypatch) -> None:
        """日期格式错误必须立刻报错，且不因为要连数据库而卡住。"""
        from typer.testing import CliRunner

        from app.cli import app

        config = tmp_path / "config.yaml"
        # 故意指向不可用的数据库：若命令在解析日期前就去连库，这个测试会失败（这正是要防的）
        config.write_text(
            yaml.safe_dump(
                {"database": {"host": "127.0.0.1", "port": 1, "user": "nobody", "password": "x", "connect_timeout": 2}}
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("AFC_CONFIG_FILE", str(config))

        result = CliRunner().invoke(app, ["sync", "--as-of", "2024/01/01"])
        output = result.stdout + (result.stderr if result.stderr_bytes else "")
        assert result.exit_code != 0
        assert "YYYY-MM-DD" in output


# ---------------------------------------------------------------------------
# Web
# ---------------------------------------------------------------------------


class TestWebApp:
    def test_create_app_and_health(self, settings: AppSettings, monkeypatch) -> None:
        pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient

        from app.web import routes
        from app.web.app import create_app

        # 让数据库相关调用返回空结果，避免依赖真实 PostgreSQL
        monkeypatch.setattr(routes, "safe", lambda fn, default=None: default)
        app = create_app(settings)
        client = TestClient(app)
        response = client.get("/api/health")
        assert response.status_code == 200
        payload = response.json()
        assert "version" in payload

    def test_templates_are_read_as_utf8(self, settings: AppSettings) -> None:
        """模板加载器必须按 UTF-8 读取，否则 Windows 中文环境下会乱码。

        旧看板模板（含 base.html）已删除，这里只校验加载器的编码设置——
        这正是当初“导航栏中文变乱码”的根因，必须守住。
        """
        pytest.importorskip("fastapi")
        from app.web import routes

        templates = routes.build_templates()
        assert templates.env.loader.encoding == "utf-8"

    def test_legacy_pages_redirect_to_app(self, settings: AppSettings, monkeypatch) -> None:
        """旧看板页面已全部退役：GET 这些路径应 308 跳转到 /app/，而非渲染。"""
        pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient

        from app.web import routes
        from app.web.app import create_app

        monkeypatch.setattr(routes, "safe", lambda fn, default=None: default)
        client = TestClient(create_app(settings))
        for path in (
            "/",
            "/positions",
            "/market",
            "/signals",
            "/score",
            "/backtest",
            "/reports",
            "/settings",
            "/sim",
            "/sim/journal",
            "/sim/position",
            "/pick",
            "/plan",
        ):
            response = client.get(path, follow_redirects=False)
            assert response.status_code in (307, 308), (
                f"{path} 应重定向到 /app/，实际 {response.status_code}"
            )
            assert response.headers.get("location", "").endswith("/app/"), (
                f"{path} 重定向目标异常：{response.headers.get('location')}"
            )

    def test_unknown_template_raises(self) -> None:
        """引用不存在的模板必须报错（TemplateNotFound），而不是静默返回空。"""
        pytest.importorskip("fastapi")
        from jinja2 import TemplateNotFound

        from app.web import routes

        templates = routes.build_templates()
        with pytest.raises(TemplateNotFound):
            templates.get_template("不存在的模板.html")


def test_logger_disables_async_sink_under_pytest() -> None:
    """测试环境下日志不能走后台线程写文件。

    pytest 会在用例结束后关闭捕获的 stderr；若 loguru 的 sink 还在异步写它，
    就会刷出 `ValueError: I/O operation on closed file`，把真正的失败埋掉。
    """
    from app.utils.logger import _running_under_pytest

    assert _running_under_pytest() is True, "pytest 环境下应被识别出来"


def test_logger_is_idempotent(tmp_path) -> None:
    """重复 setup_logger 不应重复添加 sink。"""
    from app.utils import logger as logger_module

    logger_module.reset_logger()
    try:
        first = logger_module.setup_logger(tmp_path, "INFO", console=False)
        handlers_after_first = len(first._core.handlers) if hasattr(first, "_core") else 0
        second = logger_module.setup_logger(tmp_path, "INFO", console=False)
        assert first is second, "应返回同一个 logger"
        assert (len(second._core.handlers) if hasattr(second, "_core") else 0) == handlers_after_first, (
            "重复调用不应重复注册 sink"
        )
        # 应真的写出日志文件（编码为 UTF-8，中文不乱码）
        second.info("编码自检中文消息")
        second.complete()
        log_files = list(tmp_path.glob("app_*.log"))
        assert log_files, "应生成日志文件"
        assert "编码自检中文消息" in log_files[0].read_text(encoding="utf-8")
    finally:
        logger_module.reset_logger()


def test_date_helper_used_by_cli() -> None:
    """CLI 的日期解析接受 YYYY-MM-DD。"""
    from app.cli import _parse_date

    assert _parse_date("2024-01-05") == date(2024, 1, 5)
    assert _parse_date(None) is None


def test_codes_parser() -> None:
    from app.cli import _parse_codes

    assert _parse_codes("000001,600519") == ["000001", "600519"]
    assert _parse_codes("1,  600519.SH ") == ["000001", "600519"]
    assert _parse_codes(None) is None


def test_normalize_code_used_by_cli() -> None:
    assert normalize_code("sz000001") == "000001"
