"""程序入口。

两种用法：

1. 命令行（推荐）::

       python -m app.cli <命令>

   本模块等价于 `app.cli`，直接 `python -m app.main <命令>` 也可。

2. 作为 ASGI 应用（给 uvicorn / gunicorn 用）::

       uvicorn app.main:app --host 127.0.0.1 --port 8848

   注意：`app` 工厂会在导入时读取配置并建表，因此需要数据库可用。
"""

from __future__ import annotations

from app import __version__


def create_web_app():
    """构建 Web 应用（延迟导入，避免 CLI 场景去加载 FastAPI）。"""
    from app.web.app import create_app

    return create_app()


def main() -> int:
    """转发到 CLI。"""
    from app.cli import app as cli_app

    cli_app()
    return 0


#: ASGI 入口（uvicorn app.main:app）
try:  # pragma: no cover - 仅在作为 ASGI 应用导入时执行
    app = create_web_app()
except Exception:  # noqa: BLE001 - CLI 场景下不需要 Web，导入失败不应影响 `python -m app.main`
    app = None


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main", "create_web_app", "app", "__version__"]
