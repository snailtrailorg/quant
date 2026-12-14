<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center">
        <div>
          <el-button type="primary" @click="$router.back()">← {{ t('common.return') }}</el-button>
          <span style="margin-left: var(--sp-2)">{{ t('symbol.listTitle', { title, n: total }) }}</span>
        </div>
        <div style="display: flex; gap: var(--icon-gap); align-items: center">
          <el-input v-model="q" :placeholder="t('symbol.phSearch')" style="width: 180px" clearable @keyup.enter="onSearch" />
          <el-button type="primary" @click="onSearch">{{ t('common.search') }}</el-button>
          <RefreshBtn @refresh="load" />
          <IconBtn :icon="Refresh" :title="t('symbol.syncAll')" @click="onSyncAll" :loading="allRunning" />
        </div>
      </div>
    </template>

    <!-- 批 91：本地计数聚合降级提示（后端 count_error）——勿把「查不到」当「本地 0 条」 -->
    <el-alert v-if="countError" type="warning" :closable="false" show-icon
      :title="t('symbol.countDegraded', { err: countError })" style="margin-bottom: var(--sp-3)" />

    <!-- 全量同步进度条 -->
    <el-card v-if="allRunning || progress.status === 'running' || progress.status === 'error'" style="margin-bottom: var(--sp-3)">
      <div style="display: flex; align-items: center; gap: 12px">
        <el-progress :percentage="Number(progress.pct || 0)" :status="progress.status === 'error' ? 'exception' : ''" style="flex: 1" />
        <span style="font-size: var(--fs-foot); color: var(--text-secondary); white-space: nowrap">
          {{ progress.done || 0 }} / {{ progress.total || 0 }} · {{ progress.current || '' }}
          <span v-if="progress.status === 'error'" style="color: var(--critical)">{{ progress.error }}</span>
        </span>
      </div>
    </el-card>

    <!-- 虚拟滚动表格（el-table-v2，5534 只只渲染可见行） -->
    <div style="height: 600px">
      <el-auto-resizer>
        <template #default="{ height, width }">
          <el-table-v2
            :columns="columns"
            :data="items"
            :width="width"
            :height="height"
            :row-height="50"
            v-loading="loading"
            fixed
          />
        </template>
      </el-auto-resizer>
    </div>

    <!-- 回补弹窗 -->
    <el-dialog v-model="bfVisible" :close-on-click-modal="false" :title="t('symbol.backfillTitle', { symbol: bfSymbol })" width="420px">
      <el-form label-width="80px">
        <el-form-item :label="t('symbol.start')">
          <el-date-picker v-model="bfForm.start" type="date" value-format="YYYYMMDD" :disabled-date="noFuture" style="width: 100%" />
        </el-form-item>
        <el-form-item :label="t('symbol.end')">
          <el-date-picker v-model="bfForm.end" type="date" value-format="YYYYMMDD" :disabled-date="noFuture" style="width: 100%" />
        </el-form-item>
        <el-alert type="warning" :closable="false" show-icon
          :title="t('symbol.backfillHint')" />
      </el-form>
      <template #footer>
        <el-button type="primary" @click="bfVisible = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" @click="doBackfill" :loading="bfLoading">{{ t('symbol.backfill') }}</el-button>
      </template>
    </el-dialog>
  </el-card>
</template>

<script setup>
const noFuture = d => d.getTime() > Date.now()   // 批36b-β：回补禁未来（DataManage 基准同款）
import { ref, computed, onMounted, onUnmounted, h } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { ElMessage, ElMessageBox, ElButton, ElTag } from 'element-plus'
import { estColWidth, sample } from '../utils/colwidth'
import { useV2ColWidths } from '../utils/v2colwidth'
import RefreshBtn from '../components/RefreshBtn.vue'
import IconBtn from '../components/IconBtn.vue'
import { Refresh } from '@element-plus/icons-vue'
import { apiErr } from '../api'
import api, { submitJob as submitJobApi, getJobProgress } from '../api'

const { t } = useI18n()
const route = useRoute()
const syncId = route.params.syncId
const title = ref(syncId)
const items = ref([])
const total = ref(0)
const q = ref(String(route.query.q || ''))  // 从完整性页「修复」跳转时预填标的过滤
const loading = ref(false)

const allRunning = ref(false)
const countError = ref('')   // 批 91：本地计数聚合降级标记（后端 count_error）
const progress = ref({})
const taskId = ref('')
const idleSince = ref(0)
let progressTimer = null

// 虚拟滚动 columns（computed 响应语言切换；cellRenderer 用 h 函数）
// 批16 M3 估宽（#22）：内容列对数据采样估宽，local 长文本 flexGrow 吃剩余
// 批17 17A：withWidths 叠用户拖拽宽（表头手柄+localStorage 持久化）
const { withWidths } = useV2ColWidths('symbol-manage')
const columns = computed(() => withWidths([
  { key: 'ts_code', dataKey: 'ts_code', title: t('symbol.code'), width: estColWidth(t('symbol.code'), sample(items.value, 'ts_code')) },
  { key: 'name', dataKey: 'name', title: t('common.name'), width: estColWidth(t('common.name'), sample(items.value, 'name')) },
  { key: 'list_date', dataKey: 'list_date', title: t('symbol.listDate'), width: estColWidth(t('symbol.listDate'), sample(items.value, 'list_date')) },
  {
    key: 'local', title: t('symbol.localData'), minWidth: 200, flexGrow: 1, ellipsis: true,
    cellRenderer: ({ row }) => row.local_count > 0
      ? h('span', { style: 'font-size: var(--fs-foot)' }, t('symbol.localSummary', { n: row.local_count, first: row.local_first, last: row.local_last }))
      : h(ElTag, { type: 'info' }, () => t('symbol.empty'))
  },
  {
    key: 'actions', title: t('common.action'), width: 280, fixed: 'right',
    cellRenderer: ({ row }) => h('div', { style: 'display: flex; gap: 4px' }, [
      h(ElButton, { type: 'primary', loading: row._loading, onClick: () => onSync(row) }, () => t('symbol.sync')),
      h(ElButton, { type: 'warning', onClick: () => onBackfill(row) }, () => t('symbol.backfill')),
      h(ElButton, { type: 'danger', onClick: () => onDelete(row) }, () => t('common.delete')),
    ])
  },
]))

const load = async () => {
  loading.value = true
  try {
    const r = await api.get(`/sync/symbols/${syncId}`, { params: { q: q.value, page: 1, size: 9999 } })
    items.value = r.items
    total.value = r.total
    countError.value = r.count_error || ''   // 批 91：聚合降级时后端带此标记（local_count 全 0 不可信）
  } finally { loading.value = false }
}
const onSearch = () => load()

// 单标的同步改走统一作业端点（异步+轮询，替代 120s 同步 HTTP）
const onSync = async (row) => {
  row._loading = true
  try {
    const r = await submitJobApi({ sid: syncId, action: 'sync', scope: 'symbol',
                                   target: { symbol: row.ts_code } })
    if (r.status === 'submitted') {
      ElMessage.success(t('symbol.taskSubmitted', { id: r.job_id.slice(0, 8) }))
      await progressUntilDone(r.job_id)
    } else ElMessage.warning(t('symbol.syncFailed'))
    await load()
  } catch (e) { ElMessage.error(apiErr(e, t('symbol.syncFailed'))) }
  finally { row._loading = false }
}
// 统一进度轮询（新端点 /api/sync/jobs/{sid}/progress）
const progressUntilDone = async (jobId) => {
  for (let i = 0; i < 60; i++) {
    await new Promise(r => setTimeout(r, 2000))
    const p = await getJobProgress(jobId)
    // queued=已入队未领取，与 running 同为进行中，继续轮询（生命周期真源）
    if (p.status !== 'running' && p.status !== 'queued') {
      if (p.status === 'success') ElMessage.success(t('symbol.backfillResult', { code: '', pulled: p.rows_pulled || 0, range: '' }))
      else if (p.status === 'error') ElMessage.error(p.error || t('symbol.syncFailed'))
      else if (p.status === 'stale') ElMessage.warning(p.stale_reason || t('symbol.statusQueryFailed'))
      else if (p.status === 'skipped' || p.status === 'cancelled') ElMessage.warning(p.note || t('symbol.statusQueryFailed'))
      else if (p.status === 'awaiting_input') ElMessage.info(t('dataManage.awaitingConfirm'))
      break
    }
  }
}

const bfVisible = ref(false)
const bfSymbol = ref('')
const bfForm = ref({ start: '', end: '' })
const bfLoading = ref(false)
const onBackfill = (row) => {
  bfSymbol.value = row.ts_code
  const today = new Date().toISOString().slice(0, 10).replace(/-/g, '')
  const ago = new Date(); ago.setDate(ago.getDate() - 90)
  bfForm.value = { start: ago.toISOString().slice(0, 10).replace(/-/g, ''), end: today }
  bfVisible.value = true
}
const doBackfill = async () => {
  bfLoading.value = true
  try {
    // 统一作业契约（删除的 /sync/symbol/.../backfill 不再调用）：显式单标的+历史窗口
    const r = await submitJobApi({
      sid: syncId, action: 'backfill', scope: 'symbol',
      target: { symbol: bfSymbol.value, window: { from: bfForm.value.start, to: bfForm.value.end } }
    })
    if (r.status === 'submitted') {
      ElMessage.success(t('symbol.taskSubmitted', { id: r.job_id.slice(0, 8) }))
      bfVisible.value = false
      await progressUntilDone(r.job_id)
      await load()
    }
  } catch (e) { ElMessage.error(apiErr(e, t('symbol.backfillFailed'))) }
  finally { bfLoading.value = false }
}

const onDelete = async (row) => {
  try {
    await ElMessageBox.confirm(t('symbol.confirmDelete', { code: row.ts_code }), t('common.confirm'), { type: 'warning' })
    const r = await api.delete(`/sync/symbol/${syncId}/${row.ts_code}`)
    ElMessage.success(t('symbol.deletedRows', { code: row.ts_code, n: r.deleted }))
    await load()
  } catch (e) { if (e !== 'cancel') ElMessage.error(t('common.deleteFailed')) }
}

const onSyncAll = async () => {
  try {
    await ElMessageBox.confirm(t('symbol.confirmSyncAll', { title: title.value }), t('symbol.syncAllTitle'), { type: 'warning' })
    const r = await submitJobApi({ sid: syncId, action: 'rebuild', scope: 'dataset' })
    taskId.value = r.job_id   // 双盲审 A-P1：不落 job_id 则进度恒 idle
    ElMessage.success(t('symbol.taskSubmitted', { id: r.job_id.slice(0, 8) }))
    allRunning.value = true
    startProgress()
  } catch (e) { if (e !== 'cancel') ElMessage.error(t('symbol.submitFailed')) }
}

const startProgress = () => {
  stopProgress()
  progressTimer = setInterval(async () => {
    try {
      const p = await getJobProgress(taskId.value)
      progress.value = p
      if (p.status === 'running' || p.status === 'queued') {
        // queued=已入队未领取，保持进行中
        allRunning.value = true
      } else if (p.status === 'idle') {
        idleSince.value += 2
        if (idleSince.value > 30) {
          allRunning.value = false
          ElMessage.warning(t('symbol.statusQueryFailed'))
          stopProgress()
        }
      } else {
        allRunning.value = false
        if (p.status === 'success' || p.status === 'partial') {
          ElMessage.success(t('symbol.syncAllDone', { ok: p.ok || 0, total: p.total, saved: p.saved || 0, failed: p.failed_count || 0 }))
          await load()
        } else if (p.status === 'stale') {
          ElMessage.warning(p.stale_reason || t('symbol.statusQueryFailed'))
        } else if (p.status === 'awaiting_input') {
          ElMessage.info(t('dataManage.awaitingConfirm'))
        } else if (p.status === 'cancelled' || p.status === 'skipped') {
          ElMessage.info(p.note || t('symbol.statusQueryFailed'))
        }
        // 任何非进行中状态都停轮询（含 cancelled/skipped/awaiting_input，堵 2s timer 泄漏）
        stopProgress()
      }
    } catch { /* ignore */ }
  }, 2000)
}
const stopProgress = () => { if (progressTimer) { clearInterval(progressTimer); progressTimer = null } }

onMounted(async () => {
  // 批9：标的列表与全量重建进度互不依赖（progress 只用路由参数）→并发
  await Promise.all([
    load(),
    (async () => {
      if (!taskId.value) return   // 无在途 job——不打 /sync/jobs//progress 死请求
      try {
        const p = await getJobProgress(taskId.value)
        progress.value = p
        if (p.status === 'running') { allRunning.value = true; startProgress() }
      } catch (e) { console.error(e) }
    })(),
  ])
})
onUnmounted(stopProgress)
</script>
