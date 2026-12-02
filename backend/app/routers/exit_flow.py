"""余料退场回执与失败恢复接口。

所有动作接口沿用资源路由的约定：业务校验失败返回 200 + ``{ok: false, message}``，
资源不存在返回 404；成功返回 ``{ok: true, message, ...领域数据}``。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException

from app.services.exit_receipt import FlowError, exit_receipt_service

router = APIRouter(prefix="/api/exit-flow", tags=["余料退场回执恢复"])


def _flow(call) -> dict[str, Any]:
    try:
        return call()
    except FlowError as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": False, "message": str(exc)}


@router.get("/batches")
def list_batches() -> dict[str, Any]:
    """批次台账与三量核对（材料进场撤回页面使用）。"""
    return {"ok": True, "items": exit_receipt_service.list_batches()}


@router.get("/tickets")
def list_tickets() -> dict[str, Any]:
    return {"ok": True, "items": exit_receipt_service.list_tickets()}


@router.post("/tickets")
def create_ticket(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    result = _flow(lambda: exit_receipt_service.create_ticket(body))
    if "ok" not in result:
        result["ok"] = True
    return result


@router.get("/tickets/{ticket_no}")
def get_ticket(ticket_no: str) -> dict[str, Any]:
    return _flow(lambda: exit_receipt_service.ticket_detail(ticket_no))


@router.post("/tickets/{ticket_no}/offline-sign")
def offline_sign(ticket_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    result = _flow(lambda: exit_receipt_service.register_offline_sign(ticket_no, body))
    if "ok" not in result:
        result["ok"] = True
    return result


@router.post("/tickets/{ticket_no}/sign-upload")
def sign_upload(ticket_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    result = _flow(lambda: exit_receipt_service.upload_signature(ticket_no, body))
    if "ok" not in result:
        result["ok"] = True
    return result


@router.post("/tickets/{ticket_no}/return")
def return_goods(ticket_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    result = _flow(lambda: exit_receipt_service.register_return(ticket_no, body))
    if "ok" not in result:
        result["ok"] = True
    return result


@router.post("/tickets/{ticket_no}/abort")
def abort_ticket(ticket_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    result = _flow(lambda: exit_receipt_service.abort_ticket(ticket_no, body))
    if "ok" not in result:
        result["ok"] = True
    return result


@router.post("/tickets/{ticket_no}/replay")
def replay_ticket(ticket_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    result = _flow(lambda: exit_receipt_service.replay_ticket(ticket_no, body))
    if "ok" not in result:
        result["ok"] = True
    return result


@router.get("/receipts")
def list_receipts(
    batch_no: str | None = None,
    material_in_id: int | None = None,
) -> dict[str, Any]:
    return {
        "ok": True,
        "items": exit_receipt_service.list_receipts(
            batch_no=batch_no, material_in_id=material_in_id
        ),
    }


@router.get("/receipts/{receipt_no}")
def get_receipt(receipt_no: str) -> dict[str, Any]:
    return _flow(lambda: exit_receipt_service.get_receipt(receipt_no))


@router.get("/material-in/{material_in_id}/reconciliation")
def material_in_reconciliation(material_in_id: int) -> dict[str, Any]:
    return _flow(lambda: exit_receipt_service.withdrawal_report(material_in_id, sync=True))


@router.post("/material-in/{material_in_id}/withdrawal-check")
def withdrawal_check(material_in_id: int) -> dict[str, Any]:
    try:
        report = exit_receipt_service.check_withdrawal(material_in_id)
    except FlowError as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": False, "message": str(exc)}
    return {"ok": True, "report": report}


@router.post("/material-in/{material_in_id}/withdraw")
def withdraw_material_in(material_in_id: int) -> dict[str, Any]:
    return _flow(lambda: exit_receipt_service.execute_withdrawal(material_in_id))
