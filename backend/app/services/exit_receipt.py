"""余料退场确认回执：领域编排、三量核对与失败恢复。

业务主线（M7 场景）：

1. 材料员按到货批次开退场票（领 6 袋），签发带回执原号的确认回执并交装车员；
2. 装车点断网，终端离线签实装 4 袋——签字事件先持久化为 ``pending_upload``，
   回执保留“原确认结果（申请 6）”与“离线实装主张（4）”；
3. 库管线上中止余料单：存在离线装车证据时进入 ``冲突待核``，不自动释放数量；
4. 装车点核对并交回未装的 2 袋后才写交回释放流水；
5. 终端补传签字，核验票号/批次/数量/签字摘要绑定后，才对实装 4 袋写一次核销；
6. 重放同一张票走同一套幂等结算，返回同一张回执，不重复扣账。

材料进场撤回页通过 :meth:`withdrawal_report` 取得同一批回执与三量核对结果。
"""
from __future__ import annotations

import hashlib
from typing import Any

from app.services.exit_ledger import ExitLedger, exit_ledger, new_event_id, now_iso, today
from app.store import store


class FlowError(Exception):
    """业务校验失败；路由层统一转成 ``{ok: false, message}``。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _pick(body: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = body.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        raise FlowError(f"数量必须是整数，收到：{value!r}")


def batch_key_for_row(row: dict[str, Any]) -> tuple[str, str, str]:
    """材料进场行 -> (台账键, 原始批号, 核验状态)。

    旧登记只有材料名、没有批号时，保留原始空值并以 ``PENDING:material_in:<id>``
    作为隔离键，标记 ``待核``，绝不与同名已验明批次合并。
    """
    raw_batch = str(row.get("批号") or "").strip()
    if raw_batch:
        return raw_batch, raw_batch, "已验明"
    return f"PENDING:material_in:{row.get('id')}", "", "待核"


def signature_digest(
    *, ticket_no: str, event_id: str, batch_key: str, qty: int,
    signer: str, shift: str,
) -> str:
    raw = "|".join(
        [ticket_no, event_id, batch_key, str(int(qty)), signer or "", shift or ""]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ExitReceiptService:
    MODULE_OUT = "material_out"
    MODULE_IN = "material_in"

    def __init__(self, ledger: ExitLedger | None = None) -> None:
        self.ledger = ledger or exit_ledger

    # ------------------------------------------------------------ batch sync
    def sync_batches(self) -> list[dict[str, Any]]:
        """从已确认的材料进场记录同步到货批次台账（幂等 upsert）。"""
        aggregated: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for row in store.rows(self.MODULE_IN):
            if row.get("status") != "已确认":
                continue
            key, batch_no, verify_state = batch_key_for_row(row)
            qty = _as_int(row.get("进场数量"))
            if key not in aggregated:
                aggregated[key] = {
                    "batch_key": key,
                    "batch_no": batch_no,
                    "material_in_id": row.get("id"),
                    "material_name": str(row.get("材料名称") or ""),
                    "spec": str(row.get("规格型号") or ""),
                    "arrived_qty": 0,
                    "verify_state": verify_state,
                    "remark": str(row.get("附注") or ""),
                }
                order.append(key)
            item = aggregated[key]
            item["arrived_qty"] += qty
            if batch_no:
                item["batch_no"] = batch_no
            if str(row.get("材料名称") or ""):
                item["material_name"] = str(row["材料名称"])
            if str(row.get("规格型号") or ""):
                item["spec"] = str(row["规格型号"])
            if verify_state == "待核":
                item["verify_state"] = "待核"
        for key in order:
            item = aggregated[key]
            self.ledger.upsert_batch(
                batch_key=key,
                batch_no=item["batch_no"],
                material_in_id=item["material_in_id"],
                material_name=item["material_name"],
                spec=item["spec"],
                arrived_qty=item["arrived_qty"],
                verify_state=item["verify_state"],
                remark=item["remark"],
            )
        return [self.ledger.get_batch(key) for key in order if self.ledger.get_batch(key)]

    def _resolve_batch(
        self,
        *,
        batch_no: str | None = None,
        material_in_id: int | None = None,
        material_name: str = "",
    ) -> dict[str, Any]:
        if material_in_id is not None:
            row = store.find(self.MODULE_IN, int(material_in_id))
            if row is None:
                raise FlowError(f"材料进场记录 {material_in_id} 不存在", 404)
            key, _, _ = batch_key_for_row(row)
            batch = self.ledger.get_batch(key)
            if batch is None:
                self.sync_batches()
                batch = self.ledger.get_batch(key)
            if batch is not None:
                return batch
        if batch_no:
            batch = self.ledger.get_batch(batch_no)
            if batch is not None:
                return batch
            # 批号可能刚通过通用登记+确认写入，补一次同步再找。
            self.sync_batches()
            batch = self.ledger.get_batch(batch_no)
            if batch is not None:
                return batch
        # 按同名材料的已确认进场行兜底（仅当批号缺失时由调用方显式给出名称）。
        if material_name:
            self.sync_batches()
            candidates = [
                b for b in self.ledger.list_batches()
                if b["material_name"] == material_name and b["verify_state"] == "已验明"
            ]
            if len(candidates) == 1:
                return candidates[0]
        raise FlowError(
            f"找不到已确认的到货批次（批号={batch_no or '未提供'}，材料={material_name or '未提供'}）。"
            "请先在材料进场中登记并确认带批号的到货；只有材料名、无法验明批号的旧记录按「待核」保留，"
            "不能直接作为可扣批次。",
            404,
        )

    # --------------------------------------------------------- reconciliation
    def batch_account(self, batch_key: str) -> dict[str, int]:
        """批次账：进场量、承诺(领出)、核销、交回释放、中止释放与当前可办理量。"""
        batch = self.ledger.get_batch(batch_key)
        arrived = int(batch["arrived_qty"]) if batch else 0
        moves = self.ledger.moves_for(batch_key)
        commit = sum(int(m["qty"]) for m in moves if m["move_type"] == "commit")
        writeoff = sum(int(m["qty"]) for m in moves if m["move_type"] == "writeoff")
        returned = sum(int(m["qty"]) for m in moves if m["move_type"] == "return_release")
        abort_release = sum(
            int(m["qty"]) for m in moves if m["move_type"] == "abort_release"
        )
        free = arrived - commit + returned + abort_release
        return {
            "arrived_qty": arrived,
            "commit_qty": commit,
            "writeoff_qty": writeoff,
            "returned_qty": returned,
            "abort_release_qty": abort_release,
            "free_qty": free,
        }

    def ticket_reconciliation(self, ticket: dict[str, Any]) -> dict[str, Any]:
        events = self.ledger.events_for(ticket["ticket_no"])
        sign_events = [e for e in events if e["event_type"] == "offline_sign"]
        verified_loaded = sum(
            int(e["qty"]) for e in sign_events if e["sync_state"] == "uploaded"
        )
        pending_loaded = sum(
            int(e["qty"]) for e in sign_events if e["sync_state"] == "pending_upload"
        )
        online_confirm = sum(
            int(e["qty"]) for e in events if e["event_type"] == "online_confirm"
        )
        verified_loaded += online_confirm
        returned = sum(int(e["qty"]) for e in events if e["event_type"] == "return")
        abort_release = sum(
            int(m["qty"])
            for m in self.ledger.moves_for_ticket(ticket["ticket_no"])
            if m["move_type"] == "abort_release"
        )
        planned = int(ticket["planned_qty"])
        loaded_total = verified_loaded + pending_loaded
        at_point = max(0, planned - loaded_total - returned - abort_release)
        return {
            "ticket_no": ticket["ticket_no"],
            "planned_qty": planned,
            "loaded_verified_qty": verified_loaded,
            "loaded_offline_pending_qty": pending_loaded,
            "loaded_qty": loaded_total,
            "returned_qty": returned,
            "abort_release_qty": abort_release,
            "loading_point_qty": at_point,
            # 需求要求分别核对的三量：已装 / 仍交由装车点确认 / 已交回仓里
            "buckets": {
                "已装": loaded_total,
                "仍交由装车点确认": at_point,
                "已交回仓里": returned,
            },
            "settled": loaded_total + returned + abort_release >= planned,
        }

    def batch_reconciliation(self, batch_key: str) -> dict[str, Any]:
        batch = self.ledger.get_batch(batch_key)
        tickets = self.ledger.list_tickets(batch_key)
        ticket_recs = [self.ticket_reconciliation(t) for t in tickets]
        account = self.batch_account(batch_key)
        blockers: list[str] = []
        for rec, ticket in zip(ticket_recs, tickets):
            no = ticket["ticket_no"]
            if rec["loaded_offline_pending_qty"] > 0:
                blockers.append(
                    f"退场票 {no} 有 {rec['loaded_offline_pending_qty']} 袋离线装车签字"
                    "尚未由终端补传核验"
                )
            if rec["loading_point_qty"] > 0:
                blockers.append(
                    f"退场票 {no} 尚有 {rec['loading_point_qty']} 袋仍在装车点，"
                    "需装车点核对并交回后才能释放"
                )
            if ticket.get("status") == "冲突待核":
                blockers.append(f"退场票 {no} 处于离线装车与线上中止冲突待核状态")
        withdrawable = not blockers
        receipts = self.ledger.list_receipts(batch_key=batch_key)
        return {
            "batch": batch,
            "account": account,
            "tickets": ticket_recs,
            "receipts": [self._receipt_public(r) for r in receipts],
            "aggregated": {
                "loaded_qty": sum(r["loaded_qty"] for r in ticket_recs),
                "loaded_verified_qty": sum(
                    r["loaded_verified_qty"] for r in ticket_recs
                ),
                "loaded_offline_pending_qty": sum(
                    r["loaded_offline_pending_qty"] for r in ticket_recs
                ),
                "loading_point_qty": sum(r["loading_point_qty"] for r in ticket_recs),
                "returned_qty": sum(r["returned_qty"] for r in ticket_recs),
            },
            "withdrawable": withdrawable,
            "blockers": blockers,
        }

    def withdrawal_report(self, material_in_id: int, *, sync: bool = True) -> dict[str, Any]:
        row = store.find(self.MODULE_IN, int(material_in_id))
        if row is None:
            raise FlowError(f"材料进场记录 {material_in_id} 不存在", 404)
        if sync:
            self.sync_batches()
        key, batch_no, verify_state = batch_key_for_row(row)
        report = self.batch_reconciliation(key)
        report["material_in"] = row
        report["batch_key"] = key
        report["batch_no"] = batch_no
        report["verify_state"] = verify_state
        return report

    # ------------------------------------------------------------- receipt IO
    @staticmethod
    def _receipt_public(receipt: dict[str, Any]) -> dict[str, Any]:
        snap = receipt.get("snapshot") or {}
        return {
            "receipt_no": receipt["receipt_no"],
            "ticket_no": receipt["ticket_no"],
            "out_id": receipt.get("out_id"),
            "batch_key": receipt["batch_key"],
            "batch_no": (snap.get("batch") or {}).get("batch_no", ""),
            "material_name": receipt["material_name"],
            "planned_qty": receipt["planned_qty"],
            "effective_qty": receipt["effective_qty"],
            "returned_qty": receipt["returned_qty"],
            "pending_qty": receipt["pending_qty"],
            "offline_claimed_qty": receipt["offline_claimed_qty"],
            "status": receipt["status"],
            "signer": receipt["signer"],
            "shift": receipt["shift"],
            "signed_at": receipt["signed_at"],
            "replay_count": receipt["replay_count"],
            "created_at": receipt["created_at"],
            "updated_at": receipt["updated_at"],
        }

    def ticket_detail(self, ticket_no: str) -> dict[str, Any]:
        ticket = self.ledger.get_ticket(ticket_no)
        if ticket is None:
            raise FlowError(f"退场票 {ticket_no} 不存在", 404)
        rec = self.ticket_reconciliation(ticket)
        batch = self.ledger.get_batch(ticket["batch_key"])
        account = self.batch_account(ticket["batch_key"])
        receipt = self.ledger.get_receipt_by_ticket(ticket_no)
        return {
            "ticket": ticket,
            "reconciliation": rec,
            "batch": batch,
            "batch_account": account,
            "receipt": receipt,
            "events": self.ledger.events_for(ticket_no),
            "allocations": self.ledger.allocations_for(ticket_no),
            "ledger_moves": self.ledger.moves_for_ticket(ticket_no),
        }

    def list_tickets(self) -> list[dict[str, Any]]:
        result = []
        for ticket in self.ledger.list_tickets():
            rec = self.ticket_reconciliation(ticket)
            receipt = self.ledger.get_receipt_by_ticket(ticket["ticket_no"])
            result.append(
                {
                    "ticket": ticket,
                    "reconciliation": rec,
                    "receipt": self._receipt_public(receipt) if receipt else None,
                }
            )
        return result

    def list_receipts(
        self, *, batch_no: str | None = None, material_in_id: int | None = None
    ) -> list[dict[str, Any]]:
        batch_key = batch_no
        if batch_no and self.ledger.get_batch(batch_no) is None:
            self.sync_batches()
        rows = self.ledger.list_receipts(
            batch_key=batch_key, material_in_id=material_in_id
        )
        return [self._receipt_public(r) for r in rows]

    def list_batches(self) -> list[dict[str, Any]]:
        self.sync_batches()
        return [self.batch_reconciliation(b["batch_key"]) for b in self.ledger.list_batches()]

    def get_receipt(self, receipt_no: str) -> dict[str, Any]:
        receipt = self.ledger.get_receipt(receipt_no)
        if receipt is None:
            raise FlowError(f"核销回执 {receipt_no} 不存在", 404)
        detail = self.ticket_detail(receipt["ticket_no"])
        return {"receipt": receipt, "detail": detail}

    # ------------------------------------------------------- module row mirror
    def _mirror_out_row(
        self,
        *,
        ticket_no: str,
        batch: dict[str, Any],
        material_name: str,
        planned_qty: int,
        body: dict[str, Any],
    ) -> int:
        with store.edit(self.MODULE_OUT):
            records = store.rows(self.MODULE_OUT)
            new_id = max((int(r.get("id", 0)) for r in records), default=0) + 1
            row = {
                "id": new_id,
                "材料名称": material_name,
                "批号": batch.get("batch_no", ""),
                "退场数量": planned_qty,
                "实装数量": 0,
                "退场原因": str(_pick(body, "reason", "退场原因") or "余料退场"),
                "退场日期": str(_pick(body, "out_date", "退场日期") or today()),
                "登记编号": str(_pick(body, "register_no", "登记编号") or ticket_no),
                "票号": ticket_no,
                "负责人": str(_pick(body, "loader", "装车员", "负责人") or "装车员"),
                "附注": str(_pick(body, "remark", "附注") or "退场确认回执已交装车员"),
                "status": "待确认",
                "pending": True,
                "abnormal": False,
                "回执状态": "已签发",
            }
            records.append(row)
            return int(row["id"])

    def _sync_out_row_from_receipt(self, ticket: dict[str, Any], receipt: dict[str, Any]) -> None:
        out_id = ticket.get("out_id")
        if not out_id:
            return
        with store.edit(self.MODULE_OUT):
            records = store.rows(self.MODULE_OUT)
            row = next((r for r in records if int(r.get("id", -1)) == int(out_id)), None)
            if row is None:
                return
            row["实装数量"] = int(receipt.get("effective_qty", 0))
            row["票号"] = ticket["ticket_no"]
            row["回执号"] = receipt["receipt_no"]
            row["回执状态"] = receipt["status"]
            if receipt["status"] == "已核销":
                row["status"] = "已确认"
                row["pending"] = False
                row["abnormal"] = False
            elif receipt["status"] == "冲突待核":
                row["status"] = "待确认"
                row["pending"] = True
                row["abnormal"] = True
            elif receipt["status"] == "已中止":
                row["status"] = "已撤回"
                row["pending"] = False
                row["abnormal"] = True

    def _set_out_row_abnormal(self, out_id: int | None, status: str, abnormal: bool) -> None:
        if not out_id:
            return
        with store.edit(self.MODULE_OUT):
            records = store.rows(self.MODULE_OUT)
            row = next((r for r in records if int(r.get("id", -1)) == int(out_id)), None)
            if row is not None:
                row["回执状态"] = status
                row["abnormal"] = abnormal

    # ------------------------------------------------------------- status build
    def _derive_receipt_status(self, ticket: dict[str, Any], rec: dict[str, Any]) -> str:
        if ticket.get("status") == "已中止" and int(ticket.get("abort_requested") or 0):
            return "已中止"
        # 冲突是否已被“交回 + 补传核验”完全化解：三量合计覆盖申请量且无待补传/在点量。
        fully_reconciled = (
            rec["loaded_offline_pending_qty"] == 0
            and rec["loading_point_qty"] == 0
            and rec["loaded_verified_qty"]
            + rec["returned_qty"]
            + rec["abort_release_qty"]
            >= int(ticket["planned_qty"])
        )
        if (
            ticket.get("abort_requested")
            and not fully_reconciled
            and (rec["loaded_qty"] > 0 or rec["loading_point_qty"] > 0)
        ):
            return "冲突待核"
        if rec["loaded_offline_pending_qty"] > 0:
            return "离线签收待补传"
        if rec["loaded_verified_qty"] > 0 and rec["loading_point_qty"] == 0:
            return "已核销"
        if rec["loaded_verified_qty"] > 0 or rec["returned_qty"] > 0:
            return "部分核销"
        return "已签发"

    def rebuild_receipt(self, ticket_no: str) -> dict[str, Any]:
        ticket = self.ledger.get_ticket(ticket_no)
        if ticket is None:
            raise FlowError(f"退场票 {ticket_no} 不存在", 404)
        rec = self.ticket_reconciliation(ticket)
        batch = self.ledger.get_batch(ticket["batch_key"])
        events = self.ledger.events_for(ticket_no)
        allocations = self.ledger.allocations_for(ticket_no)
        moves = self.ledger.moves_for_ticket(ticket_no)
        existing = self.ledger.get_receipt_by_ticket(ticket_no)
        status = self._derive_receipt_status(ticket, rec)

        sign_events = [e for e in events if e["event_type"] == "offline_sign"]
        latest_sign = next(
            (e for e in reversed(sign_events) if e["sync_state"] == "uploaded"),
            next((e for e in reversed(sign_events)), None),
        )
        snapshot = {
            "ticket_no": ticket_no,
            "receipt_no": ticket["receipt_no"],
            "original_confirmation": ticket.get("original_confirmation") or {},
            "batch": batch,
            "buckets": rec["buckets"],
            "reconciliation": rec,
            "allocations": allocations,
            "events": [
                {
                    "event_id": e["event_id"],
                    "event_type": e["event_type"],
                    "qty": e["qty"],
                    "channel": e["channel"],
                    "sync_state": e["sync_state"],
                    "signer": e["signer"],
                    "shift": e["shift"],
                    "signature_digest": e["signature_digest"],
                    "device": e["device"],
                    "operator": e["operator"],
                    "occurred_at": e["occurred_at"],
                }
                for e in events
            ],
            "ledger_moves": moves,
            "allocation_total": sum(int(a["qty"]) for a in allocations),
        }
        receipt = {
            "receipt_no": ticket["receipt_no"],
            "ticket_no": ticket_no,
            "out_id": ticket.get("out_id"),
            "batch_key": ticket["batch_key"],
            "material_name": ticket["material_name"],
            "planned_qty": ticket["planned_qty"],
            "effective_qty": rec["loaded_verified_qty"],
            "returned_qty": rec["returned_qty"],
            "pending_qty": rec["loading_point_qty"],
            "offline_claimed_qty": rec["loaded_offline_pending_qty"],
            "status": status,
            "signer": (latest_sign or {}).get("signer", ""),
            "shift": (latest_sign or {}).get("shift", ticket.get("shift", "")),
            "signed_at": (latest_sign or {}).get("occurred_at", ""),
            "signature_digest": (latest_sign or {}).get("signature_digest", ""),
            "replay_count": int((existing or {}).get("replay_count", 0)),
            "snapshot": snapshot,
            "created_at": (existing or {}).get("created_at"),
        }
        self.ledger.upsert_receipt(receipt)
        # 票状态与回执保持一致（冲突/待补传/已核销），已中止保持。
        if ticket.get("status") != "已中止":
            self.ledger.update_ticket_status(ticket_no, status)
        saved = self.ledger.get_receipt(ticket["receipt_no"])
        assert saved is not None
        self._sync_out_row_from_receipt(ticket, saved)
        return saved

    # ------------------------------------------------------------- workflow API
    def create_ticket(self, body: dict[str, Any]) -> dict[str, Any]:
        body = body or {}
        ticket_no = str(_pick(body, "ticket_no", "票号", "回执号") or "").strip()
        if not ticket_no:
            ticket_no = new_event_id("TC")
        existing = self.ledger.get_ticket(ticket_no)
        if existing is not None:
            detail = self.ticket_detail(ticket_no)
            detail["duplicate"] = True
            detail["message"] = f"退场票 {ticket_no} 已存在，按原票回执返回（幂等）"
            return detail

        batch_no = str(_pick(body, "batch_no", "批号", "到货批次") or "").strip()
        material_in_id = _as_int(body.get("material_in_id")) if body.get("material_in_id") else None
        material_name = str(_pick(body, "material_name", "材料名称") or "").strip()
        planned_qty = _as_int(_pick(body, "planned_qty", "退场数量", "qty", "数量"))
        if planned_qty <= 0:
            raise FlowError("退场数量必须为正整数（单位：袋）")

        batch = self._resolve_batch(
            batch_no=batch_no or None,
            material_in_id=material_in_id,
            material_name=material_name,
        )
        key = batch["batch_key"]
        if not material_name:
            material_name = batch.get("material_name", "")
        if batch["verify_state"] == "待核":
            raise FlowError(
                f"批次 {key} 只有材料名称、批号无法验明，按「待核」保留原值；"
                "请先补验批号后再开退场票，不能与同名已验明批次混办。"
            )

        account = self.batch_account(key)
        if planned_qty > account["free_qty"]:
            raise FlowError(
                f"批次 {batch.get('batch_no') or key} 当前可重新办理量为 "
                f"{account['free_qty']} 袋（进场 {account['arrived_qty']}、已核销 "
                f"{account['writeoff_qty']}、已交回 {account['returned_qty']}、"
                f"在票承诺 {account['commit_qty']}），申请退场 {planned_qty} 袋超出可用量。"
            )

        shift = str(_pick(body, "shift", "班次") or "").strip()
        loader = str(_pick(body, "loader", "装车员") or "").strip()
        creator = str(_pick(body, "creator", "负责人", "材料员") or "材料员").strip()
        reason = str(_pick(body, "reason", "退场原因") or "余料退场").strip()
        original = {
            "action": "提交退场确认",
            "result": "退场确认回执已签发并交装车员",
            "ticket_no": ticket_no,
            "receipt_no": ticket_no,
            "material_name": material_name,
            "batch_no": batch.get("batch_no", ""),
            "batch_key": key,
            "planned_qty": planned_qty,
            "shift": shift,
            "loader": loader,
            "reason": reason,
            "issued_at": now_iso(),
            "note": "回执先固定原确认结果（申请退场量）；实装签字补传/重放后追加实际扣减批次与有效退量。",
        }
        self.ledger.insert_ticket(
            {
                "ticket_no": ticket_no,
                "receipt_no": ticket_no,
                "batch_key": key,
                "material_name": material_name,
                "planned_qty": planned_qty,
                "reason": reason,
                "shift": shift,
                "loader": loader,
                "creator": creator,
                "status": "已签发",
                "original_confirmation": original,
            }
        )
        out_id = self._mirror_out_row(
            ticket_no=ticket_no,
            batch=batch,
            material_name=material_name,
            planned_qty=planned_qty,
            body=body,
        )
        self.ledger.update_ticket_out_id(ticket_no, out_id)
        receipt = self.rebuild_receipt(ticket_no)
        detail = self.ticket_detail(ticket_no)
        detail["message"] = (
            f"余料单 {ticket_no} 已按批次 {batch.get('batch_no') or key} 签发 "
            f"{planned_qty} 袋退场确认回执，回执已交装车员"
        )
        detail["receipt_no"] = receipt["receipt_no"]
        return detail

    def _bind_signature(
        self, ticket: dict[str, Any], event_id: str, qty: int,
        signer: str, shift: str, supplied_digest: str,
    ) -> str:
        expected = signature_digest(
            ticket_no=ticket["ticket_no"],
            event_id=event_id,
            batch_key=ticket["batch_key"],
            qty=qty,
            signer=signer,
            shift=shift,
        )
        if supplied_digest and supplied_digest != expected:
            raise FlowError(
                "签字摘要校验失败：签名与本票号、终端事件号、到货批次、实装数量、班次绑定不一致；"
                "同班另一笔退料的签字不能互认到本票。"
            )
        reused = self.ledger.find_signature_event(expected, exclude_ticket=ticket["ticket_no"])
        if reused is not None:
            raise FlowError(
                f"该签字已绑定同班另一笔退料票 {reused['ticket_no']}（事件 {reused['event_id']}），"
                "装车签字按票独立核验，不能跨票互认。"
            )
        return expected

    def register_offline_sign(self, ticket_no: str, body: dict[str, Any]) -> dict[str, Any]:
        ticket = self.ledger.get_ticket(ticket_no)
        if ticket is None:
            raise FlowError(f"退场票 {ticket_no} 不存在", 404)
        body = body or {}
        qty = _as_int(_pick(body, "actual_qty", "实装数量", "qty", "loaded_qty"))
        if qty <= 0:
            raise FlowError("离线实装数量必须为正整数")
        if qty > int(ticket["planned_qty"]):
            raise FlowError(
                f"离线实装 {qty} 袋超过本票申请量 {ticket['planned_qty']} 袋，签字不能成立"
            )
        event_id = str(
            _pick(body, "event_id", "client_event_id", "终端事件号") or new_event_id("OFF")
        )
        signer = str(_pick(body, "signer", "签字人", "装车员") or ticket.get("loader") or "").strip()
        shift = str(_pick(body, "shift", "班次") or ticket.get("shift") or "").strip()
        supplied = str(_pick(body, "signature_digest", "digest", "签字摘要") or "").strip()
        digest = self._bind_signature(ticket, event_id, qty, signer, shift, supplied)

        existing = self.ledger.get_event(event_id)
        if existing is not None:
            if existing["ticket_no"] != ticket_no:
                raise FlowError(
                    f"终端事件 {event_id} 属于另一笔退料票 {existing['ticket_no']}，"
                    "不能把同班其他退料的离线签字登记到本票。"
                )
            detail = self.ticket_detail(ticket_no)
            detail["duplicate"] = True
            detail["message"] = "同一离线签字事件已持久化，按原记录返回（幂等）"
            return detail

        self.ledger.insert_event(
            event_id=event_id,
            ticket_no=ticket_no,
            event_type="offline_sign",
            qty=qty,
            channel="offline",
            sync_state="pending_upload",
            signer=signer,
            shift=shift,
            signature_digest=digest,
            signature=str(_pick(body, "signature", "签名") or f"{signer} 离线签字"),
            device=str(_pick(body, "device", "终端") or "装车点终端(离线)"),
            operator=signer,
            occurred_at=str(_pick(body, "signed_at", "签字时间") or now_iso()),
            payload={
                "offline": True,
                "note": "断网期间装车点实装签字，待终端恢复后补传",
                "raw": {k: v for k, v in body.items()},
            },
        )
        self.rebuild_receipt(ticket_no)
        detail = self.ticket_detail(ticket_no)
        detail["message"] = (
            f"离线签字已持久化：实装 {qty} 袋（签字人 {signer or '未署名'}，班次 {shift or '未填'}），"
            "状态为待终端补传；未装数量仍在装车点核对范围内。"
        )
        return detail

    def upload_signature(self, ticket_no: str, body: dict[str, Any]) -> dict[str, Any]:
        ticket = self.ledger.get_ticket(ticket_no)
        if ticket is None:
            raise FlowError(f"退场票 {ticket_no} 不存在", 404)
        body = body or {}
        event_id = str(_pick(body, "event_id", "client_event_id", "终端事件号") or "").strip()
        if not event_id:
            raise FlowError("补传签字必须携带离线终端事件号 event_id，以便与原签字记录对账")

        existing = self.ledger.get_event(event_id)
        if existing is not None and existing["ticket_no"] != ticket_no:
            raise FlowError(
                f"补传事件 {event_id} 属于另一笔退料票 {existing['ticket_no']}，"
                "装车签字按票绑定，不能与同班另一笔退料互认。"
            )

        qty = _as_int(_pick(body, "actual_qty", "实装数量", "qty") or (existing or {}).get("qty"))
        if qty <= 0:
            raise FlowError("补传的实装数量必须为正整数")
        signer = str(
            _pick(body, "signer", "签字人") or (existing or {}).get("signer")
            or ticket.get("loader") or ""
        ).strip()
        shift = str(
            _pick(body, "shift", "班次") or (existing or {}).get("shift")
            or ticket.get("shift") or ""
        ).strip()
        supplied = str(_pick(body, "signature_digest", "digest", "签字摘要") or "").strip()
        digest = self._bind_signature(ticket, event_id, qty, signer, shift, supplied)

        self.ledger.upsert_sign_event(
            event_id,
            ticket_no,
            qty=qty,
            channel="offline",
            sync_state="uploaded",
            signer=signer,
            shift=shift,
            signature_digest=digest,
            signature=str(_pick(body, "signature", "签名") or f"{signer} 补传签字"),
            device=str(_pick(body, "device", "终端") or (existing or {}).get("device") or "装车点终端"),
            operator=signer,
            occurred_at=str(_pick(body, "signed_at", "签字时间") or (existing or {}).get("occurred_at") or now_iso()),
            payload={"uploaded": True, "raw": {k: v for k, v in body.items()}},
        )
        receipt = self.settle(ticket_no)
        detail = self.ticket_detail(ticket_no)
        detail["message"] = (
            f"签字已补传并核验：有效退量 {receipt['effective_qty']} 袋按批次 "
            f"{ticket['batch_key']} 核销一次；回执 {receipt['receipt_no']} 已同步材料进场撤回页。"
        )
        detail["receipt_no"] = receipt["receipt_no"]
        return detail

    def register_return(self, ticket_no: str, body: dict[str, Any]) -> dict[str, Any]:
        ticket = self.ledger.get_ticket(ticket_no)
        if ticket is None:
            raise FlowError(f"退场票 {ticket_no} 不存在", 404)
        body = body or {}
        qty = _as_int(_pick(body, "returned_qty", "交回数量", "qty", "return_qty"))
        if qty <= 0:
            raise FlowError("交回数量必须为正整数")
        rec_before = self.ticket_reconciliation(ticket)
        max_returnable = (
            int(ticket["planned_qty"])
            - rec_before["loaded_qty"]
            - rec_before["returned_qty"]
            - rec_before["abort_release_qty"]
        )
        if qty > max(0, max_returnable):
            raise FlowError(
                f"交回 {qty} 袋超过本票未装余量 {max(0, max_returnable)} 袋"
                f"（已装签字 {rec_before['loaded_qty']}、已交回 {rec_before['returned_qty']}）；"
                "未装数量须经装车点核对后按实交回。"
            )
        event_id = str(
            _pick(body, "event_id", "client_event_id", "交回事件号")
            or new_event_id("RET")
        )
        if self.ledger.get_event(event_id) is not None:
            detail = self.ticket_detail(ticket_no)
            detail["duplicate"] = True
            detail["message"] = "同一交回事件已入账，按原记录返回（幂等）"
            return detail

        checker = str(_pick(body, "checker", "核对人", "operator") or "装车点核对员").strip()
        location = str(_pick(body, "location", "交回地点") or "装车点→材料仓").strip()
        self.ledger.insert_event(
            event_id=event_id,
            ticket_no=ticket_no,
            event_type="return",
            qty=qty,
            channel="loading_point",
            sync_state="synced",
            operator=checker,
            device=location,
            occurred_at=str(_pick(body, "returned_at", "交回时间") or now_iso()),
            payload={"checker": checker, "location": location},
        )
        self.ledger.add_move(
            batch_key=ticket["batch_key"],
            move_type="return_release",
            qty=qty,
            direction="in",
            ticket_no=ticket_no,
            event_id=event_id,
            remark=f"装车点核对交回 {qty} 袋，释放回仓（核对人 {checker}）",
        )
        self.rebuild_receipt(ticket_no)
        detail = self.ticket_detail(ticket_no)
        detail["message"] = f"装车点核对交回 {qty} 袋已入仓并释放可用量，交回事件 {event_id} 已持久化。"
        return detail

    def abort_ticket(self, ticket_no: str, body: dict[str, Any]) -> dict[str, Any]:
        ticket = self.ledger.get_ticket(ticket_no)
        if ticket is None:
            raise FlowError(f"退场票 {ticket_no} 不存在", 404)
        body = body or {}
        reason = str(_pick(body, "reason", "abort_reason", "中止原因") or "库管在线上中止余料单").strip()
        operator = str(_pick(body, "operator", "负责人") or "库管").strip()
        abort_event_id = str(_pick(body, "event_id") or f"abort:{ticket_no}")
        if self.ledger.get_event(abort_event_id) is None:
            self.ledger.insert_event(
                event_id=abort_event_id,
                ticket_no=ticket_no,
                event_type="abort",
                qty=0,
                channel="online",
                sync_state="synced",
                operator=operator,
                payload={"reason": reason},
            )
        rec = self.ticket_reconciliation(ticket)
        has_loading_evidence = rec["loaded_qty"] > 0
        if has_loading_evidence:
            # 冲突路径：线上中止不能覆盖离线签字事实，也不能提前释放未装量。
            self.ledger.update_ticket_status(
                ticket_no, "冲突待核", abort_requested=True, abort_reason=reason
            )
            self._set_out_row_abnormal(ticket.get("out_id"), "冲突待核", True)
            self.rebuild_receipt(ticket_no)
            detail = self.ticket_detail(ticket_no)
            detail["conflict"] = True
            detail["message"] = (
                f"线上中止与离线装车记录冲突：已有装车签字主张 {rec['loaded_qty']} 袋"
                f"（其中待补传 {rec['loaded_offline_pending_qty']}），"
                f"装车点仍有 {rec['loading_point_qty']} 袋待核对交回。"
                "已装量只按补传核验核销一次；未装量须交回核对后释放，中止操作不自动回库。"
            )
            return detail

        # 无任何装车证据的纯线上中止：未承诺实装，按未交回数量释放承诺。
        release_qty = (
            int(ticket["planned_qty"])
            - rec["returned_qty"]
            - rec["abort_release_qty"]
        )
        if release_qty > 0:
            self.ledger.add_move(
                batch_key=ticket["batch_key"],
                move_type="abort_release",
                qty=release_qty,
                direction="in",
                ticket_no=ticket_no,
                event_id=abort_event_id,
                remark=f"线上中止余料单，未装车 {release_qty} 袋释放回仓（{reason}）",
            )
        self.ledger.update_ticket_status(
            ticket_no, "已中止", abort_requested=True, abort_reason=reason
        )
        self._set_out_row_abnormal(ticket.get("out_id"), "已中止", True)
        self.rebuild_receipt(ticket_no)
        detail = self.ticket_detail(ticket_no)
        detail["conflict"] = False
        detail["message"] = f"余料单 {ticket_no} 已线上中止，{release_qty} 袋未装数量已释放回仓。"
        return detail

    def settle(self, ticket_no: str) -> dict[str, Any]:
        """幂等结算：把已补传核验的装车事件写成唯一核销流水与批次扣减明细。"""
        ticket = self.ledger.get_ticket(ticket_no)
        if ticket is None:
            raise FlowError(f"退场票 {ticket_no} 不存在", 404)
        for event in self.ledger.events_for(ticket_no):
            is_verified_sign = (
                event["event_type"] == "offline_sign" and event["sync_state"] == "uploaded"
            )
            is_online_confirm = event["event_type"] == "online_confirm"
            if not (is_verified_sign or is_online_confirm):
                continue
            qty = int(event["qty"])
            if qty <= 0:
                continue
            self.ledger.add_move(
                batch_key=ticket["batch_key"],
                move_type="writeoff",
                qty=qty,
                direction="out",
                ticket_no=ticket_no,
                event_id=event["event_id"],
                remark="实装签字核验通过，实际扣减到货批次（只扣一次）",
            )
            batch = self.ledger.get_batch(ticket["batch_key"])
            self.ledger.add_allocation(
                receipt_no=ticket["receipt_no"],
                ticket_no=ticket_no,
                batch_key=ticket["batch_key"],
                batch_no=(batch or {}).get("batch_no", ""),
                qty=qty,
                event_id=event["event_id"],
            )
        return self.rebuild_receipt(ticket_no)

    def replay_ticket(self, ticket_no: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        ticket = self.ledger.get_ticket(ticket_no)
        if ticket is None:
            raise FlowError(f"退场票 {ticket_no} 不存在", 404)
        body = body or {}
        replay_count = self.ledger.increment_replay(ticket["receipt_no"])
        self.ledger.insert_event(
            event_id=new_event_id("REPLAY"),
            ticket_no=ticket_no,
            event_type="replay",
            qty=0,
            channel="online",
            sync_state="synced",
            operator=str(_pick(body, "operator") or "终端重放"),
            payload={"replay_count": replay_count, "note": "重放同一张票，幂等结算"},
        )
        receipt = self.settle(ticket_no)
        detail = self.ticket_detail(ticket_no)
        detail["replay_count"] = receipt["replay_count"]
        detail["idempotent"] = True
        detail["message"] = (
            f"同一张票第 {replay_count} 次重放完成：回执号 {receipt['receipt_no']} 不变，"
            f"有效退量仍为 {receipt['effective_qty']} 袋，核销流水未重复入账。"
        )
        return detail

    # ------------------------------------------------------- material-in withdraw
    def check_withdrawal(self, material_in_id: int) -> dict[str, Any]:
        return self.withdrawal_report(material_in_id, sync=True)

    def execute_withdrawal(self, material_in_id: int) -> dict[str, Any]:
        report = self.withdrawal_report(material_in_id, sync=True)
        if not report["withdrawable"]:
            return {
                "ok": False,
                "message": "材料进场撤回核对未通过：" + "；".join(report["blockers"]),
                "reconciliation": report,
            }
        row = report["material_in"]
        key = report["batch_key"]
        with store.edit(self.MODULE_IN):
            records = store.rows(self.MODULE_IN)
            target = next((r for r in records if int(r.get("id", -1)) == int(material_in_id)), None)
            if target is None:
                raise FlowError(f"材料进场记录 {material_in_id} 不存在", 404)
            receipt_nos = [r["receipt_no"] for r in report["receipts"]]
            target["status"] = "已撤回"
            target["pending"] = False
            target["abnormal"] = True
            target["撤回核销回执"] = receipt_nos
            target["撤回三量核对"] = report["aggregated"]
        self.ledger.set_batch_state(key, "已撤回")
        return {
            "ok": True,
            "message": (
                f"材料进场 {material_in_id}（批次 {report['batch_no'] or key}）已实际撤回："
                f"已装核销 {report['aggregated']['loaded_verified_qty']} 袋、"
                f"装车点待确认 {report['aggregated']['loading_point_qty']} 袋、"
                f"已交回仓 {report['aggregated']['returned_qty']} 袋；"
                f"关联退场核销回执 {', '.join(receipt_nos) or '无'} 已存档可查。"
            ),
            "entry": store.find(self.MODULE_IN, int(material_in_id)),
            "reconciliation": report,
        }

    def gate_generic_withdrawal(self, material_in_id: int) -> tuple[bool, str, dict[str, Any]]:
        """供通用材料进场「撤回记录」动作调用：只读核对，不在事务内写台账。"""
        row = store.find(self.MODULE_IN, int(material_in_id))
        if row is None:
            return False, f"材料进场 {material_in_id} 不存在或已归档", {}
        key, _, _ = batch_key_for_row(row)
        report = self.batch_reconciliation(key)
        report["material_in"] = row
        report["batch_key"] = key
        if report["withdrawable"]:
            return True, (
                f"撤回核对通过：已装核销 {report['aggregated']['loaded_verified_qty']}、"
                f"装车点待确认 {report['aggregated']['loading_point_qty']}、"
                f"已交回仓 {report['aggregated']['returned_qty']}"
            ), report
        summary = "；".join(report["blockers"])
        return False, f"材料进场撤回核对未通过，系统须分别核对三量：{summary}", report


exit_receipt_service = ExitReceiptService()
