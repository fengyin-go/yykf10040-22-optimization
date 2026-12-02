<template>
  <section class="mi-panel" data-testid="material-in-withdraw-panel">
    <header class="mi-head">
      <div>
        <h3>材料进场撤回核对 · 退场核销回执同步</h3>
        <p>
          库管从材料进场办撤回某到货批次前，系统分别核对
          <strong>已装核销</strong>、<strong>仍交由装车点确认</strong>、<strong>已交回仓里</strong>
          三量，并把该批次下的退场核销回执（含实际扣减批次与签字）同步到此处，按原号可查实际去向。
          无批号的旧登记保留原值并标「待核」，同名不同批独立建账。
        </p>
      </div>
      <button class="btn ghost" data-testid="mi-refresh" type="button" :disabled="busy" @click="loadBatches">
        刷新核对
      </button>
    </header>

    <p v-if="message.text" class="mi-message" :class="`mi-message-${message.kind}`" data-testid="mi-message">
      {{ message.text }}
    </p>

    <div class="table-scroll">
      <table class="data-table mi-table">
        <thead>
          <tr>
            <th>到货批次</th><th>材料名称</th><th>核验状态</th><th>进场</th>
            <th>已装核销</th><th>离线待补传</th><th>装车点待确认</th><th>已交回仓</th>
            <th>可办理量</th><th>批次状态</th><th>核对 / 撤回</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="report in reports" :key="report.batch.batch_key" :data-testid="`mi-batch-row-${report.batch.batch_key}`">
            <td>
              <strong>{{ report.batch.batch_no || '（无批号）' }}</strong>
              <span class="mi-key">{{ report.batch.batch_key }}</span>
            </td>
            <td>{{ report.batch.material_name }}</td>
            <td>
              <span class="mi-badge" :class="report.batch.verify_state === '待核' ? 'mi-badge-pending' : 'mi-badge-ok'">
                {{ report.batch.verify_state }}
              </span>
            </td>
            <td>{{ report.batch.arrived_qty }}</td>
            <td class="mi-num">{{ report.aggregated.loaded_verified_qty }}</td>
            <td>{{ report.aggregated.loaded_offline_pending_qty }}</td>
            <td :class="{ 'mi-warn': report.aggregated.loading_point_qty > 0 }">
              {{ report.aggregated.loading_point_qty }}
            </td>
            <td>{{ report.aggregated.returned_qty }}</td>
            <td><strong>{{ report.account.free_qty }}</strong></td>
            <td>
              <span class="mi-badge" :class="report.batch.batch_state === '已撤回' ? 'mi-badge-gray' : 'mi-badge-info'">
                {{ report.batch.batch_state }}
              </span>
            </td>
            <td class="mi-actions-cell">
              <button
                class="link"
                type="button"
                :data-testid="`mi-check-${report.batch.material_in_id}`"
                :disabled="report.batch.material_in_id == null || busy"
                @click="check(report)"
              >
                撤回核对
              </button>
              <button
                class="link mi-danger-link"
                type="button"
                :data-testid="`mi-withdraw-${report.batch.material_in_id}`"
                :disabled="report.batch.material_in_id == null || busy"
                @click="withdraw(report)"
              >
                执行撤回
              </button>
            </td>
          </tr>
          <tr v-if="!reports.length">
            <td colspan="11" class="empty-state">暂无已确认的材料进场批次</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="active" class="mi-detail" data-testid="mi-detail">
      <h4>
        批次 {{ active.batch_no || active.batch_key }} 的撤回核对
        <span class="mi-badge" :class="active.withdrawable ? 'mi-badge-ok' : 'mi-badge-conflict'">
          {{ active.withdrawable ? '核对通过，可撤回' : '存在未结清量，暂不能撤回' }}
        </span>
      </h4>

      <ul v-if="active.blockers.length" class="mi-blockers" data-testid="mi-blockers">
        <li v-for="(blocker, idx) in active.blockers" :key="idx">{{ blocker }}</li>
      </ul>
      <p v-else class="mi-pass" data-testid="mi-pass">三量已结清：已装核销、装车点确认、交回仓量均与回执一致。</p>

      <h5>同步到本页的退场核销回执（{{ active.receipts.length }}）</h5>
      <div class="table-scroll">
        <table class="data-table mi-receipt-table" data-testid="mi-receipts">
          <thead>
            <tr><th>回执原号</th><th>状态</th><th>计划</th><th>有效退量</th><th>已交回</th><th>签字人/班次</th><th>重放</th></tr>
          </thead>
          <tbody>
            <tr v-for="r in active.receipts" :key="r.receipt_no" :data-testid="`mi-receipt-${r.receipt_no}`">
              <td class="mi-mono">{{ r.receipt_no }}</td>
              <td><span class="mi-badge" :class="receiptStatusClass(r.status)">{{ r.status }}</span></td>
              <td>{{ r.planned_qty }}</td>
              <td class="mi-num">{{ r.effective_qty }}</td>
              <td>{{ r.returned_qty }}</td>
              <td>{{ r.signer || '—' }}<template v-if="r.shift"> / {{ r.shift }}</template></td>
              <td>{{ r.replay_count }}</td>
            </tr>
            <tr v-if="!active.receipts.length">
              <td colspan="7" class="empty-state">该批次暂无退场回执</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p class="mi-hint">提示：回执详情、离线签字补传、交回与重放在「余料退场」模块的「退场回执与离线恢复」面板办理。</p>
    </div>
  </section>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'

import { exitFlowApi, type BatchReport, type WithdrawalReport } from '@/api/exit-flow'

const busy = ref(false)
const reports = ref<BatchReport[]>([])
const active = ref<WithdrawalReport | null>(null)
const message = reactive<{ text: string; kind: 'ok' | 'error' | '' }>({ text: '', kind: '' })

function showMessage(text: string, kind: 'ok' | 'error') {
  message.text = text
  message.kind = kind
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : '操作失败'
}

function receiptStatusClass(status: string): string {
  if (status === '已核销') return 'mi-badge-ok'
  if (status.includes('冲突')) return 'mi-badge-conflict'
  if (status.includes('中止')) return 'mi-badge-gray'
  if (status.includes('待补传')) return 'mi-badge-warn'
  return 'mi-badge-info'
}

async function loadBatches() {
  busy.value = true
  message.text = ''
  try {
    const data = await exitFlowApi.listBatches()
    reports.value = data.items
    if (active.value?.batch_key) {
      const refreshed = reports.value.find((r) => r.batch.batch_key === active.value?.batch_key)
      if (refreshed && refreshed.batch.material_in_id != null) {
        active.value = await exitFlowApi.reconciliation(refreshed.batch.material_in_id)
      }
    }
  } catch (error) {
    showMessage(errorText(error), 'error')
  } finally {
    busy.value = false
  }
}

async function check(report: BatchReport) {
  const id = report.batch.material_in_id
  if (id == null) return
  busy.value = true
  message.text = ''
  try {
    const result = await exitFlowApi.withdrawalCheck(id)
    if (result.ok === false) {
      showMessage(result.message || '撤回核对失败', 'error')
      return
    }
    active.value = result.report
    showMessage(
      result.report.withdrawable
        ? `批次 ${result.report.batch_no || result.report.batch_key} 核对通过，可执行撤回`
        : `批次 ${result.report.batch_no || result.report.batch_key} 尚有未结清量，撤回被拦截`,
      result.report.withdrawable ? 'ok' : 'error',
    )
  } catch (error) {
    showMessage(errorText(error), 'error')
  } finally {
    busy.value = false
  }
}

async function withdraw(report: BatchReport) {
  const id = report.batch.material_in_id
  if (id == null) return
  busy.value = true
  message.text = ''
  try {
    const result = await exitFlowApi.withdraw(id)
    if (!result.ok) {
      showMessage(result.message || '撤回被拦截', 'error')
      if (result.reconciliation) active.value = result.reconciliation
      return
    }
    showMessage(result.message || '材料进场已撤回', 'ok')
    active.value = result.reconciliation ?? active.value
    await loadBatches()
  } catch (error) {
    showMessage(errorText(error), 'error')
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  void loadBatches()
})
</script>

<style scoped>
.mi-panel { margin: 16px 0 22px; }
.mi-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; margin-bottom: 10px; }
.mi-head h3 { margin: 0 0 4px; font-size: 18px; color: #163e32; }
.mi-head p { margin: 0; font-size: 12.5px; color: #50665e; max-width: 900px; line-height: 1.7; }
.mi-message { border-radius: 8px; padding: 9px 12px; font-size: 13px; margin: 0 0 12px; border: 1px solid; }
.mi-message-ok { background: #eef7e8; border-color: #b9d7a8; color: #27501b; }
.mi-message-error { background: #fdeceb; border-color: #f0b8b2; color: #8a1c12; }
.mi-table { font-size: 12.5px; }
.mi-table th, .mi-table td { padding: 9px 10px; }
.mi-key { display: block; font-family: 'IBM Plex Mono', ui-monospace, monospace; font-size: 10.5px; color: #74857c; }
.mi-mono { font-family: 'IBM Plex Mono', ui-monospace, monospace; font-size: 11.5px; }
.mi-num { font-weight: 700; }
.mi-warn { color: #8a5a00; font-weight: 700; }
.mi-actions-cell { white-space: nowrap; }
.mi-danger-link { color: #b42318; margin-left: 10px; }
.mi-badge { display: inline-block; border-radius: 999px; padding: 2px 10px; font-size: 11.5px; font-weight: 600; white-space: nowrap; }
.mi-badge-ok { background: #e3f3dc; color: #27501b; }
.mi-badge-pending { background: #fdf3dd; color: #8a5a00; }
.mi-badge-conflict { background: #fde2df; color: #8a1c12; }
.mi-badge-info { background: #e3edf7; color: #1c4e80; }
.mi-badge-gray { background: #eceff1; color: #54635c; }
.mi-detail {
  margin-top: 14px; background: #fff; border: 1px solid var(--border, #cfdbd5);
  border-radius: 12px; padding: 14px 16px;
}
.mi-detail h4 { margin: 0 0 10px; font-size: 15px; color: #163e32; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.mi-detail h5 { margin: 14px 0 8px; font-size: 13.5px; color: #344e40; }
.mi-blockers { margin: 0 0 8px; padding-left: 18px; color: #8a1c12; font-size: 13px; line-height: 1.8; }
.mi-pass { margin: 0 0 8px; color: #27501b; font-size: 13px; }
.mi-receipt-table { font-size: 12.5px; }
.mi-hint { font-size: 12px; color: #74857c; margin: 10px 0 0; }
</style>
