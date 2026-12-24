<template>
  <div>
    <el-card>
      <template #header>
        <div style="display: flex; justify-content: space-between; align-items: center">
          <span>
            {{ t('backtest.runList') }}
            <!-- P2-4（05 §5.7）：badge 摘要 -->
            <el-tag size="small" style="margin-left: var(--sp-2)">{{ t('backtest.runningTag') }} {{ runningCount }}</el-tag>
            <el-tag size="small" type="info" style="margin-left: var(--sp-1)">{{ t('backtest.todayTag') }} {{ todayCount }}</el-tag>
            <el-tag v-if="failedCount" size="small" type="danger" style="margin-left: var(--sp-1)">{{ t('backtest.failedTag') }} {{ failedCount }}</el-tag>
          </span>
          <span style="display: inline-flex; gap: var(--icon-gap); align-items: center">
            <!-- 批23：动作组统一序=筛选→新建→列设置（本页轮询自刷无刷新钮）；状态筛选 RowFilter 多选本地过滤 -->
            <RowFilter v-model="filterStatus" :options="statusOptions" :title="t('common.filter')" />
            <IconBtn :icon="Plus" :title="t('backtest.create')" @click="openCreate" :disabled="navReadonly" />
            <ColumnSettings storage-key="cols.backtest-list" :columns="btColDefs" v-model:visible="btVisible" />
          </span>
        </div>
      </template>
      <!-- 批17 17A：TableShell 列宽拖拽+持久化 -->
      <TableShell :data="filteredRuns" :loading="loading" @row-click="goDetail" storage-key="backtest-list">
        <el-table-column prop="id" label="ID" min-width="80" />
        <el-table-column prop="strategy_id" :label="t('backtest.strategy')" min-width="120" show-overflow-tooltip>
          <template #default="{ row }">{{ strategyName(row.strategy_config_id) }}</template>
        </el-table-column>
        <!-- P2-4：指标摘要——列表行直接给成绩，不用点进 Run 页 -->
        <el-table-column v-if="colOn('ret')" prop="ret" :label="t('backtest.retCol')" min-width="90" class-name="num">
          <template #default="{ row }">
            <span v-if="bs(row).ret != null" :class="bs(row).ret >= 0 ? 'up' : 'down'">
              {{ pct(bs(row).ret) }}
            </span><span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column v-if="colOn('dd')" prop="dd" :label="t('backtest.ddCol')" min-width="101" class-name="num">
          <template #default="{ row }">{{ bs(row).dd != null ? pct(bs(row).dd) : '—' }}</template>
        </el-table-column>
        <el-table-column v-if="colOn('sharpe')" prop="sharpe" :label="t('backtest.sharpeCol')" min-width="80" class-name="num">
          <template #default="{ row }">{{ bs(row).sharpe != null ? bs(row).sharpe.toFixed(2) : '—' }}</template>
        </el-table-column>
        <el-table-column v-if="colOn('date_range')" prop="date_range" :label="t('backtest.dateRangeCol')" min-width="170">
          <template #default="{ row }">
            {{ fmtTime.day(row.created_at) }} ~ {{ fmtTime.day(row.finished_at)?.slice(5) || '…' }}
          </template>
        </el-table-column>
        <!-- 失败原因透出（05 §5.7：failed 行点开见原因） -->
        <el-table-column v-if="colOn('reason')" prop="reason" :label="t('backtest.reason')" min-width="140" show-overflow-tooltip>
          <template #default="{ row }">
            <span v-if="row.status === 'failed'" style="color: var(--critical)">{{ row.summary?.error || row.error || '—' }}</span>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column v-if="colOn('status')" prop="status" :label="t('common.status')" min-width="100">
          <template #default="{ row }">
            <StatusTag :value="row.status" />
          </template>
        </el-table-column>
        <el-table-column v-if="colOn('mode')" prop="mode" :label="t('backtest.mode')" min-width="80" />
        <el-table-column v-if="colOn('symbols')" prop="symbols" :label="t('common.symbol')" min-width="100" show-overflow-tooltip>
          <template #default="{ row }">{{ t('backtest.symbolCount', { n: row.symbols?.length || 0 }) }}</template>
        </el-table-column>
        <el-table-column v-if="colOn('created_at')" prop="created_at" :label="t('common.createdAt')" min-width="220">
          <template #default="{ row }">{{ row.created_at?.slice(0, 19) }}</template>
        </el-table-column>
        <el-table-column prop="actions" :label="t('common.action')" min-width="190" fixed="right">
          <template #default="{ row }">
            <!-- 批16：行内留详情+更多；终止/删除（后端 DELETE 现无按钮，批16 新接）收进弹窗 -->
            <IconBtn size="small" :icon="View" :title="t('common.detail')" @click.stop="goDetail(row)" />
            <IconBtn size="small" :icon="MoreFilled" :title="t('common.more')" @click.stop="moreRow = row" />
          </template>
        </el-table-column>
      </TableShell>
    </el-card>

    <!-- 批16：行「更多」弹窗（终止/删除） -->
    <el-dialog v-model="moreVisible" :title="`#${moreRow?.id ?? ''}`" width="380px">
      <div style="display: flex; flex-direction: column; gap: 12px">
        <el-button v-if="moreRow?.status === 'running'" type="danger" @click="cancelRun(moreRow); moreVisible = false" :disabled="navReadonly">
          {{ t('backtest.terminate') }}
        </el-button>
        <el-button type="danger" plain @click="deleteRun(moreRow)" :disabled="navReadonly || moreRow?.status === 'running'">
          {{ t('common.delete') }}
        </el-button>
      </div>
    </el-dialog>

    <!-- 新建回测弹窗 -->
    <el-dialog v-model="showForm" :close-on-click-modal="false" :title="t('backtest.create')" width="720px">
      <el-form :model="form" label-width="120px">
        <el-form-item :label="t('backtest.strategy')">
          <el-select v-model="form.strategyId" :placeholder="t('backtest.phStrategy')" style="width: 100%" @change="onStrategyChange">
            <el-option v-for="st in strategies" :key="st.id" :value="st.id"
                       :label="`${st.name}${st.backtest_verified ? ' ✓' : t('backtest.unverified')}`" :disabled="false" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('common.symbol')">
          <el-input v-model="form.symbolsStr" type="textarea" :rows="2"
            :placeholder="t('backtest.phSymbols')" @blur="loadDefaultRules(false)" />
        </el-form-item>
        <el-form-item :label="t('backtest.pool')">
          <el-select v-model="form.poolId" :placeholder="t('backtest.phPool')" clearable style="width: 100%">
            <el-option v-for="p in pools" :key="p.id" :label="p.name" :value="p.id" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('backtest.dateRange')">
          <el-date-picker v-model="form.dateRange" type="daterange" :start-placeholder="t('common.startDate')" :end-placeholder="t('common.endDate')" style="width: 100%" />
          <div style="width: 100%; margin-top: var(--sp-1)">
            <el-button v-for="q in quickRanges" :key="q.label" size="small" text type="primary" @click="form.dateRange = q.range()">{{ q.label }}</el-button>
          </div>
        </el-form-item>
        <el-form-item :label="t('backtest.commission')">
          <!-- wd-20 §2.6：万 N select 消灭"默认 5=万5"歧义（万1/万2/万3/万5/自定义） -->
          <el-select v-model="feePreset" style="width: 130px" @change="onFeePreset">
            <el-option v-for="n in [1, 2, 3, 5]" :key="n" :value="String(n)" :label="`万${n}`" />
            <el-option value="custom" :label="t('backtest.feeCustom')" />
          </el-select>
          <!-- 批36a-3：万单位 bug 修（原 step 0.0001/precision 4 与万N 语义错位——输 0.0003 实际佣金 3e-8 变相零费） -->
          <el-input-number v-if="feePreset === 'custom'" v-model="form.commissionRate"
                           :min="0" :max="100" :step="0.1" :precision="1" style="margin-left: var(--sp-2)" />
          <span v-else style="margin-left: var(--sp-2); color: var(--text-secondary); font-size: var(--fs-foot)">{{ t('backtest.feeUnit') }}</span>
        </el-form-item>
        <el-form-item :label="t('backtest.mode')">
          <el-select v-model="form.mode" style="width: 100%">
            <el-option :label="t('backtest.modeParallel')" value="parallel" />
            <el-option :label="t('backtest.modeSerial')" value="serial" />
            <el-option :label="t('backtest.modeSingle')" value="single" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('common.initialCapital')">
          <el-input-number v-model="form.capital" v-bind="CAPITAL_INPUT" style="width: 100%" />   <!-- 批36b-β：三胞胎单源 -->
        </el-form-item>

        <el-divider content-position="left">{{ t('execRules.title') }}</el-divider>
        <ExecutionRulesForm :model-value="form.executionRules" :market="form.ruleMarket"
                            @update:model-value="onRulesUpdate" @reset="loadDefaultRules(true)" />

        <!-- 统一参数 -->
        <el-divider content-position="left">{{ t('backtest.unifiedParams') }}</el-divider>
        <ParameterForm v-if="parameterDefs.length" :defs="parameterDefs" v-model="form.params" />
        <div v-else style="color: var(--text-secondary); font-size: var(--fs-foot); padding-left: 120px">{{ t('backtest.noParams') }}</div>

        <!-- per-symbol 参数（高级） -->
        <el-divider content-position="left">
          <el-checkbox v-model="form.useSymbolParams">{{ t('backtest.advSymbolParams') }}</el-checkbox>
        </el-divider>
        <template v-if="form.useSymbolParams">
          <div style="color: var(--text-secondary); font-size: var(--fs-foot); margin-bottom: var(--sp-2); padding-left: 120px">
            {{ t('backtest.jsonHint') }}
          </div>
          <JsonInput ref="symParamsRef" v-model="form.symbolParamsStr" :rows="4"
            placeholder='{"600000.XSHG": {"buy_threshold": 0.03}}' />   <!-- 批36b-β：JSON 校验组件 -->
        </template>
      </el-form>
      <template #footer>
        <el-button type="primary" @click="showForm = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" @click="submitRun" :loading="submitting">{{ t('backtest.startRun') }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, inject } from 'vue'
import { fmtTime } from '../utils/fmtTime'
import { useRouter, useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { ElMessage, ElMessageBox } from 'element-plus'
import { bs, pct } from '../utils/backtestSummary'
import StatusTag from '../components/StatusTag.vue'
import { CAPITAL_INPUT } from '../utils/inputRanges'
import JsonInput from '../components/JsonInput.vue'
import TableShell from '../components/TableShell.vue'
import ColumnSettings from '../components/ColumnSettings.vue'
import RowFilter from '../components/RowFilter.vue'
import IconBtn from '../components/IconBtn.vue'
import { Plus, View, MoreFilled } from '@element-plus/icons-vue'
import { getBacktests, createBacktest, getStrategies, getPools, getExecutionRuleDefaults } from '../api'
import api from '../api'
import ParameterForm from '../components/ParameterForm.vue'
import ExecutionRulesForm from '../components/ExecutionRulesForm.vue'

const { t } = useI18n()
const navReadonly = inject('navReadonly', ref(false))
const router = useRouter()
const route = useRoute()
const runs = ref([])
const strategies = ref([])
const pools = ref([])
const loading = ref(false)
const submitting = ref(false)
const feePreset = ref('5')   // wd-20 §2.6：万 N 预设（'5'=万5 默认档）
const onFeePreset = (v) => { if (v !== 'custom') form.value.commissionRate = Number(v) }
const showForm = ref(false)
const parameterDefs = ref([])
const DEFAULT_EXEC_RULES = { exec_timing: '', exec_vwap_min: 5, volume_type: 'SHARES', volume: 100, volume_pct: 10, price_type: 'LIMIT', order_validity: 'DAY' }
const form = ref({
  strategyId: '', poolId: '', symbolsStr: '', dateRange: null, mode: 'parallel', capital: 1000000,
  params: {}, useSymbolParams: false, symbolParamsStr: '', commissionRate: 5,
  executionRules: { ...DEFAULT_EXEC_RULES }, rulesTouched: false, ruleMarket: '',
})
const onRulesUpdate = (v) => { form.value.executionRules = v; form.value.rulesTouched = true }
const loadDefaultRules = async (force = false) => {
  if (!force && form.value.rulesTouched) return
  const syms = (form.value.symbolsStr || '').split(/[,，\s]+/).map(s => s.trim()).filter(Boolean)
  try {
    const res = await getExecutionRuleDefaults(syms[0] || '', form.value.strategyId || '')
    if (res?.rules) form.value.executionRules = res.rules
    form.value.ruleMarket = res?.market || ''
    if (force) form.value.rulesTouched = false
  } catch { /* 默认保持本地兜底 */ }
}
const openCreate = async () => {
  showForm.value = true
  form.value.rulesTouched = false
  await loadDefaultRules(true)
}

const onStrategyChange = (sid) => {
  const s = strategies.value.find(x => x.id === sid)
  parameterDefs.value = s?.params?.parameter_defs || []
  form.value.params = {}
  loadDefaultRules(false)
}


// 批23：状态筛选多选本地过滤（[] =全部）；label 走 backtest.statusMap 词条（裸英文退役）
const filterStatus = ref([])
const statusOptions = computed(() => ['running', 'done', 'failed', 'pending']
  .map(st => ({ value: st, label: t(`backtest.statusMap.${st}`) })))
const moreRow = ref(null)

// 批17 17B：列显示配置——ID/策略/操作列恒显不进 defs；创建时间=低频列默认隐
const btColDefs = computed(() => [
  { key: 'ret', label: t('backtest.retCol') },
  { key: 'dd', label: t('backtest.ddCol') },
  { key: 'sharpe', label: t('backtest.sharpeCol') },
  { key: 'date_range', label: t('backtest.dateRangeCol') },
  { key: 'reason', label: t('backtest.reason') },
  { key: 'status', label: t('common.status') },
  { key: 'mode', label: t('backtest.mode') },
  { key: 'symbols', label: t('common.symbol') },
  { key: 'created_at', label: t('common.createdAt'), hidden: true },
])
const btVisible = ref([])
const colOn = k => btVisible.value.includes(k)
const moreVisible = computed({
  get: () => !!moreRow.value,
  set: v => { if (!v) moreRow.value = null },
})
const deleteRun = async (row) => {
  if (!row) return
  try {
    // 盲审A-P2-2：裸 "#id" 确认不知删什么——换文案师全文案（对象+后果+不可恢复）
    await ElMessageBox.confirm(t('backtest.confirmDelete', { id: row.id, name: strategyName(row.strategy_config_id) }),
                               t('common.confirm'), { type: 'warning' })
    await api.delete(`/backtest/${row.id}`)
    ElMessage.success(t('common.deleteSuccess'))
    moreRow.value = null
    await loadRuns()
  } catch (e) { if (e !== 'cancel' && e !== 'close') ElMessage.error(String(e?.response?.data?.detail || t('common.failed'))) }   // 盲审B-P2-5：ESC reject 'close' 不算失败
}
const strategyName = (sid) => strategies.value.find(x => x.id === sid)?.name || sid
const runningCount = computed(() => runs.value.filter(r => r.status === 'running').length)
const todayCount = computed(() => runs.value.filter(r => fmtTime.day(r.created_at) === fmtTime.day(new Date())).length)
const failedCount = computed(() => runs.value.filter(r => r.status === 'failed').length)
const filteredRuns = computed(() => filterStatus.value.length ? runs.value.filter(r => filterStatus.value.includes(r.status)) : runs.value)
// P2-6：区间快捷项
const daysAgo = (n) => { const d = new Date(); d.setDate(d.getDate() - n); return d }
const quickRanges = [
  { label: t('backtest.r1m'), range: () => [daysAgo(30), new Date()] },
  { label: t('backtest.r3m'), range: () => [daysAgo(90), new Date()] },
  { label: t('backtest.r6m'), range: () => [daysAgo(182), new Date()] },
  { label: t('backtest.r1y'), range: () => [daysAgo(365), new Date()] },
]
const loadRuns = async () => {
  loading.value = true
  try { runs.value = await getBacktests() } catch (e) { ElMessage.error(t('backtest.loadFailed')) }
  finally { loading.value = false }
}

const goDetail = (row) => router.push(`/backtest/${row.id}`)

const cancelRun = async (row) => {
  try {
    await ElMessageBox.confirm(t('backtest.confirmTerminate'), t('common.confirm'), { type: 'warning' })
    await api.post(`/tasks/${row.task_id}/terminate`)
    ElMessage.success(t('backtest.terminated'))
    await loadRuns()
  } catch (e) { ElMessage.error(t('backtest.terminateFailed')) }
}

const submitRun = async () => {
  if (!form.value.strategyId) { ElMessage.warning(t('backtest.selectStrategy')); return }
  submitting.value = true
  try {
    let symbols = []
    if (form.value.symbolsStr) {
      symbols = form.value.symbolsStr.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean)
    }
    let symbolParams = {}
    if (form.value.useSymbolParams && form.value.symbolParamsStr) {
      try { symbolParams = JSON.parse(form.value.symbolParamsStr) }
      catch { ElMessage.error(t('backtest.jsonError')); submitting.value = false; return }
    }
    const payload = {
      strategy_config_id: form.value.strategyId,
      symbols,
      pool_id: form.value.poolId || null,
      mode: form.value.mode,
      params: {
        capital: form.value.capital,
        commission: (form.value.commissionRate ?? 5) / 10000,   // 盲审A-P3：?? 保 0（|| 会吞自定义 0）   // A2:表单佣金(万分之)接入——原硬编码死控件
        start: form.value.dateRange?.[0]?.toISOString().slice(0, 10),
        end: form.value.dateRange?.[1]?.toISOString().slice(0, 10),
        ...form.value.params,
      },
      ...(Object.keys(symbolParams).length ? { symbol_params: symbolParams } : {}),
      execution_rules: form.value.executionRules,
    }
    await createBacktest(payload)
    ElMessage.success(t('backtest.submitted'))
    showForm.value = false
    await loadRuns()
  } catch (e) { ElMessage.error(t('backtest.submitFailed')) }
  finally { submitting.value = false }
}

let pollTimer = null
onUnmounted(() => clearInterval(pollTimer))
onMounted(async () => {
  // P2-4：URL 预填（策略页"发起回测"深链 ?strategy=）
  const pre = route.query.strategy   // B-P1-5:history 路由,深链读 query
  if (pre) { showForm.value = true; form.value.strategyId = String(pre); loadDefaultRules(true) }
  pollTimer = setInterval(() => { if (runs.value.some(r => r.status === 'running')) loadRuns() }, 5000)
  // 批9：三源互不依赖→并发（pools 保留独立 catch；轮询 timer 查 runs 空数组安全）
  await Promise.all([
    (async () => { strategies.value = await getStrategies() })(),
    (async () => { try { pools.value = await getPools() } catch (e) {} })(),
    loadRuns(),
  ])
})
</script>

