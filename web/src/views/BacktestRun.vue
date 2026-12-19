<template>
  <el-card v-loading="loading">
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center">
        <span>{{ t('backtest.detailTitle', { id: $route.params.id }) }}</span>
        <el-button type="primary" @click="$router.back()">{{ t('common.return') }}</el-button>
        <IconBtn type="success" :icon="CircleCheck" :title="t('backtest.markVerified')" @click="markVerified" :disabled="!run.strategy_config_id" />
        <!-- P2-5（05 §5.7 要点 4）：三级开关终点——以此结果创建实盘任务（预填策略/参数） -->
        <IconBtn :icon="VideoPlay" :title="t('backtest.createLive')" @click="createLiveFromRun" :disabled="!run.strategy_config_id" />
      </div>
    </template>

    <el-alert v-if="failureReason" type="error" :closable="false" style="margin-bottom: var(--sp-5)">
      {{ t('backtest.reason') }}: {{ failureReason }}
    </el-alert>

    <el-row :gutter="20" style="margin-bottom: var(--sp-5)">
      <el-col :span="6"><el-card shadow="hover"><div class="stat"><div class="label">{{ t('backtest.totalReturn') }}</div><div class="value">{{ pct(run.total_return_pct) }}</div></div></el-card></el-col>
      <el-col :span="6"><el-card shadow="hover"><div class="stat"><div class="label">{{ t('backtest.winRate') }}</div><div class="value">{{ pct(run.win_rate) }}</div></div></el-card></el-col>
      <el-col :span="6"><el-card shadow="hover"><div class="stat"><div class="label">{{ t('backtest.sharpe') }}</div><div class="value">{{ run.sharpe_ratio ?? '-' }}</div></div></el-card></el-col>
      <el-col :span="6"><el-card shadow="hover"><div class="stat"><div class="label">{{ t('backtest.maxDrawdown') }}</div><div class="value">{{ pct(run.max_drawdown_pct) }}</div></div></el-card></el-col>
      <el-col :span="6"><el-card shadow="hover"><div class="stat"><div class="label">{{ t('backtest.tradeCount') }}</div><div class="value">{{ run.total_trades ?? '—' }}</div></div></el-card></el-col>
      <el-col :span="6"><el-card shadow="hover"><div class="stat"><div class="label">{{ t('backtest.annualized') }}</div><div class="value">{{ pct(run.annualized_return, 1) }}</div></div></el-card></el-col>
      <el-col :span="6"><el-card shadow="hover"><div class="stat"><div class="label">{{ t('backtest.benchmarkReturn') }}</div><div class="value">{{ pct(run.benchmark_return) }}</div></div></el-card></el-col>
    </el-row>

    <!-- P2-5：费用与摩擦面板（引擎侧已参数化：佣金/印花税卖出0.05%/过户费/滑点/涨跌停约束） -->
    <el-alert type="info" :closable="false" style="margin-bottom: var(--sp-3)">
      {{ t('backtest.feePanel') }}
    </el-alert>
    <div style="margin-bottom: var(--sp-5); font-size: var(--fs-foot); color: var(--text-secondary)">
      {{ t('execRules.title') }}: {{ fmtExecutionRules(run.execution_rules) }}
    </div>

    <el-card>
      <template #header>
        <div style="display: flex; justify-content: space-between; align-items: center">
          <span>{{ t('backtest.symbolResults') }}</span>
          <span>
            <!-- 批17 17B：列显示配置（代码/操作列恒显不进 defs）；夏普=低频指标列默认隐 -->
            <span style="margin-right: var(--sp-2)"><ColumnSettings storage-key="cols.backtest-run-symbols" :columns="runColDefs" v-model:visible="runVisible" /></span>
            <IconBtn :icon="Files" :title="t('backtest.groupSummary')" @click="loadSummary" :loading="summaryLoading" />
          </span>
        </div>
      </template>
      <el-alert v-if="summary" type="info" :closable="false" style="margin-bottom: var(--sp-3)">
        {{ t('backtest.groupAvg', { ret: summary.avg?.total_return_pct, wr: summary.avg?.win_rate, sh: summary.avg?.sharpe_ratio, n: summary.count }) }}
      </el-alert>
      <!-- 批17 17A：TableShell 列宽拖拽+持久化 -->
      <TableShell :data="symbols" @row-click="goView" storage-key="backtest-run-symbols">
        <el-table-column prop="symbol" :label="t('common.symbol')" min-width="110" show-overflow-tooltip />
        <el-table-column v-if="colOn('status')" prop="status" :label="t('common.status')" min-width="100">
          <template #default="{ row }">
            <StatusTag :value="row.status" />
          </template>
        </el-table-column>
        <el-table-column v-if="colOn('ret')" prop="ret" :label="t('backtest.returnCol')" min-width="110">
          <template #default="{ row }">{{ row.result?.total_return_pct }}%</template>
        </el-table-column>
        <!-- 批16：核心三列（波动率/胜率/最大回撤——后端 symbol 级已返回） -->
        <el-table-column v-if="colOn('volatility')" prop="volatility" :label="t('cols.volatility')" min-width="120" class-name="num">
          <template #default="{ row }">{{ row.result?.volatility ?? '—' }}</template>
        </el-table-column>
        <el-table-column v-if="colOn('win_rate')" prop="win_rate" :label="t('cols.winRate')" min-width="101" class-name="num">
          <template #default="{ row }">{{ row.result?.win_rate != null ? row.result.win_rate + '%' : '—' }}</template>
        </el-table-column>
        <el-table-column v-if="colOn('max_drawdown')" prop="max_drawdown" :label="t('cols.maxDrawdown')" min-width="138" class-name="num">
          <template #default="{ row }">{{ row.result?.max_drawdown_pct != null ? row.result.max_drawdown_pct + '%' : '—' }}</template>
        </el-table-column>
        <el-table-column v-if="colOn('sharpe')" prop="sharpe" :label="t('backtest.sharpe')" min-width="90">
          <template #default="{ row }">{{ row.result?.sharpe_ratio }}</template>
        </el-table-column>
        <el-table-column prop="actions" :label="t('common.action')" min-width="150">
          <template #default="{ row }">
            <IconBtn size="small" :icon="View" :title="t('backtest.viewBtn')" @click.stop="goView(row)" />
            <IconBtn size="small" :icon="DataAnalysis" :title="t('backtest.metricsBtn')" @click.stop="metricsRow = row" />
          </template>
        </el-table-column>
      </TableShell>

    <!-- 批16：指标弹窗（低频全量指标——后端已返回） -->
    <el-dialog v-model="metricsVisible" :title="`${metricsRow?.symbol ?? ''} · ${t('backtest.metricsBtn')}`" width="520px">
      <el-descriptions v-if="metricsRow" :column="2" border size="small">
        <el-descriptions-item :label="t('backtest.sortino')">{{ metricsRow.result?.sortino_ratio ?? '—' }}</el-descriptions-item>
        <el-descriptions-item :label="t('backtest.informationRatio')">{{ metricsRow.result?.information_ratio ?? '—' }}</el-descriptions-item>
        <el-descriptions-item :label="t('backtest.alpha')">{{ metricsRow.result?.alpha ?? '—' }}</el-descriptions-item>
        <el-descriptions-item :label="t('backtest.beta')">{{ metricsRow.result?.beta ?? '—' }}</el-descriptions-item>
        <el-descriptions-item :label="t('backtest.benchmarkReturn')">{{ pct(metricsRow.result?.benchmark_return) }}</el-descriptions-item>
        <el-descriptions-item :label="t('backtest.benchmarkVolatility')">{{ metricsRow.result?.benchmark_volatility ?? '—' }}</el-descriptions-item>
        <el-descriptions-item :label="t('backtest.spanDays')">{{ run.span_days ?? '—' }}</el-descriptions-item>
        <el-descriptions-item :label="t('backtest.annualized')">{{ pct(run.annualized_return) }}</el-descriptions-item>
      </el-descriptions>
    </el-dialog>
    </el-card>
  </el-card>
</template>

<script setup>
import StatusTag from '../components/StatusTag.vue'
import TableShell from '../components/TableShell.vue'
import ColumnSettings from '../components/ColumnSettings.vue'
import IconBtn from '../components/IconBtn.vue'
import { CircleCheck, VideoPlay, Files, View, DataAnalysis } from '@element-plus/icons-vue'
import { ref, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { ElMessage, ElMessageBox } from 'element-plus'
import { getBacktestRun, verifyStrategy } from '../api'
import api from '../api'
import { formatExecutionRules } from '../utils/execRules'

const { t } = useI18n()
const fmtExecutionRules = (r) => formatExecutionRules(r, t)
const pct = (v, digits) => (v == null ? '—' : (digits != null ? Number(v).toFixed(digits) : v) + '%')   // 盲审A-P2-4：null 不带 '%' 尾巴
const route = useRoute()
const router = useRouter()
const loading = ref(false)
const run = ref({})
const symbols = ref([])
const metricsRow = ref(null)
const metricsVisible = computed({
  get: () => !!metricsRow.value,
  set: v => { if (!v) metricsRow.value = null },
})
const summary = ref(null)
const summaryLoading = ref(false)
const failureReason = computed(() => {
  if (run.value?.status !== 'failed') return ''
  const top = run.value?.summary?.error || run.value?.error
  if (top) return top
  return (run.value?.symbols || []).filter(s => s.status === 'failed' || s.status === 'error')
    .map(s => {
      const issues = s.result?.issues || []
      return `${s.symbol}: ${s.result?.error || t('backtest.failedTag')}${issues.length ? ' — ' + issues.join('; ') : ''}`
    }).join(' | ')
})

// 批17 17B：列显示配置——代码/操作列恒显不进 defs；夏普=低频指标列默认隐（样本天数无表内列，指标弹窗可见）
const runColDefs = computed(() => [
  { key: 'status', label: t('common.status') },
  { key: 'ret', label: t('backtest.returnCol') },
  { key: 'volatility', label: t('cols.volatility') },
  { key: 'win_rate', label: t('cols.winRate') },
  { key: 'max_drawdown', label: t('cols.maxDrawdown') },
  { key: 'sharpe', label: t('backtest.sharpe') },   // 盲审A-P2-9：夏普=核心指标不默认隐,
])
const runVisible = ref([])
const colOn = k => runVisible.value.includes(k)

const goView = (row) => router.push(`/backtest/${route.params.id}/view/${row.symbol}`)
const loadSummary = async () => {
  summaryLoading.value = true
  try { summary.value = await api.get(`/backtest/${route.params.id}/summary`) } catch (e) { ElMessage.error(t('backtest.loadSummaryFailed')) }
  finally { summaryLoading.value = false }
}

const createLiveFromRun = () => {
  router.push({ path: '/live-task', query: { strategy: run.value.strategy_config_id } })
}
const markVerified = async () => {
  // wd-20 §1.2 验证门（修 19 号 P0 死按钮：原读不存在的 run.days→恒拦）：
  // span_days 后端单点派生；门槛常量 MIN_SPAN_DAYS=90 天 / MIN_TRADES=10 笔（05 §5.7 最低证据样本）
  const MIN_SPAN_DAYS = 90, MIN_TRADES = 10
  const days = run.value?.span_days ?? 0
  const trades = run.value?.total_trades ?? 0
  if (days < MIN_SPAN_DAYS || trades < MIN_TRADES) {
    ElMessage.warning(t('backtest.sampleThreshold', { d: days, s: trades }))
    return
  }
  try {
    await ElMessageBox.confirm(t('backtest.confirmVerify'), t('common.confirm'), { type: 'warning' })
    await verifyStrategy(run.value.strategy_config_id)
    ElMessage.success(t('backtest.markedVerified'))
  } catch (e) { ElMessage.error(t('backtest.markFailed')) }
}
onMounted(async () => {
  loading.value = true
  try {
    const data = await getBacktestRun(route.params.id)
    run.value = data
    symbols.value = data.symbols || []
  } catch (e) { ElMessage.error(t('backtest.loadDetailFailed')) }
  finally { loading.value = false }
})
</script>

<style scoped>
.stat { text-align: center; padding: var(--sp-3) 0; }
.stat .label { color: var(--text-secondary); font-size: var(--fs-label); }
.stat .value { font-size: var(--fs-kpi); font-weight: bold; color: var(--text-primary); margin-top: var(--sp-1); }
</style>
