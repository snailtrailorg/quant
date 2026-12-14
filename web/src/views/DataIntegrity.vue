<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center; gap: var(--sp-2)">
        <span>{{ t('dataIntegrity.title', { n: summary.total || 0 }) }}</span>
        <div style="display: flex; align-items: center; gap: var(--sp-2)">
          <span v-if="scannedAt" :style="{ color: stale ? 'var(--warn-fill)' : 'var(--text-secondary)', fontSize: 'var(--fs-sm)' }">
            {{ t('dataIntegrity.lastScan') }}: {{ scannedAt }} · {{ stale ? t('dataIntegrity.stale') : t('dataIntegrity.fresh') }}
          </span>
          <el-button v-if="sid !== '__unclassified__'" size="small" type="primary" :loading="scanning" :disabled="navReadonly"
                     @click="onScan">{{ t('dataIntegrity.scanNow') }}</el-button>
        </div>
      </div>
    </template>

    <el-alert v-if="sid === '__unclassified__'" type="warning" :closable="false" show-icon style="margin-bottom: var(--sp-3)">
      {{ t('dataIntegrity.unclassifiedHint') }}
    </el-alert>
    <el-alert v-else type="info" :closable="false" show-icon style="margin-bottom: var(--sp-3)">
      {{ t('dataIntegrity.repairHint') }}
    </el-alert>

    <!-- 空态 CTA：无快照时明确引导扫描，不留白 -->
    <el-empty v-if="!scannedAt && !loading" :description="t('dataIntegrity.notScanned')">
      <el-button v-if="sid !== '__unclassified__'" type="primary" :loading="scanning" @click="onScan">{{ t('dataIntegrity.scanNow') }}</el-button>
    </el-empty>

    <template v-if="scannedAt || loading">
      <el-row :gutter="12" style="margin-bottom: var(--sp-3)">
        <el-col :span="6"><el-card><div style="color:var(--text-secondary)">{{ t('dataIntegrity.complete') }}</div><div style="font-size: var(--fs-kpi); color: var(--success)">{{ summary.complete || 0 }}</div></el-card></el-col>
        <el-col :span="6"><el-card><div style="color:var(--text-secondary)">{{ t('dataIntegrity.partial') }}</div><div style="font-size: var(--fs-kpi); color: var(--warn-fill)">{{ summary.partial || 0 }}</div></el-card></el-col>
        <el-col :span="6"><el-card><div style="color:var(--text-secondary)">{{ t('dataIntegrity.missing') }}</div><div style="font-size: var(--fs-kpi); color: var(--critical)">{{ summary.missing || 0 }}</div></el-card></el-col>
        <el-col :span="6"><el-card><div style="color:var(--text-secondary)">{{ t('dataIntegrity.completeRate') }}</div><div style="font-size: var(--fs-kpi)">{{ completePct }}%</div></el-card></el-col>
      </el-row>

      <TableShell :data="items" :loading="loading" style="width: 100%" fill :fill-reserve="60" :storage-key="'data-integrity-' + sid">
        <el-table-column prop="symbol" :label="t('common.symbol')" min-width="120" />
        <el-table-column prop="local_count" :label="t('dataIntegrity.localCount')" min-width="120" />
        <el-table-column prop="first" :label="t('dataIntegrity.first')" min-width="120" />
        <el-table-column prop="last" :label="t('dataIntegrity.last')" min-width="120" />
        <el-table-column prop="expected" :label="t('dataIntegrity.expected')" min-width="100" />
        <el-table-column prop="gap_segments" :label="t('dataIntegrity.gapSegments')" min-width="100" />
        <el-table-column prop="suspended_days" :label="t('dataIntegrity.suspended')" min-width="110">
          <template #default="{ row }">{{ row.suspended_days ? t('dataIntegrity.suspendedN', { n: row.suspended_days }) : '—' }}</template>
        </el-table-column>
        <el-table-column prop="raw_expected" :label="t('dataIntegrity.rawExpected')" min-width="110">
          <template #default="{ row }">{{ row.raw_expected && row.raw_expected !== row.expected ? row.raw_expected : '—' }}</template>
        </el-table-column>
        <el-table-column prop="pct" :label="t('dataIntegrity.integrityPct')" min-width="180">
          <template #default="{ row }">
            <el-progress :percentage="Number(row.pct || 0)" :status="row.status === 'complete' ? 'success' : row.status === 'missing' ? 'exception' : ''" />
          </template>
        </el-table-column>
        <el-table-column prop="status" :label="t('common.status')" min-width="100">
          <template #default="{ row }"><StatusTag :value="row.status" /></template>
        </el-table-column>
        <el-table-column :label="t('common.action')" width="100" fixed="right">
          <template #default="{ row }">
            <el-button v-if="sid !== '__unclassified__' && (row.pct < 100 || row.status !== 'complete')" size="small" type="warning"
                       :loading="busyRow === row.symbol" @click="openRepair(row)">{{ t('dataIntegrity.repairBtn') }}</el-button>
            <span v-else style="color: var(--text-secondary)">—</span>
          </template>
        </el-table-column>
      </TableShell>
      <el-pagination v-if="summary.total > pageSize" style="margin-top: var(--sp-3); justify-content: flex-end"
                     layout="total, prev, pager, next" :total="summary.total" :page-size="pageSize"
                     v-model:current-page="page" @current-change="onPageChange" />
    </template>

    <!-- 统一修复确认框（三页复用）：打开即告知耗时，确认即提交 -->
    <RepairDialog v-model="repairDlg.open"
                  context="integrity" :symbol="repairDlg.symbol" :busy="!!busyRow"
                  @submit="onConfirmRepair" @close="v => repairDlg.open = v" />
  </el-card>
</template>

<script setup>
import StatusTag from '../components/StatusTag.vue'
import TableShell from '../components/TableShell.vue'
import { ref, computed, inject, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { getDataIntegrity, scanDataIntegrity, submitJob as submitJobApi, getJobProgress, apiErr } from '../api'
import RepairDialog from '../components/RepairDialog.vue'
import { ElMessage } from 'element-plus'

const props = defineProps({ sid: { type: String, default: '' }, freq: { type: String, default: '1D' } })
const { t } = useI18n()
const navReadonly = inject('navReadonly', ref(false))
const items = ref([])
const summary = ref({})
const page = ref(1)
const pageSize = 200
const loading = ref(false)
const scanning = ref(false)
const scannedAt = ref(null)
const stale = ref(false)
const loadFailed = ref(false)

const completePct = computed(() => {
  const total = summary.value.total || 0
  return total ? Math.round((summary.value.complete || 0) / total * 100) : 0
})

// V2-5：按 sid 读当前数据集快照（sid 来自页签 prop）
const load = async () => {
  if (!props.sid) return
  loading.value = true
  loadFailed.value = false
  try {
    const r = await getDataIntegrity(props.freq, page.value, pageSize, props.sid)
    if (r.error) { loadFailed.value = true; items.value = []; summary.value = {}; return }
    items.value = r.items || []
    summary.value = r.summary || {}
    lastLoadedPage.value = page.value
    scannedAt.value = r.scanned_at || null
    stale.value = !!r.stale
  } catch { loadFailed.value = true }
  finally { loading.value = false }
}

const lastLoadedPage = ref(1)
// 切页签（sid 变化）重置分页 + 重载（immediate 覆盖首次挂载）
watch(() => props.sid, () => { page.value = 1; lastLoadedPage.value = 1; load() }, { immediate: true })
const onPageChange = (p) => { if (p === lastLoadedPage.value) return; lastLoadedPage.value = p; load() }

const onScan = async () => {
  scanning.value = true
  try {
    const r = await scanDataIntegrity(props.freq, props.sid)
    if (r.status === 'success') {
      ElMessage.success(t('dataIntegrity.scanDone', { n: r.count }))
      page.value = 1
      await load()
    } else if (r.status === 'skipped') {
      ElMessage.warning(r.reason || t('dataIntegrity.scanning'))
    } else if (r.error) {
      ElMessage.error(r.error)
    }
  } catch (e) { ElMessage.error(t('dataIntegrity.scanFailed')) }
  finally { scanning.value = false }
}

// 统一修复确认框（重构 §4 M9）：打开零评估请求，确认即提交
const repairDlg = ref({ open: false, symbol: '' })
const busyRow = ref('')
const openRepair = (row) => { repairDlg.value = { open: true, symbol: row.symbol } }
const onConfirmRepair = async () => {
  const sym = repairDlg.value.symbol
  if (!sym || !props.sid) return
  busyRow.value = sym
  repairDlg.value.open = false
  try {
    // V2-5：sid 从页签直取，作 submitJob 顶层 sid（_validate_sid 读 body['sid']）；target 只留 symbol/freq。
    const r = await submitJobApi({
      sid: props.sid, action: 'auto-repair', scope: 'symbol',
      target: { symbol: sym, freq: props.freq }
    })
    if (r.status === 'submitted') {
      ElMessage.success(t('status.submitted'))
      for (let i = 0; i < 30; i++) {
        await new Promise(res => setTimeout(res, 2000))
        const p = await getJobProgress(r.job_id)
        if (p.status === 'running' || p.status === 'queued') continue
        if (p.status === 'success' || p.status === 'partial') ElMessage.success(t('common.success'))
        else if (p.status === 'awaiting_input') ElMessage.info(t('dataManage.awaitingConfirm'))
        else if (p.status === 'error') ElMessage.error(p.error || t('dataIntegrity.repairFailed'))
        else if (p.status === 'stale') ElMessage.warning(p.stale_reason || t('dataIntegrity.repairFailed'))
        else if (p.status === 'skipped' || p.status === 'cancelled') ElMessage.info(p.note || t('dataIntegrity.repairFailed'))
        break
      }
      await load()
    } else ElMessage.warning(t('dataIntegrity.repairFailed'))
  } catch (e) { ElMessage.error(apiErr(e, t('dataIntegrity.repairFailed'))) }
  finally { busyRow.value = '' }
}
</script>
