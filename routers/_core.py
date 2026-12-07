"""Muse Hub 路由核心桥接代理。

所有业务路由模块通过 `core.<name>` 动态读取 `app` 模块上的运行时单例与核心函数
（如 `core.store`、`core.CFG`、`core.engine`、`core._run_generation`、`core.auth`），
既彻底消除循环导入，又 100% 兼容单元测试对 `app.*` 的 monkeypatch。
"""
from __future__ import annotations

import sys
from typing import Any


class _CoreProxy:
    def __getattr__(self, name: str) -> Any:
        mod = sys.modules.get("app")
        if mod is None:
            raise RuntimeError("app 模块尚未初始化，无法解析 core." + name)
        return getattr(mod, name)

    def __setattr__(self, name: str, value: Any) -> None:
        mod = sys.modules.get("app")
        if mod is None:
            raise RuntimeError("app 模块尚未初始化，无法写入 core." + name)
        setattr(mod, name, value)


core = _CoreProxy()
