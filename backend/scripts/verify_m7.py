#!/usr/bin/env python3
"""M7 余料退场回执持久化与失败恢复 —— 端到端验收脚本（仅用标准库）。

用法：
    cd backend
    ./run.sh &                       # 启动 FastAPI（默认 127.0.0.1:8000）
    .venv/bin/python scripts/verify_m7.py
    # 或指定地址：
    .venv/bin/python scripts/verify_m7.py --base-url http://127.0.0.1:8000

脚本按题述主线逐步调用真实 HTTP 接口并核对：
  M7 进场 10 -> 领 6 签回执 -> 离线签实装 4 -> 进场撤回尝试（三量 4/2/0 被拦）
  -> 线上中止冲突不释放 -> 装车点交回 2 -> 补传签字 -> 重放同票幂等
  -> 有效退量仅 4、剩余 6 可重新办理、4 袋不被撤回/重放放回
  -> 同班另一笔 M8 退料签字不得互认 -> 无批号旧登记待核、同名 M8 独立。
建议对全新数据库运行（脚本会自行登记 M7；固定票号重跑时走幂等返回）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from typing import Any


def make_digest(ticket_no: str, event_id: str, batch_key: str, qty: int,
                signer: str, shift: str) -> str:
    raw = "|".join([ticket_no, event_id, batch_key, str(int(qty)), signer or "", shift or ""])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Client:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body or {}).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.base}{path}", data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8") or "{}")
            except json.JSONDecodeError:
                payload = {"ok": False, "message": f"HTTP {exc.code}"}
            return exc.code, payload

    def get(self, path: str) -> dict[str, Any]:
        _, data = self.call("GET", path)
        return data

    def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        _, data = self.call("POST", path, body)
        return data


class Report:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.lines: list[str] = []

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed += 1
            self.lines.append(f"  ✅ {name}" + (f" —— {detail}" if detail else ""))
            print(f"  [PASS] {name}" + (f" | {detail}" if detail else ""))
        else:
            self.failed += 1
            self.lines.append(f"  ❌ {name}" + (f" —— {detail}" if detail else ""))
            print(f"  [FAIL] {name}" + (f" | {detail}" if detail else ""))


def main() -> int:
    parser = argparse.ArgumentParser(description="M7 退场回执恢复验收")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    api = Client(args.base_url)
    rep = Report()

    print(f"== M7 余料退场回执恢复验收（{args.base_url}） ==")
    health = api.get("/api/health")
    rep.check("后端健康检查", health.get("ok") is True, str(health.get("modules")))

    # 0. 登记并确认 M7 进场 10 袋（若库中已有同批号已确认记录也允许复用）。
    print("\n[1] 材料进场：登记 M7 / 10 袋并确认")
    created = api.post("/api/material_in", {
        "values": {
            "材料名称": "袋装水泥", "规格型号": "P·O 42.5 50kg/袋",
            "进场数量": 10, "批号": "M7", "供应商": "城西建材站",
            "登记编号": "MATE-M7-20261201", "负责人": "材料员李霞",
            "附注": "M7 到货 10 袋（验收脚本）",
        }
    })
    m7_id = (created.get("entry") or {}).get("id")
    if m7_id is None:
        # 重跑场景：从列表里找已存在的 M7。
        rows = api.get("/api/material_in?size=200").get("items", [])
        m7_id = next((r["id"] for r in rows if str(r.get("批号")) == "M7"), None)
    rep.check("M7 进场记录存在", m7_id is not None, f"material_in id={m7_id}")
    if m7_id is not None:
        act = api.post(f"/api/material_in/{m7_id}/actions", {"action": "确认进场"})
        rep.check("M7 确认进场", act.get("ok") is True, act.get("message", ""))

    ticket_no = "TC-M7-HTTP-01"
    event_off = "EVT-OFF-M7-HTTP-01"
    event_ret = "EVT-RET-M7-HTTP-01"
    signer = "装车员赵师傅"
    shift = "白班"
    d4 = make_digest(ticket_no, event_off, "M7", 4, signer, shift)

    # 1. 领 6 袋开票，回执交装车员。
    print("\n[2] 给 M7 领 6 袋，签发退场确认回执")
    t = api.post("/api/exit-flow/tickets", {
        "ticket_no": ticket_no, "batch_no": "M7", "planned_qty": 6,
        "shift": shift, "loader": signer, "reason": "余料退场", "creator": "材料员李霞",
    })
    rep.check("开票成功", t.get("ok") is True and t.get("ticket", {}).get("planned_qty") == 6,
              t.get("message", t.get("detail", "")))
    rep.check("回执原号=票号", (t.get("receipt") or {}).get("receipt_no") == ticket_no)
    rep.check("领票后 M7 可用量=4（10-6 承诺）",
              (t.get("batch_account") or {}).get("free_qty") == 4,
              str(t.get("batch_account")))

    # 2. 离线签实装 4。
    print("\n[3] 装车点断网：终端离线签实装 4 袋、2 袋未装")
    off = api.post(f"/api/exit-flow/tickets/{ticket_no}/offline-sign", {
        "event_id": event_off, "actual_qty": 4, "signer": signer, "shift": shift,
        "signature_digest": d4, "device": "装车点终端-07(离线)",
    })
    rec = (off.get("reconciliation") or {})
    buckets = rec.get("buckets") or {}
    rep.check("离线签字持久化", off.get("ok") is True, off.get("message", ""))
    rep.check("三量：已装=4", buckets.get("已装") == 4, str(buckets))
    rep.check("三量：仍交由装车点确认=2", buckets.get("仍交由装车点确认") == 2)
    rep.check("三量：已交回仓里=0", buckets.get("已交回仓里") == 0)
    rep.check("离线主张待补传（有效退量暂为 0）",
              (off.get("receipt") or {}).get("effective_qty") == 0)

    # 3. 从进场尝试撤回：核对拦截。
    print("\n[4] 从材料进场尝试撤回 M7：系统分别核对三量并拦截")
    check = api.post(f"/api/exit-flow/material-in/{m7_id}/withdrawal-check", {})
    report = check.get("report") or {}
    rep.check("撤回核对返回报告", check.get("ok") is True)
    rep.check("存在未结清量时不可撤回", report.get("withdrawable") is False,
              "；".join(report.get("blockers", [])))
    gate = api.post(f"/api/material_in/{m7_id}/actions", {"action": "撤回记录"})
    rep.check("通用撤回动作被拒绝", gate.get("ok") is False and "撤回核对未通过" in gate.get("message", ""),
              gate.get("message", ""))
    m7_row = api.get(f"/api/material_in/{m7_id}")
    rep.check("M7 状态仍为已确认（未被撤回）", m7_row.get("status") == "已确认", m7_row.get("status"))

    # 4. 库管线上中止 -> 冲突，不自动释放。
    print("\n[5] 库管线上中止余料单：离线装车与线上回收冲突")
    ab = api.post(f"/api/exit-flow/tickets/{ticket_no}/abort",
                  {"reason": "断网冲突，库管线上中止余料单", "operator": "库管周敏"})
    rep.check("中止标记冲突", ab.get("conflict") is True and ab.get("ticket", {}).get("status") == "冲突待核",
              ab.get("message", ""))
    acct = (ab.get("batch_account") or {})
    rep.check("冲突路径不写中止释放、可用量仍为 4",
              acct.get("abort_release_qty") == 0 and acct.get("free_qty") == 4, str(acct))

    # 5. 装车点交回 2。
    print("\n[6] 装车点核对并交回未装的 2 袋")
    ret = api.post(f"/api/exit-flow/tickets/{ticket_no}/return", {
        "event_id": event_ret, "returned_qty": 2,
        "checker": "装车点核对员孙磊", "location": "装车点→材料仓 M7 货位",
    })
    rb = ((ret.get("reconciliation") or {}).get("buckets") or {})
    rep.check("交回 2 入账", ret.get("ok") is True, ret.get("message", ""))
    rep.check("三量：已交回=2、在点=0", rb.get("已交回仓里") == 2 and rb.get("仍交由装车点确认") == 0, str(rb))
    rep.check("交回后 M7 可用量恢复为 6", (ret.get("batch_account") or {}).get("free_qty") == 6,
              str(ret.get("batch_account")))

    # 6. 补传签字。
    print("\n[7] 终端补传签字，核验绑定后核销")
    up = api.post(f"/api/exit-flow/tickets/{ticket_no}/sign-upload", {
        "event_id": event_off, "actual_qty": 4, "signer": signer,
        "shift": shift, "signature_digest": d4,
    })
    rcpt = up.get("receipt") or {}
    rep.check("补传成功且回执已核销", up.get("ok") is True and rcpt.get("status") == "已核销",
              up.get("message", ""))
    rep.check("有效退量只有 4", rcpt.get("effective_qty") == 4, f"effective={rcpt.get('effective_qty')}")
    rep.check("回执记录实际扣减批次 M7/4",
              any(a.get("batch_key") == "M7" and a.get("qty") == 4 for a in up.get("allocations", [])),
              json.dumps(up.get("allocations", []), ensure_ascii=False))
    rep.check("M7 核销流水仅 4 袋一次",
              sum(int(m["qty"]) for m in up.get("ledger_moves", []) if m["move_type"] == "writeoff") == 4
              and len([m for m in up.get("ledger_moves", []) if m["move_type"] == "writeoff"]) == 1)

    # 7. 重放同一张票两次 + 重复补传。
    print("\n[8] 重放同一张票：同回执号、幂等不重复扣")
    r1 = api.post(f"/api/exit-flow/tickets/{ticket_no}/replay", {})
    r2 = api.post(f"/api/exit-flow/tickets/{ticket_no}/replay", {})
    rep.check("重放回执原号不变", (r1.get("receipt") or {}).get("receipt_no") == ticket_no
              and (r2.get("receipt") or {}).get("receipt_no") == ticket_no)
    rep.check("重放计数递增", int((r2.get("receipt") or {}).get("replay_count", 0)) >= 2)
    wm = [m for m in (r2.get("ledger_moves") or []) if m["move_type"] == "writeoff"]
    rep.check("重放后 writeoff 仍只有 1 条/4 袋", len(wm) == 1 and sum(int(m["qty"]) for m in wm) == 4,
              json.dumps(wm, ensure_ascii=False))
    rep.check("重放后 M7 可用量仍为 6（4 袋未被放回）",
              (r2.get("batch_account") or {}).get("free_qty") == 6)
    dup_up = api.post(f"/api/exit-flow/tickets/{ticket_no}/sign-upload", {
        "event_id": event_off, "actual_qty": 4, "signer": signer,
        "shift": shift, "signature_digest": d4})
    rep.check("重复补传幂等", dup_up.get("ok") is True
              and (dup_up.get("receipt") or {}).get("effective_qty") == 4)

    # 8. 同班另一笔退料 M8（同名材料、同班次同装车员），签字不得互认。
    print("\n[9] 同班另一笔退料 M8：独立办理且签字不得互认")
    t8 = "TC-M8-HTTP-01"
    e8 = "EVT-OFF-M8-HTTP-01"
    d8 = make_digest(t8, e8, "M8", 5, signer, shift)
    c8 = api.post("/api/exit-flow/tickets", {
        "ticket_no": t8, "batch_no": "M8", "planned_qty": 5,
        "shift": shift, "loader": signer, "reason": "余料退场（同班另一笔）"})
    rep.check("M8 同名批次独立开票", c8.get("ok") is True, c8.get("message", ""))
    api.post(f"/api/exit-flow/tickets/{t8}/offline-sign",
             {"event_id": e8, "actual_qty": 5, "signer": signer, "shift": shift, "signature_digest": d8})
    u8 = api.post(f"/api/exit-flow/tickets/{t8}/sign-upload",
                  {"event_id": e8, "actual_qty": 5, "signer": signer, "shift": shift, "signature_digest": d8})
    rep.check("M8 自己的签字正常核销 5", (u8.get("receipt") or {}).get("effective_qty") == 5)
    cross = api.post(f"/api/exit-flow/tickets/{ticket_no}/sign-upload",
                     {"event_id": e8, "actual_qty": 5, "signer": signer, "shift": shift, "signature_digest": d8})
    rep.check("用 M8 签字补传 M7 被拒绝（不互认）",
              cross.get("ok") is False and "另一笔退料" in cross.get("message", ""), cross.get("message", ""))
    fake = api.post(f"/api/exit-flow/tickets/{ticket_no}/offline-sign", {
        "event_id": "EVT-FAKE-M7-HTTP", "actual_qty": 4, "signer": signer,
        "shift": shift, "signature_digest": d8})
    rep.check("伪造摘要绑定校验被拒", fake.get("ok") is False and "摘要" in fake.get("message", ""),
              fake.get("message", ""))
    m7_rcpt = api.get(f"/api/exit-flow/receipts/{ticket_no}")
    rep.check("M7 回执始终有效 4，未被跨票污染",
              (m7_rcpt.get("receipt") or {}).get("effective_qty") == 4)

    # 9. 核对通过 -> 回执同步进场撤回页 -> 实际撤回 M7。
    print("\n[10] 回执同步材料进场撤回页，核对通过后实际撤回 M7")
    report2 = api.post(f"/api/exit-flow/material-in/{m7_id}/withdrawal-check", {}).get("report") or {}
    rep.check("恢复后撤回核对通过", report2.get("withdrawable") is True, "；".join(report2.get("blockers", [])))
    synced = api.get(f"/api/exit-flow/receipts?material_in_id={m7_id}").get("items", [])
    rep.check("退场核销回执同步到进场撤回页",
              any(r.get("receipt_no") == ticket_no and r.get("effective_qty") == 4 for r in synced),
              json.dumps([(r.get("receipt_no"), r.get("effective_qty")) for r in synced], ensure_ascii=False))
    wd = api.post(f"/api/exit-flow/material-in/{m7_id}/withdraw", {})
    rep.check("M7 实际撤回成功", wd.get("ok") is True, wd.get("message", ""))
    m7_after = api.get(f"/api/material_in/{m7_id}")
    rep.check("M7 进场记录状态=已撤回且挂回执号",
              m7_after.get("status") == "已撤回" and ticket_no in (m7_after.get("撤回核销回执") or []))

    # 10. 剩余 6 可重新办理。
    print("\n[11] 剩余 6 袋可重新办理（新开 6 袋退场票）")
    t2 = api.post("/api/exit-flow/tickets", {
        "ticket_no": "TC-M7-HTTP-02", "batch_no": "M7", "planned_qty": 6,
        "shift": "夜班", "loader": "装车员钱进", "reason": "余料重新办理"})
    rep.check("新办 6 袋成功", t2.get("ok") is True and t2.get("ticket", {}).get("planned_qty") == 6,
              t2.get("message", ""))
    over = api.post("/api/exit-flow/tickets",
                    {"ticket_no": "TC-M7-HTTP-03", "batch_no": "M7", "planned_qty": 1})
    rep.check("超出剩余量的开单被拒", over.get("ok") is False and "超出可用量" in over.get("message", ""),
              over.get("message", ""))
    final_detail = api.get(f"/api/exit-flow/tickets/{ticket_no}")
    rep.check("终态：M7 有效退量恒为 4",
              (final_detail.get("receipt") or {}).get("effective_qty") == 4)
    rep.check("终态：M7 核销流水合计 4（撤回/重试未放回）",
              (final_detail.get("batch_account") or {}).get("writeoff_qty") == 4)

    # 11. 历史记录：无批号待核 + 同名独立批 M8。
    print("\n[12] 另查无法验明批号的历史记录与独立同名批")
    batches = api.get("/api/exit-flow/batches").get("items", [])
    by_key = {b.get("batch", {}).get("batch_key"): b for b in batches}
    pending = by_key.get("PENDING:material_in:4")
    rep.check("旧登记存在并保留为待核",
              pending is not None and pending["batch"].get("verify_state") == "待核"
              and pending["batch"].get("batch_no") == ""
              and pending["batch"].get("material_name") == "袋装水泥"
              and pending["batch"].get("arrived_qty") == 20,
              json.dumps((pending or {}).get("batch"), ensure_ascii=False))
    rep.check("待核旧登记未被任何退场扣动（20 全在）",
              pending is not None and (pending.get("account") or {}).get("writeoff_qty") == 0
              and (pending.get("account") or {}).get("free_qty") == 20)
    m8 = by_key.get("M8")
    rep.check("同名 M8 独立批次照常办理（核销 5、可用 19）",
              m8 is not None and m8["batch"].get("verify_state") == "已验明"
              and (m8.get("account") or {}).get("writeoff_qty") == 5
              and (m8.get("account") or {}).get("free_qty") == 19,
              json.dumps(m8.get("account") if m8 else None, ensure_ascii=False))
    in_rows = api.get("/api/material_in?size=200").get("items", [])
    old_row = next((r for r in in_rows if r.get("登记编号") == "MATE-OLD-2025-1108"), None)
    m8_row = next((r for r in in_rows if r.get("登记编号") == "MATE-M8-20261120"), None)
    rep.check("进场列表标注旧记录=待核、M8=已验明",
              old_row is not None and old_row.get("批号核验状态") == "待核"
              and m8_row is not None and m8_row.get("批号核验状态") == "已验明")

    print(f"\n== 验收结果：{rep.passed} 项通过，{rep.failed} 项失败 ==")
    return 0 if rep.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
