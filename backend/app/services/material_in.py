"""材料进场领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

``撤回记录`` 不再是单纯改状态：余料退场回执恢复上线后，撤回一笔进场批次前必须
经退场回执服务核对“已装 / 仍交由装车点确认 / 已交回仓里”三量，存在未结清量时
拒绝撤回并返回核对说明（结构化报告走 /api/exit-flow 接口）。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.exit_ledger import exit_ledger


class MaterialInService(BaseModuleService):
    MODULE = "material_in"
    ENTITY = "材料进场"
    OPERATION_TERM = "确认进场"
    ACTION_HOLD = None
    LIST_FIELDS = ["材料名称", "规格型号", "进场数量", "批号", "供应商", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["材料名称", "规格型号", "进场数量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认进场": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        items, total = super().list_entries(
            filters=filters, keyword=keyword, status=status, page=page, size=size
        )
        batch_map = {b["batch_key"]: b for b in exit_ledger.list_batches()}
        for row in items:
            raw_batch = str(row.get("批号") or "").strip()
            key = raw_batch if raw_batch else f"PENDING:material_in:{row.get('id')}"
            batch = batch_map.get(key)
            row["批号核验状态"] = (batch or {}).get("verify_state", "待核" if not raw_batch else "已验明")
        return items, total

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.find_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "撤回记录":
            # 延迟导入避免服务注册表初始化顺序问题；只读核对，不在通用写事务内写台账。
            from app.services.exit_receipt import exit_receipt_service

            allowed, message, report = exit_receipt_service.gate_generic_withdrawal(entry_id)
            if not allowed:
                return None, message
            receipt_nos = [r["receipt_no"] for r in report.get("receipts", [])]
            entry["撤回核销回执"] = receipt_nos
            entry["撤回三量核对"] = report.get("aggregated", {})

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        if action == "撤回记录":
            return entry, (
                f"材料进场已撤回；三量核对通过，关联退场核销回执 "
                f"{('、'.join(entry['撤回核销回执']) or '无')} 已同步存档"
            )
        return entry, f"{self.ENTITY}已{action}"

    @staticmethod
    def find_entry(entry_id: int) -> dict[str, Any] | None:
        from app.store import store

        return store.find(MaterialInService.MODULE, entry_id)
