"""回归测试：配置文件写回的安全边界。

这一组测试防的是**"改一个字段，毁掉整份配置"**这一类事故。实测踩过两次：

1. **注释全丢**：`_add_codes` 早先用 `PyYAML` 的
   `yaml.safe_load` + `yaml.safe_dump` **全量重写** config.yaml。
   后果是**所有注释被抹掉**——用户在配置里写的解释
   （回撤推导、调度顺序依赖、为什么用 127.0.0.1 而不是 localhost）
   全部消失，而**没有任何报错**。

2. **时间被解析成整数**：`ruamel.yaml` round-trip 写出时不主动加引号，
   `update_time: 15:30` 未加引号；而 `load_settings` 走的 **PyYAML 是
   YAML 1.1**，会把 `15:30` 当成**六十进制整数** `15*60+30 = 930`。
   于是配置校验直接失败 6 个字段（`schedule.*_time`）。

两条都属于"看着成功了、其实是坏的"，所以必须有测试盯着。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = REPO_ROOT / "config.example.yaml"


class TestYamlSexagesimalTrap:
    """YAML 1.1 把 `HH:MM` 解析成六十进制整数——这是配置里最容易踩的坑。"""

    def test_unquoted_time_becomes_int(self) -> None:
        """**证明这个陷阱真实存在**（不是理论风险）。

        `15:30` 不加引号 -> `15 * 60 + 30 = 930`。
        """
        data = yaml.safe_load("update_time: 15:30")
        assert data["update_time"] == 930, (
            "PyYAML 是 YAML 1.1，未加引号的 HH:MM 会被解析成六十进制整数"
        )
        assert isinstance(data["update_time"], int)

    def test_quoted_time_stays_string(self) -> None:
        """加引号就安全。"""
        for text in ("update_time: '15:30'", 'update_time: "15:30"'):
            data = yaml.safe_load(text)
            assert data["update_time"] == "15:30"
            assert isinstance(data["update_time"], str)

    def test_int_to_hhmm_recovery(self) -> None:
        """被吃掉的整数能还原（`930` -> `'15:30'`）。"""
        assert _recover(930) == "15:30"
        assert _recover(965) == "16:05"
        assert _recover(960) == "16:00"

    def test_all_example_times_are_quoted(self) -> None:
        """`config.example.yaml` 里所有时间字段**必须**是字符串。

        这条直接看守模板文件——模板是所有人复制配置的起点，
        它写错等于让每个新用户都踩一次。
        """
        data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        schedule = data.get("schedule", {})
        time_keys = [
            "update_time", "news_time", "score_time",
            "sim_time", "plan_time", "report_time",
        ]
        for key in time_keys:
            value = schedule.get(key)
            assert value is not None, f"schedule.{key} 缺失"
            assert isinstance(value, str), (
                f"schedule.{key} 被解析成 {value!r}（{type(value).__name__}）："
                "HH:MM 必须加引号，否则 YAML 1.1 会当成六十进制整数"
            )
            assert _HHMM_PATTERN.match(value), f"schedule.{key}={value!r} 不是 HH:MM"

    def test_schedule_settings_accepts_example(self) -> None:
        """模板的时间能被 `ScheduleSettings` 正常校验（端到端）。"""
        from app.config import ScheduleSettings

        data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        sched = ScheduleSettings(**data["schedule"])
        assert sched.update_time == "15:30"
        assert sched.plan_time == "16:20"

    def test_schedule_settings_rejects_int(self) -> None:
        """传整数应当**明确报错**，而不是被悄悄接受。"""
        from app.config import ScheduleSettings

        with pytest.raises(Exception):  # noqa: B017 - pydantic ValidationError
            ScheduleSettings(update_time=930)  # type: ignore[arg-type]


class TestConfigWriterPreservesComments:
    """`_add_codes` 必须保留注释——这是用户手写配置的底线。"""

    def test_roundtrip_keeps_comments(self, tmp_path: Path) -> None:
        """round-trip 写回后注释仍在。"""
        from ruamel.yaml import YAML

        source = tmp_path / "cfg.yaml"
        source.write_text(
            "# 顶部说明\n"
            "schedule:\n"
            "  # 这条注释很重要\n"
            "  update_time: '15:30'\n"
            "watchlist:\n"
            "  stocks: ['600519']\n",
            encoding="utf-8",
        )
        yaml_rt = YAML()
        yaml_rt.preserve_quotes = True
        with source.open(encoding="utf-8") as fh:
            doc = yaml_rt.load(fh)
        doc["watchlist"]["stocks"].append("000001")
        with source.open("w", encoding="utf-8") as fh:
            yaml_rt.dump(doc, fh)

        text = source.read_text(encoding="utf-8")
        assert "# 顶部说明" in text, "顶部注释被抹掉了"
        assert "# 这条注释很重要" in text, "段内注释被抹掉了"
        assert "000001" in text

    def test_pyyaml_dump_loses_comments(self, tmp_path: Path) -> None:
        """**反证**：用 PyYAML 全量重写会丢注释（解释为什么要换 ruamel）。

        这条不是"测 bug"，而是把当初的错误固化成文档——
        避免有人图省事又改回 `yaml.safe_dump`。
        """
        source = tmp_path / "cfg.yaml"
        source.write_text("# 重要说明\nkey: value\n", encoding="utf-8")
        data = yaml.safe_load(source.read_text(encoding="utf-8"))
        source.write_text(yaml.safe_dump(data), encoding="utf-8")
        assert "# 重要说明" not in source.read_text(encoding="utf-8"), (
            "PyYAML 全量重写确实会丢注释——所以配置写回不能用它"
        )


class TestConfigExampleCoverage:
    """模板要覆盖代码里新增的配置节，否则用户升级后拿不到新功能。"""

    def test_example_has_risk_budget(self) -> None:
        data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        assert "risk_budget" in data
        assert "max_drawdown_tolerance" in data["risk_budget"]

    def test_example_has_plan_time(self) -> None:
        data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        assert "plan_time" in data["schedule"], "交易计划的调度时间必须写进模板"

    def test_example_has_trading_costs(self) -> None:
        data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        trading = data.get("trading", {})
        for key in (
            "stock_commission_rate",
            "stock_min_commission",
            "etf_min_commission",
            "fund_min_commission",
        ):
            assert key in trading, f"trading.{key} 缺失"


#: `HH:MM` 校验（与 `app.config._parse_hhmm` 的口径一致）
import re as _re  # noqa: E402

_HHMM_PATTERN = _re.compile(r"^\d{1,2}:\d{2}$")


def _recover(value: int) -> str:
    """把被六十进制解析吃掉的整数还原成 `HH:MM`。"""
    hh, mm = divmod(value, 60)
    return f"{hh:02d}:{mm:02d}"
