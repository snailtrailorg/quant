<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center">
        <span>{{ t('dataIntegrity.title', { n: summary.total || 0 }) }}</span>
        <el-alert v-if="loadFailed" type="error" :closable="false" style="margin-bottom: var(--sp-3)">
          {{ t('common.loadFailed') }}
          <RefreshBtn :loading="loading" @refresh="load" style="margin-left: var(--sp-2)" />
        </el-alert>
        <el-radio-group v-model="freq" @change="load">
          <el-radio-button value="1D">{{ t('dataIntegrity.daily') }}</el-radio-button>
          <el-radio-button value="1min">{{ t('dataIntegrity.min1') }}</el-radio-button>
          <el-radio-button value="5min">{{ t('dataIntegrity.min5') }}</el-radio-button>
        </el-radio-group>
      </div>
    </template>

    <el-alert type="info" :closable="false" show-icon style="margin-bottom: var(--sp-3)">
      {{ t('dataIntegrity.repairHint') }}
    </el-alert>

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
        <template #default="{ row }">
          <StatusTag :value="row.status" />
        </template>
      </el-table-column>
      <el-table-column v-if="freq === '1D'" prop="suggested_strategy" :label="t('dataIntegrity.suggested')" min-width="110">
        <template #default="{ row }">{{ row.suggested_strategy || t('dataIntegrity.noSuggestion') }}</template>
      </el-table-column>
      <el-table-column v-if="freq === '1D'" :label="t('common.action')" width="90" fixed="right">
        <template #default="{ row }">
          <el-button v-if="row.status !== 'complete'" size="small" type="warning"
                     @click="goRepair(row)">{{ t('dataIntegrity.repairBtn') }}</el-button>
        </template>
      </el-table-column>
    </TableShell>
  </el-card>
</template>

<script setup>
import StatusTag from '../components/StatusTag.vue'
import TableShell from '../components/TableShell.vue'
import RefreshBtn from '../components/RefreshBtn.vue'
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { getDataIntegrity } from '../api'

const { t } = useI18n()
const router = useRouter()

// 发现页→修复入口页：按标的形态跳到对应标的页（其已有 同步/回补 三入口）
const goRepair = (row) => {
  const sym = row.symbol || ''
  const sid = sym.endsWith('.XBIN') ? 'binance_perp_daily'
    : sym.endsWith('.XOKX') ? 'okx_perp_daily' : 'astock_daily'
  router.push(`/data-manage/${sid}?q=${encodeURIComponent(sym)}`)
}
const items = ref([])
const summary = ref({})
const freq = ref('1D')
const loading = ref(false)

const completePct = computed(() => {
  const total = summary.value.total || 0
  return total ? Math.round((summary.value.complete || 0) / total * 100) : 0
})

const loadFailed = ref(false)   // wd-20 §2.6：静默吞错→错误条+重试
const load = async () => {
  loading.value = true
  loadFailed.value = false
  try {
    const r = await getDataIntegrity(freq.value)
    // 批 91：后端失败不再返回 200 空体——带 error 字段（此前与「表真的空」同形，
    // 界面把「查询失败」谎报成「0 只标的 / 暂无数据」，错误条永不亮）。
    if (r.error) {
      loadFailed.value = true
      items.value = []
      summary.value = {}
      return
    }
    items.value = r.items || []
    summary.value = r.summary || {}
  } catch { loadFailed.value = true }
  finally {
    loading.value = false
  }
}

onMounted(load)
</script>
