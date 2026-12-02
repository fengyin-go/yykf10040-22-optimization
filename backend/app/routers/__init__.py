"""业务路由汇总。

专用的退场回执恢复路由（``/api/exit-flow/...``）必须在通用资源路由之前注册：
通用路由里的 ``GET /api/{module}/{entry_id}`` 会匹配两段式路径
``/api/exit-flow/batches`` 并在参数校验阶段返回 422，抢先于专用路由。
"""
from __future__ import annotations

from app.routers import exit_flow, resource

ROUTERS = [exit_flow, resource]
