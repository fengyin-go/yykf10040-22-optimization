"""余料退场领域服务：退场数量不能超过已确认进场总量，退场后联动更新材料台账。

回执恢复（离线签字、补传、交回、重放、冲突核对）的完整编排位于
``app.services.exit_receipt`` 与 ``app.routers.exit_flow``；本服务保留通用
登记/动作骨架，并在按批号登记或确认时使用批次台账的可办理量。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.exit_ledger import exit_ledger
from app.store import store


class MaterialOutService(BaseModuleService):
    MODULE = "material_out"
    ENTITY = "余料退场"
    OPERATION_TERM = "确认退场"
    LIST_FIELDS = [
        "材料名称", "批号", "退场数量", "实装数量", "退场原因", "退场日期",
        "登记编号", "票号", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["材料名称", "退场数量", "退场原因"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认退场": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def available_quantity(self, material_name: str) -> int:
        """计算某材料当前可用量：已确认进场总量 - 已确认/待确认退场总量（按材料名）。"""
        in_rows = store.rows("material_in")
        confirmed_in = sum(
            int(r.get("进场数量", 0))
            for r in in_rows
            if r.get("材料名称") == material_name and r.get("status") == "已确认"
        )
        out_rows = store.rows(self.MODULE)
        confirmed_out = sum(
            int(r.get("退场数量", 0))
            for r in out_rows
            if r.get("材料名称") == material_name and r.get("status") in ("已确认", "待确认")
            and r.get("id") != getattr(self, "_creating_id", None)
        )
        return confirmed_in - confirmed_out

    def _batch_free(self, batch_no: str) -> int | None:
        batch = exit_ledger.get_batch(batch_no)
        if batch is None:
            return None
        from app.services.exit_receipt import exit_receipt_service

        return int(exit_receipt_service.batch_account(batch_no)["free_qty"])

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        # 入场量检查：按批号优先走批次台账，无批号的旧登记退回按材料名核对。
        material_name = str(values.get("材料名称", ""))
        batch_no = str(values.get("批号") or "").strip()
        if batch_no:
            free = self._batch_free(batch_no)
            if free is not None:
                available = free
                batch = exit_ledger.get_batch(batch_no)
                entry["批号核验状态"] = (batch or {}).get("verify_state", "已验明")
            else:
                available = self.available_quantity(material_name)
        else:
            available = self.available_quantity(material_name)
        if available <= 0:
            entry["abnormal"] = True
        rows.append(entry)
        return entry, []

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 由回执恢复流程托管的票：通用确认不能按申请量直接入账，避免离线实装 4
        # 被通用「确认退场」按申请 6 重复/错误扣减；引导到恢复面板办理。
        ticket_no = str(entry.get("票号") or "").strip()
        if action == "确认退场" and ticket_no and exit_ledger.get_ticket(ticket_no) is not None:
            return None, (
                f"退场票 {ticket_no} 已纳入回执持久化与失败恢复流程，实装量以装车签字补传、"
                "交回核对和同票重放的幂等结算为准，请在「余料退场 → 退场回执与离线恢复」"
                "面板办理，不要按登记申请量直接确认。"
            )

        if target == "已确认":
            batch_no = str(entry.get("批号") or "").strip()
            if batch_no and exit_ledger.get_batch(batch_no) is not None:
                free = self._batch_free(batch_no)
                out_qty = int(entry.get("退场数量", 0))
                if free is not None and out_qty > free + int(
                    getattr(self, "_self_commit", 0)
                ):
                    return None, f"退场量 {out_qty} 超过批次 {batch_no} 可办理量 {free}，无法确认退场"
            else:
                self._creating_id = entry_id
                available = self.available_quantity(entry.get("材料名称", ""))
                self._creating_id = None
                out_qty = int(entry.get("退场数量", 0))
                if out_qty > available:
                    return None, f"退场量 {out_qty} 超过可用量 {available}，无法确认退场"
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"
