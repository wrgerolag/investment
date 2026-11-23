"""全局计划生成锁。

让「页面一键生成计划」(`app.web.plan_job`) 与「内置调度器每日计划」
(`app.scheduler.jobs.job_trade_plan`) **互斥**，避免两者并发跑同一套重计算
（选股粗筛 + NAV 精算）。

两处各自本来都有"只允许一个"的语义：
  * `PlanGenManager` 用实例锁保证页面按钮不双点；
  * APScheduler 用 `max_instances=1` 保证同一任务不并发。
但「页面的手动生成」和「调度器的自动生成」是**两条不相干的锁**，彼此看不到对方，
于是手动点一下 + 恰好赶上 16:20 自动任务就会双跑。这个模块把两把锁收敛成一把。
"""

from __future__ import annotations

import threading

#: 进程级单例锁；`plan_job` 与 `jobs` 都 import 它。
PLAN_GENERATION_LOCK = threading.Lock()

__all__ = ["PLAN_GENERATION_LOCK"]
