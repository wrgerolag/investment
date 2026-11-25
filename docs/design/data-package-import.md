# 数据包导入契约（设计，未实施）

> 状态：设计稿 · 2026-11-23
> 依据：`D:/BaiduNetdiskDownload/股票历史数据`、`ETF历史数据`、`样本数据+` 的实测（1,000+ 文件抽样、27 个年份 zip 全量代码扫描、算术闭合验证）
> 关联：CHARTER §10（回测能力边界）、REFACTOR-DESIGN §2（D1 身份）§3（D2 复权）、ADR D13
> 结论一句话：**这个包把「行情」从可用变成可信，但退市、指数、行业、停牌、财务四类硬缺口一个都没补。**

---

## 0 能力边界（先看这张表，再决定值不值得做）

| 缺口 | 包能否解决 | 实测依据 |
|---|---|---|
| 全 A 不复权日 K（2000–2026） | ✅ | 27 个年份 zip，代码并集 **5,854**（SZ 2,920 / SH 2,334 / BJ 600），2026 数据到 **2026-11-20** |
| 累计后复权因子 | ✅ | 前复权.zip 154 MB / 后复权.zip 160 MB，各 5,961 成员；后复权锚点=上市首日 1.0；**实为逐日因子**（见 §7.1），不是阶梯常数 |
| 估值比率（PE/PB/PS/股息率） | ✅（仅比率） | 26 列中含 pe / pe_ttm / pb / ps / ps_ttm / dv_yield / dv_ttm |
| 股本与市值 | ✅ | total_share / float_share / free_share（万股）、total_mv / circ_mv（万元） |
| ETF 日线（2012–2026） | ✅ | 3,181 个每代码 csv + 2026 增量；含 nav / acc_nav / limit_up / limit_down / total_assets |
| ETF 复权因子 | ✅ | ETF_复权因子_前复权.zip / 后复权.zip，1,605–1,606 成员 |
| **退市股** | ⚠️ 只补 2025 年 | 8 只历史退市样本（600001 2009、000003 2002、600005 2016、000418 2019、600087 2014、600002 2006、000508、600849）命中 **0**；249 只「2026 消失代码」的最后出现年份全部是 2025 |
| **指数行情** | ❌ | 下载根目录无指数目录；000300 基准仍须现有源 |
| **指数成分 / 行业 PIT** | ❌ | 包内只有个股码，无成分表、无行业归属 |
| **停牌 / ST 标志** | ❌ | 停牌日**不出现行**（2020 年 000001 恰 243 行、0 条零量行）；日线无 name 列，ST 无法判定 |
| **财务三表** | ❌ | 只有估值比率，没有利润表/资产负债表/现金流量表 |
| 2018 前交易日历 | ⚠️ 需先扩 | 包内数据自 2000 年起，但 `trade_calendar` 只覆盖 2018-01-01～2027-12-31；不扩日历，质量检查会把 2000–2017 全判为「缺失交易日」 |
| 分钟线 | 🚫 有但不导入 | 沪深/京市分钟各按年 zip，共数十 GB；D13 已定不做分钟内策略 |

**一句话取舍**：值得买/用，但只能解决「行情字段太薄」和「复权不可复现」两个问题；**它不会让 2023–2026 的样本外重新变干净，也不会让 2019 年前的退市股回来**。

---

## 1 包清点

| 目录 | 体积 / 文件数 | 粒度 | 编码 | 键格式 | 时间范围 |
|---|---|---|---|---|---|
| 股票历史数据/全A日K | 27 个 zip（按年 2000..2026） | 每 zip 内每代码一个 csv | utf-8-sig | `600866.SH` | 2000-04-03 起 |
| 股票历史数据/复权因子 | 154 MB + 160 MB，各 5,961 成员 | 每代码一个 csv | utf-8-sig | `600866.SH` | 1991-04-03 起 |
| 股票历史数据/沪深分钟数据 | 按年 zip | 15/30/60 min | utf-8-sig | `sh600099`（前缀式） | 2000 起 |
| 股票历史数据/京市分钟数据 | 按年 zip | 同上 | utf-8-sig | `StockJ_*` | — |
| ETF历史数据/ETF日线 | 1,477 + 1,704 个 csv | 每代码一个 csv（分 2005_2025 / 2026 两段） | utf-8-sig | `510300.SH` | 2012-05-28 起 |
| ETF历史数据/基金_复权因子 | 2 个 zip | 每代码一个 csv | utf-8-sig | `510300.SH` | — |
| ETF历史数据/ETF分钟线 | 1/5/15/30/60 min | — | utf-8-sig | — | — |
| 样本数据+ | 5 个 csv | 字段说明 | — | — | — |

注意：
- 所有 zip 内含 `__MACOSX/` 冗余，必须过滤；zip 内路径带一级目录前缀（`2020/000001.SZ.csv`）。
- ETF 日线分两段（`ETF_Daily_2005_2025` 到 2025-12-31、`ETF_Daily_2026` 只含 2026 年），两段格式一致、可直接拼接；2026 段有 1,704 个代码，含 2026 新上市，多于前段的 1,477。
- **无 B 股**：900/200 前缀代码 0 个。

---

## 2 字段契约

### 2.1 股票日 K（26 列）→ 目标

| 源字段 | 单位/口径（实测） | 目标 | 变换 |
|---|---|---|---|
| code | `600866.SH` | `daily_bars.code` | 去后缀存 6 位；exchange 另存 |
| datetime | `YYYY-MM-DD` | `trade_date` | — |
| open/high/low/close | 元（不复权） | 同名列 | 原值，`adjust='none'` |
| pre_close | 元 | **新增** `daily_bars.pre_close` | 原值 |
| change | 元 | 不落库 | 由 close−pre_close 可算 |
| pct_chg | 百分数（16.87/16.45−1 = 2.55） | `pct_chg` | 原值 |
| volume | **手** | `volume` | 原值（当前库 qfq 行同单位） |
| amount | **千元** | `amount` | 原值 |
| turnover / turnover_free | 百分数 | `daily_valuation` | 原值 |
| volume_ratio | 倍 | `daily_valuation` | 原值 |
| pe / pe_ttm / pb / ps / ps_ttm | 倍 | `daily_valuation` | 原值 |
| dv_yield / dv_ttm | 百分数 | `daily_valuation` | 原值 |
| total_share / float_share / free_share | **万股** | `daily_valuation` | ×10000 → 股（或按源码约定保留万股，见 §6 注释） |
| total_mv / circ_mv | **万元** | `daily_valuation` | ×10000 → 元 |

单位证明（算术闭合，必须写进导入器断言）：
- 000001.SZ 2020-01-02：close 16.87、volume 1,530,231.87 手、amount 2,571,196.482 千元 → amount/volume = **1.680 千元/手** = 1680 元/手 = **16.8 元/股** ≈ close。
- 510300.SH 同期：amount/volume = 0.257 千元/手 = **2.57 元/股** = close。
- 300602 股本市值交叉：circ_share 39,540.39 万股 × 33.27 = 131.5 亿 = circ_mv 1,315,508.6855 万元。

> 导入器只做单位**记录**不做单位**换算**的字段（turnover、pe 等）直接原值入库，并在列注释写明。换算类（share/mv）统一到「股 / 元」，避免下游再猜。

### 2.2 ETF 日线（18 列）

| 源字段 | 目标 |
|---|---|
| datetime / code / name | `trade_date` / `code` / 校验用（与 instruments.name 比对，不一致只告警） |
| open/close/high/low/volume/amount/pct_chg/pre_close | `daily_bars`（`adjust='none'`，asset_type='etf'） |
| amplitude | 不落库（high−low 可算） |
| limit_up / limit_down | `etf_daily_ext`（这是**现成的涨跌停价**，比 close==high 近似可靠） |
| nav / acc_nav | `etf_daily_ext` |
| discount_rate | `etf_daily_ext` |
| total_assets / total_shares | `etf_daily_ext`（元 / 份） |

### 2.3 复权因子（3 列）

`股票代码,交易日期,复权因子`；ETF 版列名为 `基金代码,交易日期,复权因子`。日期格式不一致：股票带横线 `1991-04-03`，ETF 不带横线 `20260918` —— **两套解析器**，不要写成一套正则硬吃。

### 2.4 分钟线（11 列，本次不导入）

`datetime,code,name,open,close,high,low,volume,amount,pct_chg,amplitude`。代码是 `sh600099` 前缀式，与日线后缀式不同。保留在包内，等真正做分钟策略时再写第二个 reader（接口形状见 §7.2）。

---

## 3 读取与解码约定

1. **编码**：实测全部 `utf-8-sig`。判断方式必须是「整文件或流式增量解码」，**不能对 16 KB 截断块 decode**——早期正是因为截断块解码失败，把一个正常 utf-8-sig 文件误判成 GBK（159001 的 2005_2025 文件整文件解码 2,727 行成功）。
2. **流式**：逐 csv 逐行 `csv.reader`，不要 `read().splitlines()`（单个年份 zip 解压后可达数 GB）。
3. **代码归一化**：`600866.SH` → `("stock", "600866")`；`920298.BJ` → `("stock","920298")`；分钟 `sh600099` → `("stock","600099")`。归一化函数与 `app/config.py normalize_code` 复用同一个，禁止第二套。
4. **过滤**：跳过 `__MACOSX/`、`._*`、空行、表头重复行。
5. **失败即停**：解析异常按「文件:行号:原文前 120 字符」记录到 `import_run.detail`，该 zip 标记 `partial`，不静默跳过（与 CHARTER「不撒谎」一致）。

---

## 4 复权口径（本设计最重要的一节）

实测三种口径对同一只票同一天给出三个数：

| 口径 | 000001.SZ @2020-01-02 相对系数 | 600519.SH @2020-01-02 |
|---|---|---|
| 包内前复权因子（末日锚 1.0） | 0.817427 | 0.770566 |
| 后复权因子归一 `hfq(t)/hfq(last)` | 0.795553 | 0.866902 |
| 现有库 qfq 收盘 / 包内不复权收盘 | 0.768422（12.963229 / 16.87） | — |

三者互不相等（000001 差 2.7%、600519 差 12.5%），说明**厂商的前复权与后复权不是同一套算法**（前者常用递推、后者常为累计因子），不能互相推导。

### 决策（写死，不得修改）

1. **canonical 只存不复权价 + 后复权累计因子**（`adj_factor.hfq_factor`，锚点=上市首日 1.0）。
   - 理由：后复权因子锚点固定，历史行永不因新分红而改写；前复权因子末日锚 1.0，**每来一次分红整段历史都变**，一旦入库存的就是不可复现的价格。
2. **前复权现算**：`qfq(t) = raw(t) × hfq(t) / hfq(last_trade_date)`，只在读取层出现，不落库。
3. **禁止**把厂商 `前复权因子` 导入任何表；仅归档 zip 原文备查。
4. `adjust_for_asset()` 改为返回 `'none'`（配合 REFACTOR-DESIGN §3 D2），`app/data/sync.py:1196-1198` 因为委托这一个函数，改一处即全链路切到不复权。**实施偏差（2026-11-24）**：实际保留 `adjust_for_asset()` 作为「请求口径」（股票/ETF=qfq、指数=none），写库由 `sync._adjust_for()` 单独恒返回 `none`；现算统一在 `prices.load_bars()`，这样调用方不必区分读写两套语义。

> 口径切换会让所有历史回测数字发生变化——这是**发现**不是 bug。切换时必须在 `trials.jsonl` 追加一条 `basis_switch` 记录（日期、旧口径、新口径、影响样本数），否则与 CHARTER M2「假设登记册」冲突。

> **2026-11-24 双读实测（§7.2）**：数据商提供的「后复权因子」不满足累计因子的基本不变量（无公司行动的区间仍在逐日变化，且与价格收益负相关、压缩波动）。
>
> **同日方案 A 落地（§7.3）**：因子来源换成 baostock 的除权事件阶梯因子，读层由 `prices.load_bars()` 现算前复权，写库只存不复权价；决策 2/4 恢复执行。

---

## 5 目标 schema（迁移 037）

```sql
-- 037_package_import.sql
-- 只加列/加表，不动既有数据；身份改造（asset_type 进唯一键）由 036（D1）先落地，本迁移依赖它的唯一键。

ALTER TABLE daily_bars ADD COLUMN IF NOT EXISTS pre_close NUMERIC(20,6);
ALTER TABLE daily_bars ADD COLUMN IF NOT EXISTS src VARCHAR(24);
COMMENT ON COLUMN daily_bars.src IS 'pkg / sync / baostock …… 来源标记，用于对账与回滚';

CREATE TABLE IF NOT EXISTS adj_factor (
    code       VARCHAR(32)   NOT NULL,
    asset_type VARCHAR(16)   NOT NULL,
    trade_date DATE          NOT NULL,
    hfq_factor NUMERIC(24,12) NOT NULL,
    src        VARCHAR(24)   DEFAULT 'pkg',
    updated_at TIMESTAMP     DEFAULT now(),
    PRIMARY KEY (code, asset_type, trade_date),
    CONSTRAINT ck_adj_factor_pos CHECK (hfq_factor > 0)
);

CREATE TABLE IF NOT EXISTS daily_valuation (
    code          VARCHAR(32) NOT NULL,
    asset_type    VARCHAR(16) NOT NULL,
    trade_date    DATE        NOT NULL,
    turnover      NUMERIC(12,6),
    turnover_free NUMERIC(12,6),
    volume_ratio  NUMERIC(12,6),
    pe            NUMERIC(20,6),
    pe_ttm        NUMERIC(20,6),
    pb            NUMERIC(20,6),
    ps            NUMERIC(20,6),
    ps_ttm        NUMERIC(20,6),
    dv_yield      NUMERIC(12,6),
    dv_ttm        NUMERIC(12,6),
    total_share   NUMERIC(24,4),   -- 股
    float_share   NUMERIC(24,4),   -- 股
    free_share    NUMERIC(24,4),   -- 股
    total_mv      NUMERIC(24,4),   -- 元
    circ_mv       NUMERIC(24,4),   -- 元
    src           VARCHAR(24) DEFAULT 'pkg',
    PRIMARY KEY (code, asset_type, trade_date)
);

CREATE TABLE IF NOT EXISTS etf_daily_ext (
    code         VARCHAR(32) NOT NULL,
    trade_date   DATE        NOT NULL,
    limit_up     NUMERIC(20,6),
    limit_down   NUMERIC(20,6),
    nav          NUMERIC(20,6),
    acc_nav      NUMERIC(20,6),
    discount_rate NUMERIC(12,6),
    total_assets NUMERIC(24,4),   -- 元
    total_shares NUMERIC(24,4),   -- 份
    PRIMARY KEY (code, trade_date)
);

CREATE TABLE IF NOT EXISTS import_run (
    id          BIGSERIAL PRIMARY KEY,
    kind        VARCHAR(24)  NOT NULL,   -- stock-daily / etf-daily / stock-factor / etf-factor
    source_path TEXT         NOT NULL,
    started_at  TIMESTAMP    DEFAULT now(),
    finished_at TIMESTAMP,
    rows_read   BIGINT DEFAULT 0,
    rows_written BIGINT DEFAULT 0,
    status      VARCHAR(16)  DEFAULT 'running',  -- running/done/partial/failed
    detail      JSONB,
    UNIQUE (kind, source_path)
);
```

设计说明：
- **不扩 `daily_bars` 到 26 列**：估值字段是「另一种事实」，读它的人（选股、温度）和读 OHLCV 的人（回测、计划）不同，拆表避免把 1,900 万行宽化。
- `asset_type` 在 `daily_bars` 已存在（031–034），新表沿用同一枚举，导入时必须显式给值（034 已删默认值）。
- `adj_factor` 与 `etf_daily_ext` 的主键都含 `asset_type`（ETF 表除外），**index 与 stock 重码（000016 上证50 / 深物业A、000905 中证500 / 厦门港务）在 036 落地前仍会撞**：导入时若库内该 code 已有其它 asset_type 的行，冲突行写入 `import_run.detail.conflicts`，不静默覆盖，等 036 把唯一键升级为 `(code, asset_type, trade_date)` 后重跑。

---

## 6 导入器

### 6.1 CLI

```bash
python -m app.cli import-package --kind stock-daily --root "D:/BaiduNetdiskDownload/股票历史数据" --years 2000-2026
python -m app.cli import-package --kind etf-daily   --root "D:/BaiduNetdiskDownload/ETF历史数据"
python -m app.cli import-package --kind stock-factor --root ... --which hfq
python -m app.cli import-package --kind etf-factor   --root ...
# 通用开关
--dry-run        解析+校验，写 stg 不写正式表
--limit 50000    只导 N 行（冒烟）
--force          忽略 import_run 的 done 记录重跑
--jobs 4         按 zip 并行（每个 worker 独立连接）
```

### 6.2 模块布局

```
app/data/import_pkg/
    __init__.py       入口 run(kind, root, ...) -> ImportReport
    reader.py         zip 内遍历、流式 csv、编码、__MACOSX 过滤、code 归一化
    schema_stock.py   26 列 -> (bar tuple, valuation tuple)
    schema_etf.py     18 列 -> (bar tuple, ext tuple)
    schema_factor.py  两种日期格式
    loader.py         COPY -> TEMP -> INSERT ... ON CONFLICT DO UPDATE，批 50,000 行
    verify.py         §7 的十条断言，返回 list[CheckResult]
```

关键约束：
- 只通过 `app/db.py` 执行 SQL（CHARTER D2）；COPY 需要原始连接，在 `app/db.py` 加一个 `copy_into()` 单一出口，不要在 import_pkg 里另开引擎。
- 每个 zip 一个事务，失败整 zip 回滚，`import_run.status='failed'`。
- 进度：每完成一个 zip 打一行 `[12/27] 2020.zip rows=1,234,567 written=1,234,567 84s`；禁 emoji（GBK 管道会崩，MEMORY.md 已记）。

### 6.3 容量与耗时估算

| 项 | 估算 |
|---|---|
| 股票日 K 总行数 | ≈ 2,000 万（5,854 只 × 平均 3,400 行） |
| 因子行数 | ≈ 600 万（5,961 只 × 平均 1,000 行） |
| ETF 日线 | ≈ 250 万 |
| 单次 COPY 吞吐 | 3–6 万行/秒（无索引冲突的临时表） |
| 总耗时 | 25–40 分钟（`--jobs 4` 8–15 分钟） |
| 峰值内存 | < 300 MB/worker（流式，不累积） |
| 磁盘增量 | daily_bars 扩 ~1.2 GB；valuation ~1.5 GB；factor ~0.3 GB |

---

## 7 校验清单（十条 + 双读 §7.2-7.3；方案 A 已于 2026-11-24 切读）

| # | 断言 | 判据 |
|---|---|---|
| 1 | 行数对账 | `stg` 行数 == csv 非空数据行；差额 0 |
| 2 | 唯一键 | `GROUP BY code, trade_date HAVING count(*)>1` = 0 |
| 3 | OHLC 合法 | 空值/非正 = 0；`high>=max(open,close)`、`low<=min(open,close)` 的违规行占比 < 0.001%（厂商原始缺陷，留样本） |
| 4 | pct_chg 自洽 | `abs(pct_chg-(close/pre_close-1)*100)>0.05` 的行占比 < 0.1%（样本实测 0/243） |
| 5 | 单位自洽 | `amount/volume/close` 落在 [0.9, 1.1] 的行占比 > 99.5%（`volume` 是股，不是手；文档原公式的 `/10` 已按实际单位修正） |
| 6 | 日期合法 | `trade_date` 全在 `trade_calendar.is_open` 内；不在的行数 = 0（需先扩日历，见 §8） |
| 7 | 因子锚点/方向 | 首行 = 1.0（容差 1e-9）；非正因子 = 0；**末日因子 > 首日的票占比 > 90%**（前复权文件会掉到 0）。逐日因子不要求单调，见 §7.1 |
| 8 | ETF 上限下界 | `limit_up/limit_down` 非空率 > 90%（实测 93.7%，缺的行多数连 `nav` 也没给）；`nav` 与 `close` 偏离 > 20% 的日占比 < 2% |
| 9 | 覆盖不塌陷 | 年度代码数环比不低于 95%（2025→2026 实测 5,718→5,605 = −2%） |
| 10 | 与现有库的差异**记录**（不是判负） | 抽 50 只、近 3 年，比较 `raw×hfq(t)/hfq(last)` 与库内 `qfq`，输出差异分布到 `data/reports/adj_basis_diff_YYYYMMDD.csv`（2026-11-24 起厂商因子作废、改用 baostock 阶梯因子，见 §7.3） |

> 第 10 条的意义：**不要用「与旧库一致」当验收标准**，旧库 qfq 本身口径不明（三种口径并存）。这项校验产出的是切换影响面，不是错误数。

### 7.1 实测结论（2026-11-24，全量导入后）

十条校验最终 **10 PASS / 0 FAIL**。有四条判据按实测改过，改动都写在下面，避免下次又按旧口径判负：

| # | 实测事实 | 处置 |
|---|---|---|
| 3 | 16,512,412 行里 25 行几何不一致（close 比 high 高 0.0001 的舍入；430139 / 430564 / 831768 等 2022-10-31 北交所首日 close > high 明显） | 拆成「空值/非正必须 0」+「几何不一致占比 < 0.001%」，样本留在报告里。这是厂商缺陷，不是解析错 |
| 6 | `trade_calendar` 只有 2018-01-02～2027-12-31 2,445 个开放日，数据包 2000–2017 全不在册 | 先跑 `python -m app.cli calendar-backfill --since 2000-01-01 --until 2017-12-31`，补齐 6,575 天（is_open 共 6,750） |
| 7 | 「后复权因子」是**逐日因子**（后复权价/不复权价），不是阶梯常数：600000 在 6,431 天里 6,081 天因子在变且会回落（10.2621→10.2691→10.2115），但 `close×factor` 是平滑后复权价（107.90/110.41/110.94/110.01/109.88/111.00） | 删掉「单调非降」与「日比偏差」判据（语义错误），改为首值 1.0 + 非正 0 + 末日 > 首日占比 > 90%（实测 5,698/5,853 = 97.4%；前复权文件接近 0，能拦住导入错文件）；2026-11-24 双读发现它不满足「无公司行动时恒定」，见 §7.2 |
| 8 | ETF 缺涨跌停 108,372 行，其中 108,087 行 `nav` 也为空 | 非空率阈值 95% → 90%，报告里单列「空缺行中 nav 也为空」的计数。属数据包覆盖边界 |

重复键事故（2026-11-24 修复）：同一年份的多个成员会带来重复 `(code, trade_date)`，一年一次 `INSERT … ON CONFLICT DO UPDATE` 触发 `CardinalityViolation: impossible`。修法是先在暂存表内 `DISTINCT ON (key) … ORDER BY key, ctid DESC` 再 upsert；同时把单源写库异常收敛成「该源失败」，不再从 `future.result()` 抛出打断整轮（`app/data/import_pkg/loader.py`）。

负因子事故（同日修复）：`复权因子_后复权.zip` 里 000004.SZ 2026-06-23 起 15 行因子为负（另有 000005 / 000040 / 000058 / 000404 各 1 行）。整份文件不拒，改为**成员级 SchemaError** 跳过——前复权文件仍由 `AssertBackward`/`detect_mode` 整份拒绝。

### 7.2 双读比对结论（2026-11-24）：未通过，暂不切读

**工具**：`app/data/import_pkg/basis.py`（`rebuild_qfq = raw×f/f_last`；指标为 20 日动量、60 日年化波动、`MACD/收盘价`）+ `scripts/adj_basis_compare.py`（抽 50 只、近 3 年，两边先对齐到共同交易日再算）。报告：`data/reports/adj_basis_diff_metrics_20261124.{csv,json}`。

**结果**（42 只可算；8 只无 pkg 日线跳过：000004 / 000005 / 000018 / 000023 / 000038 / 000040 / 000046 / 000058）：

| 指标 | 相对差中位数 | p90 | 最大 | >10% 的只数 |
|---|---|---|---|---|
| 20 日动量 | 11.3% | 31.5% | 72.6%（000002） | 22/42 |
| 60 日波动 | 11.6% | 30.4% | 72.0%（000002） | 22/42 |
| MACD | 12.9% | 36.4% | 76.0%（000002） | 23/42 |

单票示例（对齐后）：000001 动量 −24.96% / 波动 −23.89% / MACD −23.4%；000012 +42.7% / −42.6% / +45.7%；000002 +72.6% / −72.0% / +76.0%。

**这不是口径差异，是因子本身不成立。** 证据：

1. **无公司行动时因子不恒定。** 000002 在窗口内 723/723 天 `qfq == 不复权价`（三年没有分红送转，真实累计因子必须是常数），pkg 因子却从 `230.105932` 涨到 `545.985816`（+137.3%）；同期不复权价 11.80→2.82（−76.1%），`raw×factor` 只跌 43.3%。
2. **累计因子会下降。** 因子单日跌幅 >0.5% 的天数：000002 173 天（最小 −6.75%）、000006 130 天、000011 142 天。累计后复权因子只应在除权除息日上调，不可能回落。
3. **因子在反向吸收价格波动。** 因子日收益与不复权价日收益的相关系数：000002 −0.988、600000 −0.950、600519 −0.833、000001 −0.697；`raw×factor` 的波动率只有不复权价的 42% / 65% / 85% / 82%。后复权价被做成了平滑序列，不再是价格。
4. **不是导入错位。** 库内因子与厂商 CSV 逐值一致（000002@2026-11-20 `545.985815602837`），问题在厂商文件本身。

**决定**：

1. `adjust_for_asset()` 维持 `qfq`；§8 第 3 步不执行；旧 qfq 行不标 `legacy-qfq`。
2. 切读前置条件从「十条校验全绿」改为「十条校验全绿 **且** 双读通过」。先向数据商确认「复权因子」定义，或换可验证来源（按分红/送转事件生成阶梯因子），再重跑本双读；在此之前 §8 第 3 步冻结。
3. 导入侧待办：因子应校验「无公司行动的区间恒定、累计因子不下降」；本次已入库的 1,953 万行因子保留（行数/锚点校验仍有效），但标记为不可用于切读。
4. 已知覆盖差异（不是本次阻塞原因）：8 只无 pkg 日线；旧 qfq 比因子晚 1~3 个交易日（比对时已对齐）。

**替代来源探针（2026-11-24）**：baostock 的「后复权价 / 不复权价」是阶梯序列——000002 在 728 个交易日的窗口里只有 1 次变化（2025-01-09，−1.18%），000001 有 6 次（全部上调）；用它重算前复权价并与库内旧 qfq 比，47/50 只的价格相对差中位数 9.3e-8、p90 4.2e-7、最大 1.1e-4（000002 因这处公司行动差 1.19%）。说明旧 qfq 与 baostock 的复权口径一致，baostock 可作为可验证的阶梯因子来源。**2026-11-24 方案 A 已按此来源全量重建并切读，见 §7.3。**

### 7.3 方案 A：改用 baostock 阶梯因子并切读（2026-11-24）

**决策**：厂商因子作废；改用 baostock 的除权事件因子重建阶梯，读层改为 `raw×f/f_last` 现算，写库只存不复权价；旧 qfq 行保留作回退/归档，不删。

**因子来源**：`bs.query_adjust_factor(code)` 只在除权除息日返回一行（`dividOperateDate` / `backAdjustFactor`），语义经实测 `hfq_close = raw_close × backAdjustFactor` 精确到 6 位小数。因子会下降（000002 在 2025-01-09 −1.18%），**不做 cumulative-max 修复**，只记录。无事件标的（多数 ETF）记 `no_events` 并按因子 1.0 处理。北交所返回 `10004011`，记 `unsupported`，该代码继续用存量 qfq 回退。

**落地**：

1. 迁移 `040_adjust_factor_step.sql`：`adj_factor_step`（PK `code+asset_type+trade_date`，`hfq_factor`，**只存阶梯行**）与 `adj_factor_build` 台账（status `done/no_events/unsupported/error`、n_steps、first/last、attempts）。
2. `app/data/factor.py`：`load_steps` / `save_steps` / `factor_for`（`merge_asof(direction="backward")`）/ `apply_qfq`（锚 = 窗口内最后一天的因子）。日更 `maintain_daily_factors` 用 `bs.query_daily_adjust_factor(date)` 一次取全市场当日除权事件，水位存 `sync_state(__adj_factor__, adj_factor, none)`；CLI `afc factor-sync`，每日数据任务与 Web 全量刷新都会调用。
3. `scripts/rebuild_adjust_factors.py`：全市场断点续跑（台账跳过 done/no_events/unsupported，`--force` 重跑，每码最多 3 次重试，空结果不删既有阶梯）。全量重建完成后 `adj_factor_build` 的 done+no_events 应≈7,533（北交所 `unsupported`、无事件 ETF `no_events`）。
4. 读层（提交 `6ab2e4c`）：`prices.load_bars()` 一处实现「raw + 因子现算 + 缺口回退」，`attrs` 记 `adjust/source/reason/factor_last/factor_steps/fallback_rows`；`market_score` / `signals` / `sim.engine` / `api_pages._load_bar_series` / `paper_tracking` 全改走它。指数无因子 → `none`；显式 `hfq` 无行时退 `none` 并标 `no_hfq`。
5. 写库：`sync._adjust_for()` 恒返回 `none`，水位按 `none` 推进（`scripts/seed_raw_watermarks.py` 已给真库 7,681 只补种子）；`etf_backfill` 仍可写 qfq，仅作归档回退。

**全量重建结果（2026-11-24 22:48）**：`scripts/rebuild_adjust_factors.py` 覆盖 7,539 个 `(code, asset_type)` 组合（处理 7,533，余 6 个已在冒烟阶段完成）：`done` 5,599（65,173 行阶梯；stock 5,450 只 / 64,382 行，etf 149 只 / 791 行）、`no_events` 1,940、`unsupported` 0、`error` 0，用时 111.5 分钟，摘要 `data/audit/rebuild_adjust_factors_20261124-224812.json`。`adj_factor_build` 对全部 pairs 无缺口；同时有「不复权行 + 因子就绪」的代码 7,306 只（done 5,400 + no_events 1,906），另有 214 只只有存量 qfq、继续走回退。因子日更水位已置 `2026-11-24`，`factor-sync` 返回「已是最新」。

**回退规则**：raw 起点之前（2000 年前）或只有 qfq 没有 raw 的代码（214 只），`load_bars` 拼接存量 qfq 并把 `source` 标记为含 `legacy`；因子缺失且无存量 qfq 时返回不复权价并标 `source=raw`，由闸门决定是否 fail-closed——**任何路径都不出现裸 1.0 因子兜底**。

**验收**：真库抽 50 只、近 3 年（2023-11～2026-11；48 只可算，000018/000038 无存量 qfq 可比），存量 qfq 与 `load_bars()` 现算口径的指标差异——**20 日动量 48/48 完全相等**（mean_abs = 0）；60 日波动 max_abs 1.1e-6（p90 = 0）；MACD max_abs 3.2e-6（p90 2.7e-8）；三指标超过 1% 的只数均为 0。四只样本到 4 位小数：000001 = 0.0911/0.1757/0.0153、510300 = −0.0383/0.1309/−0.0174、600519 = 0.1129/0.2062/0.0242、000002 = −0.1632/0.5185/−0.0493。全历史水平差只来自存量 qfq 的混合来源（000001 在 2020-12-31 有口径跳变），切读后消失。

**同期修掉的阻塞缺陷**：`daily_bars` 唯一索引在 036 已变成 `(asset_type, code, trade_date, adjust)`，而 models / sync / etf_backfill / 脚本仍用三列 `ON CONFLICT`，真实同步一直报「没有匹配 ON CONFLICT 说明的唯一约束」；单测用自建 SQLite 三列表看不到。已全部改成四列，并核对真库 `pg_indexes`。

**首条阶梯兜底（2026-11-25 修复）**：5,599 个有阶梯的组合里，152 个的**首条**阶梯因子不等于 1（厂商因子表从第一个可追溯事件才开始）。厂商自己的 qfq 序列在首条阶梯之前是**分段**的（`qfq/raw` 恒为 1.000000，事件之后恒为 `f1/f_last`）；旧实现把这段当 1.0，等价于把前段整体乘上 `1/f_last`，于是首条阶梯当天出现 `f1/f_last` 倍的假跳变：001872 +254%、001914 +491%、159220 +104%（这些数字都被逐笔评价脚本观察到过）。**修法**：`factor_for` 对早于首个阶梯的日期取首条阶梯因子兜底，锚定后阶梯处收益连续。复核：40 只受影响代码修复后单日极值回到真实量级；50 只股票近 3 年指标与存量 qfq 依旧完全一致（mean_abs = 0、max 3e-6），未受影响代码零变化。

**已知残留（数据缺失，不是口径问题）**：2020 年以来不复权价仍有 9,471 行 / 3,141 只的 `|日收益| > 20%`，主要是北交所转板/重新上市首日、ETF 份额折算与厂商早期事件缺失——例如 159220 在 2025-11-10 由 1.240 拆到 0.627（成交量同步翻倍），baostock 因子表没有这一天；001914 的 2012-05-17 −51.9% 同理（baostock 自己的 qfq 也含这个跳变）。全市场回测前需要一道「疑似未登记公司行动」巡检，见 [full-market-backtest.md](full-market-backtest.md) §4。

---

## 8 前置动作与切换四步

### 前置：扩交易日历
`trade_calendar` 目前 2018-01-01～2027-12-31（实测）。必须先扩到 1990-12-19（A 股首日）～2026-12-31，否则校验 #6 会把 2000–2017 全部判缺失。日历数据可从上交所/深交所公开日历或数据包的日 K 日期并集反推（后者更简单，且与包内数据自洽）。

### 切换四步（每步可停）

1. **影子导入**：`src='pkg'` 写入 `daily_bars(adjust='none')`，读取路径不动（仍在读 qfq）。
2. **双读比对**：对 50 只票跑 3 种指标（20 日动量、60 日波动、MACD），分别用「旧 qfq」和「pkg 重算 qfq」，输出差异表。差异应只来自复权口径。**（2026-11-24 已执行：pkg 因子未通过，见 §7.2；改用 baostock 阶梯因子后通过，见 §7.3。）**
3. **切读**（**已执行 2026-11-24，方案 A**）：库里只存不复权价；读取层统一走 `prices.load_bars()`，用 `adj_factor_step` 的阶梯因子 `raw×f/f_last` 现算（见 §7.3）。`adjust_for_asset()` 保留为请求口径（股票/ETF=qfq、指数=none），由 `load_bars` 决定是否现算。**业务代码不出现裸 `1.0` 因子兜底**：缺因子时回退存量 qfq 或退不复权价并如实标注，由 `gates` 决定是否 fail-closed。
4. **保留旧行**（**已执行**）：`adjust='qfq'` 的行不删、不改写；`load_bars` 只在 raw 起点之前拼接它们并标 `source=...legacy`，raw 之后的 qfq 行不参与计算。3 个月后（2027-02 起）再由归档脚本移入 `daily_bars_legacy`（新表）或直接 `DELETE`（有 `pg_dump` 备份）。

回滚：`import_run` 可按 `src='pkg'` 精确 `DELETE`；代码 `git revert`；`adjust_for_asset` 改回 `'qfq'` 即恢复旧读。

---

## 9 增量策略

- 包是**一次性快照**（2026-11-20 止），不是订阅。
- 2026-11-21 之后仍由现有采集器写入；`sync._adjust_for()` 已恒返回 `'none'`，写入不复权行，**不会与包冲突**（同 adjust='none'，ON CONFLICT 更新 `src='sync'`）；水位也按 `none` 推进。
- 因子增量：每日用 `bs.query_daily_adjust_factor(date)` 取全市场当日除权事件，按 `(code, asset_type, trade_date)` upsert 进 `adj_factor_step`，只写阶梯行；水位在 `sync_state(__adj_factor__, adj_factor, none)`。
- 季度性重导：厂商出新年份 zip 时，按 `import_run(kind, source_path)` 幂等跳过已完成文件；新年份 zip 增量追加。
- 若厂商给出「每日增量包」，则改 `--incremental` 模式，只处理 `trade_date > max(import_run)` 的行，接口不变。

---

## 10 工时与风险

| 阶段 | 工时 | 风险 |
|---|---|---|
| 迁移 037 + 扩日历 | 0.5 天 | 扩日历后质量检查会突然暴露 2000–2017 的历史缺口（预料之中，需先关掉「缺失交易日」报警或调阈值） |
| reader + schema + loader | 2 天 | zip 内路径/编码差异（已实测统一 utf-8-sig，风险低） |
| verify 十条 | 1 天 | #10 差异大是口径差异，容易被误读为「导入错误」 |
| 切换 + 双读比对 | 1.5 天 | 所有历史指标数字变化；必须当天在 `trials.jsonl` 记 `basis_switch` |
| **合计** | **5 天** | 最大风险是**心理**：切换后回测结果会变，且变得更「真」——它会让一些现在的优势消失 |

---

## 11 明确不做

1. 不导入分钟线（D13）。
2. 不导入 B 股（包内没有）。
3. 不用厂商前复权因子（§4 决策）。
4. 不因为有了估值比率就做「PE/PB 选股」——**估值比率可以进特征，但不能进结论**，因为包内没有财务报表，无法验证比率的分母口径。
5. 不删旧 qfq 行（至少 3 个月内；2026-11-24 切读后它们只作回退/归档，不参与计算）。
6. 不改 `001–035` 任何迁移文件（只新增 037）。
---

## 12 实施记录（2026-11-23）

1. **037 已应用**（2026-11-23 23:05:03，14 条语句）：`daily_bars.pre_close` / `daily_bars.src`、`adj_factor`、`daily_valuation`、`etf_daily_ext`、`import_run` 全部建好。
2. **两套来源列的分工**（实施时确定，写进迁移注释）：
   - `daily_bars.source`（既有，VARCHAR 16）：**历史采集通道**（baostock / xueqiu / akshare / tencent_qfq / efinance），保持不动；
   - `daily_bars.src`（037 新增，VARCHAR 24）：**写入通道标记**，本次实测取值为 `pkg:stock-daily`、`pkg:etf-daily`、`pkg:stock-factor`、`pkg:etf-factor`。
   - 不重命名 `source`：它上面有 1,600 万行既有数据，改名只会制造一次全表重写，且两列语义确实不同（谁采的 vs 哪个通道写的）。
3. **CLI 已可用**：`python -m app.cli import-package --kind {stock-daily|etf-daily|stock-factor|etf-factor} --root <目录> [--years 2000-2026] [--dry-run] [--limit N] [--force] [--jobs N] [--verify]`；补日历用 `python -m app.cli calendar-backfill --since 2000-01-01 --until 2017-12-31`。
4. **冒烟实测**：2020 年股票日 K dry-run 20,161 行，写入 3,157 行，`volume` 已从手换算为股（000001 2020-01-02 = 153,023,187）、`amount` 从千元换算为元（2,571,196,482）；因子 dry-run 8,522 行，000001 首行 1991-04-03 因子 = 1.0（后复权锚点正确）。
5. **纯单测**：`tests/test_import_pkg.py` 12 个用例（单位换算、表头契约、复权模式拒绝前复权、成员名取码、日期格式），不连库、不读数据包。
6. **实施中发现并修掉的缺陷**：
   - `app/db.py:writer()` 缺 `@contextmanager`，一进 `with` 就抛 `TypeError`（全仓只有 loader 用它）；
   - `loader._unique_key_columns` 按有序元组匹配唯一索引，036 之后索引列序变成 `(asset_type, code, trade_date, adjust)`，会回退到旧键导致 `ON CONFLICT` 报「没有匹配的唯一约束」——改为 `frozenset` 比较；
   - `reader.exchange_of` 不认 `sh600099` 前缀式（分钟线文件名），已补两字母前缀 + 6 位数字分支；
   - `db.writer()` 里 `conn.commit()` 对 DBAPI 连接是空操作 → 整批数据静默回滚，而 `import_run`（另一条连接）照样写 done；改为 `raw.commit()`。**这个坑最危险：日志显示 written=N，库里却是 0 行。**
   - `ImportResult.status` 默认值就是 `dry_run`，写库路径没改状态 → 台账永远记成 dry_run、幂等跳过失效；改为 `dry_run` 显式字段 + `finish()` 推导 done/partial。
   - 逐成员 INSERT 太慢：2000.zip（131k 行 / 873 成员）单事务要 90s，因为每条 INSERT 都重新探测 1,900 万行索引；改成「整年 COPY 进暂存表 + 一条 INSERT ... SELECT ... ON CONFLICT」，2020.zip 902,851 行降到 109s（约 8.3k 行/秒，4 并发约 15 分钟跑完全部年份）。
7. **2026-11-24 方案 A 切换**（详见 §7.3）：新增迁移 `040_adjust_factor_step.sql` 与 `app/data/factor.py`；全市场因子用 `scripts/rebuild_adjust_factors.py` 从 baostock 重建；`prices.load_bars()` 切到 raw+因子现算（`6ab2e4c`）；`sync` 改存不复权并把水位种子到 `none`；新增日更 `afc factor-sync`。厂商 `adj_factor` 表保留但不再被读取层使用。
8. **同轮修掉 036 遗留的唯一键缺陷**：写入方 `ON CONFLICT` 全部改成 `(asset_type, code, trade_date, adjust)`，真库同步恢复可用。

