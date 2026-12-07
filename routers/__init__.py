"""Muse Hub 模块化路由注册中心。

按业务域挂载 5 个 FastAPI APIRouter，并将所有导出函数重新绑定到 app 模块命名空间，
确保所有路由路径、OpenAPI 文档与既有单元测试 100% 零回归兼容。
"""
from __future__ import annotations

from typing import Any


def mount_all_routers(app_module: Any) -> None:
    """按顺序挂载全部业务路由并将导出符号同步绑定到 app 模块。"""
    from routers import (
        accounts_admin,
        media_canvas,
        openai_gateway,
        prompt_studio,
        sync_ops,
    )

    modules = (
        openai_gateway,
        accounts_admin,
        media_canvas,
        prompt_studio,
        sync_ops,
    )
    for mod in modules:
        app_module.app.include_router(mod.router)
        for name in getattr(mod, '__all__', ()):
            if name == 'router':
                continue
            if not hasattr(app_module, name):
                setattr(app_module, name, getattr(mod, name))
