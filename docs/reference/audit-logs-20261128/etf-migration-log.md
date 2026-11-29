- # ETF-only 迁移设计（ADR D11）

  > 状态：设计稿 · 2026-11-23
  > 决策来源：CHARTER §1.3「不做场外开放式基金」、ADR D11
  > 关联：REFACTOR-DESIGN §2（D1 身份）、`docs/design/data-package-import.md`（037）、模拟仓设计（D12）
  > 一句话：**目标不是「删掉基金代码」，而是把场外净值这条数据链从系统里连根拔掉，同时不碰 ETF。**

  ---

  ## 0 范围判定

  | 类别                                   | 处理               | 依据                                                         |
  | -------------------------------------- | ------------------ | ------------------------------------------------------------ |
  | 场内 ETF（`asset_type='etf'`）         | **保留**，且要变强 | 用户 (m00098) 明确「基金就保留 ETF 就可以了」                |
  | 场外开放式基金（净值申赎、`fund_nav`） | **撤除**           | 数据链断（净值未披露即结算、4433 的 72 只里只有 2 只有净值）、费率高、无法盘中撮合 |
  | 指数（`asset_type='index'`）           | 保留（基准用）     | 不受本迁移影响                                               |
  | 股票                                   | 保留               | 不受影响                                                     |

  **判定口径（写进代码，不要靠人记）**：`is_otc_fund(asset_type) == (asset_type == "fund")`。只要全库不再出现 `asset_type='fund'`，这条数据链就断了。

  ---

  ## 1 现状盘点（2026-11-23 实测）

  ### 1.1 代码面

  | 模块                       | 行数                | 处置                                                         |
  | -------------------------- | ------------------- | ------------------------------------------------------------ |
  | `app/analysis/fund.py`     | 962                 | ✅ 已收成 145 行兼容桩：指标搬到 `series.py`，场外函数改为 raise / 返回空 |
  | `app/data/fund_rank.py`    | 684                 | ✅ 改为签名兼容桩（`is_available→False`、`load→{}`、`save→0`） |
  | `app/data/fund_profile.py` | 545                 | ✅ 改为签名兼容桩（同上）                                     |
  | 全仓 `fund` 字面命中       | 1,924 处 / 184 文件 | 大部分是「ETF 也被叫作 fund」的变量名，不能按目录无脑删      |

  ### 1.2 数据面（实测）

  | 对象                              | 现状                                                    | 处置                                                         |
  | --------------------------------- | ------------------------------------------------------- | ------------------------------------------------------------ |
  | `fund_nav`                        | 94,085 行 / 67 只（2014-01-02～2026-11-20）             | ✅ P4 CSV 归档（94,095 行 / 7.5 MB）→ P5 已 DROP              |
  | `fund_profile` / `fund_peer_rank` | 各 8 行                                                 | ✅ CSV 归档 → P5 已 DROP                                      |
  | `universe` 里 `asset_type='fund'` | 28,471 行                                               | 其中 **2,785 个 code 有日线** → 是被误标的 ETF，须重标为 etf；其余才是真场外 |
  | `instruments` 里 fund             | 79 行                                                   | 删除或重标                                                   |
  | `daily_bars` 里 fund              | **0 行**                                                | ETF 都在 etf 下，说明 fund 从来不是行情类型                  |
  | `sim_account`                     | 6 个：A / B / C / E-advice / F-pool-fund / S-pool-stock | F-pool-fund 归档，其余不动                                   |
  | `sim_position`（F 账户）          | 1 只 etf + **3 只 fund**                                | 3 只场外按最后净值折现金                                     |
  | 外键                              | 全库 `FOREIGN KEY` **0 条**                             | 意味着 DROP TABLE 不会报错——**这是风险，不是便利**           |

  ### 1.3 配置面

  | 位置                      | 内容                                                         |
  | ------------------------- | ------------------------------------------------------------ |
  | `config.yaml:53`          | `watchlist.funds`                                            |
  | `config.yaml:124-125`     | 费率 `fund: 1.5` / `long_term_fund: 6.0`                     |
  | `config.yaml:132`         | 赎回费 `fund: 0.01`                                          |
  | `config.yaml:189`         | `priority_by_asset.fund: [akshare]`                          |
  | `config.yaml:209`         | `fund_rank_max_age_days: 5`                                  |
  | `config.yaml:271/278/279` | `fund_min_commission` / `fund_purchase_rate` / `fund_purchase_rate_c` |
  | `config.yaml:385-410`     | `F-pool-fund` 账户（`:397 otc_slots: 100`、`:410 regime_adaptive: false`） |

  ### 1.4 入口面

  - CLI：`fund-screen`（cli.py:1858）、`fund-test`（cli.py:1922）、`fund_rank_refresh`（cli.py:3409）
  - Web：`Funds.tsx` 页面；`api_pages.py:647`（fund_summary / screen_funds）、`:892`（annotate_peer_4433）
  - automation：`app/automation/__init__.py:643` 步骤 `("market","universe_stock","universe_fund","peer_rank")`

  ---

  ## 2 五处不能直接删（否则会坏 ETF 或丢数据）

  | #    | 位置                                                         | 为什么不能删                                                 | 正确做法                                                     |
  | ---- | ------------------------------------------------------------ | ------------------------------------------------------------ | ------------------------------------------------------------ |
  | 1    | `app/analysis/fund.py:147 fund_metrics`、`:210 window_return` | 被 `app/analysis/stock.py:24`（股票复盘）和 `app/analysis/screener.py:871`（选股）导入，实际算的是**价格序列指标**，ETF 也在用 | 先**改名搬家**到 `app/analysis/series.py`（或 `etf_metrics`），全量改引用后再删 fund.py |
  | 2    | `universe WHERE asset_type='fund'`                           | 直接删 28,471 行会连带删掉 **2,785 个 ETF 的池内记录**       | 先按 §6.1 重标，再删剩余                                     |
  | 3    | `fund_nav`                                                   | 是 F 账户历史估值/分红的唯一来源（`app/sim/engine.py:297` 装载、`:934-953` 分红入账） | 先归档 + 折现金，再 DROP                                     |
  | 4    | `app/sim/broker.py:123` `if asset_type in ("etf","fund","index")`（免五）、`:168`（免印花税）、`:317-320`（无涨跌停）、`:407-426`（无整手/100 份） | 这段是**共用分支**，整段删会把 ETF 的免五、免印花税、无涨跌停一起删掉 | 只把 `"fund"` 从元组里去掉，保留 etf/index                   |
  | 5    | `sim_trade` 判「是否场外」的写法                             | 若按 `code IN fund_nav` 判定，会把 E-advice 里 6 笔重码股票（如 000411）误判为场外 | 只能按 `sim_position.asset_type` 判定                        |

  补充：`app/analysis/trade_plan.py:542` 导入 `screen_funds`，`app/analysis/__init__.py:26` 再导出——这两个引用必须在 P1 一起改，否则 import 期就炸。

  ---

  ## 3 P0 冻结（0.5 天）

  目标：先让「场外基金」不再产生新数据，避免边删边长。

  1. `config.yaml` 关掉产生新场外数据的配置：
     - `watchlist.funds: []`
     - `F-pool-fund` 账户加 `enabled: false`（若无此字段，改为从 `automation.yaml` 的账户列表移除）
     - `automation` 步骤去掉 `universe_fund`、`peer_rank`
  2. `afc doctor` 增加一条检查：`SELECT count(*) FROM universe WHERE asset_type='fund'` 只允许下降不允许上升（临时护栏）。
  3. 提交：`chore(etf-only): P0 冻结场外基金数据入口`

  验收：
      python -m app.cli status
      python -m app.cli doctor
      # universe fund 行数不再增长（连续两次运行对比）

  ---

  ## 4 P1 拔入口（1 天）

  目标：**任何入口都不再能触达场外基金**，但表还在。

  | 动作               | 位置                                                         | 具体改法                                                     |
  | ------------------ | ------------------------------------------------------------ | ------------------------------------------------------------ |
  | 删 CLI             | `app/cli.py:1858-1921`（fund-screen）、`:1922-1990`（fund-test） | 整段删除；`app/cli.py:3430`、`:3477` 的提示文案一并删        |
  | 删 Web 页          | `web/src/pages/Funds.tsx` + 路由 + 菜单项                    | 先删路由，再删文件，最后删 api 调用                          |
  | 删 API             | `app/web/api_pages.py:647` 的 fund_summary/screen_funds 分支、`:892` 的 annotate_peer_4433 | 删除对应函数与路由注册                                       |
  | 拆 trade_plan 引用 | `app/analysis/trade_plan.py:542`、`app/analysis/__init__.py:26` | 改为不导入；若 trade_plan 里确有场外逻辑，直接删分支         |
  | 改 broker 类型元组 | `app/sim/broker.py:123`、`:168`                              | `("etf","fund","index")` → `("etf","index")`（**只改这两处**，涨跌停/整手分支先不动） |

  验收：
      pytest -q -k "fund or otc or 4433"
      python -m app.cli --help | grep -i fund   # 应无 fund-screen/fund-test
      cd web && npx tsc --noEmit && npm run build

  ---

  ## 5 P2 停摄取（0.5 天）

  | 摄取点               | 位置                                                     | 处置                                                         |
  | -------------------- | -------------------------------------------------------- | ------------------------------------------------------------ |
  | `universe_fund` 步骤 | `app/automation/__init__.py:643`                         | 从 tuple 移除                                                |
  | `peer_rank` 步骤     | 同上                                                     | 从 tuple 移除                                                |
  | `fund_rank` 抓取     | `app/data/fund_rank.py`（`fetch_fund_rank` 等）          | 调用点删除，文件留到 P3                                      |
  | `fund_profile` 抓取  | `app/data/fund_profile.py`                               | 同上                                                         |
  | `sync` 的 fund 分支  | `app/data/sync.py` 中按 `asset_type='fund'` 取净值的路径 | 加 `if asset_type == "fund": return 0`（幂等空操作），P3 再删 |

  验收：
      # 跑一次日常同步，确认 fund_nav 行数与 max(nav_date) 都不变
      SELECT count(*), max(nav_date) FROM fund_nav;

  ---

  ## 6 P3 拆实现（2 天）

  ### 6.1 指标搬家（必须先做，否则 P4 会连带坏 ETF）

  1. 新建 `app/analysis/series.py`，从 `app/analysis/fund.py` 原样搬：
     - `fund_metrics(series)` → `price_metrics(series)`
     - `window_return(series, months)` → `window_return(series, months)`（同名，语义不变）
     - `load_nav_series(code)` → `load_price_series(code, asset_type="etf")`，内部从 `fund_nav` 改读 `daily_bars`（`adjust_for_asset()` 口径）
  2. 改引用：
     - `app/analysis/stock.py:24`
     - `app/analysis/screener.py:871`、`:1035`
     - `app/web/api_pages.py` 中用于 ETF 的部分
  3. 跑一次全量选股与 ETF 复盘，**逐字段比对改前改后输出**（`load_nav_series` 换数据源后数值必然变，需在 `trials.jsonl` 记一条 `basis_switch: nav_source`）。

  ### 6.2 删除场外专属实现

  - `fund.py` 剩余部分：4433 排名、同花顺排名合并、`WINDOWS_4433`、`_persist_fund_metrics`、`FundScreeningRow`（若被 Web 用则先删 Web）
  - `app/data/fund_rank.py`、`app/data/fund_profile.py`：整文件删除
  - `app/models.py` 三张表定义：✅ P5 已删除（迁移 `039_drop_fund_tables.sql` 已应用）

  验收：
      pytest -q
      python -m app.cli score --limit 50        # 选股链路可用
      python -m app.cli etf-returns            # ETF 链路可用

  ---

  ## 7 P4 数据处置（1 天，需用户确认）

  > 顺序铁律：**P4 必须在 P5 之前**；`pg_dump` 备份必须在任何 DELETE/DROP 之前完成。

  ### 7.1 universe 重标（2,785 行）

  优先用数据包的 ETF 清单做权威源（`docs/design/data-package-import.md` §2.2：`ETF_Daily_2026` 有 1,704 个代码）：
      -- 1) 先备份
      pg_dump -h 127.0.0.1 -U postgres -t universe -t fund_nav -t fund_profile -t fund_peer_rank ashare_fund > data/backups/etf_only_20261123.sql
      -- 2) 建临时映射表（从数据包 ETF 代码清单导入）
      CREATE TABLE _etf_codes (code VARCHAR(32) PRIMARY KEY);
      -- 3) 只重标「有日线」的误标行
      UPDATE universe u SET asset_type='etf'
       WHERE u.asset_type='fund'
         AND EXISTS (SELECT 1 FROM daily_bars b WHERE b.code=u.code)
         AND EXISTS (SELECT 1 FROM _etf_codes e WHERE e.code=u.code);
      -- 预期 2,785 行
      -- 4) 剩余真场外：先导出 csv 归档，再删除
      \copy (SELECT * FROM universe WHERE asset_type='fund') TO 'data/backups/universe_otc_20261123.csv' CSV HEADER
      DELETE FROM universe WHERE asset_type='fund';

  ### 7.2 instruments

      -- 79 行 fund：有日线的重标 etf，其余删除（先 \copy 归档）
      UPDATE instruments i SET asset_type='etf'
       WHERE i.asset_type='fund' AND EXISTS (SELECT 1 FROM daily_bars b WHERE b.code=i.code);
      DELETE FROM instruments WHERE asset_type='fund';

  ### 7.3 F 账户（sim_account / sim_position / sim_equity）

  **已决（2026-11-23）：采用方案 A 折现金。** 备选 B（整账户只读归档）已否决——它会留下一个"看起来还在跑、实际不写"的账户，后来人无法判断这是停用还是故障。

  - **方案 A：折现金**
    1. 对 3 只 fund 持仓按 `fund_nav` 最后一条 `unit_nav` 估值，生成 3 笔 `sim_trade`（`side='sell'`，`price=nav`，`fee=0`，备注 `etf-only 迁移折现金`）
    2. 现金计入 `sim_account.cash`
    3. `sim_equity` 最后一天重算一次权益
    4. 账户改名 `F-pool-fund(已停用)` 或直接 `enabled=0`

  风险：方案 A 会让 F 账户的历史净值序列出现一次跳变（3 只基金市值转现金，权益不变但持仓消失），必须在 `sim_decision` 或备注里写清原因。

  ### 7.4 判「是否场外」的代码

  按 §2 第 5 条，一律改成读 `sim_position.asset_type`；`code IN fund_nav` 的写法全库清零：
      grep -rn "fund_nav" app/ | grep -v "models.py\|fund_rank\|fund_profile\|cli.py:279"

  ---

  ## 8 P5 删表（0.5 天，需用户确认）

      -- 前置：P4 完成 + pg_dump 已生成 + 确认 0 行引用
      DROP TABLE IF EXISTS fund_peer_rank;
      DROP TABLE IF EXISTS fund_profile;
      DROP TABLE IF EXISTS fund_nav;
      -- models.py 同步删除三张表定义（:257-268、:1051-1078、fund_profile）
      -- 类型清单 :1098/:1132/:1165 中移除
      -- cli.py:279 的 truncate 清单移除 fund_nav

  迁移文件：新增 `migrations/039_drop_otc_fund.sql`（**不改 001–035**；036 身份 / 037 导入 / 038 实验臂 已占用）。

  验收：
      SELECT table_name FROM information_schema.tables
       WHERE table_schema='public' AND table_name LIKE 'fund%';   -- 期望 0 行
      pytest -q
      python -m app.cli doctor

  ---

  ## 9 配置清理

  | 键                                                           | 处置                                                  |
  | ------------------------------------------------------------ | ----------------------------------------------------- |
  | `watchlist.funds`                                            | 删除键                                                |
  | `priority_by_asset.fund`                                     | 删除键                                                |
  | `fund_rank_max_age_days`                                     | 删除键 + `app/config.py:429-453` 校验器               |
  | `fund_min_commission` / `fund_purchase_rate` / `fund_purchase_rate_c` | 删除键 + broker 里对应常量（`broker.py:78-111` 区块） |
  | 费率 `fund: 1.5` / `long_term_fund: 6.0` / 赎回 `fund: 0.01` | 删除                                                  |
  | `F-pool-fund` 账户块（`:385-410`）                           | 删除或 `enabled: false` 保留一行注释                  |

  注意：`config.yaml` 里删键会让 `AppSettings` 校验失败——必须与 `app/config.py` 的字段删除**同一次提交**，否则服务起不来。

  ---

  ## 10 验收（全部通过才算完成）

  | #    | 命令 / 断言                                                | 期望                           |
  | ---- | ---------------------------------------------------------- | ------------------------------ |
  | 1    | `SELECT count(*) FROM universe WHERE asset_type='fund'`    | 0                              |
  | 2    | `SELECT count(*) FROM daily_bars WHERE asset_type='fund'`  | 0（本来就是 0）                |
  | 3    | `SELECT count(*) FROM instruments WHERE asset_type='fund'` | 0                              |
  | 4    | `afc --help` 中无 fund-screen / fund-test                  | 通过                           |
  | 5    | `web` 无 Funds 路由                                        | 通过                           |
  | 6    | `pytest -q` 全绿                                           | 通过                           |
  | 7    | `afc doctor` 无新增 red                                    | 通过                           |
  | 8    | ETF 全链路：`sync`→`score`→`report`→`advice`→`etf-returns` | 数字与迁移前一致（同口径比对） |
  | 9    | F 账户历史权益可读，3 笔折现金有备注                       | 通过                           |

  ---

  ## 11 回滚

  每一步都可单独回滚，但**顺序不可逆**：

  | 阶段     | 回滚方式                                                     |
  | -------- | ------------------------------------------------------------ |
  | P0/P1/P2 | `git revert` 单个提交                                        |
  | P3       | `git revert`（指标搬家前后有对照测试）                       |
  | P4       | 从 `data/backups/etf_only_20261123.sql` 与 csv 恢复；F 账户从 `sim_trade` 反冲 |
  | P5       | `pg_dump` 恢复三表；`git revert` 迁移 039                    |

  ---

  ## 12 工时与风险

  | 阶段     | 工时       | 主要风险                                                     |
  | -------- | ---------- | ------------------------------------------------------------ |
  | P0       | 0.5 天     | 关配置后自动化步骤数变化，需同步更新 `automation.yaml` 的预期步骤断言 |
  | P1       | 1 天       | 拆 `trade_plan.py:542` 与 `__init__.py:26` 时容易漏，import 期即炸 |
  | P2       | 0.5 天     | 低                                                           |
  | P3       | 2 天       | `load_nav_series` 换源后 ETF 指标会变，必须留对照            |
  | P4       | 1 天       | universe 2,785 行重标是唯一不可轻易回滚的一步                |
  | P5       | 0.5 天     | DROP 不可逆，必须先备份                                      |
  | **合计** | **5.5 天** | 与 REFACTOR-DESIGN R7 的 5-8 天估算一致                      |

  ---

  ## 13 明确不做

  1. 不保留「场外基金只读展示」——半留状态会让后来的人以为还能用。
  2. 不改 `001–035` 迁移。
  3. 不动 ETF 的费率/整手/涨跌停逻辑。
  4. 不在 P4 之前改 `universe.asset_type`。
  5. 不用 `code LIKE '5%'` 之类的启发式判定 ETF——用数据包的 ETF 清单与 `daily_bars` 存在性双条件。

  ---

  ## 14 实施记录（2026-11-23，P0/P1/P2 完成）

  本次只做**已确认安全**的三步（P0 冻结、P1 拔入口、P2 停摄取）。P3 拆实现、
  P4 数据处置、P5 删表按原计划留到 037 数据包导入完成之后——universe 里 2,785 行
  误标 ETF 需要用数据包的 ETF 清单才能可靠重标。

  ### 14.1 P0 冻结

  | 动作                 | 位置                                                         | 说明                                                         |
  | -------------------- | ------------------------------------------------------------ | ------------------------------------------------------------ |
  | 冻结 F 账户          | `config.yaml` F-pool-fund 块                                 | 加 `enabled: false`，保留整个块以便 P4 处置后对照；持仓里 3 只场外基金的结算口径问题未解，不推进 |
  | 清空自选基金         | `config.yaml` `watchlist.funds`                              | 改为 `[]`，ETF 加在 `watchlist.etfs`                         |
  | 换掉账户里的场外代码 | `config.yaml` `simulation.default_universe` / `news_event_account` | 008163 / 110020 / 009267 → 511010（国债 ETF）/ 518880（黄金 ETF）/ 513100（纳指 ETF）；defense_code 009267 → 511010 |

  ### 14.2 P1 拔入口（对外不再有场外基金入口）

  | 层              | 动作                                                         |
  | --------------- | ------------------------------------------------------------ |
  | HTTP            | 删除 `GET /api/funds`（api_pages.py）、`GET /api/funds/profiles`（api_evidence.py）、`POST /api/fund-rank/refresh`（api.py）；`_LEGACY_PAGE_PATHS` 去掉 `/funds` |
  | CLI             | `fund-screen` / `fund-test` / `add-fund` 保留命令名但直接 `typer.Exit(code=2)` 并红字提示「场外基金已停用（2026-11-23 ETF-only）」——彻底删函数要动 fund.py 引用，留到 P3 |
  | 交易计划        | `app/analysis/trade_plan.py::_screen_fund_candidates` 开头直接返回 `([], ["场外基金已停用（ETF-only）：本次计划不含场外基金"])` |
  | 4433 标注       | `api_pages.py` 的 `/api/pick` 标注门控改为只在 `"fund" in types` 时触发（ETF 没有同类排名，不能拿股票排名冒充） |
  | Web             | 删除 `/funds` 路由与「基金池」导航、删除 `web/src/pages/Funds.tsx`；`web/src/lib/api.ts` 去掉 funds / fundProfiles / startFundRankRefresh 三个方法；`useSyncJob` 去掉 `payload === "peer"` 分支 |
  | Web（关键判断） | **选基页改成「选 ETF」而不是删除**：`/api/pick` 的契约是选股页 `stock`、选基页 `fund,etf`，ETF 筛选只存在于选基页。改为 `assetTypes: ["etf"]` + ETF 文案（`web/src/pages/Pick.tsx` 的 `COPY.fund`），路径 `/pick/funds` 保留以免书签失效 |
  | 计划页          | `web/src/pages/Plan.tsx` 的基金资料查询（`/api/funds/profiles`）换成空壳常量：非 fund 方案走 `{kind:"na"}` 行为不变；历史计划残留的 fund 行显示「从未核查」，不冒充「开放申购」也不冒充「读取失败」 |

  ### 14.3 P2 停摄取

  | 动作                         | 位置                                                         |
  | ---------------------------- | ------------------------------------------------------------ |
  | 自动刷新默认步骤去掉基金两步 | `app/web/refresh_all_job.py`：`DEFAULT_STEPS = ("market", "universe_stock", "etf_history")`，`_run` 的 all_runners 同步收窄；`_step_universe_fund` / `_step_peer_rank` 定义保留但不再被调度 |
  | 定时链路同步                 | `app/automation/__init__.py` deep_refresh 的 `steps` 默认值同上 |

  ### 14.4 与原计划的偏差（以及为什么）

  1. **选基页保留并改为「选 ETF」**——原计划把它当纯场外入口删掉，实际删掉会连 ETF 筛选一起消失。
  2. **CLI 三命令保留命令名报停用**，不是直接删：`fund.py` 的指标函数还在被 ETF 链路引用，命令体删除会牵动 P3 的搬家。
  3. **`watchlist.funds` 与 `fund_*` 配置键保留为空值/原值**，不在此次删键：`AppSettings` 校验和 broker 费率常量要同一次提交删（doc §9 已写明），留给 P3。
  4. **P0 的自动化预期步骤数**：本次没有改 `automation.yaml` 断言（仓库里没有该文件），改为在 refresh_all / deep_refresh 两处默认值上收窄。

  ### 14.5 验收现状（2026-11-24 P4 之后）

  | #    | 项                                               | 结果                                                         |
  | ---- | ------------------------------------------------ | ------------------------------------------------------------ |
  | 1    | `afc --help` 无 fund-screen / fund-test          | 未通过（命令仍在，执行即失败退出 2）——留给 P3                |
  | 2    | web 无 Funds 路由                                | 通过（/funds、/api/funds、/api/funds/profiles、POST /api/fund-rank/refresh 实测均 404） |
  | 3    | `pytest -q` 全绿                                 | 通过                                                         |
  | 4    | `afc doctor` 无新增 red                          | 通过（F 账户标的池 0 只的告警属冻结后的预期）                |
  | 5    | universe / instruments / sim_position 无 fund 行 | **通过**：三者均为 0；`daily_bars where asset_type='fund'` 也是 0 |
  | 6    | ETF 现货链路可用                                 | 通过：`/api/pick?asset_types=etf` 返回 1,717 只 ETF          |

  P4 实跑结果（`data/audit/etf_only_p4_20261124-123442.json`，备份在同名 `*_<table>.csv`）：

  - `universe` 重标 1,693 行（fund→etf，只重标「没有同 code etf 行」的），删除 28,471 行 fund；
  - `instruments` 重标 3 行、删除 76 行；
  - F 账户 3 只场外按最后净值折现金：gross 31,185.42 / fee 155.93 / net 31,029.49 / pnl −343.43，写 3 条 `sim_trade`（reason「ETF-only P4 折现金（最后净值）」），删 3 条 `sim_position`；
  - F 现金 53,941.66 → **84,971.15**，权益按剩余持仓（513290 × 5,500）重估为 **94,524.65**。

  两个 P4 期间的实现坑（已修，提交 bac8ba3）：

  1. **重标撞唯一键**：有些 fund 行旁边已有一条同 code 的 etf 行，直接 `update` 会撞 `uq_universe_code_type`。改为只重标「没有 etf 同胞」的行，其余随 `delete` 一起清掉。
  2. **单条 UPDATE 里现金和权益互相看不见**：`equity = cash + 市值` 与 `cash = cash + net` 写在同一条 UPDATE 时，右值全部读旧行，折现进来的钱会从权益里消失。拆成两条 UPDATE（先现金、后权益）。

  ### 14.6 仍待办

  - **P3 拆实现：已完成**（2026-11-24）。`price_metrics` / `window_return` 搬到 `app/analysis/series.py`（`81aaee5`）；随后删除：四个源的 `fetch_fund_nav` 与 `frame_to_navs`、`sync.py` 的 fund 分支、`fund.py`（962 → 145 行兼容桩）、`broker/engine/pool` 的场外分支、`portfolio/prices/freshness` 的净值查询、`trade_plan` 的场外主流程、`cli` 的 fund 命令组、`api` 的 `/api/funds*` 与 `fund-rank/refresh`、`api_ops` 的净值运维行。测试同步对齐（删 7 个 fund-only 测试文件、改写 32 个文件里的 fund 用例）。
  - **P5 删表：已完成**（2026-11-24）。迁移 `039_drop_fund_tables.sql` 已应用：三表 DROP、`sync_state` 的 fund 水位删除。`app/models.py` / `app/schemas.py` 的定义已删，`scripts/` 里 8 个脚本改读 `daily_bars`，4 个纯场外脚本删除。回滚脚本 `migrations/rollback/039_down.sql` 只重建 `fund_nav` 空表（数据不可恢复）。
  - 归档位置：`data/backups/etf_only_p4_20261124-123423_fund_nav.csv`（7.5 MB，94,095 行）、`data/backups/etf_only_p5_fund_profile.csv`（8 行）、`data/backups/etf_only_p5_fund_peer_rank.csv`（8 行）。
  - 剩余待办：无（037 已于 2026-11-24 完成读层切读，见 [data-package-import.md](data-package-import.md) §7.3）；`docs/` 里历史文档（LLM_PRD、deferred-landing、design-spec.html 等）仍按旧口径描述场外能力，属`[历史]`，不回改。