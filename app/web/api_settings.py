"""设置页可编辑参数的读写出口。

三条取舍：
1. 只暴露白名单字段（app.settings_store.FIELDS），凭据类参数永远不出现在这里；
2. 写成功后就地刷新 app.state.settings，页面立刻看到新值，但标记为
   restart_required 的字段（模拟仓资金/死区/补跑上限）要等调度器重启才生效；
3. 校验失败必须回 400 且带上具体是哪一项越界——静默忽略会让人以为改成功了。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.web.api import fail, ok
from app.web.api_pages import _internal_error, _settings

router = APIRouter(prefix="/api", tags=["settings"])


def _reload_settings(request: Request):
    """重新加载配置并替换 app.state.settings（覆盖文件刚变过）。"""
    from app.config import load_settings

    fresh = load_settings()
    request.app.state.settings = fresh
    return fresh


def _snapshot(settings) -> dict:
    from app import settings_store

    return settings_store.snapshot(settings)


@router.get("/settings/editable")
def settings_editable(request: Request) -> JSONResponse:
    """可编辑参数：字段元数据 + 当前生效值 + 覆盖文件位置。"""
    try:
        return ok(_snapshot(_settings(request)))
    except Exception as error:  # noqa: BLE001
        return _internal_error("settings.editable", error)


@router.put("/settings/editable")
async def settings_update(request: Request) -> JSONResponse:
    """保存若干参数到 data/settings_overrides.json。"""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return fail(400, "invalid_json", "请求体不是合法 JSON")
    changes = payload.get("changes") if isinstance(payload, dict) else None
    if not isinstance(changes, dict) or not changes:
        return fail(400, "invalid_changes", "changes 必须是非空对象（字段名 -> 新值）")
    try:
        from app import settings_store

        settings_store.save_overrides(changes)
        fresh = _reload_settings(request)
        snapshot = _snapshot(fresh)
        changed = sorted(changes)
        unknown_restart = [
            key for key in changed if key in snapshot.get("restart_required", [])
        ]
        return ok(
            snapshot,
            meta={
                "saved": changed,
                "restart_required": unknown_restart,
                "note": "已生效" if not unknown_restart else "部分参数需重启调度器后生效",
            },
        )
    except Exception as error:  # noqa: BLE001
        from app.settings_store import SettingsOverrideError

        if isinstance(error, SettingsOverrideError):
            return fail(400, "invalid_settings", str(error))
        return _internal_error("settings.update", error)


@router.post("/settings/editable/reset")
async def settings_reset(request: Request) -> JSONResponse:
    """清除覆盖：不传 keys 表示恢复全部默认（删除覆盖文件）。"""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    keys = payload.get("keys") if isinstance(payload, dict) else None
    if keys is not None and not isinstance(keys, list):
        return fail(400, "invalid_keys", "keys 必须是字符串数组或省略")
    try:
        from app import settings_store

        settings_store.clear_overrides(keys or None)
        fresh = _reload_settings(request)
        return ok(_snapshot(fresh), meta={"cleared": keys or "all"})
    except Exception as error:  # noqa: BLE001
        return _internal_error("settings.reset", error)
