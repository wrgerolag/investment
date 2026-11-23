"""网络超时保护：**防止任何一次请求把整个程序挂死**。

为什么必须有这个模块
====================
实测事故（2026-10-18）：补深任务在跑到第 250 只后**彻底卡死**，
90 秒、10 分钟、整晚都没有任何进展，页面显示"很久没有新进展"。

排查过程：

    Get-NetTCPConnection -OwningProcess <pid>
    -> [Established] 10.127.239.248:54459 -> 114.94.20.42:10030

`114.94.20.42:10030` 是 **baostock 的行情服务器**。连接建立了，
但服务端再也不返回数据，而客户端**没有设置 socket 超时** → `recv()` 永久阻塞。

为什么项目里原有的 `timeout=15` 没能防住
----------------------------------------
`app/data/sources/base.py` 里的 `self.timeout = 15` 是**我们自己的属性**，
对**第三方库内部的 socket** 完全没有作用：

  * baostock 用的是裸 `socket`（不走 requests，也不看我们的属性）
  * akshare / efinance 用 requests，但**不传 timeout** 时 requests 默认无限等待

而 `app/utils/retry` 只在**抛出异常**时重试。永久阻塞不抛异常，
所以重试机制永远不会触发 —— 这正是"看起来在跑、其实早死了"的成因。

两层保护
--------
1. **`socket.setdefaulttimeout()`**：让所有新建的裸 socket 都有超时。
   直接覆盖 baostock 这类自己握手、自己收发的库。

2. **给 requests 注入默认 timeout**：akshare/efinance 底层都是 requests，
   它们不显式传 timeout。这里替换 `HTTPAdapter.send`，
   在调用方没指定超时时补一个默认值。

两者都只在**调用方没指定**时生效，不会覆盖业务上刻意设置的长超时。
"""

from __future__ import annotations

import socket
from typing import Any

from loguru import logger

#: 默认网络超时（秒）。
#:
#: ⚠️ **这个值不能设小**。实测（baostock，socket 超时 22.5 秒）：
#:
#:     请求区间        耗时    行数    结果
#:     2 个月          0.1s      23    ✓
#:     2018 起         7.9s   2,130    ✓
#:     全历史         46.0s   6,096    ✗ err=10002007 网络接收错误
#:
#: 全历史要传几千行，**服务端分多个包发送**；如果两个包之间的间隔
#: 超过 socket 超时，`recv()` 就抛 timeout，整次请求作废。
#: 设 22.5 秒时**每一只老股票都拿不到全历史**——界面上就是
#: "一直在循环但数字不动"，而这恰恰是本次事故的直接原因。
#:
#: 取 60 秒：给大 payload 足够余量，同时仍然是**有界**的（不是无限等待）。
#: 真正的"服务端不响应"依然会在 60 秒内报错，不会像原来那样挂一整晚。
DEFAULT_TIMEOUT_SECONDS = 60.0

#: 是否已经装过（幂等：重复调用不该反复打补丁）
_INSTALLED = False


def install_network_guard(timeout: float = DEFAULT_TIMEOUT_SECONDS) -> None:
    """装上两层超时保护。

    **幂等但不跳过**：每次调用都会重新设置 socket 默认超时。
    原因是 `socket.setdefaulttimeout()` 是**进程级全局状态**，
    任何第三方库都可以把它重置回 None（有的库确实这么干）。
    如果这里用"装过一次就跳过"的短路，那保护会在某次重置后**静默失效**——
    而失效的表现又是"整晚卡死"，很难再查一次。

    requests 的补丁则用标记位短路：重复替换函数没有意义，还会层层套娃。
    """
    # ---- 第 1 层：裸 socket 的默认超时（覆盖 baostock）----
    try:
        socket.setdefaulttimeout(timeout)
    except Exception as exc:  # noqa: BLE001 - 装不上也不能让程序起不来
        logger.warning(f"[netguard] 设置 socket 默认超时失败：{exc}")

    # ---- 第 2 层：requests 的默认超时（覆盖 akshare / efinance）----
    global _INSTALLED
    if not _INSTALLED:
        try:
            _patch_requests_timeout(timeout)
        except Exception as exc:  # noqa: BLE001 - requests 不在也正常
            logger.debug(f"[netguard] 注入 requests 默认超时失败（可能未安装）：{exc}")
        _INSTALLED = True


def _patch_requests_timeout(timeout: float) -> None:
    """让 requests 在**调用方没传 timeout** 时带上默认超时。

    为什么改 `HTTPAdapter.send` 而不是 `requests.get`：
    akshare/efinance 大量走 `Session`，不一定经过模块级 `requests.get`；
    而无论怎么发起，最终都会落到 `HTTPAdapter.send`。
    这样改**一处覆盖全部**。
    """
    import requests  # noqa: F401 - 只为确认依赖在，实际用的是它的 HTTPAdapter
    from requests.adapters import HTTPAdapter

    if getattr(HTTPAdapter.send, "_dsh_timeout_patched", False):
        return

    original_send = HTTPAdapter.send

    def send(self: Any, request: Any, **kwargs: Any) -> Any:
        # 只在调用方**没有**指定超时时补默认值：
        # 业务上刻意设置的长超时（比如下载大文件）不该被覆盖。
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = timeout
        return original_send(self, request, **kwargs)

    send._dsh_timeout_patched = True  # type: ignore[attr-defined]
    HTTPAdapter.send = send  # type: ignore[method-assign]
    logger.debug(f"[netguard] 已给 requests 注入默认超时 {timeout} 秒")


def current_socket_timeout() -> float | None:
    """读当前 socket 默认超时（诊断用）。"""
    return socket.getdefaulttimeout()


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "current_socket_timeout",
    "install_network_guard",
]
