"""余料退场回执的持久化台账。

与通用模块的 ``modules`` JSON 快照不同，这里把“批次 / 退场票 / 终端事件 / 核销回执 /
批次扣减明细 / 库存流水”落成关系表：

* 事件以 ``event_id`` 为主键、流水以唯一约束去重，终端补传、失败重放同一张票时
  不会重复扣账（已装的 4 袋只扣一次）；
* 只有“实装签字已补传核验”的装车事件才写 ``writeoff`` 流水；
* 未装数量只有在装车点核对并交回后才写 ``return_release`` 流水；
* 线上中止在存在离线装车证据时不自动释放任何数量，交给冲突核对流程。

数据库文件与 ``app.store.Store`` 共用同一个 sqlite（路径由 ``WORKBENCH_DB`` 控制）。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.store import store


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def new_event_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class ExitLedger:
    """回执台账的薄持久化层；每个高层操作使用短连接，写事务即时提交。"""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else store.path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=15000")
        return db

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise

    def init_schema(self) -> None:
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS exit_batches (
                    batch_key       TEXT PRIMARY KEY,
                    batch_no        TEXT NOT NULL DEFAULT '',
                    material_in_id  INTEGER,
                    material_name   TEXT NOT NULL DEFAULT '',
                    spec            TEXT NOT NULL DEFAULT '',
                    arrived_qty     INTEGER NOT NULL DEFAULT 0,
                    verify_state    TEXT NOT NULL DEFAULT '已验明',
                    batch_state     TEXT NOT NULL DEFAULT '正常',
                    remark          TEXT NOT NULL DEFAULT '',
                    created_at      TEXT NOT NULL,
                    updated_at      TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS exit_tickets (
                    ticket_no            TEXT PRIMARY KEY,
                    receipt_no           TEXT NOT NULL,
                    out_id               INTEGER,
                    batch_key            TEXT NOT NULL,
                    material_name        TEXT NOT NULL DEFAULT '',
                    planned_qty          INTEGER NOT NULL DEFAULT 0,
                    reason               TEXT NOT NULL DEFAULT '',
                    shift                TEXT NOT NULL DEFAULT '',
                    loader               TEXT NOT NULL DEFAULT '',
                    creator              TEXT NOT NULL DEFAULT '材料员',
                    status               TEXT NOT NULL DEFAULT '已签发',
                    abort_requested      INTEGER NOT NULL DEFAULT 0,
                    abort_reason         TEXT NOT NULL DEFAULT '',
                    original_confirmation TEXT NOT NULL DEFAULT '{}',
                    created_at           TEXT NOT NULL,
                    updated_at           TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS exit_events (
                    event_id         TEXT PRIMARY KEY,
                    ticket_no        TEXT NOT NULL,
                    event_type       TEXT NOT NULL,
                    qty              INTEGER NOT NULL DEFAULT 0,
                    channel          TEXT NOT NULL DEFAULT 'online',
                    sync_state       TEXT NOT NULL DEFAULT 'synced',
                    signer           TEXT NOT NULL DEFAULT '',
                    shift            TEXT NOT NULL DEFAULT '',
                    signature_digest TEXT NOT NULL DEFAULT '',
                    signature        TEXT NOT NULL DEFAULT '',
                    device           TEXT NOT NULL DEFAULT '',
                    operator         TEXT NOT NULL DEFAULT '',
                    occurred_at      TEXT NOT NULL DEFAULT '',
                    payload          TEXT NOT NULL DEFAULT '{}',
                    created_at       TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_exit_events_ticket
                    ON exit_events(ticket_no);

                CREATE TABLE IF NOT EXISTS exit_receipts (
                    receipt_no           TEXT PRIMARY KEY,
                    ticket_no            TEXT NOT NULL UNIQUE,
                    out_id               INTEGER,
                    batch_key            TEXT NOT NULL,
                    material_name        TEXT NOT NULL DEFAULT '',
                    planned_qty          INTEGER NOT NULL DEFAULT 0,
                    effective_qty        INTEGER NOT NULL DEFAULT 0,
                    returned_qty         INTEGER NOT NULL DEFAULT 0,
                    pending_qty          INTEGER NOT NULL DEFAULT 0,
                    offline_claimed_qty  INTEGER NOT NULL DEFAULT 0,
                    status               TEXT NOT NULL DEFAULT '已签发',
                    signer               TEXT NOT NULL DEFAULT '',
                    shift                TEXT NOT NULL DEFAULT '',
                    signed_at            TEXT NOT NULL DEFAULT '',
                    signature_digest     TEXT NOT NULL DEFAULT '',
                    replay_count         INTEGER NOT NULL DEFAULT 0,
                    snapshot             TEXT NOT NULL DEFAULT '{}',
                    created_at           TEXT NOT NULL,
                    updated_at           TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS exit_allocation (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    receipt_no  TEXT NOT NULL,
                    ticket_no   TEXT NOT NULL,
                    batch_key   TEXT NOT NULL,
                    batch_no    TEXT NOT NULL DEFAULT '',
                    qty         INTEGER NOT NULL,
                    event_id    TEXT NOT NULL,
                    kind        TEXT NOT NULL DEFAULT 'writeoff',
                    created_at  TEXT NOT NULL,
                    UNIQUE(ticket_no, batch_key, event_id, kind)
                );

                CREATE TABLE IF NOT EXISTS exit_ledger_move (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_key  TEXT NOT NULL,
                    move_type  TEXT NOT NULL,
                    qty        INTEGER NOT NULL,
                    direction  TEXT NOT NULL,
                    ticket_no  TEXT NOT NULL,
                    event_id   TEXT NOT NULL DEFAULT '',
                    remark     TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(batch_key, move_type, ticket_no, event_id)
                );
                CREATE INDEX IF NOT EXISTS idx_exit_moves_batch
                    ON exit_ledger_move(batch_key);
                """
            )

    # ---------------------------------------------------------------- batches
    def upsert_batch(
        self,
        *,
        batch_key: str,
        batch_no: str,
        material_in_id: int | None,
        material_name: str,
        spec: str,
        arrived_qty: int,
        verify_state: str,
        remark: str = "",
    ) -> None:
        ts = now_iso()
        with self.connect() as db:
            db.execute(
                """
                INSERT INTO exit_batches (
                    batch_key, batch_no, material_in_id, material_name, spec,
                    arrived_qty, verify_state, remark, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_key) DO UPDATE SET
                    batch_no=excluded.batch_no,
                    material_in_id=excluded.material_in_id,
                    material_name=excluded.material_name,
                    spec=excluded.spec,
                    arrived_qty=excluded.arrived_qty,
                    verify_state=excluded.verify_state,
                    remark=excluded.remark,
                    updated_at=excluded.updated_at
                """,
                (
                    batch_key,
                    batch_no,
                    material_in_id,
                    material_name,
                    spec,
                    arrived_qty,
                    verify_state,
                    remark,
                    ts,
                    ts,
                ),
            )

    def set_batch_state(self, batch_key: str, batch_state: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE exit_batches SET batch_state=?, updated_at=? WHERE batch_key=?",
                (batch_state, now_iso(), batch_key),
            )

    def get_batch(self, batch_key: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM exit_batches WHERE batch_key=?", (batch_key,)
            ).fetchone()
            return dict(row) if row else None

    def list_batches(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM exit_batches ORDER BY created_at, batch_key"
            ).fetchall()
            return [dict(row) for row in rows]

    # ---------------------------------------------------------------- tickets
    def insert_ticket(self, data: dict[str, Any]) -> None:
        ts = now_iso()
        with self.transaction() as db:
            db.execute(
                """
                INSERT INTO exit_tickets (
                    ticket_no, receipt_no, out_id, batch_key, material_name,
                    planned_qty, reason, shift, loader, creator, status,
                    abort_requested, abort_reason, original_confirmation,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?, ?)
                ON CONFLICT(ticket_no) DO NOTHING
                """,
                (
                    data["ticket_no"],
                    data["receipt_no"],
                    data.get("out_id"),
                    data["batch_key"],
                    data.get("material_name", ""),
                    int(data["planned_qty"]),
                    data.get("reason", ""),
                    data.get("shift", ""),
                    data.get("loader", ""),
                    data.get("creator", "材料员"),
                    data.get("status", "已签发"),
                    json.dumps(data.get("original_confirmation", {}), ensure_ascii=False),
                    ts,
                    ts,
                ),
            )
            # 领票即形成一笔承诺流水：6 袋从可用库存中划出到装车点。
            self.add_move(
                db,
                batch_key=data["batch_key"],
                move_type="commit",
                qty=int(data["planned_qty"]),
                direction="commit",
                ticket_no=data["ticket_no"],
                event_id=f"issue:{data['ticket_no']}",
                remark="签发退场票，数量交由装车点",
            )
            self.insert_event(
                db,
                event_id=f"issue:{data['ticket_no']}",
                ticket_no=data["ticket_no"],
                event_type="issue",
                qty=int(data["planned_qty"]),
                channel="online",
                sync_state="synced",
                operator=data.get("creator", "材料员"),
                payload={"planned_qty": int(data["planned_qty"])},
            )

    def update_ticket_out_id(self, ticket_no: str, out_id: int) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE exit_tickets SET out_id=?, updated_at=? WHERE ticket_no=?",
                (out_id, now_iso(), ticket_no),
            )

    def update_ticket_status(
        self, ticket_no: str, status: str, *, abort_requested: bool | None = None,
        abort_reason: str | None = None,
    ) -> None:
        fields = ["status=?"]
        args: list[Any] = [status]
        if abort_requested is not None:
            fields.append("abort_requested=?")
            args.append(1 if abort_requested else 0)
        if abort_reason is not None:
            fields.append("abort_reason=?")
            args.append(abort_reason)
        fields.append("updated_at=?")
        args.append(now_iso())
        args.append(ticket_no)
        with self.connect() as db:
            db.execute(
                f"UPDATE exit_tickets SET {', '.join(fields)} WHERE ticket_no=?", args
            )

    def get_ticket(self, ticket_no: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM exit_tickets WHERE ticket_no=?", (ticket_no,)
            ).fetchone()
            if not row:
                return None
            item = dict(row)
            item["original_confirmation"] = json.loads(
                item.get("original_confirmation") or "{}"
            )
            return item

    def list_tickets(self, batch_key: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM exit_tickets"
        args: list[Any] = []
        if batch_key:
            sql += " WHERE batch_key=?"
            args.append(batch_key)
        sql += " ORDER BY created_at, ticket_no"
        with self.connect() as db:
            rows = db.execute(sql, args).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                item["original_confirmation"] = json.loads(
                    item.get("original_confirmation") or "{}"
                )
                items.append(item)
            return items

    # ---------------------------------------------------------------- events
    def insert_event(self, db: sqlite3.Connection | None = None, **data: Any) -> bool:
        """插入终端事件；event_id 已存在时忽略（补传/重放幂等）。返回是否新插入。"""
        ts = now_iso()
        params = (
            data["event_id"],
            data["ticket_no"],
            data["event_type"],
            int(data.get("qty", 0)),
            data.get("channel", "online"),
            data.get("sync_state", "synced"),
            data.get("signer", ""),
            data.get("shift", ""),
            data.get("signature_digest", ""),
            data.get("signature", ""),
            data.get("device", ""),
            data.get("operator", ""),
            data.get("occurred_at") or ts,
            json.dumps(data.get("payload", {}), ensure_ascii=False),
            ts,
        )
        sql = """
            INSERT OR IGNORE INTO exit_events (
                event_id, ticket_no, event_type, qty, channel, sync_state,
                signer, shift, signature_digest, signature, device, operator,
                occurred_at, payload, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """
        if db is not None:
            cur = db.execute(sql, params)
            return cur.rowcount > 0
        with self.connect() as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0

    def upsert_sign_event(
        self, event_id: str, ticket_no: str, **data: Any
    ) -> dict[str, Any]:
        """补传签字：同一终端事件把待补传记录更新为已补传，并落签名要素。"""
        ts = now_iso()
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM exit_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if row is None:
                self.insert_event(
                    db,
                    event_id=event_id,
                    ticket_no=ticket_no,
                    event_type="offline_sign",
                    **data,
                )
            else:
                db.execute(
                    """
                    UPDATE exit_events SET
                        ticket_no=?, qty=?, channel=?, sync_state=?, signer=?,
                        shift=?, signature_digest=?, signature=?, device=?,
                        operator=?, occurred_at=?, payload=?
                    WHERE event_id=?
                    """,
                    (
                        ticket_no,
                        int(data.get("qty", 0)),
                        data.get("channel", "offline"),
                        data.get("sync_state", "uploaded"),
                        data.get("signer", ""),
                        data.get("shift", ""),
                        data.get("signature_digest", ""),
                        data.get("signature", ""),
                        data.get("device", ""),
                        data.get("operator", ""),
                        data.get("occurred_at") or ts,
                        json.dumps(data.get("payload", {}), ensure_ascii=False),
                        event_id,
                    ),
                )
        return self.get_event(event_id)  # type: ignore[return-value]

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM exit_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if not row:
                return None
            item = dict(row)
            item["payload"] = json.loads(item.get("payload") or "{}")
            return item

    def find_signature_event(self, digest: str, exclude_ticket: str) -> dict[str, Any] | None:
        if not digest:
            return None
        with self.connect() as db:
            row = db.execute(
                """
                SELECT * FROM exit_events
                WHERE signature_digest=? AND event_type='offline_sign'
                  AND ticket_no <> ?
                ORDER BY created_at LIMIT 1
                """,
                (digest, exclude_ticket),
            ).fetchone()
            return dict(row) if row else None

    def events_for(self, ticket_no: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM exit_events WHERE ticket_no=? ORDER BY created_at, rowid",
                (ticket_no,),
            ).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                item["payload"] = json.loads(item.get("payload") or "{}")
                items.append(item)
            return items

    # ---------------------------------------------------------------- moves
    def add_move(
        self,
        db: sqlite3.Connection | None = None,
        *,
        batch_key: str,
        move_type: str,
        qty: int,
        direction: str,
        ticket_no: str,
        event_id: str,
        remark: str = "",
    ) -> bool:
        """写流水；唯一约束保证同一事件不重复入账。返回是否实际写入。"""
        sql = """
            INSERT OR IGNORE INTO exit_ledger_move (
                batch_key, move_type, qty, direction, ticket_no, event_id,
                remark, created_at
            ) VALUES (?,?,?,?,?,?,?,?)
        """
        params = (
            batch_key,
            move_type,
            int(qty),
            direction,
            ticket_no,
            event_id,
            remark,
            now_iso(),
        )
        if db is not None:
            cur = db.execute(sql, params)
            return cur.rowcount > 0
        with self.connect() as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0

    def moves_for(self, batch_key: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM exit_ledger_move WHERE batch_key=? ORDER BY created_at, id",
                (batch_key,),
            ).fetchall()
            return [dict(row) for row in rows]

    def moves_for_ticket(self, ticket_no: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM exit_ledger_move WHERE ticket_no=? ORDER BY created_at, id",
                (ticket_no,),
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------ allocations
    def add_allocation(
        self,
        *,
        receipt_no: str,
        ticket_no: str,
        batch_key: str,
        batch_no: str,
        qty: int,
        event_id: str,
        kind: str = "writeoff",
    ) -> bool:
        with self.connect() as db:
            cur = db.execute(
                """
                INSERT OR IGNORE INTO exit_allocation (
                    receipt_no, ticket_no, batch_key, batch_no, qty, event_id,
                    kind, created_at
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    receipt_no,
                    ticket_no,
                    batch_key,
                    batch_no,
                    int(qty),
                    event_id,
                    kind,
                    now_iso(),
                ),
            )
            return cur.rowcount > 0

    def allocations_for(self, ticket_no: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM exit_allocation WHERE ticket_no=? ORDER BY id",
                (ticket_no,),
            ).fetchall()
            return [dict(row) for row in rows]

    # -------------------------------------------------------------- receipts
    def upsert_receipt(self, receipt: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute(
                """
                INSERT INTO exit_receipts (
                    receipt_no, ticket_no, out_id, batch_key, material_name,
                    planned_qty, effective_qty, returned_qty, pending_qty,
                    offline_claimed_qty, status, signer, shift, signed_at,
                    signature_digest, replay_count, snapshot, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(receipt_no) DO UPDATE SET
                    out_id=excluded.out_id,
                    batch_key=excluded.batch_key,
                    material_name=excluded.material_name,
                    planned_qty=excluded.planned_qty,
                    effective_qty=excluded.effective_qty,
                    returned_qty=excluded.returned_qty,
                    pending_qty=excluded.pending_qty,
                    offline_claimed_qty=excluded.offline_claimed_qty,
                    status=excluded.status,
                    signer=excluded.signer,
                    shift=excluded.shift,
                    signed_at=excluded.signed_at,
                    signature_digest=excluded.signature_digest,
                    replay_count=excluded.replay_count,
                    snapshot=excluded.snapshot,
                    updated_at=excluded.updated_at
                """,
                (
                    receipt["receipt_no"],
                    receipt["ticket_no"],
                    receipt.get("out_id"),
                    receipt["batch_key"],
                    receipt.get("material_name", ""),
                    int(receipt["planned_qty"]),
                    int(receipt.get("effective_qty", 0)),
                    int(receipt.get("returned_qty", 0)),
                    int(receipt.get("pending_qty", 0)),
                    int(receipt.get("offline_claimed_qty", 0)),
                    receipt["status"],
                    receipt.get("signer", ""),
                    receipt.get("shift", ""),
                    receipt.get("signed_at", ""),
                    receipt.get("signature_digest", ""),
                    int(receipt.get("replay_count", 0)),
                    json.dumps(receipt.get("snapshot", {}), ensure_ascii=False),
                    receipt.get("created_at") or now_iso(),
                    now_iso(),
                ),
            )

    def increment_replay(self, receipt_no: str) -> int:
        with self.connect() as db:
            db.execute(
                "UPDATE exit_receipts SET replay_count=replay_count+1, updated_at=? "
                "WHERE receipt_no=?",
                (now_iso(), receipt_no),
            )
            row = db.execute(
                "SELECT replay_count FROM exit_receipts WHERE receipt_no=?",
                (receipt_no,),
            ).fetchone()
            return int(row["replay_count"]) if row else 0

    def get_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM exit_receipts WHERE receipt_no=?", (receipt_no,)
            ).fetchone()
            if not row:
                return None
            item = dict(row)
            item["snapshot"] = json.loads(item.get("snapshot") or "{}")
            return item

    def get_receipt_by_ticket(self, ticket_no: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM exit_receipts WHERE ticket_no=?", (ticket_no,)
            ).fetchone()
            if not row:
                return None
            item = dict(row)
            item["snapshot"] = json.loads(item.get("snapshot") or "{}")
            return item

    def list_receipts(
        self, *, batch_key: str | None = None, material_in_id: int | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM exit_receipts WHERE 1=1"
        args: list[Any] = []
        if batch_key:
            sql += " AND batch_key=?"
            args.append(batch_key)
        if material_in_id is not None:
            sql += (
                " AND batch_key IN (SELECT batch_key FROM exit_batches "
                "WHERE material_in_id=?)"
            )
            args.append(material_in_id)
        sql += " ORDER BY created_at"
        with self.connect() as db:
            rows = db.execute(sql, args).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                item["snapshot"] = json.loads(item.get("snapshot") or "{}")
                items.append(item)
            return items


exit_ledger = ExitLedger()
