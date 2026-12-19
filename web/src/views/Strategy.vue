<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center">
        <span>{{ t('strategy.title') }}</span>
        <IconBtn :icon="Plus" :title="t('strategy.create')" @click="!navReadonly && openCreate()" :disabled="navReadonly" />
      </div>
    </template>
    <!-- 批17 17A：TableShell 列宽拖拽+持久化 -->
    <TableShell :data="strategies" storage-key="strategy-main-v2">
      <el-table-column prop="name" :label="t('strategy.name')" min-width="180" show-overflow-tooltip />
      <el-table-column prop="type" :label="t('strategy.type')" width="150" />
      <el-table-column prop="drive_freq" :label="t('strategy.freqCol')" width="100">
        <template #default="{ row }">{{ freqLabel(row.drive_freq) }}</template>
      </el-table-column>
      <el-table-column prop="factors" :label="t('strategy.factorsCol')" min-width="200" show-overflow-tooltip>
        <template #default="{ row }">{{ factorNames(row).join(', ') || '—' }}</template>
      </el-table-column>
      <el-table-column prop="used_by" :label="t('strategy.usedBy')" width="100">
        <template #default="{ row }">
          <el-link v-if="refsCount(row).total" type="primary" :title="refsTooltip(row)" @click="refsRow = row">{{ refsCount(row).total }} ↗</el-link>
          <span v-else>0</span>
        </template>
      </el-table-column>
      <el-table-column prop="last_backtest" :label="t('strategy.lastBtCol')" width="200">
        <template #default="{ row }">
          <span v-if="lastRun(row)" style="cursor:pointer" @click="$router.push(`/backtest/${lastRun(row).id}`)">
            <span :class="(bs(lastRun(row)).ret ?? 0) >= 0 ? 'up' : 'down'">
              {{ pct(bs(lastRun(row)).ret) }}
            </span>
            <span style="color: var(--text-secondary); font-size: var(--fs-foot)"> #{{ lastRun(row).id }}</span>
          </span>
          <span v-else style="color: var(--text-secondary)">—</span>
        </template>
      </el-table-column>
      <el-table-column prop="actions" :label="t('common.action')" width="320" fixed="right">
        <template #default="{ row }">
          <IconBtn size="small" :icon="VideoPlay" :title="t('strategy.runBacktest')" @click="runBacktest(row)" :disabled="navReadonly" />
          <span style="display: inline-flex">
            <IconBtn size="small" :icon="CopyDocument" :title="t('common.copy')" @click="onCopy(row)" :disabled="navReadonly" />
          </span>
          <span style="display: inline-flex">
            <IconBtn size="small" :icon="Edit" :title="t('common.edit')" @click="openEdit(row)" :disabled="navReadonly" />
          </span>
          <span v-if="deleteDisabledReason(row)" style="display: inline-flex" :title="deleteDisabledReason(row)">
            <IconBtn size="small" :icon="Delete" type="danger" :aria-label="deleteDisabledReason(row)" :disabled="true" />
          </span>
          <span v-else style="display: inline-flex">
            <IconBtn size="small" :icon="Delete" type="danger" :title="t('common.delete')" @click="onDelete(row)" :disabled="navReadonly" />
          </span>
        </template>
      </el-table-column>
    </TableShell>

    <!-- 被引用实盘任务弹窗 -->
    <el-dialog v-model="refsVisible" :title="t('strategy.refsTitle', { name: refsRow?.name || '' })" width="560px">
      <TableShell v-if="refsRow" :data="refsList" size="small" storage-key="strategy-refs">
        <el-table-column prop="kind" :label="t('common.type')" width="110" />
        <el-table-column prop="name" :label="t('common.name')" />
        <el-table-column prop="symbol" :label="t('common.symbol')" />
        <el-table-column prop="status" :label="t('common.status')" width="110">
          <template #default="{ row }"><StatusTag :value="row.status" /></template>
        </el-table-column>
      </TableShell>
      <div v-if="refsRow && !refsList.length" style="color: var(--text-secondary); text-align: center; padding: var(--sp-5)">—</div>
    </el-dialog>

    <!-- 编辑弹窗 -->
    <el-dialog v-model="editVisible" :title="editForm.isNew ? t('strategy.createTitle') : t('strategy.editTitle')" width="720px" :close-on-click-modal="false">
      <!-- P2-2（05 §5.6 要点 4）：快照隔离横幅——改在跑策略不影响存量任务（快照固化） -->
      <el-alert v-if="runningTasksFor(editForm.id).length" type="warning" :closable="false" style="margin-bottom: var(--sp-3)">
        {{ t('strategy.snapshotIsolation', { n: runningTasksFor(editForm.id).length }) }}
      </el-alert>
      <el-form :model="editForm" label-width="100px" v-loading="saving">
        <el-form-item label="ID">
          <el-input v-model="editForm.id" :placeholder="t('strategy.idHint')" :disabled="!editForm.isNew" />
        </el-form-item>
        <el-form-item :label="t('common.name')">
          <el-input v-model="editForm.name" />
        </el-form-item>
        <el-form-item :label="t('strategy.enable')">
          <el-switch v-model="editForm.enabled" />
        </el-form-item>
        <div style="color: var(--text-secondary); font-size: var(--fs-foot); margin: -var(--sp-25) 0 var(--sp-25) 100px">
          {{ t('strategy.hintNoSymbol') }}
        </div>

        <!-- 模式切换 -->
                <!-- P2-2(wd-05 §5.6/arch-16 §6):多频率 needs 声明段 -->
        <el-form-item :label="t('strategy.needsDecl')">
          <el-checkbox v-model="editForm.needs_daily" :label="t('strategy.needsDaily')" />
          <el-checkbox v-model="editForm.needs_minute" :label="t('strategy.needsMinute')" style="margin-left: var(--sp-3)" />
        </el-form-item>
        <el-form-item :label="t('strategy.driveFreq')">
          <el-select v-model="editForm.drive_freq" style="width: 160px">
            <el-option label="bar_minute（分钟）" value="bar_minute" />
            <el-option label="bar_daily（日线）" value="bar_daily" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('strategy.freqs')">
          <el-select v-model="editForm.freqs" multiple style="width: 260px">
            <el-option v-for="f in ['bar_1min','bar_5min','bar_15min','bar_1h','bar_4h']" :key="f" :label="f" :value="f" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('strategy.subTick')">
          <el-switch v-model="editForm.subscribes_tick" />
        </el-form-item>
<el-divider content-position="left">{{ t('strategy.mode') }}</el-divider>
        <el-form-item :label="t('strategy.mode')">
          <el-radio-group v-model="editForm.mode">
            <el-radio-button value="dsl">{{ t('strategy.dslMode') }}</el-radio-button>
            <el-radio-button value="python">{{ t('strategy.pythonMode') }}</el-radio-button>
          </el-radio-group>
        </el-form-item>

        <!-- DSL 模式 -->
        <template v-if="editForm.mode === 'dsl'">
          <el-divider content-position="left">{{ t('strategy.factorConfig') }}</el-divider>
          <div v-for="(f, i) in editForm.factors" :key="i" style="margin-bottom: var(--sp-3)">
            <div style="display: flex; gap: 8px; align-items: center">
              <el-select v-model="f.name" :placeholder="t('strategy.phFactor')" style="width: 180px" @change="onFactorChange(f)">
                <el-option v-for="fac in availableFactors" :key="fac.identifier" :label="`${pickLocalized(fac.name, locale, fac.identifier)} (${fac.domain})`" :value="fac.identifier" />
              </el-select>
              <el-input-number v-model="f.weight" :min="0" :max="2" :step="0.1" :precision="2" style="width: 120px" />
              <el-button type="danger" @click="removeFactor(i)">{{ t('strategy.removeFactor') }}</el-button>
            </div>
            <!-- 链条打磨#9：因子参数子表单（按因子 schema 动态展开——此前 params 锁死默认值改不了） -->
            <div v-if="factorSchema(f.name).length" style="display: flex; gap: 12px; margin: var(--sp-15) 0 0 188px; flex-wrap: wrap">
              <div v-for="p in factorSchema(f.name)" :key="p.k" style="display: flex; align-items: center; gap: 4px">
                <span style="font-size: var(--fs-foot); color: var(--el-text-color-secondary)">{{ p.k }}:</span>
                <el-input-number v-model="f.params[p.k]" :step="1" size="small" style="width: 110px" />
              </div>
            </div>
          </div>
          <el-button type="primary" @click="addFactor">{{ t('strategy.addFactor') }}</el-button>

          <el-divider content-position="left">{{ t('strategy.signalAgg') }}</el-divider>
          <el-form-item :label="t('strategy.thresholdBuy')">
            <el-input-number v-model="editForm.aggregator.threshold_buy" :step="0.1" :precision="2" />
          </el-form-item>
          <el-form-item :label="t('strategy.thresholdSell')">
            <el-input-number v-model="editForm.aggregator.threshold_sell" :step="0.1" :precision="2" />
          </el-form-item>

        </template>

        <!-- Python 模式 -->
        <template v-if="editForm.mode === 'python'">
          <el-divider content-position="left">{{ t('strategy.pythonCode') }}</el-divider>
          <el-form-item>
            <div style="width: 100%">
              <div style="margin-bottom: var(--sp-2); font-size: var(--fs-foot); color: var(--el-text-color-secondary)">
                {{ t('strategy.pythonHint') }}
              </div>
              <PythonEditor v-model="editForm.pythonCode" :height="350" />
              <div style="margin-top: var(--sp-2); display: flex; gap: 8px; align-items: center">
                <el-button type="primary" @click="validateCode" :loading="validating">{{ t('strategy.codeValidate') }}</el-button>
                <span v-if="codeValid === true" style="color: var(--el-color-success); display: inline-flex; align-items: center; gap: 4px"><el-icon :size="14"><CircleCheckFilled /></el-icon>{{ t('strategy.codeValid') }}</span>
                <span v-else-if="codeValid === false" style="color: var(--el-color-danger); display: inline-flex; align-items: center; gap: 4px"><el-icon :size="14"><CircleCloseFilled /></el-icon>{{ codeError }}</span>
              </div>
            </div>
          </el-form-item>
        </template>

        <!-- 参数定义 -->
        <el-divider content-position="left">{{ t('strategy.paramDef') }}</el-divider>
        <div v-for="(pd, i) in editForm.parameterDefs" :key="i" style="margin-bottom: var(--sp-3); padding: var(--sp-2); border: 1px solid var(--border-weak); border-radius: 4px">
          <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center">
            <el-input v-model="pd.name" :placeholder="t('strategy.phParamName')" style="width: 140px" />
            <el-select v-model="pd.type" :placeholder="t('common.type')" style="width: 100px">
              <el-option :label="t('strategy.optNumber')" value="number" />
              <el-option :label="t('strategy.optBoolean')" value="boolean" />
              <el-option :label="t('strategy.optString')" value="string" />
              <el-option :label="t('strategy.optSelect')" value="select" />
            </el-select>
            <el-input v-model="pd.label" :placeholder="t('strategy.phLabel')" style="width: 120px" />
            <el-input-number v-if="pd.type === 'number'" v-model="pd.default"
                             :min="pd.min ?? undefined" :max="pd.max ?? undefined" :controls="false" style="width: 100px" />   <!-- 批36a-4：number 默认值数值控件（原文本框类型不受控） -->
            <el-input v-else-if="pd.type !== 'boolean'" v-model="pd.default" :placeholder="t('strategy.phDefault')" style="width: 100px" />
            <el-switch v-model="pd.default" v-else />
            <template v-if="pd.type === 'number'">
              <el-input-number v-model="pd.min" :placeholder="t('strategy.phMin')" style="width: 110px" :controls="false" />
              <el-input-number v-model="pd.max" :placeholder="t('strategy.phMax')" style="width: 110px" :controls="false" />
              <el-input-number v-model="pd.step" :placeholder="t('strategy.phStep')" style="width: 100px" :controls="false" />
            </template>
            <el-button type="danger" @click="editForm.parameterDefs.splice(i, 1)">{{ t('common.delete') }}</el-button>
          </div>
          <el-input v-model="pd.description" :placeholder="t('strategy.phDesc')" style="margin-top: var(--sp-15)" />
        </div>
        <el-button type="primary" @click="addParamDef">{{ t('strategy.addParam') }}</el-button>

        <el-divider content-position="left">{{ t('strategy.execRule') }}</el-divider>
        <el-form-item :label="t('strategy.volumeType')">
          <el-select v-model="editForm.volumeType" style="width: 100%">
            <el-option :label="t('strategy.optShares')" value="SHARES" />
            <el-option :label="t('strategy.optPercent')" value="PERCENT" />
            <el-option :label="t('strategy.optAllIn')" value="ALL_IN" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('strategy.priceType')">
          <el-select v-model="editForm.priceType" style="width: 100%">
            <el-option :label="t('strategy.optLimit')" value="LIMIT" />
            <el-option :label="t('strategy.optMarket')" value="MARKET" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('strategy.validity')">
          <el-select v-model="editForm.orderValidity" style="width: 100%">
            <el-option :label="t('strategy.optDay')" value="DAY" />
            <el-option :label="t('strategy.optGtc')" value="GTC" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <div v-if="!editForm.isNew" style="display: flex; justify-content: space-between; width: 100%">
          <el-button size="small" type="danger" plain @click="onDelete(editRow)">{{ t('common.delete') }}</el-button>
          <div>
            <el-button @click="editVisible = false">{{ t('common.cancel') }}</el-button>
            <el-button type="primary" @click="saveEdit" :loading="saving">{{ t('common.save') }}</el-button>
            <el-button type="success" @click="saveAndBacktest" :loading="saving">{{ t('strategy.saveAndBacktest') }}</el-button>
          </div>
        </div>
        <template v-else>
          <el-button type="primary" @click="editVisible = false">{{ t('common.cancel') }}</el-button>
          <el-button type="primary" @click="saveEdit" :loading="saving">{{ t('common.save') }}</el-button>
          <el-button type="success" @click="saveAndBacktest" :loading="saving">{{ t('strategy.saveAndBacktest') }}</el-button>
        </template>
      </template>
    </el-dialog>
  </el-card>
</template>

<script setup>
import { ref, computed, onMounted, inject } from 'vue'
import { useI18n } from 'vue-i18n'
import { pickLocalized } from '../utils/localized'
import { useRouter } from 'vue-router'
const router = useRouter()
import { ElMessage, ElMessageBox } from 'element-plus'
import { bs, pct } from '../utils/backtestSummary'
import { getStrategies, updateStrategy, createStrategy, getFactorList, validatePythonCode } from '../api'
import { CAPITAL_INPUT } from '../utils/inputRanges'
import api from '../api'
import PythonEditor from '../components/PythonEditor.vue'
import CodeEditor from '../components/CodeEditor.vue'
import TableShell from '../components/TableShell.vue'
import StatusTag from '../components/StatusTag.vue'
import IconBtn from '../components/IconBtn.vue'
import { Plus, VideoPlay, CopyDocument, Edit, Delete, CircleCheckFilled, CircleCloseFilled } from '@element-plus/icons-vue'

const { t, locale } = useI18n()
const navReadonly = inject('navReadonly', ref(false))
const strategies = ref([])
const availableFactors = ref([])
const refsRow = ref(null)
const refsVisible = computed({ get: () => !!refsRow.value, set: v => { if (!v) refsRow.value = null } })
const refsBreakdown = (row) => {
  const id = row?.id
  const bts = (backtestRuns.value || []).filter(b => b.strategy_config_id === id)
  const papers = (paperTasks.value || []).filter(x => x.strategy_id === id)
  const lives = (liveTasksAll.value || []).filter(x => x.strategy_id === id)
  return { backtest: bts.length, paper: papers.length, live: lives.length, total: bts.length + papers.length + lives.length }
}
const refsCount = (row) => row?.refs || refsBreakdown(row)
const parseStrategyFactors = (raw) => {
  try { return typeof raw === 'string' ? JSON.parse(raw || '[]') : (raw || []) } catch { return [] }
}
const factorDisplayName = (ident) => {
  const fac = availableFactors.value.find(x => x.identifier === ident)
  return fac ? pickLocalized(fac.name, locale.value, fac.identifier) : ident
}
const factorNames = (row) => parseStrategyFactors(row?.factors)
  .map(f => factorDisplayName(f?.name || f?.identifier)).filter(Boolean)
const freqLabel = (v) => v === 'bar_daily' ? t('strategy.freqDaily')
  : v === 'bar_minute' ? t('strategy.freqMinute') : (v || '—')
const deleteDisabledReason = (row) => {
  const c = refsCount(row)
  if (!c.total) return ''
  return t('strategy.deleteBlocked', { bt: c.backtest, paper: c.paper, live: c.live })
}
const refsTooltip = (row) => {
  const c = refsCount(row)
  return `${t('strategy.refTypeBacktest')} ${c.backtest} / ${t('strategy.refTypePaper')} ${c.paper} / ${t('strategy.refTypeLive')} ${c.live}`
}
const refsList = computed(() => {
  if (!refsRow.value) return []
  const id = refsRow.value.id
  return [
    ...(backtestRuns.value || []).filter(b => b.strategy_config_id === id)
      .map(b => ({ kind: t('strategy.refTypeBacktest'), name: '#' + b.id, symbol: (b.symbols || []).join(', '), status: b.status })),
    ...(paperTasks.value || []).filter(x => x.strategy_id === id)
      .map(x => ({ kind: t('strategy.refTypePaper'), name: x.name, symbol: x.symbol, status: x.status })),
    ...(liveTasksAll.value || []).filter(x => x.strategy_id === id)
      .map(x => ({ kind: t('strategy.refTypeLive'), name: x.name, symbol: x.symbol, status: x.status })),
  ]
})
const editVisible = ref(false)
const editRow = ref(null)   // 批16：编辑弹窗 footer 删除条件渲染用
const saving = ref(false)
const validating = ref(false)
const codeValid = ref(null)  // null=未校验, true=通过, false=失败
const codeError = ref('')

const DEFAULT_PYTHON_TEMPLATE = `def on_bar(ctx):
    """策略逻辑入口。每根 K 线回调一次。

    ctx 可用方法：
      ctx.get_bar(field)      — 取当前 bar 字段值（close/open/high/low/volume）
      ctx.get_history(n)       — 取最近 n 根 bar 的 close 列表
      ctx.get_full_history(n)  — 取最近 n 根 bar 的完整 dict 列表
      ctx.get_param(key)       — 取策略参数
      ctx.buy(volume)          — 买入信号
      ctx.sell(volume)         — 卖出信号
      ctx.hold()               — 持仓不动
      ctx.set_state(k, v)      — 保存运行时状态
      ctx.get_state(k, d)      — 读取运行时状态
    """
    close = ctx.get_bar("close")
    hist = ctx.get_history(20)
    if len(hist) >= 20:
        sma = sum(hist) / len(hist)
        if close > sma * 1.02:
            return ctx.buy(100)
        elif close < sma * 0.98:
            return ctx.sell(100)
    return ctx.hold()
`

const editForm = ref({
  id: '', name: '', enabled: true,
  mode: 'dsl',
  factors: [], aggregator: { threshold_buy: 0.3, threshold_sell: -0.3 }, needs_daily: true, needs_minute: false,
  drive_freq: 'bar_minute',
  freqs: [], subscribes_tick: false,
  pythonCode: DEFAULT_PYTHON_TEMPLATE,
  volumeType: 'SHARES', priceType: 'LIMIT', orderValidity: 'DAY',
  parameterDefs: [],
})
const addParamDef = () => {
  editForm.value.parameterDefs.push({
    name: '', type: 'number', label: '', default: 0,
    min: undefined, max: undefined, step: undefined, description: '',
  })
}

const load = async () => { strategies.value = await getStrategies() }

// P2-1：最近回测映射 + 证据链跳转 + 一键回测 + 复制/删除
const backtestRuns = ref([])
const liveTasksAll = ref([])
const paperTasks = ref([])
const loadExtra = async () => {
  // 批9：三源各自独立容错→并发不短路（保部分失败可见语义）
  await Promise.all([
    (async () => { try { backtestRuns.value = await api.get('/backtest') } catch { backtestRuns.value = [] } })(),
    (async () => { try { liveTasksAll.value = await api.get('/live-task') } catch { liveTasksAll.value = [] } })(),
    (async () => { try { paperTasks.value = await api.get('/paper-trade') } catch { paperTasks.value = [] } })(),
  ])
}
const lastRun = (row) => {
  const runs = backtestRuns.value.filter(b => b.strategy_config_id === row.id && b.status === 'done')
  return runs[0] || null
}
const runningTasksFor = (sid) => liveTasksAll.value.filter(x => x.strategy_id === sid && x.status === 'running')
const runBacktest = (row) => { router.push({ path: '/backtest', query: { strategy: row.id } }) }
const onCopy = async (row) => {
  try {
    const copy = { ...row, id: row.id + '_copy', name: row.name + t('backtest.copySuffix') }
    delete copy.backtest_verified
    await createStrategy(copy); ElMessage.success(t('common.success')); load()
  } catch { ElMessage.error(t('common.failed')) }
}
const onDelete = async (row) => {
  const c = refsCount(row)
  if (c.total) {
    ElMessage.warning(t('strategy.deleteBlocked', { bt: c.backtest, paper: c.paper, live: c.live }))
    return
  }
  try {
    await ElMessageBox.confirm(t('strategy.confirmDeleteName', { name: row.name }), t('common.confirm'), { type: 'warning' })
    await api.delete(`/strategy/${row.id}`); ElMessage.success(t('common.success')); editVisible.value = false; load()   // 盲审A-P2-1：删完关编辑弹窗（防对已删对象再保存）
  } catch (e) { if (e?.response) ElMessage.error(t('common.failed')) }
}
const saveAndBacktest = async () => {
  await saveEdit()
  if (editForm.value.id) router.push({ path: '/backtest', query: { strategy: editForm.value.id } })
}
const loadFactors = async () => { const r = await getFactorList(); availableFactors.value = r.items || [] }
const openCreate = () => {
  editRow.value = null
  editForm.value = {
    id: '', name: '', type: 'astock_analysis', adapter: 'xtp', enabled: true,
    mode: 'dsl',
    factors: [], aggregator: { threshold_buy: 0.3, threshold_sell: -0.3 }, needs_daily: true, needs_minute: false,
  drive_freq: 'bar_minute',
  freqs: [], subscribes_tick: false,
    pythonCode: DEFAULT_PYTHON_TEMPLATE,
    volumeType: 'SHARES', priceType: 'LIMIT', orderValidity: 'DAY',
    parameterDefs: [],
    isNew: true,
  }
  codeValid.value = null
  codeError.value = ''
  editVisible.value = true
}

const openEdit = (row) => {
  editRow.value = row
  editForm.value = {
    id: row.id,
    name: row.name,
    type: row.type || 'astock_analysis',
    adapter: row.adapter || 'xtp',
    enabled: row.enabled,
    mode: row.params?.mode || 'dsl',
    factors: parseStrategyFactors(row.factors).map(f => ({ name: f.name, weight: f.weight, params: f.params || {} })),
    aggregator: { ...row.aggregator } || { threshold_buy: 0.3, threshold_sell: -0.3 },
    pythonCode: row.params?.python_code || DEFAULT_PYTHON_TEMPLATE,
    volumeType: row.params?.volume_type || 'SHARES',
    priceType: row.params?.price_type || 'LIMIT',
    orderValidity: row.params?.order_validity || 'DAY',
    parameterDefs: row.params?.parameter_defs || [],
    needs_daily: row.params?.needs_daily ?? true,
    needs_minute: row.params?.needs_minute ?? false,
    drive_freq: row.drive_freq || 'bar_minute',
    freqs: row.freqs || [], subscribes_tick: !!row.subscribes_tick,
    isNew: false,
  }
  codeValid.value = null
  codeError.value = ''
  editVisible.value = true
}

const addFactor = () => { editForm.value.factors.push({ name: '', weight: 0.5, params: {} }) }
const onFactorChange = (f) => {
  const fac = availableFactors.value.find(x => x.identifier === f.name)
  if (fac) f.params = { ...fac.params }
}
// #9：因子参数 schema（数值型 params 展开为可编辑项）
const factorSchema = (name) => {
  const fac = availableFactors.value.find(x => x.identifier === name)
  if (!fac || !fac.params) return []
  return Object.entries(fac.params)
    .filter(([, v]) => typeof v === 'number')
    .map(([k, v]) => ({ k, default: v }))
}

const validateCode = async () => {
  validating.value = true
  codeValid.value = null
  codeError.value = ''
  try {
    const res = await validatePythonCode(editForm.value.pythonCode)
    if (res.valid) {
      codeValid.value = true
      ElMessage.success(t('strategy.codeValid'))
    } else {
      codeValid.value = false
      codeError.value = res.error || t('strategy.validateFailed')
      ElMessage.error(t('strategy.codeInvalid') + ': ' + (res.error || ''))
    }
  } catch (e) {
    codeValid.value = false
    codeError.value = e?.message || t('strategy.validateReqFailed')
    ElMessage.error(t('strategy.validateReqFailed'))
  }
  finally { validating.value = false }
}

const saveEdit = async () => {
  if (!editForm.value.id || !editForm.value.name) { ElMessage.warning(t('strategy.idNameRequired')); return }
  // 批36a-4（用户裁定=必填一步到位）：number 型 defs min/max 必填+min<max——前端先拦（后端 400 兜底）
  for (const pd of editForm.value.parameterDefs) {
    if (pd.name && pd.type === 'number' && (pd.min == null || pd.max == null)) {
      ElMessage.warning(t('strategy.defsRangeRequired', { n: pd.name })); return
    }
    if (pd.name && pd.type === 'number' && Number(pd.min) >= Number(pd.max)) {
      ElMessage.warning(t('strategy.defsRangeOrder', { n: pd.name })); return
    }
  }
  saving.value = true
  try {
    const params = {
      mode: editForm.value.mode,
      volume_type: editForm.value.volumeType,
      price_type: editForm.value.priceType,
      order_validity: editForm.value.orderValidity,
      parameter_defs: editForm.value.parameterDefs.filter(pd => pd.name),
      needs_daily: editForm.value.needs_daily,      // wd-16 数据需求声明（后端前瞻消费）
      needs_minute: editForm.value.needs_minute,
    }
    if (editForm.value.mode === 'python') {
      params.python_code = editForm.value.pythonCode
    }
    const payload = {
      id: editForm.value.id,
      name: editForm.value.name,
      type: editForm.value.type || 'astock_analysis',
      adapter: editForm.value.adapter || 'xtp',
      symbol: '',
      enabled: editForm.value.enabled,
      factors: editForm.value.mode === 'dsl' ? editForm.value.factors.filter(f => f.name) : [],
      aggregator: editForm.value.aggregator,
      params,
      drive_freq: editForm.value.drive_freq || 'bar_minute',
      freqs: editForm.value.freqs || [], subscribes_tick: !!editForm.value.subscribes_tick,
    }
    if (editForm.value.isNew) {
      await createStrategy({ ...payload, risk: {} })
    } else {
      await updateStrategy(editForm.value.id, payload)
    }
    ElMessage.success(t('common.saveSuccess'))
    editVisible.value = false
    await load()
  } catch (e) { ElMessage.error(t('common.saveFailed')) }
  finally { saving.value = false }
}

const removeFactor = (i) => { editForm.value.factors = editForm.value.factors.filter((_, idx) => idx !== i) }
onMounted(async () => {
  loadExtra()
  await Promise.all([load(), loadFactors()]) })   // 批9：互不依赖→并发
</script>