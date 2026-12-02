/** 余料退场回执与失败恢复接口封装（/api/exit-flow）。 */
import { request } from './client'

export type FlowPayload = Record<string, unknown>

async function flowGet<T>(path: string): Promise<T> {
  const response = await request(path)
  if (!response.ok) throw new Error(`接口返回 ${response.status}，数据未更新`)
  return (await response.json()) as T
}

async function flowPost<T>(path: string, body: FlowPayload = {}): Promise<T> {
  const response = await request(path, {
    method: 'POST',
    body: JSON.stringify(body),
  })
  const data = (await response.json().catch(() => ({}))) as T & { detail?: unknown }
  if (!response.ok) {
    const detail = (data as { detail?: string | Array<{ msg?: string }> }).detail
    const text =
      typeof detail === 'string'
        ? detail
        : Array.isArray(detail)
          ? detail.map((item) => item.msg).filter(Boolean).join('；')
          : `接口返回 ${response.status}`
    throw new Error(text)
  }
  return data
}

export const exitFlowApi = {
  listBatches: () => flowGet<{ ok: boolean; items: BatchReport[] }>('/api/exit-flow/batches'),
  listTickets: () => flowGet<{ ok: boolean; items: TicketSummary[] }>('/api/exit-flow/tickets'),
  getTicket: (ticketNo: string) =>
    flowGet<TicketDetail>(`/api/exit-flow/tickets/${encodeURIComponent(ticketNo)}`),
  createTicket: (body: FlowPayload) =>
    flowPost<FlowActionResult>('/api/exit-flow/tickets', body),
  offlineSign: (ticketNo: string, body: FlowPayload) =>
    flowPost<FlowActionResult>(`/api/exit-flow/tickets/${encodeURIComponent(ticketNo)}/offline-sign`, body),
  signUpload: (ticketNo: string, body: FlowPayload) =>
    flowPost<FlowActionResult>(`/api/exit-flow/tickets/${encodeURIComponent(ticketNo)}/sign-upload`, body),
  returnGoods: (ticketNo: string, body: FlowPayload) =>
    flowPost<FlowActionResult>(`/api/exit-flow/tickets/${encodeURIComponent(ticketNo)}/return`, body),
  abortTicket: (ticketNo: string, body: FlowPayload) =>
    flowPost<FlowActionResult>(`/api/exit-flow/tickets/${encodeURIComponent(ticketNo)}/abort`, body),
  replayTicket: (ticketNo: string, body: FlowPayload = {}) =>
    flowPost<FlowActionResult>(`/api/exit-flow/tickets/${encodeURIComponent(ticketNo)}/replay`, body),
  listReceipts: (params: { batch_no?: string; material_in_id?: number } = {}) => {
    const query = new URLSearchParams()
    if (params.batch_no) query.set('batch_no', params.batch_no)
    if (params.material_in_id != null) query.set('material_in_id', String(params.material_in_id))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return flowGet<{ ok: boolean; items: ReceiptSummary[] }>(`/api/exit-flow/receipts${suffix}`)
  },
  getReceipt: (receiptNo: string) =>
    flowGet<{ receipt: ReceiptRow; detail: TicketDetail }>(
      `/api/exit-flow/receipts/${encodeURIComponent(receiptNo)}`,
    ),
  reconciliation: (materialInId: number) =>
    flowGet<WithdrawalReport>(
      `/api/exit-flow/material-in/${materialInId}/reconciliation`,
    ),
  withdrawalCheck: (materialInId: number) =>
    flowPost<{ ok: boolean; report: WithdrawalReport; message?: string }>(
      `/api/exit-flow/material-in/${materialInId}/withdrawal-check`,
      {},
    ),
  withdraw: (materialInId: number) =>
    flowPost<{ ok: boolean; message: string; entry?: Record<string, unknown>; reconciliation?: WithdrawalReport }>(
      `/api/exit-flow/material-in/${materialInId}/withdraw`,
      {},
    ),
}

export interface BatchRow {
  batch_key: string
  batch_no: string
  material_in_id: number | null
  material_name: string
  spec: string
  arrived_qty: number
  verify_state: string
  batch_state: string
  remark: string
}

export interface BatchAccount {
  arrived_qty: number
  commit_qty: number
  writeoff_qty: number
  returned_qty: number
  abort_release_qty: number
  free_qty: number
}

export interface TicketRec {
  ticket_no: string
  planned_qty: number
  loaded_verified_qty: number
  loaded_offline_pending_qty: number
  loaded_qty: number
  returned_qty: number
  abort_release_qty: number
  loading_point_qty: number
  buckets: { 已装: number; 仍交由装车点确认: number; 已交回仓里: number }
}

export interface ReceiptSummary {
  receipt_no: string
  ticket_no: string
  batch_key: string
  batch_no: string
  material_name: string
  planned_qty: number
  effective_qty: number
  returned_qty: number
  pending_qty: number
  offline_claimed_qty: number
  status: string
  signer: string
  shift: string
  signed_at: string
  replay_count: number
}

export interface ReceiptRow extends ReceiptSummary {
  snapshot: Record<string, unknown>
}

export interface TicketRow {
  ticket_no: string
  receipt_no: string
  out_id: number | null
  batch_key: string
  material_name: string
  planned_qty: number
  reason: string
  shift: string
  loader: string
  creator: string
  status: string
  abort_requested: number
  abort_reason: string
  original_confirmation: Record<string, unknown>
  created_at: string
  updated_at: string
}

export interface FlowEvent {
  event_id: string
  ticket_no: string
  event_type: string
  qty: number
  channel: string
  sync_state: string
  signer: string
  shift: string
  signature_digest: string
  device: string
  operator: string
  occurred_at: string
}

export interface Allocation {
  id: number
  receipt_no: string
  ticket_no: string
  batch_key: string
  batch_no: string
  qty: number
  event_id: string
  kind: string
}

export interface LedgerMove {
  id: number
  batch_key: string
  move_type: string
  qty: number
  direction: string
  ticket_no: string
  event_id: string
  remark: string
  created_at: string
}

export interface TicketDetail {
  ticket: TicketRow
  reconciliation: TicketRec
  batch: BatchRow | null
  batch_account: BatchAccount
  receipt: ReceiptRow | null
  events: FlowEvent[]
  allocations: Allocation[]
  ledger_moves: LedgerMove[]
  message?: string
  duplicate?: boolean
  conflict?: boolean
  replay_count?: number
  idempotent?: boolean
  receipt_no?: string
}

export interface TicketSummary {
  ticket: TicketRow
  reconciliation: TicketRec
  receipt: ReceiptSummary | null
}

export interface BatchReport {
  batch: BatchRow
  account: BatchAccount
  tickets: TicketRec[]
  receipts: ReceiptSummary[]
  aggregated: {
    loaded_qty: number
    loaded_verified_qty: number
    loaded_offline_pending_qty: number
    loading_point_qty: number
    returned_qty: number
  }
  withdrawable: boolean
  blockers: string[]
}

export interface WithdrawalReport extends BatchReport {
  material_in: Record<string, unknown>
  batch_key: string
  batch_no: string
  verify_state: string
}

export interface FlowActionResult extends TicketDetail {
  ok?: boolean
  message?: string
}
