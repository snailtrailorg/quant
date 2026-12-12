<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center; gap: var(--sp-2)">
        <span>{{ t('dataIntegrity.title', { n: summary.total || 0 }) }}</span>
        <div style="display: flex; align-items: center; gap: var(--sp-2)">
          <span v-if="scannedAt" :style="{ color: stale ? 'var(--warn-fill)' : 'var(--text-secondary)', fontSize: 'var(--fs-sm)' }">
            {{ t('dataIntegrity.lastScan') }}: {{ scannedAt }} · {{ stale ? t('dataIntegrity.stale') : t('dataIntegrity.fresh') }}
          </span>
          <el-radio-group v-model="freq" @change="onFreqChange">
            <el-radio-button value="1D">{{ t('dataIntegrity.daily') }}</el-radio-button>
            <el-radio-button value="1min">{{ t('dataIntegrity.min1') }}</el-radio-button>
            <el-radio-button value="5min">{{ t('dataIntegrity.min5') }}</el-radio-button>
          </el-radio-group>
          <el-button size="small" type="primary" :loading="scanning" :disabled="navReadonly"
                     @click="onScan">{{ t('dataIntegrity.scanNow') }}</el-button>
        </div>
      </div>
    </template>

    <el-alert type="info" :closable="false" show-icon style="margin-bottom: var(--sp-3)">
      {{ t('dataIntegrity.repairHint') }}
    </el-alert>

    <!-- 空态 CTA：无快照时明确引导扫描，不留白 -->
    <el-empty v-if="!scannedAt && !loading" :description="t('dataIntegrity.notScanned')">
      <el-button type="primary" :loading="scanning" @click="onScan">{{ t('dataIntegrity.scanNow') }}</el-button>
    </el-empty>

    <template v-if="scannedAt || loading">
      <el-row :gutter="12" style="margin-bottom: var(--sp-3)">
        <el-col :span="6"><el-card><div style="color:var(--text-secondary)">{{ t('dataIntegrity.complete') }}</div><div style="font-size: var(--fs-kpi); color: var(--success)">{{ summary.complete || 0 }}</div></el-card></el-col>
        <el-col :span="6"><el-card><div style="color:var(--text-secondary)">{{ t('dataIntegrity.partial') }}</div><div style="font-size: var(--fs-kpi); color: var(--warn-fill)">{{ summary.partial || 0 }}</div></el-card></el-col>
        <el-col :span="6"><el-card><div style="color:var(--text-secondary)">{{ t('dataIntegrity.missing') }}</div><div style="font-size: var(--fs-kpi); color: var(--critical)">{{ summary.missing || 0 }}</div></el-card></el-col>
        <el-col :span="6"><el-card><div style="color:var(--text-secondary)">{{ t('dataIntegrity.completeRate') }}</div><div style="font-size: var(--fs-kpi)">{{ completePct }}%</div></el-card></el-col>
      </el-row>

      <TableShell :data="items" :loading="loading" style="width: 100%" fill :fill-reserve="60" storage-key="data-integrity">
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
        <el-table-column v-if="freq === '1D'" prop="suggested_strategy" :label="t('dataIntegrity.suggested')" min-width="110">
          <template #default="{ row }">{{ row.suggested_strategy || t('dataIntegrity.noSuggestion') }}</template>
        </el-table-column>
        <el-table-column :label="t('common.action')" width="100" fixed="right">
          <template #default="{ row }">
            <el-button v-if="row.status !== 'complete' && row.gap_segments > 0" size="small" type="warning"
                       @click="openRepair(row)">{{ t('dataIntegrity.repairBtn') }}</el-button>
            <span v-else style="color: var(--text-secondary)">—</span>
          </template>
        </el-table-column>
      </TableShell>
      <el-pagination v-if="summary.total > pageSize" style="margin-top: var(--sp-3); justify-content: flex-end"
                     layout="total, prev, pager, next" :total="summary.total" :page-size="pageSize"
                     v-model:current-page="page" @current-change="onPageChange" />
    </template>

    <!-- 就地回补弹窗（不跳页） -->
    <el-dialog v-model="repairVisible" :title="t('dataIntegrity.repairTitle')" width="560px">
      <template v-if="repairRow">
        <el-descriptions :column="1" border size="small" style="margin-bottom: var(--sp-3)">
          <el-descriptions-item :label="t('common.symbol')">{{ repairRow.symbol }}</el-descriptions-item>
          <el-descriptions-item :label="t('dataIntegrity.integrityPct')">{{ repairRow.pct }}%</el-descriptions-item>
          <el-descriptions-item :label="t('dataIntegrity.suggested')">
            {{ repairRow.suggested_strategy || t('dataIntegrity.noSuggestion') }}
          </el-descriptions-item>
        </el-descriptions>
        <div style="margin-bottom: var(--sp-2)">{{ t('dataIntegrity.gapRange') }}</div>
        <el-tag v-for="(g, i) in gaps" :key="i" size="small" style="margin-right: var(--sp-1); margin-bottom: var(--sp-1)">
          {{ g.start }} ~ {{ g.end }}
        </el-tag>
        <div v-if="!gaps.length" style="color: var(--text-secondary)">{{ t('dataIntegrity.noGapDetail') }}</div>

        <!-- 数据集级建议影响面提示（作用域选择，非覆盖系统策略） -->
        <el-alert v-if="datasetScope" type="warning" :closable="false" style="margin-top: var(--sp-3)">
          {{ t('dataIntegrity.affectedNotice', { n: gaps.length }) }} {{ t('dataIntegrity.scopeHint') }}
        </el-alert>

        <el-form :model="repairForm" label-width="120px" style="margin-top: var(--sp-3)">
          <el-form-item :label="t('dataIntegrity.start')">
            <el-input v-model="repairForm.start" placeholder="YYYYMMDD" />
          </el-form-item>
          <el-form-item :label="t('dataIntegrity.end')">
            <el-input v-model="repairForm.end" placeholder="YYYYMMDD" />
          </el-form-item>
          <el-form-item v-if="datasetScope" :label="t('dataIntegrity.scope')">
            <el-radio-group v-model="repairForm.scope">
              <el-radio value="symbol">{{ t('dataIntegrity.onlyThisSymbol') }}</el-radio>
              <el-radio value="dataset">{{ t('dataIntegrity.goDataset') }}</el-radio>
            </el-radio-group>
          </el-form-item>
        </el-form>
      </template>
      <template #footer>
        <el-button @click="repairVisible = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="repairing" :disabled="repairForm.scope === 'dataset'"
                   @click="onRepair">{{ t('dataIntegrity.repairBtn') }}</el-button>
      </template>
    </el-dialog>
  </el-card>
</template>

<script setup>
import StatusTag from '../components/StatusTag.vue'
import TableShell from '../components/TableShell.vue'
import { ref, computed, inject } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { getDataIntegrity, scanDataIntegrity, getIntegrityGaps, repairIntegrity } from '../api'
import { ElMessage } from 'element-plus'

const { t } = useI18n()
const router = useRouter()
const navReadonly = inject('navReadonly', ref(false))
const items = ref([])
const summary = ref({})
const freq = ref('1D')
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

// 只读快照——打开页面不自动扫描（用户明确手动触发）
const load = async () => {
  loading.value = true
  loadFailed.value = false
  try {
    const r = await getDataIntegrity(freq.value, page.value, pageSize)
    if (r.error) { loadFailed.value = true; items.value = []; summary.value = {}; return }
    items.value = r.items || []
    summary.value = r.summary || {}
    lastLoadedPage.value = page.value
    scannedAt.value = r.scanned_at || null
    stale.value = !!r.stale
  } catch { loadFailed.value = true }
  finally { loading.value = false }
}

// 切 freq 重置到第 1 页（不同 freq 快照独立）
const onFreqChange = () => { page.value = 1; lastLoadedPage.value = 1; load() }

// 分页初值挂载会触发一次 current-change——用 lastLoadedPage 守卫跳过非用户翻页
const lastLoadedPage = ref(1)
const onPageChange = (p) => { if (p === lastLoadedPage.value) return; lastLoadedPage.value = p; load() }

const onScan = async () => {
  scanning.value = true
  try {
    const r = await scanDataIntegrity(freq.value)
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

// 就地回补：从 gaps 端点读缺口区间（真源=派生视图只读消费）
const repairVisible = ref(false)
const repairing = ref(false)
const repairRow = ref(null)
const gaps = ref([])
const datasetScope = ref(false)
const repairForm = ref({ start: '', end: '', scope: 'symbol' })

const openRepair = async (row) => {
  repairRow.value = row
  gaps.value = []
  datasetScope.value = ['按日批量', '全量'].includes(row.suggested_strategy)
  repairForm.value = { start: '', end: '', scope: 'symbol' }
  repairVisible.value = true
  try {
    const r = await getIntegrityGaps(row.symbol, freq.value)
    gaps.value = r.gaps || []
    if (gaps.value.length) {
      repairForm.value.start = gaps.value[0].start
      repairForm.value.end = gaps.value[gaps.value.length - 1].end
    }
  } catch { /* 明细不可读时下方兜底 */ }
  // 精确缺口未算出（快照 gap_segments>0 但 gaps 空）⇒ 用快照数据范围预填，不让用户面对空表单
  if (!repairForm.value.start || !repairForm.value.end) {
    repairForm.value.start = String(row.first || '').replace(/-/g, '')
    repairForm.value.end = String(row.last || '').replace(/-/g, '')
    ElMessage.warning(t('dataIntegrity.gapsFallback'))
  }
}

const onRepair = async () => {
  if (repairForm.value.scope === 'dataset') {
    // 数据集级：引导到 DataManage 执行策略回补（不在本页越级触发）
    const sid = repairRow.value.symbol?.endsWith('.XBIN') ? 'binance_perp_daily'
      : repairRow.value.symbol?.endsWith('.XOKX') ? 'okx_perp_daily' : 'astock_daily'
    router.push(`/data-manage/${sid}`)
    repairVisible.value = false
    return
  }
  repairing.value = true
  try {
    const r = await repairIntegrity({
      sync_id: repairRow.value.symbol?.endsWith('.XBIN') ? 'binance_perp_daily'
        : repairRow.value.symbol?.endsWith('.XOKX') ? 'okx_perp_daily' : 'astock_daily',
      symbol: repairRow.value.symbol,
      start: repairForm.value.start.replace(/-/g, ''),
      end: repairForm.value.end.replace(/-/g, ''),
    })
    if (r.status === 'success' || r.status === 'uptodate') {
      if (r.warning) ElMessage.warning(r.warning)
      else if (r.status === 'uptodate') ElMessage.info(t('dataIntegrity.repairNoGap'))
      else ElMessage.success(t('dataIntegrity.repairDone', {
        n: (r.gaps_filled || []).length, pulled: r.pulled || 0,
      }))
      repairVisible.value = false
      await load()  // 后端已按真源重算该行快照
    } else {
      ElMessage.warning(r.reason || r.error || t('dataIntegrity.repairFailed'))
    }
  } catch { ElMessage.error(t('dataIntegrity.repairFailed')) }
  finally { repairing.value = false }
}

load()  // 仅加载缓存快照，不扫描
</script>
