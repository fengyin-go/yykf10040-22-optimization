<template>
  <section class="ef-panel" data-testid="exit-flow-panel">
    <header class="ef-head">
      <div>
        <h3>退场回执与离线恢复</h3>
        <p>
          按到货批次开票留痕；离线实装签字先持久化、终端补传后按票核验核销，
          交回与同票重放走幂等结算——已装量只扣一次，未装量交回核对后才释放。
        </p>
      </div>
      <button class="btn ghost" data-testid="ef-refresh" type="button" :disabled="busy" @click="reloadAll">
        刷新台账
      </button>
    </header>

    <p v-if="message.text" class="ef-message" :class="`ef-message-${message.kind}`" data-testid="ef-message">
      {{ message.text }}
    </p>

    <div class="ef-grid">
      <!-- 左：开票 + 票列表 -->
      <div class="ef-col">
        <form class="ef-card ef-form" data-testid="ef-create-form" @submit.prevent="submitCreate">
          <h4>开具退场票（领出）</h4>
          <div class="ef-field-grid">
            <label>
              <span>批次号（到货批号）</span>
              <input v-model="form.createBatch" data-testid="ef-create-batch" list="ef-batch-options" placeholder="如 M7" />
              <datalist id="ef-batch-options">
                <option v-for="b in batchOptions" :key="b" :value="b" />
              </datalist>
            </label>
            <label>
              <span>计划退场数量（袋）</span>
              <input v-model="form.createQty" data-testid="ef-create-qty" inputmode="numeric" />
            </label>
            <label>
              <span>票号/回执原号（可空自动生成）</span>
              <input v-model="form.createNo" data-testid="ef-create-no" placeholder="如 TC-M7-001" />
            </label>
            <label>
              <span>班次</span>
              <input v-model="form.createShift" data-testid="ef-create-shift" />
            </label>
            <label>
              <span>装车员</span>
              <input v-model="form.createLoader" data-testid="ef-create-loader" />
            </label>
            <label>
              <span>退场原因</span>
              <input v-model="form.createReason" data-testid="ef-create-reason" />
            </label>
          </div>
          <button class="btn primary" data-testid="ef-create-submit" type="submit" :disabled="busy">
            {{ busy ? '处理中…' : '开票并签发回执' }}
          </button>
        </form>

        <div class="ef-card">
          <h4>退场票 / 回执列表（{{ tickets.length }}）</h4>
          <div class="table-scroll ef-table-scroll">
            <table class="data-table ef-table">
              <thead>
                <tr>
                  <th>票号</th><th>批次</th><th>计划</th><th>有效退量</th>
                  <th>已交回</th><th>装车点在点</th><th>状态</th><th>操作</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="item in tickets"
                  :key="item.ticket.ticket_no"
                  :data-testid="`ef-ticket-row-${item.ticket.ticket_no}`"
                  :class="{ 'ef-row-active': selectedNo === item.ticket.ticket_no }"
                >
                  <td>{{ item.ticket.ticket_no }}</td>
                  <td>{{ item.ticket.batch_key }}</td>
                  <td>{{ item.ticket.planned_qty }}</td>
                  <td :class="{ 'ef-num-ok': (item.receipt?.effective_qty ?? 0) > 0 }">
                    {{ item.receipt?.effective_qty ?? 0 }}
                  </td>
                  <td>{{ item.reconciliation.returned_qty }}</td>
                  <td>{{ item.reconciliation.loading_point_qty }}</td>
                  <td>
                    <span class="ef-badge" :class="statusClass(item.ticket.status)">
                      {{ item.receipt?.status ?? item.ticket.status }}
                    </span>
                  </td>
                  <td>
                    <button
                      class="link"
                      type="button"
                      :data-testid="`ef-open-${item.ticket.ticket_no}`"
                      @click="openTicket(item.ticket.ticket_no)"
                    >
                      办理/查回执
                    </button>
                  </td>
                </tr>
                <tr v-if="!tickets.length">
                  <td colspan="8" class="empty-state">尚未开具退场票</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- 右：选中票的回执与恢复操作 -->
      <div class="ef-col ef-col-detail">
        <div v-if="!detail" class="ef-card ef-placeholder" data-testid="ef-detail-empty">
          从左侧选择一张退场票，查看原确认结果、实际扣减批次、事件链并办理离线签字补传 / 交回 / 中止 / 重放。
        </div>

        <div v-else class="ef-card" data-testid="ef-detail">
          <div class="ef-detail-head">
            <div>
              <h4>
                回执 {{ detail.receipt?.receipt_no ?? detail.ticket.ticket_no }}
                <span class="ef-badge" :class="statusClass(detail.receipt?.status ?? detail.ticket.status)">
                  {{ detail.receipt?.status ?? detail.ticket.status }}
                </span>
                <span v-if="detail.conflict" class="ef-badge ef-badge-conflict">冲突待核</span>
              </h4>
              <p class="ef-sub">
                {{ detail.ticket.material_name }} · 批次
                <strong>{{ detail.ticket.batch_key }}</strong>
                <template v-if="detail.batch?.batch_no && detail.batch.batch_no !== detail.ticket.batch_key">
                  （批号 {{ detail.batch.batch_no }}）
                </template>
                · 班次 {{ detail.ticket.shift || '—' }} · 装车员 {{ detail.ticket.loader || '—' }}
              </p>
            </div>
            <div class="ef-replay">重放次数 {{ detail.receipt?.replay_count ?? 0 }}</div>
          </div>

          <div class="ef-bucket-row">
            <article class="ef-bucket ef-bucket-loaded" data-testid="ef-bucket-loaded">
              <span>已装（实装签字）</span>
              <strong>{{ detail.reconciliation.buckets['已装'] }}</strong>
              <small>已补传核销 {{ detail.reconciliation.loaded_verified_qty }} · 待补传
                {{ detail.reconciliation.loaded_offline_pending_qty }}</small>
            </article>
            <article class="ef-bucket ef-bucket-point" data-testid="ef-bucket-point">
              <span>仍交由装车点确认</span>
              <strong>{{ detail.reconciliation.buckets['仍交由装车点确认'] }}</strong>
              <small>未装、未交回的量</small>
            </article>
            <article class="ef-bucket ef-bucket-returned" data-testid="ef-bucket-returned">
              <span>已交回仓里</span>
              <strong>{{ detail.reconciliation.buckets['已交回仓里'] }}</strong>
              <small>核对交回后释放</small>
            </article>
            <article class="ef-bucket ef-bucket-account" data-testid="ef-bucket-account">
              <span>批次当前可办理</span>
              <strong>{{ detail.batch_account.free_qty }}</strong>
              <small>进场 {{ detail.batch_account.arrived_qty }} · 核销
                {{ detail.batch_account.writeoff_qty }}</small>
            </article>
          </div>

          <div class="ef-two-col">
            <section>
              <h5>原确认结果（开票时固定）</h5>
              <dl class="ef-kv">
                <dt>申请退场</dt><dd>{{ detail.ticket.planned_qty }} 袋</dd>
                <dt>扣减批次</dt><dd>{{ (detail.ticket.original_confirmation as any).batch_no ?? detail.ticket.batch_key }}</dd>
                <dt>确认结果</dt><dd>{{ (detail.ticket.original_confirmation as any).result ?? '已提交' }}</dd>
                <dt>签发时间</dt><dd>{{ (detail.ticket.original_confirmation as any).issued_at ?? detail.ticket.created_at }}</dd>
              </dl>
              <h5>实际扣的到货批次（核销明细）</h5>
              <table class="data-table ef-mini-table" data-testid="ef-allocations">
                <thead><tr><th>批次</th><th>核销量</th><th>签字事件</th></tr></thead>
                <tbody>
                  <tr v-for="a in detail.allocations" :key="a.id">
                    <td>{{ a.batch_no || a.batch_key }}</td>
                    <td>{{ a.qty }}</td>
                    <td class="ef-mono">{{ a.event_id }}</td>
                  </tr>
                  <tr v-if="!detail.allocations.length"><td colspan="3" class="empty-state">尚无补传核验的实装核销</td></tr>
                </tbody>
              </table>
            </section>

            <section>
              <h5>终端事件链 / 恢复轨迹</h5>
              <ol class="ef-timeline" data-testid="ef-events">
                <li v-for="e in detail.events" :key="e.event_id">
                  <span class="ef-dot" :class="`ef-ev-${e.event_type}`" />
                  <div>
                    <strong>{{ eventLabel(e.event_type) }}</strong>
                    <span class="ef-mono">{{ e.event_id }}</span>
                    <small>
                      {{ e.qty ? `${e.qty} 袋 · ` : '' }}{{ e.channel }}/{{ e.sync_state }}
                      <template v-if="e.signer"> · 签字 {{ e.signer }}{{ e.shift ? `（${e.shift}）` : '' }}</template>
                      <template v-if="e.operator"> · {{ e.operator }}</template>
                      · {{ e.occurred_at }}
                    </small>
                  </div>
                </li>
              </ol>
            </section>
          </div>

          <div class="ef-actions">
            <form class="ef-action-form" data-testid="ef-offline-form" @submit.prevent="submitOffline">
              <h5>① 现场离线签实装</h5>
              <div class="ef-inline-fields">
                <input v-model="form.offQty" data-testid="ef-offline-qty" inputmode="numeric" placeholder="实装袋数 4" />
                <input v-model="form.offEvent" data-testid="ef-offline-event" placeholder="终端事件号（留空自动）" />
                <input v-model="form.offSigner" data-testid="ef-offline-signer" placeholder="签字人" />
                <input v-model="form.offShift" data-testid="ef-offline-shift" placeholder="班次" />
              </div>
              <button class="btn" data-testid="ef-offline-sign" type="submit" :disabled="busy">登记离线签字</button>
            </form>

            <form class="ef-action-form" data-testid="ef-upload-form" @submit.prevent="submitUpload">
              <h5>② 终端补传签字（核验后核销）</h5>
              <div class="ef-inline-fields">
                <input v-model="form.upEvent" data-testid="ef-upload-event" placeholder="离线事件号" />
                <input v-model="form.upQty" data-testid="ef-upload-qty" inputmode="numeric" placeholder="实装袋数 4" />
                <input v-model="form.upSigner" data-testid="ef-upload-signer" placeholder="签字人" />
                <input v-model="form.upShift" data-testid="ef-upload-shift" placeholder="班次" />
              </div>
              <button class="btn primary" data-testid="ef-sign-upload" type="submit" :disabled="busy">补传签字并结算</button>
            </form>

            <form class="ef-action-form" data-testid="ef-return-form" @submit.prevent="submitReturn">
              <h5>③ 装车点核对交回未装量</h5>
              <div class="ef-inline-fields">
                <input v-model="form.retQty" data-testid="ef-return-qty" inputmode="numeric" placeholder="交回袋数 2" />
                <input v-model="form.retChecker" data-testid="ef-return-checker" placeholder="核对人" />
                <input v-model="form.retEvent" data-testid="ef-return-event" placeholder="交回事件号（可空）" />
              </div>
              <button class="btn" data-testid="ef-return" type="submit" :disabled="busy">交回核对并入仓</button>
            </form>

            <div class="ef-action-form">
              <h5>④ 线上中止 / ⑤ 同票重放</h5>
              <div class="ef-inline-fields">
                <input v-model="form.abortReason" data-testid="ef-abort-reason" placeholder="中止原因" />
              </div>
              <div class="ef-button-row">
                <button class="btn" data-testid="ef-abort" type="button" :disabled="busy" @click="submitAbort">库管线上中止余料单</button>
                <button class="btn primary" data-testid="ef-replay" type="button" :disabled="busy" @click="submitReplay">重放同一张票</button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'

import {
  exitFlowApi,
  type TicketDetail,
  type TicketSummary,
} from '@/api/exit-flow'

const busy = ref(false)
const tickets = ref<TicketSummary[]>([])
const detail = ref<TicketDetail | null>(null)
const selectedNo = ref<string | null>(null)
const batchOptions = ref<string[]>([])
const message = reactive<{ text: string; kind: 'ok' | 'error' | '' }>({ text: '', kind: '' })

const form = reactive({
  createNo: '',
  createBatch: 'M7',
  createQty: '6',
  createShift: '白班',
  createLoader: '装车员赵师傅',
  createReason: '余料退场',
  offQty: '4',
  offEvent: '',
  offSigner: '装车员赵师傅',
  offShift: '白班',
  upEvent: '',
  upQty: '4',
  upSigner: '装车员赵师傅',
  upShift: '白班',
  retQty: '2',
  retChecker: '装车点核对员孙磊',
  retEvent: '',
  abortReason: '断网冲突，库管线上中止余料单',
})

function showMessage(text: string, kind: 'ok' | 'error') {
  message.text = text
  message.kind = kind
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : '操作失败'
}

function eventLabel(type: string): string {
  const map: Record<string, string> = {
    issue: '开票 / 回执签发',
    offline_sign: '离线装车签字',
    return: '装车点交回',
    abort: '线上中止',
    replay: '同票重放',
    online_confirm: '在线确认',
  }
  return map[type] ?? type
}

function statusClass(status: string | undefined): string {
  if (!status) return 'ef-badge-gray'
  if (status.includes('核销') || status === '已确认') return 'ef-badge-ok'
  if (status.includes('冲突') || status.includes('异常')) return 'ef-badge-conflict'
  if (status.includes('中止') || status === '已撤回') return 'ef-badge-gray'
  if (status.includes('待补传') || status.includes('待')) return 'ef-badge-warn'
  return 'ef-badge-info'
}

async function loadBatches() {
  try {
    const data = await exitFlowApi.listBatches()
    batchOptions.value = Array.from(
      new Set(data.items.map((item) => item.batch.batch_no).filter(Boolean)),
    )
  } catch {
    // 批次下拉失败不阻塞手工输入批号。
  }
}

async function loadTickets() {
  const data = await exitFlowApi.listTickets()
  tickets.value = data.items
}

async function reloadAll() {
  await Promise.all([loadBatches(), loadTickets()])
  if (selectedNo.value) await openTicket(selectedNo.value, true)
}

async function openTicket(no: string, silent = false) {
  selectedNo.value = no
  try {
    detail.value = await exitFlowApi.getTicket(no)
    const t = detail.value.ticket
    if (!form.offSigner) form.offSigner = t.loader
    form.offShift = form.offShift || t.shift
    form.upSigner = form.upSigner || t.loader
    form.upShift = form.upShift || t.shift
    // 自动带出最近一条离线签字事件号，方便直接补传。
    const sign = [...detail.value.events].reverse().find((e) => e.event_type === 'offline_sign')
    if (sign && !form.upEvent) form.upEvent = sign.event_id
    if (!silent) showMessage(`已打开票 ${no} 的回执与恢复轨迹`, 'ok')
  } catch (error) {
    showMessage(errorText(error), 'error')
  }
}

async function runStep(label: string, fn: () => Promise<TicketDetail | { ok?: boolean; message?: string }>) {
  if (busy.value) return
  busy.value = true
  message.text = ''
  try {
    const result = await fn()
    if ((result as { ok?: boolean }).ok === false) {
      showMessage((result as { message?: string }).message || `${label}被拒绝`, 'error')
    } else {
      showMessage((result as { message?: string }).message || `${label}完成`, 'ok')
    }
    await loadTickets()
    if (selectedNo.value) await openTicket(selectedNo.value, true)
  } catch (error) {
    showMessage(errorText(error), 'error')
  } finally {
    busy.value = false
  }
}

async function submitCreate() {
  if (busy.value) return
  busy.value = true
  message.text = ''
  try {
    const result = await exitFlowApi.createTicket({
      ticket_no: form.createNo || undefined,
      batch_no: form.createBatch,
      planned_qty: Number(form.createQty),
      shift: form.createShift,
      loader: form.createLoader,
      reason: form.createReason,
    })
    if (result.ok === false) {
      showMessage(result.message || '开票失败', 'error')
    } else {
      showMessage(result.message || '开票成功', 'ok')
      form.createNo = ''
      await Promise.all([loadBatches(), loadTickets()])
      const no = result.ticket?.ticket_no ?? result.receipt_no
      if (no) await openTicket(no, true)
    }
  } catch (error) {
    showMessage(errorText(error), 'error')
  } finally {
    busy.value = false
  }
}

function submitOffline() {
  if (!selectedNo.value) return
  void runStep('离线签字', () =>
    exitFlowApi.offlineSign(selectedNo.value!, {
      event_id: form.offEvent || undefined,
      actual_qty: Number(form.offQty),
      signer: form.offSigner,
      shift: form.offShift,
    }),
  )
}

function submitUpload() {
  if (!selectedNo.value) return
  void runStep('补传签字', () =>
    exitFlowApi.signUpload(selectedNo.value!, {
      event_id: form.upEvent,
      actual_qty: Number(form.upQty),
      signer: form.upSigner,
      shift: form.upShift,
    }),
  )
}

function submitReturn() {
  if (!selectedNo.value) return
  void runStep('交回核对', () =>
    exitFlowApi.returnGoods(selectedNo.value!, {
      event_id: form.retEvent || undefined,
      returned_qty: Number(form.retQty),
      checker: form.retChecker,
    }),
  )
}

function submitAbort() {
  if (!selectedNo.value) return
  void runStep('线上中止', () =>
    exitFlowApi.abortTicket(selectedNo.value!, { reason: form.abortReason }),
  )
}

function submitReplay() {
  if (!selectedNo.value) return
  void runStep('同票重放', () => exitFlowApi.replayTicket(selectedNo.value!))
}

onMounted(() => {
  void reloadAll()
})
</script>

<style scoped>
.ef-panel {
  background: transparent;
  margin: 16px 0 22px;
}
.ef-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 10px;
}
.ef-head h3 { margin: 0 0 4px; font-size: 18px; color: #163e32; }
.ef-head p { margin: 0; font-size: 12.5px; color: #50665e; max-width: 820px; line-height: 1.6; }
.ef-message {
  border-radius: 8px;
  padding: 9px 12px;
  font-size: 13px;
  margin: 0 0 12px;
  border: 1px solid;
}
.ef-message-ok { background: #eef7e8; border-color: #b9d7a8; color: #27501b; }
.ef-message-error { background: #fdeceb; border-color: #f0b8b2; color: #8a1c12; }
.ef-grid { display: grid; grid-template-columns: minmax(380px, 5fr) minmax(460px, 7fr); gap: 14px; align-items: start; }
.ef-col { display: flex; flex-direction: column; gap: 14px; min-width: 0; }
.ef-card {
  background: #fff;
  border: 1px solid var(--border, #cfdbd5);
  border-radius: 12px;
  padding: 14px 16px;
}
.ef-card h4 { margin: 0 0 10px; font-size: 15px; color: #163e32; }
.ef-card h5 { margin: 14px 0 8px; font-size: 13.5px; color: #344e40; }
.ef-placeholder { color: #50665e; font-size: 13px; line-height: 1.8; min-height: 220px; display: grid; place-items: center; text-align: center; }
.ef-field-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-bottom: 12px; }
.ef-field-grid label, .ef-inline-fields input { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: #50665e; }
.ef-field-grid input, .ef-inline-fields input {
  font: inherit; font-size: 13px; border: 1px solid #9eafa4; border-radius: 6px; padding: 8px 9px; background: #fff; color: #192e27; width: 100%; box-sizing: border-box;
}
.ef-table-scroll { max-height: 340px; overflow: auto; border-radius: 8px; }
.ef-table { font-size: 12.5px; }
.ef-table th, .ef-table td { padding: 8px 9px; }
.ef-row-active { background: #eef4ea; }
.ef-num-ok { font-weight: 700; color: #1d6b32; }
.ef-badge {
  display: inline-block; border-radius: 999px; padding: 2px 10px; font-size: 11.5px; font-weight: 600; white-space: nowrap;
}
.ef-badge-ok { background: #e3f3dc; color: #27501b; }
.ef-badge-warn { background: #fdf3dd; color: #8a5a00; }
.ef-badge-conflict { background: #fde2df; color: #8a1c12; }
.ef-badge-info { background: #e3edf7; color: #1c4e80; }
.ef-badge-gray { background: #eceff1; color: #54635c; }
.ef-detail-head { display: flex; justify-content: space-between; gap: 10px; align-items: flex-start; }
.ef-detail-head h4 { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ef-sub { margin: 4px 0 0; font-size: 12.5px; color: #50665e; }
.ef-replay { font-size: 12px; color: #50665e; background: #f2f5f0; border-radius: 8px; padding: 6px 10px; white-space: nowrap; }
.ef-bucket-row { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin: 14px 0 6px; }
.ef-bucket { border-radius: 10px; padding: 10px 12px; border: 1px solid var(--border, #cfdbd5); background: #fafcf9; display: flex; flex-direction: column; gap: 2px; }
.ef-bucket span { font-size: 11.5px; color: #50665e; }
.ef-bucket strong { font-size: 24px; line-height: 1.2; font-family: 'IBM Plex Mono', monospace; }
.ef-bucket small { font-size: 11px; color: #74857c; line-height: 1.4; }
.ef-bucket-loaded { border-top: 3px solid #2f7d46; }
.ef-bucket-point { border-top: 3px solid #b7791f; }
.ef-bucket-returned { border-top: 3px solid #2b6cb0; }
.ef-bucket-account { border-top: 3px solid #173c32; }
.ef-two-col { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 14px; }
.ef-kv { display: grid; grid-template-columns: 84px 1fr; gap: 4px 10px; margin: 0; font-size: 12.5px; }
.ef-kv dt { color: #50665e; }
.ef-kv dd { margin: 0; }
.ef-mini-table { font-size: 12px; margin-top: 4px; }
.ef-mono { font-family: 'IBM Plex Mono', ui-monospace, monospace; font-size: 11px; word-break: break-all; }
.ef-timeline { list-style: none; margin: 0; padding: 0; max-height: 260px; overflow: auto; }
.ef-timeline li { display: flex; gap: 10px; padding: 7px 0; border-bottom: 1px dashed #dfe6e0; }
.ef-dot { width: 10px; height: 10px; border-radius: 50%; margin-top: 5px; flex: 0 0 auto; background: #94a3b8; }
.ef-ev-offline_sign { background: #b7791f; }
.ef-ev-return { background: #2b6cb0; }
.ef-ev-abort { background: #c0392b; }
.ef-ev-replay { background: #7c3aed; }
.ef-ev-issue { background: #2f7d46; }
.ef-timeline strong { display: block; font-size: 12.5px; color: #192e27; }
.ef-timeline small { display: block; color: #6b7d74; font-size: 11px; line-height: 1.5; }
.ef-actions { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-top: 14px; }
.ef-action-form { border: 1px solid #e2e9e3; border-radius: 10px; padding: 10px 12px; background: #fbfcfb; }
.ef-action-form h5 { margin: 0 0 8px; }
.ef-inline-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-bottom: 8px; }
.ef-button-row { display: flex; gap: 8px; flex-wrap: wrap; }
@media (max-width: 1100px) {
  .ef-grid, .ef-two-col, .ef-actions { grid-template-columns: 1fr; }
  .ef-bucket-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
