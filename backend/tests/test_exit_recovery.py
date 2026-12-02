"""M7 余料退场回执持久化与失败恢复的端到端领域测试（stdlib unittest）。

运行：cd backend && .venv/bin/python -m unittest discover -s tests -v
覆盖题述验收主线：
M7 进场 10 -> 领 6 签回执 -> 离线签实装 4 -> 进场撤回核对被拦（三量 4/2/0）
-> 线上中止冲突不释放 -> 交回 2 -> 补传签字 -> 重放同票幂等 -> 有效退量仅 4、
剩余 6 可重新办理、4 袋不被撤回/重放放回 -> 同班另一笔签字不得互认 ->
无批号旧登记保留待核、同名 M8 独立办理 -> 核对通过后实际撤回。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

_TMP_DIR = tempfile.mkdtemp(prefix="m7-exit-test-")
os.environ.setdefault("WORKBENCH_DB", str(Path(_TMP_DIR) / "m7-test.sqlite3"))

from app.services.exit_receipt import (  # noqa: E402
    FlowError,
    exit_receipt_service as flow,
    signature_digest,
)
from app.services.material_in import MaterialInService  # noqa: E402


class M7ExitRecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.in_service = MaterialInService()
        # 全新临时库中 seed 已含：id4 无批号旧登记（袋装水泥 20，待核）、
        # id5 同名独立批次 M8（袋装水泥 24）。
        entry, missing = cls.in_service.create_entry(
            {
                "材料名称": "袋装水泥",
                "规格型号": "P·O 42.5 50kg/袋",
                "进场数量": 10,
                "批号": "M7",
                "供应商": "城西建材站",
                "登记编号": "MATE-M7-20261201",
                "负责人": "材料员李霞",
                "附注": "M7 到货 10 袋",
            }
        )
        assert not missing, missing
        cls.m7_id = entry["id"]
        entry2, missing2 = cls.in_service.run_action(cls.m7_id, "确认进场")
        assert entry2 is not None, missing2
        cls.ticket_no = "TC-M7-001"
        cls.event_off = "EVT-OFF-M7-001"
        cls.event_ret = "EVT-RET-M7-001"
        cls.signer = "装车员赵师傅"
        cls.shift = "白班"

    def _digest(self, event_id: str, qty: int) -> str:
        return signature_digest(
            ticket_no=self.ticket_no,
            event_id=event_id,
            batch_key="M7",
            qty=qty,
            signer=self.signer,
            shift=self.shift,
        )

    def test_01_full_recovery_story(self) -> None:
        # ---- 1. 给 M7 领 6 袋，回执交装车员 ----
        ticket = flow.create_ticket(
            {
                "ticket_no": self.ticket_no,
                "batch_no": "M7",
                "planned_qty": 6,
                "shift": self.shift,
                "loader": self.signer,
                "reason": "余料退场",
                "creator": "材料员李霞",
            }
        )
        self.assertEqual(ticket["ticket"]["status"], "已签发")
        self.assertEqual(ticket["receipt"]["receipt_no"], self.ticket_no)
        acct = flow.batch_account("M7")
        self.assertEqual(acct["arrived_qty"], 10)
        self.assertEqual(acct["free_qty"], 4)  # 6 袋已承诺到装车点

        # 同票重复开单幂等，不重复承诺。
        again = flow.create_ticket({"ticket_no": self.ticket_no, "batch_no": "M7", "planned_qty": 6})
        self.assertTrue(again.get("duplicate"))
        self.assertEqual(flow.batch_account("M7")["commit_qty"], 6)

        # ---- 2. 现场离线签实装 4（另 2 袋未装）----
        d4 = self._digest(self.event_off, 4)
        off = flow.register_offline_sign(
            self.ticket_no,
            {
                "event_id": self.event_off,
                "actual_qty": 4,
                "signer": self.signer,
                "shift": self.shift,
                "signature_digest": d4,
                "device": "装车点终端-07(离线)",
                "signed_at": "2026-12-01T10:20:00+08:00",
            },
        )
        rec = off["reconciliation"]
        self.assertEqual(rec["buckets"]["已装"], 4)
        self.assertEqual(rec["buckets"]["仍交由装车点确认"], 2)
        self.assertEqual(rec["buckets"]["已交回仓里"], 0)
        self.assertEqual(rec["loaded_offline_pending_qty"], 4)
        self.assertEqual(off["receipt"]["status"], "离线签收待补传")
        # 离线主张尚未核销：有效退量仍为 0，库存不被扣成 6。
        self.assertEqual(flow.batch_account("M7")["writeoff_qty"], 0)
        self.assertEqual(flow.batch_account("M7")["free_qty"], 4)

        # ---- 3. 从材料进场尝试撤回：必须被三量核对拦截 ----
        report = flow.check_withdrawal(self.m7_id)
        self.assertFalse(report["withdrawable"])
        self.assertTrue(any("补传核验" in b for b in report["blockers"]))
        self.assertTrue(any("装车点" in b for b in report["blockers"]))
        gate_result = self.in_service.run_action(self.m7_id, "撤回记录")
        gate_ok, gate_msg = gate_result
        self.assertIsNone(gate_ok)
        self.assertIn("撤回核对未通过", gate_msg)
        # 进场记录状态未被改成已撤回。
        self.assertEqual(self.in_service.get_entry(self.m7_id)["status"], "已确认")

        # ---- 4. 库管在线上中止余料单：冲突，不自动释放 ----
        abort = flow.abort_ticket(
            self.ticket_no, {"reason": "断网冲突，库管线上中止余料单", "operator": "库管周敏"}
        )
        self.assertTrue(abort["conflict"])
        self.assertEqual(abort["ticket"]["status"], "冲突待核")
        acct = flow.batch_account("M7")
        self.assertEqual(acct["abort_release_qty"], 0)  # 冲突路径不释放
        self.assertEqual(acct["free_qty"], 4)  # 4 袋仍在装车点主张内，2 袋未交回
        moves = flow.ledger.moves_for("M7")
        self.assertFalse(any(m["move_type"] == "abort_release" for m in moves))

        # ---- 5. 装车点核对并交回 2 袋 ----
        ret = flow.register_return(
            self.ticket_no,
            {
                "event_id": self.event_ret,
                "returned_qty": 2,
                "checker": "装车点核对员孙磊",
                "location": "装车点→材料仓 M7 货位",
            },
        )
        rec = ret["reconciliation"]
        self.assertEqual(rec["buckets"]["已交回仓里"], 2)
        self.assertEqual(rec["buckets"]["仍交由装车点确认"], 0)
        acct = flow.batch_account("M7")
        self.assertEqual(acct["returned_qty"], 2)
        self.assertEqual(acct["free_qty"], 6)  # 交回的 2 袋恢复可用
        # 超额交回必须被拒。
        with self.assertRaises(FlowError):
            flow.register_return(self.ticket_no, {"returned_qty": 1, "event_id": "EVT-RET-EXTRA"})

        # ---- 6. 终端补传签字 ----
        up = flow.upload_signature(
            self.ticket_no,
            {
                "event_id": self.event_off,
                "actual_qty": 4,
                "signer": self.signer,
                "shift": self.shift,
                "signature_digest": d4,
            },
        )
        receipt = up["receipt"]
        self.assertEqual(receipt["status"], "已核销")
        self.assertEqual(receipt["effective_qty"], 4)  # 有效退量只有 4
        self.assertEqual(receipt["returned_qty"], 2)
        self.assertEqual(receipt["pending_qty"], 0)
        allocs = up["allocations"]
        self.assertEqual(len(allocs), 1)
        self.assertEqual((allocs[0]["batch_key"], allocs[0]["qty"]), ("M7", 4))
        acct = flow.batch_account("M7")
        self.assertEqual(acct["writeoff_qty"], 4)  # 4 袋只扣一次
        self.assertEqual(acct["free_qty"], 6)  # 10 - 4 = 剩余 6

        # ---- 7. 重放同一张票：幂等，回执原号不变、不重复扣 ----
        r1 = flow.replay_ticket(self.ticket_no)
        r2 = flow.replay_ticket(self.ticket_no)
        self.assertEqual(r1["receipt"]["receipt_no"], self.ticket_no)
        self.assertEqual(r2["receipt"]["receipt_no"], self.ticket_no)
        self.assertGreaterEqual(r2["replay_count"], 2)
        writeoff_moves = [
            m for m in flow.ledger.moves_for("M7") if m["move_type"] == "writeoff"
        ]
        self.assertEqual(len(writeoff_moves), 1)
        self.assertEqual(sum(int(m["qty"]) for m in writeoff_moves), 4)
        self.assertEqual(flow.batch_account("M7")["free_qty"], 6)  # 重放不把 4 放回

        # 重复补传同一签字事件也不重复扣。
        flow.upload_signature(
            self.ticket_no,
            {"event_id": self.event_off, "actual_qty": 4, "signer": self.signer, "shift": self.shift,
             "signature_digest": d4},
        )
        self.assertEqual(
            len([m for m in flow.ledger.moves_for("M7") if m["move_type"] == "writeoff"]), 1
        )

        # ---- 8. 同班另一笔退料（同名 M8 批次、同班次同装车员）签字不得互认 ----
        t8 = "TC-M8-001"
        e8 = "EVT-OFF-M8-001"
        flow.create_ticket(
            {"ticket_no": t8, "batch_no": "M8", "planned_qty": 5,
             "shift": self.shift, "loader": self.signer, "reason": "余料退场"}
        )
        d8 = signature_digest(
            ticket_no=t8, event_id=e8, batch_key="M8", qty=5,
            signer=self.signer, shift=self.shift,
        )
        flow.register_offline_sign(
            t8, {"event_id": e8, "actual_qty": 5, "signer": self.signer,
                 "shift": self.shift, "signature_digest": d8}
        )
        flow.upload_signature(
            t8, {"event_id": e8, "actual_qty": 5, "signer": self.signer,
                 "shift": self.shift, "signature_digest": d8}
        )
        self.assertEqual(flow.get_receipt(t8)["receipt"]["effective_qty"], 5)

        # 拿 M8 的签字事件去补传 M7 票 -> 拒绝。
        with self.assertRaises(FlowError) as ctx:
            flow.upload_signature(
                self.ticket_no,
                {"event_id": e8, "actual_qty": 5, "signer": self.signer,
                 "shift": self.shift, "signature_digest": d8},
            )
        self.assertIn("另一笔退料", str(ctx.exception))
        # 拿 M8 的摘要伪造 M7 签字 -> 绑定校验拒绝。
        with self.assertRaises(FlowError):
            flow.register_offline_sign(
                self.ticket_no,
                {"event_id": "EVT-FAKE-M7", "actual_qty": 4, "signer": self.signer,
                 "shift": self.shift, "signature_digest": d8},
            )
        # M7 回执仍是有效 4，未被污染。
        self.assertEqual(flow.get_receipt(self.ticket_no)["receipt"]["effective_qty"], 4)

        # ---- 9. 核对通过，回执同步到进场撤回页，实际撤回 M7 ----
        report = flow.check_withdrawal(self.m7_id)
        self.assertTrue(report["withdrawable"], report["blockers"])
        synced = flow.list_receipts(material_in_id=self.m7_id)
        self.assertTrue(any(r["receipt_no"] == self.ticket_no for r in synced))
        withdrawn = flow.execute_withdrawal(self.m7_id)
        self.assertTrue(withdrawn["ok"], withdrawn.get("message"))
        self.assertEqual(self.in_service.get_entry(self.m7_id)["status"], "已撤回")
        self.assertIn(self.ticket_no, self.in_service.get_entry(self.m7_id)["撤回核销回执"])

        # ---- 10. 剩余 6 可重新办理：新开 6 袋退场票成功 ----
        t2 = flow.create_ticket(
            {"ticket_no": "TC-M7-002", "batch_no": "M7", "planned_qty": 6,
             "shift": "夜班", "loader": "装车员钱进", "reason": "余料重新办理"}
        )
        self.assertFalse(t2.get("ok") is False)
        self.assertEqual(t2["ticket"]["planned_qty"], 6)
        # 再开 1 袋则无可用量（6 已被新票承诺）。
        with self.assertRaises(FlowError) as ctx:
            flow.create_ticket({"ticket_no": "TC-M7-003", "batch_no": "M7", "planned_qty": 1})
        self.assertIn("超出可用量", str(ctx.exception))
        # 实际装走的 4 始终没有被任何撤回/重试放回：M7 核销恒为 4。
        self.assertEqual(flow.batch_account("M7")["writeoff_qty"], 4)

        # ---- 11. 无批号历史记录保留原值作待核；同名 M8 独立 ----
        batches = {b["batch"]["batch_key"]: b for b in flow.list_batches()}
        pending_key = "PENDING:material_in:4"
        self.assertIn(pending_key, batches)
        pending = batches[pending_key]["batch"]
        self.assertEqual(pending["verify_state"], "待核")
        self.assertEqual(pending["batch_no"], "")  # 原始批号缺失，原值（空）保留
        self.assertEqual(pending["material_name"], "袋装水泥")
        self.assertEqual(pending["arrived_qty"], 20)
        # 待核批次没有被 M7/M8 的票扣动。
        self.assertEqual(batches[pending_key]["account"]["writeoff_qty"], 0)
        self.assertEqual(batches[pending_key]["account"]["free_qty"], 20)
        m8 = batches["M8"]
        self.assertEqual(m8["batch"]["verify_state"], "已验明")
        self.assertEqual(m8["batch"]["arrived_qty"], 24)
        self.assertEqual(m8["account"]["writeoff_qty"], 5)  # M8 自己的 5 袋
        # 账式 free = 进场 - 承诺(commit 5) + 交回(0) + 中止释放(0) = 19；
        # writeoff 是 commit 的一部分，不重复参与 free 公式。
        self.assertEqual(m8["account"]["free_qty"], 19)

        # 通用材料进场列表把旧登记标成待核。
        rows, total = self.in_service.list_entries(size=200)
        old_row = next(r for r in rows if r["id"] == 4)
        self.assertEqual(old_row["批号核验状态"], "待核")
        m8_row = next(r for r in rows if r["id"] == 5)
        self.assertEqual(m8_row["批号核验状态"], "已验明")


if __name__ == "__main__":
    unittest.main(verbosity=2)
