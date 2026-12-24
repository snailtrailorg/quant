<template>
  <el-card>
    <template #header>
      <div v-if="!workspaceOpen" style="display: flex; justify-content: space-between; align-items: center">
        <span>{{ t('strategy.title') }}</span>
        <IconBtn :icon="Plus" :title="t('strategy.create')" @click="!navReadonly && openCreate()" :disabled="navReadonly" />
      </div>
      <div v-else style="display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap">
        <span>{{ t('strategy.editorTitle') }}</span>
        <div style="display: flex; align-items: center; gap: 8px">
          <IconBtn :icon="Finished" :title="t('strategy.codeValidate')" @click="validateCode" :loading="validating" :disabled="editForm.type !== 'python'" />
          <IconBtn :icon="Download" :title="t('common.save')" @click="saveEdit" :loading="saving" :disabled="navReadonly" />
          <IconBtn :icon="VideoPlay" :title="t('strategy.saveAndBacktest')" @click="saveAndBacktest" :loading="saving" :disabled="navReadonly" />
          <IconBtn :icon="Back" :title="t('strategy.backToList')" @click="backToList" />
        </div>
      </div>
    </template>

    <!-- 列表视图 -->
    <template v-if="!workspaceOpen">
      <TableShell :data="strategies" storage-key="strategy-main-v3">
        <el-table-column prop="name" :label="t('strategy.name')" min-width="240" show-overflow-tooltip>
          <template #default="{ row }">
            <span>{{ row.name }}</span>
            <el-tag v-if="row.read_only" size="small" type="info" style="margin-left: var(--sp-1)">{{ t('strategy.presetTag') }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="id" :label="t('strategy.idCol')" min-width="220" show-overflow-tooltip />
        <el-table-column prop="description" :label="t('common.description')" min-width="220" show-overflow-tooltip />
        <el-table-column prop="type" :label="t('strategy.type')" width="140">
          <template #default="{ row }">{{ typeLabel(row.type) }}</template>
        </el-table-column>
        <el-table-column prop="factors" :label="t('strategy.factorsCol')" min-width="280" show-overflow-tooltip>
          <template #default="{ row }">{{ factorSlotSummary(row) }}</template>
        </el-table-column>
        <el-table-column prop="drive_freq" :label="t('strategy.freqCol')" width="100">
          <template #default="{ row }">{{ freqLabel(row.drive_freq) }}</template>
        </el-table-column>
        <el-table-column prop="used_by" :label="t('strategy.usedBy')" width="100">
          <template #default="{ row }">
            <el-link v-if="refsCount(row).total" type="primary" :title="refsTooltip(row)" @click="refsRow = row">{{ refsCount(row).total }} ↗</el-link>
            <span v-else>0</span>
          </template>
        </el-table-column>
        <el-table-column prop="last_backtest" :label="t('strategy.lastBtCol')" width="160">
          <template #default="{ row }">
            <span v-if="row.last_backtest_run_id != null" style="cursor:pointer" @click="$router.push(`/backtest/${row.last_backtest_run_id}`)">
              <span :class="(row.last_backtest_return_pct ?? 0) >= 0 ? 'up' : 'down'">
                {{ pct(row.last_backtest_return_pct) }}
              </span>
              <span style="color: var(--text-secondary); font-size: var(--fs-foot)"> #{{ row.last_backtest_run_id }}</span>
            </span>
            <span v-else></span>
          </template>
        </el-table-column>
        <el-table-column prop="actions" :label="t('common.action')" width="160" fixed="right">
          <template #default="{ row }">
            <IconBtn size="small" :icon="Edit" :title="t('common.edit')" @click="openEdit(row)" :disabled="navReadonly" />
            <IconBtn size="small" :icon="CopyDocument" :title="t('strategy.copyAsNew')" @click="onCopy(row)" :disabled="navReadonly" />
            <IconBtn size="small" :icon="VideoPlay" :title="t('strategy.runBacktest')" @click="runBacktest(row)" :disabled="navReadonly" />
            <template v-if="!row.read_only">
              <el-tooltip v-if="deleteDisabledReason(row)" :content="deleteDisabledReason(row)" placement="top">
                <IconBtn size="small" :icon="Delete" type="danger" :aria-label="deleteDisabledReason(row)" :disabled="true" />
              </el-tooltip>
              <IconBtn v-else size="small" :icon="Delete" type="danger" :title="t('common.delete')" @click="onDelete(row)" :disabled="navReadonly" />
            </template>
          </template>
        </el-table-column>
      </TableShell>
    </template>

    <!-- 策略编辑器工作区 -->
    <div v-else class="strategy-workspace" @wheel.capture="onWorkspaceWheel">
      <!-- 左栏：基础配置 + 运行频率 -->
      <div class="ws-panel">
        <el-alert v-if="presetEditing" type="info" :closable="false" style="margin-bottom: var(--sp-3)">
          {{ t('strategy.presetEditHint') }}
        </el-alert>
        <el-alert v-if="runningTasksFor(editForm.id).length" type="warning" :closable="false" style="margin-bottom: var(--sp-3)">
          {{ t('strategy.snapshotIsolation', { n: runningTasksFor(editForm.id).length }) }}
        </el-alert>
        <div class="ws-section-title">{{ t('strategy.baseConfig') }}</div>
        <el-form :model="editForm" label-position="top">
          <el-form-item :label="t('strategy.strategyType')">
            <el-radio-group v-model="editForm.type">
              <el-radio value="combo">{{ t('strategy.dslMode') }}</el-radio>
              <el-radio value="python">{{ t('strategy.pythonMode') }}</el-radio>
            </el-radio-group>
          </el-form-item>
          <el-form-item :label="t('strategy.idCol')">
            <el-input v-model="editForm.id" :placeholder="t('strategy.idHint')" :disabled="!editForm.isNew && !presetEditing" />
          </el-form-item>
          <el-form-item :label="t('common.name')">
            <el-input v-model="editForm.name" />
          </el-form-item>
          <el-form-item :label="t('common.description')">
            <el-input v-model="editForm.description" />
          </el-form-item>
        </el-form>

        <div class="ws-section-title" style="margin-top: var(--sp-4)">{{ t('strategy.runFreq') }}</div>
        <div class="ws-hint">{{ t('strategy.runFreqHint') }}</div>
        <el-form :model="editForm" label-position="top">
          <el-form-item :label="t('strategy.driveFreq')">
            <el-select v-model="editForm.drive_freq" style="width: 100%">
              <el-option :label="t('strategy.freqMinute') + '（bar_minute）'" value="bar_minute" />
              <el-option :label="t('strategy.freqDaily') + '（bar_daily）'" value="bar_daily" />
            </el-select>
          </el-form-item>
          <el-form-item :label="t('strategy.freqs')">
            <el-checkbox-group v-model="editForm.freqs" class="freq-checks">
              <el-checkbox v-for="f in FREQ_OPTIONS" :key="f" :value="f" class="freq-opt">{{ f }}</el-checkbox>
            </el-checkbox-group>
          </el-form-item>
          <el-form-item v-if="editForm.type === 'python'" :label="t('strategy.subTick')">
            <el-switch v-model="editForm.subscribes_tick" />
          </el-form-item>
        </el-form>

        <div class="ws-section-title" style="margin-top: var(--sp-4)">{{ t('execRules.execTiming') }}</div>
        <div class="ws-hint">{{ t('execRules.timingHint') }}</div>
        <el-form :model="editForm" label-position="top">
          <el-form-item :label="t('execRules.execTiming')">
            <el-select v-model="editForm.exec_timing" style="width: 100%">
              <el-option :label="t('execRules.timingAuto')" value="" />
              <el-option :label="t('execRules.timingImmediate')" value="immediate" />
              <el-option :label="t('execRules.timingNextOpen')" value="next_open" />
              <el-option :label="t('execRules.timingNextVwap')" value="next_vwap" />
            </el-select>
          </el-form-item>
          <el-form-item v-if="editForm.exec_timing === 'next_vwap'" :label="t('execRules.minutesUnit')">
            <el-input-number v-model="editForm.exec_vwap_min" :min="1" :max="60" :step="1" />
          </el-form-item>
        </el-form>
      </div>

      <!-- 右栏：当前逻辑写法对应配置 -->
      <div class="ws-panel">
        <!-- 因子组合 -->
        <template v-if="editForm.type === 'combo'">
          <div class="ws-section-title">
            <span>{{ t('strategy.factorConfig') }}</span>
            <IconBtn :icon="Plus" :title="t('strategy.addFactor')" @click="addFactor" />
          </div>
          <div v-if="!editForm.factors.length" class="ws-empty">{{ t('strategy.factorModeHint') }}</div>
          <div v-for="(f, i) in editForm.factors" :key="i" class="factor-row">
            <div style="display: flex; gap: var(--sp-2); align-items: center; flex-wrap: wrap">
              <el-select v-model="f.name" :placeholder="t('strategy.phFactor')" style="width: 220px" @change="onFactorChange(f)">
                <el-option v-for="fac in availableFactors" :key="fac.identifier"
                           :label="pickLocalized(fac.name, locale, fac.identifier)" :value="fac.identifier" />
              </el-select>
              <el-select v-model="f.source" :placeholder="t('strategy.phSource')" style="width: 170px"
                         :disabled="sourceOptionsFor(f.name).length === 1">
                <el-option v-for="s in sourceOptionsFor(f.name)" :key="s" :label="s" :value="s" />
              </el-select>
              <el-input-number v-model="f.weight" :min="0" :max="2" :step="0.1" :precision="2" style="width: 120px" />
              <div class="ws-inline-field">
                <span class="ws-field-label">{{ t('strategy.maxAgeMs') }}</span>
                <el-input-number v-model="f.max_age_ms" :min="1" :step="1000" :precision="0"
                                 :controls="false" :placeholder="t('strategy.maxAgeDefault')" style="width: 130px" />
              </div>
              <IconBtn size="small" :icon="Delete" type="danger" :title="t('strategy.removeFactor')" @click="removeFactor(i)" />
            </div>
            <div v-if="factorSchema(f.name).length" class="factor-params">
              <div v-for="p in factorSchema(f.name)" :key="p.k" style="display: flex; align-items: center; gap: var(--sp-1)">
                <span class="ws-field-label">{{ p.k }}:</span>
                <el-input-number v-model="f.params[p.k]" :step="1" size="small" style="width: 110px" />
              </div>
            </div>
          </div>
          <div class="ws-section-title" style="margin-top: var(--sp-4)">{{ t('strategy.triggerOn') }}</div>
          <div class="ws-inline-field">
            <span class="ws-field-label">{{ t('strategy.triggerOn') }}</span>
            <el-select v-model="editForm.trigger_on" clearable :placeholder="t('strategy.triggerOnPlaceholder')" style="width: 240px">
              <el-option v-for="s in triggerSourceOptions" :key="s"
                         :label="s === 'any' ? t('strategy.triggerAny') : s" :value="s" />
            </el-select>
          </div>
          <div class="ws-hint">{{ t('strategy.triggerOnHint') }}</div>
          <div class="ws-section-title" style="margin-top: var(--sp-4)">{{ t('strategy.signalAgg') }}</div>
          <div style="display: flex; gap: var(--sp-6); align-items: center; flex-wrap: wrap">
            <div class="ws-inline-field">
              <span>{{ t('strategy.thresholdBuy') }}</span>
              <el-input-number v-model="editForm.aggregator.threshold_buy" :step="0.1" :precision="2" style="width: 140px" />
            </div>
            <div class="ws-inline-field">
              <span>{{ t('strategy.thresholdSell') }}</span>
              <el-input-number v-model="editForm.aggregator.threshold_sell" :step="0.1" :precision="2" style="width: 140px" />
            </div>
          </div>
        </template>

        <!-- Python 代码 -->
        <template v-else>
          <div class="ws-section-title">{{ t('strategy.pythonCode') }}</div>
          <div class="ws-hint">{{ t('strategy.pythonHint') }}</div>
          <div v-if="editForm.subscribes_tick" class="ws-hint">{{ t('strategy.tickHint') }}</div>
          <PythonEditor v-model="editForm.pythonCode" :height="260" />
          <div v-if="codeValid === true || codeValid === false" style="margin-top: var(--sp-2)">
            <span v-if="codeValid === true" style="color: var(--el-color-success); display: inline-flex; align-items: center; gap: var(--sp-1)">
              <el-icon :size="14"><CircleCheckFilled /></el-icon>{{ t('strategy.codeValid') }}
            </span>
            <span v-else style="color: var(--el-color-danger); display: inline-flex; align-items: center; gap: var(--sp-1)">
              <el-icon :size="14"><CircleCloseFilled /></el-icon>{{ codeError }}
            </span>
          </div>

          <div class="ws-section-title" style="margin-top: var(--sp-4)">
            <span>{{ t('strategy.needsTitle') }}</span>
            <IconBtn :icon="Plus" :title="t('strategy.needsAdd')" @click="addNeedRow" />
          </div>
          <div class="ws-hint">{{ t('strategy.needsHint') }}</div>
          <div v-for="(nr, i) in editForm.needsRows" :key="i" class="need-row">
            <el-select v-model="nr.kind" :placeholder="t('strategy.needsKind')" style="width: 200px">
              <el-option v-for="k in NEED_KINDS" :key="k" :label="k" :value="k" />
            </el-select>
            <el-input-number v-model="nr.window" :min="1" :step="1" :precision="0" style="width: 140px" />
            <IconBtn size="small" :icon="Delete" type="danger" :title="t('common.delete')" @click="editForm.needsRows.splice(i, 1)" />
          </div>
          <div v-if="!editForm.needsRows.length" class="ws-empty">{{ t('strategy.needsEmpty') }}</div>

          <div class="ws-section-title" style="margin-top: var(--sp-4)">
            <span>{{ t('strategy.paramDef') }}</span>
            <IconBtn :icon="Plus" :title="t('strategy.addParam')" @click="addParamDef" />
          </div>
          <div v-for="(pd, i) in editForm.parameterDefs" :key="i" class="param-def-row">
            <div style="display: flex; gap: var(--sp-2); flex-wrap: wrap; align-items: center">
              <el-input v-model="pd.name" :placeholder="t('strategy.phParamName')" style="width: 140px" />
              <el-select v-model="pd.type" :placeholder="t('common.type')" style="width: 110px">
                <el-option :label="t('strategy.optNumber')" value="number" />
                <el-option :label="t('strategy.optBoolean')" value="boolean" />
                <el-option :label="t('strategy.optString')" value="string" />
                <el-option :label="t('strategy.optSelect')" value="select" />
              </el-select>
              <el-input v-model="pd.label" :placeholder="t('strategy.phLabel')" style="width: 130px" />
              <el-input-number v-if="pd.type === 'number'" v-model="pd.default"
                               :min="pd.min ?? undefined" :max="pd.max ?? undefined" :controls="false" style="width: 110px" />
              <el-input v-else-if="pd.type !== 'boolean'" v-model="pd.default" :placeholder="t('strategy.phDefault')" style="width: 110px" />
              <el-switch v-model="pd.default" v-else />
              <template v-if="pd.type === 'number'">
                <el-input-number v-model="pd.min" :placeholder="t('strategy.phMin')" style="width: 110px" :controls="false" />
                <el-input-number v-model="pd.max" :placeholder="t('strategy.phMax')" style="width: 110px" :controls="false" />
                <el-input-number v-model="pd.step" :placeholder="t('strategy.phStep')" style="width: 100px" :controls="false" />
              </template>
              <IconBtn size="small" :icon="Delete" type="danger" :title="t('common.delete')" @click="editForm.parameterDefs.splice(i, 1)" />
            </div>
            <el-input v-model="pd.description" :placeholder="t('strategy.phDesc')" style="margin-top: var(--sp-2)" />
          </div>
          <div v-if="!editForm.parameterDefs.length" class="ws-empty">{{ t('strategy.paramDefHint') }}</div>
        </template>
      </div>
    </div>

    <!-- 被引用对象弹窗 -->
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
  </el-card>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, inject } from 'vue'
import { useI18n } from 'vue-i18n'
import { pickLocalized } from '../utils/localized'
import { useRouter, onBeforeRouteLeave } from 'vue-router'
const router = useRouter()
import { ElMessage, ElMessageBox } from 'element-plus'
import { pct } from '../utils/backtestSummary'
import { getStrategies, updateStrategy, createStrategy, getFactorList, validatePythonCode, apiErr } from '../api'
import api from '../api'
import PythonEditor from '../components/PythonEditor.vue'
import TableShell from '../components/TableShell.vue'
import StatusTag from '../components/StatusTag.vue'
import IconBtn from '../components/IconBtn.vue'
import {
  Plus, VideoPlay, CopyDocument, Edit, Delete, CircleCheckFilled, CircleCloseFilled, Finished, Download, Back,
} from '@element-plus/icons-vue'

const { t, locale } = useI18n()
const navReadonly = inject('navReadonly', ref(false))
const strategies = ref([])
const availableFactors = ref([])
const workspaceOpen = ref(false)
const presetEditing = ref(false)
const presetOriginal = ref({ id: '', name: '', templateKey: '' })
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
const freqLabel = (v) => v === 'bar_daily' ? t('strategy.freqDaily')
  : v === 'bar_minute' ? t('strategy.freqMinute') : (v || '')
const TYPE_KEYS = { combo: 'dslMode', python: 'pythonMode' }
const typeLabel = (v) => TYPE_KEYS[v] ? t('strategy.' + TYPE_KEYS[v]) : (v || '')
const STRATEGY_ID_RE = /^[a-z0-9_][a-z0-9_-]{1,63}$/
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

const EMPTY_FORM = () => ({
  id: '', name: '', description: '', type: 'combo', adapter: 'xtp', enabled: true, derived_from: '',
  factors: [], aggregator: { threshold_buy: 0.3, threshold_sell: -0.3 },
  drive_freq: 'bar_minute',
  exec_timing: '', exec_vwap_min: 5,
  freqs: [], subscribes_tick: false, trigger_on: null,
  pythonCode: DEFAULT_PYTHON_TEMPLATE,
  parameterDefs: [],
  needsRows: [],
  isNew: true,
})
const editForm = ref(EMPTY_FORM())
const initialSnapshot = ref('')
const snapshotOf = () => JSON.stringify({
  id: editForm.value.id, name: editForm.value.name, description: editForm.value.description,
  type: editForm.value.type, adapter: editForm.value.adapter, enabled: editForm.value.enabled,
  derived_from: editForm.value.derived_from,
  factors: editForm.value.factors, aggregator: editForm.value.aggregator,
  drive_freq: editForm.value.drive_freq, freqs: editForm.value.freqs,
  exec_timing: editForm.value.exec_timing, exec_vwap_min: editForm.value.exec_vwap_min,
  subscribes_tick: editForm.value.subscribes_tick, trigger_on: editForm.value.trigger_on,
  pythonCode: editForm.value.pythonCode,
  parameterDefs: editForm.value.parameterDefs, needsRows: editForm.value.needsRows,
})
const markClean = () => { initialSnapshot.value = snapshotOf() }
const formDirty = computed(() => workspaceOpen.value && snapshotOf() !== initialSnapshot.value)

const FREQ_OPTIONS = ['bar_1min', 'bar_5min', 'bar_15min', 'bar_1h', 'bar_4h']
const STRATEGY_BAR_SOURCES = ['bar_1min', 'bar_5min', 'bar_15min', 'bar_1h', 'bar_4h', 'bar_daily']
const NEED_KINDS = ['bar_minute', 'bar_daily', 'bar_1min', 'bar_5min', 'bar_15min', 'bar_1h', 'bar_4h', 'static_list', 'tick_trade', 'tick_orderbook']
const factorInputKind = (name) => {
  const fac = availableFactors.value.find(x => x.identifier === name)
  if (fac?.input) return fac.input
  return 'bar'
}
const sourceOptionsFor = (name) => {
  const kind = factorInputKind(name)
  if (kind === 'tick_orderbook' || kind === 'tick_trade') return [kind]
  return STRATEGY_BAR_SOURCES
}
const defaultBarSource = () => (editForm.value.drive_freq === 'bar_daily' ? 'bar_daily' : 'bar_1min')
const copyFactorForEdit = (f) => {
  const opts = sourceOptionsFor(f.name)
  const src = f.source && opts.includes(f.source) ? f.source : (opts[0] || defaultBarSource())
  return {
    name: f.name, source: src, weight: f.weight,
    params: { ...(f.params || {}) }, max_age_ms: f.max_age_ms ?? null,
  }
}
const factorSlotSummary = (row) => {
  if (row.type === 'python') return row.factor_ids || ''
  const parts = parseStrategyFactors(row.factors)
    .map(f => {
      const nm = f.name || f.identifier || ''
      if (!nm) return ''
      return f.source ? nm + '@' + f.source : nm
    })
    .filter(Boolean)
  return parts.length ? parts.join(', ') : (row.factor_ids || '')
}
const slotSources = computed(() => [...new Set((editForm.value.factors || [])
  .map(f => f.source).filter(Boolean))])
const triggerSourceOptions = computed(() => {
  const srcs = slotSources.value
  return srcs.length ? [...srcs, 'any'] : ['any']
})
const addNeedRow = () => {
  editForm.value.needsRows.push({ kind: 'bar_minute', window: 100 })
}
const needsFromParams = (p) => Object.entries(p?.needs && typeof p.needs === 'object' ? p.needs : {})
  .map(([kind, window]) => ({ kind, window: Number(window) || 0 }))
const addParamDef = () => {
  editForm.value.parameterDefs.push({
    name: '', type: 'number', label: '', default: 0,
    min: undefined, max: undefined, step: undefined, description: '',
  })
}

const load = async () => { strategies.value = await getStrategies() }

// 最近回测等派生数据
const backtestRuns = ref([])
const liveTasksAll = ref([])
const paperTasks = ref([])
const loadExtra = async () => {
  await Promise.all([
    (async () => { try { backtestRuns.value = await api.get('/backtest') } catch { backtestRuns.value = [] } })(),
    (async () => { try { liveTasksAll.value = await api.get('/live-task') } catch { liveTasksAll.value = [] } })(),
    (async () => { try { paperTasks.value = await api.get('/paper-trade') } catch { paperTasks.value = [] } })(),
  ])
}
const runningTasksFor = (sid) => liveTasksAll.value.filter(x => x.strategy_id === sid && x.status === 'running')
const runBacktest = (row) => { router.push({ path: '/backtest', query: { strategy: row.id } }) }
const onCopy = (row) => {
  const cfg = parseStrategyFactors(row.factors).map(copyFactorForEdit)
  editForm.value = {
    ...EMPTY_FORM(),
    trigger_on: row.trigger_on || null,
    id: row.id + '_copy',
    name: row.name + t('backtest.copySuffix'),
    description: row.description || '',
    type: row.type || 'combo',
    adapter: row.adapter || 'xtp',
    enabled: row.enabled ?? true,
    derived_from: row.read_only ? (row.template_key || row.id) : (row.derived_from || ''),
    factors: cfg,
    aggregator: { ...(row.aggregator || { threshold_buy: 0.3, threshold_sell: -0.3 }) },
    drive_freq: row.drive_freq || 'bar_minute',
    exec_timing: row.exec_timing || '', exec_vwap_min: row.exec_vwap_min || 5,
    freqs: [...(row.freqs || [])],
    subscribes_tick: !!row.subscribes_tick,
    pythonCode: row.params?.python_code || DEFAULT_PYTHON_TEMPLATE,
    parameterDefs: JSON.parse(JSON.stringify(row.params?.parameter_defs || [])),
    needsRows: needsFromParams(row.params),
    isNew: true,
  }
  presetEditing.value = false
  presetOriginal.value = { id: '', name: '', templateKey: '' }
  codeValid.value = null
  codeError.value = ''
  workspaceOpen.value = true
  markClean()
}
const onDelete = async (row) => {
  const c = refsCount(row)
  if (c.total) {
    ElMessage.warning(t('strategy.deleteBlocked', { bt: c.backtest, paper: c.paper, live: c.live }))
    return
  }
  try {
    await ElMessageBox.confirm(t('strategy.confirmDeleteName', { name: row.name }), t('common.confirm'), { type: 'warning' })
    await api.delete(`/strategy/${row.id}`); ElMessage.success(t('common.success')); load()
  } catch (e) { if (e?.response) ElMessage.error(t('common.failed') + ': ' + apiErr(e)) }
}
const finishWorkspace = () => {
  workspaceOpen.value = false
  presetEditing.value = false
  presetOriginal.value = { id: '', name: '', templateKey: '' }
  codeValid.value = null
  codeError.value = ''
  editForm.value = EMPTY_FORM()
}
const backToList = async () => {
  if (formDirty.value) {
    try {
      await ElMessageBox.confirm(t('strategy.unsavedConfirm'), t('common.confirm'), { type: 'warning' })
    } catch { return }
  }
  finishWorkspace()
}
const loadFactors = async () => { const r = await getFactorList(); availableFactors.value = r.items || [] }
const openCreate = () => {
  presetEditing.value = false
  presetOriginal.value = { id: '', name: '', templateKey: '' }
  editForm.value = EMPTY_FORM()
  codeValid.value = null
  codeError.value = ''
  workspaceOpen.value = true
  markClean()
}
const openEdit = (row) => {
  presetEditing.value = !!row.read_only
  presetOriginal.value = {
    id: row.id, name: row.name,
    templateKey: row.template_key || row.id,
  }
  editForm.value = {
    id: row.id,
    name: row.name,
    description: row.description || '',
    type: row.type || 'combo',
    adapter: row.adapter || 'xtp',
    enabled: row.enabled ?? true,
    derived_from: row.read_only ? (row.template_key || row.id) : (row.derived_from || ''),
    factors: parseStrategyFactors(row.factors).map(copyFactorForEdit),
    aggregator: { ...(row.aggregator || { threshold_buy: 0.3, threshold_sell: -0.3 }) },
    trigger_on: row.trigger_on || null,
    pythonCode: row.params?.python_code || DEFAULT_PYTHON_TEMPLATE,
    parameterDefs: JSON.parse(JSON.stringify(row.params?.parameter_defs || [])),
    needsRows: needsFromParams(row.params),
    drive_freq: row.drive_freq || 'bar_minute',
    exec_timing: row.exec_timing || '', exec_vwap_min: row.exec_vwap_min || 5,
    freqs: [...(row.freqs || [])],
    subscribes_tick: !!row.subscribes_tick,
    isNew: false,
  }
  codeValid.value = null
  codeError.value = ''
  workspaceOpen.value = true
  markClean()
}

const addFactor = () => { editForm.value.factors.push({ name: '', source: defaultBarSource(), weight: 0.5, params: {}, max_age_ms: null }) }
const onFactorChange = (f) => {
  const fac = availableFactors.value.find(x => x.identifier === f.name)
  if (fac) f.params = { ...fac.params }
  const opts = sourceOptionsFor(f.name)
  if (!f.source || !opts.includes(f.source)) f.source = opts[0] || defaultBarSource()
}
const factorSchema = (name) => {
  const fac = availableFactors.value.find(x => x.identifier === name)
  if (!fac || !fac.params) return []
  return Object.entries(fac.params)
    .filter(([, v]) => typeof v === 'number')
    .map(([k, v]) => ({ k, default: v }))
}
const removeFactor = (i) => { editForm.value.factors = editForm.value.factors.filter((_, idx) => idx !== i) }

const validateCode = async () => {
  if (editForm.value.type !== 'python') return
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
  } finally { validating.value = false }
}

const saveEdit = async () => {
  let targetId = (editForm.value.id || '').trim()
  const targetName = (editForm.value.name || '').trim()
  let createNew = !!editForm.value.isNew
  let derivedFrom = editForm.value.derived_from || ''
  if (presetEditing.value) {
    const orig = presetOriginal.value
    const idChanged = targetId !== orig.id
    const nameChanged = targetName !== orig.name
    if (!idChanged && !nameChanged) {
      ElMessage.error(t('strategy.presetNoOverride'))
      return false
    }
    if (!idChanged && nameChanged) {
      const existing = new Set((strategies.value || []).map(s => s.id))
      let base = orig.id + '_copy'
      let cand = base
      let n = 2
      while (existing.has(cand) || cand === orig.id) {
        cand = base + String(n)
        n += 1
      }
      targetId = cand
      editForm.value.id = targetId
    }
    createNew = true
    derivedFrom = orig.templateKey || orig.id
  }
  if (!targetId || !targetName) { ElMessage.warning(t('strategy.idNameRequired')); return false }
  if (!STRATEGY_ID_RE.test(targetId)) { ElMessage.error(t('strategy.idInvalid')); return false }
  if (editForm.value.type === 'python') {
    for (const pd of editForm.value.parameterDefs) {
      if (pd.name && pd.type === 'number' && (pd.min == null || pd.max == null)) {
        ElMessage.warning(t('strategy.defsRangeRequired', { n: pd.name })); return false
      }
      if (pd.name && pd.type === 'number' && Number(pd.min) >= Number(pd.max)) {
        ElMessage.warning(t('strategy.defsRangeOrder', { n: pd.name })); return false
      }
    }
  }
  saving.value = true
  try {
    const isPython = editForm.value.type === 'python'
    const needsObj = {}
    if (isPython) {
      for (const nr of editForm.value.needsRows) {
        if (nr.kind && nr.window != null) needsObj[nr.kind] = Number(nr.window)
      }
    }
    const params = isPython
      ? {
          python_code: editForm.value.pythonCode,
          parameter_defs: editForm.value.parameterDefs.filter(pd => pd.name),
          ...(Object.keys(needsObj).length ? { needs: needsObj } : {}),
        }
      : {}
    const payload = {
      id: targetId,
      name: targetName,
      description: editForm.value.description || '',
      derived_from: derivedFrom,
      type: editForm.value.type || 'combo',
      adapter: editForm.value.adapter || 'xtp',
      symbol: '',
      enabled: editForm.value.enabled ?? true,
      factors: isPython ? [] : editForm.value.factors.filter(f => f.name).map(f => {
        const out = { name: f.name, source: f.source, weight: f.weight, params: { ...(f.params || {}) } }
        if (f.max_age_ms != null && f.max_age_ms !== '') out.max_age_ms = Number(f.max_age_ms)
        return out
      }),
      aggregator: isPython ? {} : editForm.value.aggregator,
      params,
      drive_freq: editForm.value.drive_freq || 'bar_minute',
      exec_timing: editForm.value.exec_timing || '',
      exec_vwap_min: Number(editForm.value.exec_vwap_min) || 5,
      freqs: editForm.value.freqs || [],
      subscribes_tick: !!editForm.value.subscribes_tick,
      trigger_on: isPython ? null : (editForm.value.trigger_on || null),
    }
    if (!isPython) {
      for (const f of payload.factors) {
        if (!f.source) { ElMessage.error(t('strategy.sourceRequired')); return false }
      }
      if (slotSources.value.length > 1 && !payload.trigger_on) {
        ElMessage.error(t('strategy.triggerRequired')); return false
      }
    }
    if (createNew) {
      await createStrategy({ ...payload, risk: {} })
    } else {
      await updateStrategy(targetId, payload)
    }
    ElMessage.success(t('common.saveSuccess'))
    const savedId = targetId
    finishWorkspace()
    await load()
    return savedId
  } catch (e) { ElMessage.error(t('common.saveFailed') + ': ' + apiErr(e)); return false }
  finally { saving.value = false }
}
const saveAndBacktest = async () => {
  const savedId = await saveEdit()
  if (savedId) router.push({ path: '/backtest', query: { strategy: savedId } })
}
const onWorkspaceWheel = (e) => {
  if (!e.deltaY) return
  const tgt = e.target
  const main = document.querySelector('.el-main')
  if (!main || !tgt?.closest) return
  if (tgt.closest('.monaco-editor')) {
    const vsb = tgt.closest('.monaco-editor').querySelector('.scrollbar.vertical')
    if (vsb && !vsb.classList.contains('invisible')) return
  }
  if (tgt.closest('.monaco-editor')) {
    main.scrollTop += e.deltaY
    e.preventDefault()
    e.stopPropagation()
  }
}

onBeforeRouteLeave(async () => {
  if (!workspaceOpen.value || !formDirty.value) return true
  try {
    await ElMessageBox.confirm(t('strategy.unsavedConfirm'), t('common.confirm'), { type: 'warning' })
    return true
  } catch { return false }
})
const handleBeforeUnload = (e) => {
  if (!workspaceOpen.value || !formDirty.value) return
  e.preventDefault()
  e.returnValue = ''
}
onMounted(async () => {
  window.addEventListener('beforeunload', handleBeforeUnload)
  loadExtra()
  await Promise.all([load(), loadFactors()])
})
onUnmounted(() => window.removeEventListener('beforeunload', handleBeforeUnload))
</script>

<style scoped>
.strategy-workspace {
  display: grid;
  grid-template-columns: 360px minmax(0, 1fr);
  gap: var(--sp-4);
  align-items: start;
}
.ws-panel {
  border: 1px solid var(--border-weak);
  border-radius: 6px;
  padding: var(--sp-4);
  min-width: 0;
}
.freq-checks {
  display: flex;
  flex-direction: column;
  align-items: stretch;
}
/* 与 ColumnSettings/RowFilter 复选框列表同风格（fs-label、26px 行高、单列全宽） */
.freq-opt {
  display: block;
  height: 26px;
  line-height: 26px;
  margin-right: 0;
  width: 100%;
  font-size: var(--fs-label);
  font-weight: 400;
}
:deep(.freq-opt .el-checkbox__label) {
  font-size: var(--fs-label);
  font-weight: 400;
}
.need-row {
  display: flex;
  gap: var(--sp-2);
  align-items: center;
  margin-bottom: var(--sp-2);
}
.factor-row {
  padding: var(--sp-2);
  border: 1px solid var(--border-weak);
  border-radius: 4px;
  margin-bottom: var(--sp-2);
}
.factor-params {
  display: flex;
  gap: var(--sp-3);
  margin-top: var(--sp-2);
  flex-wrap: wrap;
  padding-left: var(--sp-3);
}
.param-def-row {
  padding: var(--sp-2);
  border: 1px solid var(--border-weak);
  border-radius: 4px;
  margin-bottom: var(--sp-2);
}
@media (max-width: 1024px) {
  .strategy-workspace { grid-template-columns: 1fr; }
}
</style>
