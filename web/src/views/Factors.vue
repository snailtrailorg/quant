<template>
  <el-card>
    <template #header>
      <div v-if="!workspaceOpen" style="display: flex; justify-content: space-between; align-items: center">
        <span>{{ t('factors.title') }}</span>
        <IconBtn :icon="Plus" :title="t('factors.create')" @click="openCreate" />
      </div>
      <div v-else style="display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap">
        <span style="font-weight: 600">{{ t('factors.editFactor') }}</span>
        <div style="display: flex; align-items: center; gap: 8px">
          <template v-if="editingRow?.read_only">
            <IconBtn :icon="CopyDocument" :title="t('factors.clone')" @click="onClone(editingRow)" />
            <IconBtn :icon="Close" :title="t('common.cancel')" @click="backToList" />
          </template>
          <template v-else>
            <el-tooltip :content="t('factors.validate')" placement="top" :disabled="form.ftype !== 'dsl'">
              <span style="display: inline-flex">
                <IconBtn :icon="DocumentChecked" :title="t('factors.validate')" @click="validateCode" :loading="validating" :disabled="form.ftype === 'dsl'" />
              </span>
            </el-tooltip>
            <IconBtn :icon="TrendCharts" :title="t('factors.preview')" @click="previewFactor" :loading="previewing" />
            <IconBtn :icon="Check" :title="t('factors.save')" @click="save" :loading="saving" />
            <IconBtn :icon="Close" :title="t('common.cancel')" @click="backToList" />
          </template>
        </div>
      </div>
    </template>

    <template v-if="!workspaceOpen">
      <TableShell :data="factors" storage-key="factors-main">
        <el-table-column prop="name" :label="t('factors.colDisplayName')" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">{{ pickLocalized(row.name, locale, row.identifier) }}</template>
        </el-table-column>
        <el-table-column prop="identifier" :label="t('factors.colIdentifier')" min-width="150" show-overflow-tooltip />
        <el-table-column prop="domain" :label="t('factors.adaptDomain')" min-width="115">
          <template #default="{ row }"><el-tag>{{ domainLabel(row.domain) }}</el-tag></template>
        </el-table-column>
        <el-table-column prop="type" :label="t('common.type')" min-width="125">
          <template #default="{ row }">
            <el-tag :type="row.type === 'dsl' ? 'success' : row.type === 'tick_factor' ? 'warning' : 'primary'">{{ typeLabel(row.type) }}</el-tag>
            <el-icon v-if="row.read_only" style="margin-left:var(--sp-1);vertical-align:middle" :title="t('factors.readonly')"><Lock /></el-icon>
          </template>
        </el-table-column>
        <el-table-column prop="used_by" :label="t('factors.usedBy')" min-width="75">
          <template #default="{ row }">
            <el-link v-if="usedByCount(row.identifier)" type="primary" @click="showRefs(row.identifier)">{{ usedByCount(row.identifier) }} ↗</el-link>
            <span v-else>0</span>
          </template>
        </el-table-column>
        <el-table-column prop="description" :label="t('common.description')" min-width="220" show-overflow-tooltip />
        <el-table-column prop="params" :label="t('factors.paramsCol')" min-width="130">
          <template #default="{ row }">
            <el-tag v-for="(v, k) in (row.params || {})" :key="k" size="small" style="margin: 2px">{{ k }}={{ v }}</el-tag>
            <span v-if="!row.params || !Object.keys(row.params).length"></span>
          </template>
        </el-table-column>
        <el-table-column prop="actions" :label="t('common.action')" min-width="90" fixed="right">
          <template #default="{ row }">
            <span style="display: inline-flex; align-items: center; gap: 4px">
              <IconBtn size="small" :icon="Edit" :title="t('common.edit')" @click="openEdit(row)" />
              <el-tooltip v-if="deleteDisabledReason(row)" :content="deleteDisabledReason(row)" placement="top">
                <span style="display: inline-flex">
                  <IconBtn size="small" :icon="Delete" type="danger" :title="deleteDisabledReason(row)" disabled />
                </span>
              </el-tooltip>
              <IconBtn v-else size="small" :icon="Delete" type="danger" :title="t('common.delete')" @click="onDelete(row)" />
            </span>
          </template>
        </el-table-column>
      </TableShell>
    </template>

    <div v-else class="factor-workspace" @wheel.capture="onWorkspaceWheel">
      <div class="ws-panel">
        <div class="ws-section-title">{{ t('factors.baseConfig') }}</div>
        <el-form :model="form" label-position="top" :disabled="!!editingRow?.read_only">
          <el-form-item :label="t('factors.factorType')">
            <el-radio-group v-model="form.ftype" :disabled="isEditing || !!editingRow?.read_only">
              <el-radio value="bar_factor">{{ t('factors.typeBarFactor') }}</el-radio>
              <el-radio value="dsl">{{ t('factors.typeDsl') }}</el-radio>
              <el-radio value="tick_factor">{{ t('factors.typeTickFactor') }}</el-radio>
            </el-radio-group>
          </el-form-item>
          <el-form-item :label="t('factors.factorName')">
            <el-input v-model="form.name" :disabled="isEditing || !!editingRow?.read_only" />
          </el-form-item>
          <el-form-item :label="t('factors.displayName')">
            <el-input v-model="form.displayName" :placeholder="t('factors.displayNamePh')" />
            <span style="color: var(--text-secondary); font-size: var(--fs-foot)">{{ t('factors.displayNameHint') }}</span>
          </el-form-item>
          <el-form-item :label="t('factors.adaptCategory')">
            <el-select v-model="form.category" style="width: 100%">
              <el-option :label="t('factors.catTrend')" value="trend" />
              <el-option :label="t('factors.catMeanrev')" value="meanrev" />
              <el-option :label="t('factors.catConvertible')" value="convertible" />
              <el-option :label="t('factors.catCrypto')" value="crypto" />
              <el-option :label="t('factors.catCustom')" value="custom" />
            </el-select>
          </el-form-item>
          <el-form-item :label="t('common.description')">
            <el-input v-model="form.description" />
          </el-form-item>
          <el-form-item :label="t('factors.defaultParams')">
            <JsonInput v-model="form.paramsStr" :rows="2" :placeholder="t('factors.phParams')" :disabled="!!editingRow?.read_only" />
          </el-form-item>
        </el-form>

        <div class="ws-section-title" style="margin-top: var(--sp-4)">{{ t('factors.pvParams') }}</div>
        <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap">
          <el-input v-model="preview.symbol" style="width: 150px" placeholder="600000.XSHG" :disabled="!!editingRow?.read_only" />
          <el-select v-model="preview.freq" style="width: 90px" :disabled="!!editingRow?.read_only">
            <el-option v-for="f in ['1D','1min','5min']" :key="f" :value="f" :label="f" />
          </el-select>
          <el-input-number v-model="preview.bars" :min="20" :max="500" :step="20" :disabled="!!editingRow?.read_only" />
        </div>
      </div>

      <div class="ws-panel">
        <div class="ws-section-title">{{ form.ftype === 'dsl' ? t('factors.exprLabel') : t('factors.pythonCode') }}</div>
        <template v-if="form.ftype === 'dsl'">
          <DslEditor v-model="form.code" :placeholder="t('factors.dslPlaceholder')" :readonly="!!editingRow?.read_only" :height="210" />
          <div style="margin-top: var(--sp-15); font-size: var(--fs-foot); color: var(--text-secondary)">{{ t('factors.dslHint') }}</div>
          <div style="margin-top: var(--sp-2); font-size: var(--fs-foot); color: var(--text-secondary)">{{ t('factors.dslPreviewHint') }}</div>
        </template>
        <template v-else>
          <div style="margin-bottom: var(--sp-2); font-size: var(--fs-foot); color: var(--text-secondary)">{{ t('factors.codeHint') }}</div>
          <PythonEditor v-model="form.code" :height="210" :readonly="!!editingRow?.read_only" />
          <div v-if="codeValid === true || codeValid === false" style="margin-top: var(--sp-2)">
            <span v-if="codeValid === true" style="color: var(--el-color-success); display: inline-flex; align-items: center; gap: 4px">
              <el-icon :size="14"><CircleCheckFilled /></el-icon>{{ t('factors.codeValid') }}
            </span>
            <span v-else style="color: var(--el-color-danger); display: inline-flex; align-items: center; gap: 4px">
              <el-icon :size="14"><CircleCloseFilled /></el-icon>{{ codeError }}
            </span>
          </div>
        </template>

        <div class="ws-preview">
          <div class="ws-section-title">{{ t('factors.previewTitle') }}</div>
          <div v-if="previewError" style="color: var(--el-color-danger); font-size: var(--fs-foot)">{{ previewError }}</div>
          <template v-else-if="previewData">
            <el-descriptions :column="5" border size="small" style="margin-bottom: var(--sp-4)">
              <el-descriptions-item :label="t('factors.pvCount')">{{ previewData.stats.count }}</el-descriptions-item>
              <el-descriptions-item :label="t('factors.pvErrors')">{{ previewData.stats.errors }}</el-descriptions-item>
              <el-descriptions-item :label="t('factors.pvMin')">{{ previewData.stats.min }}</el-descriptions-item>
              <el-descriptions-item :label="t('factors.pvMax')">{{ previewData.stats.max }}</el-descriptions-item>
              <el-descriptions-item :label="t('factors.pvLast')">{{ previewData.stats.last }}</el-descriptions-item>
            </el-descriptions>
            <div ref="previewChart" style="height: 300px"></div>
          </template>
          <div v-else style="color: var(--text-secondary); font-size: var(--fs-foot); padding: var(--sp-3) 0">{{ t('factors.previewEmpty') }}</div>
        </div>
      </div>
    </div>

    <el-dialog v-model="refsDlg" :title="t('factors.refsTitle', { name: refsFactor })" width="560px">
      <TableShell :data="refsList" size="small" storage-key="factors-refs">
        <el-table-column prop="name" :label="t('common.name')" />
        <el-table-column prop="weight" :label="t('factors.weightInStrategy')" width="80">
          <template #default="{ row }">
            {{ (row.factors || []).find(f => f.name === refsFactor)?.weight ?? '—' }}
          </template>
        </el-table-column>
      </TableShell>
      <div v-if="!refsList.length" style="color: var(--text-secondary); text-align: center; padding: var(--sp-5)">—</div>
    </el-dialog>
  </el-card>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount, nextTick } from 'vue'
import { fmtTime } from '../utils/fmtTime'
import { cssVar } from '../utils/cssVar'
import { useI18n } from 'vue-i18n'
import { Lock, Plus, Edit, Delete, CircleCheckFilled, CircleCloseFilled, DocumentChecked, TrendCharts, Check, Close, CopyDocument } from '@element-plus/icons-vue'
import { pickLocalized } from '../utils/localized'
import { ElMessage, ElMessageBox } from 'element-plus'
import { getFactorList, createFactor, updateFactor, deleteFactor, cloneFactor, validateFactorCode, apiErr } from '../api'
import JsonInput from '../components/JsonInput.vue'
import api from '../api'
import PythonEditor from '../components/PythonEditor.vue'
import DslEditor from '../components/DslEditor.vue'
import TableShell from '../components/TableShell.vue'
import IconBtn from '../components/IconBtn.vue'

const { t, locale } = useI18n()

const DOMAIN_LABEL_KEY = {
  trend: 'catTrend', meanrev: 'catMeanrev', volatility: 'catVolatility',
  volume: 'catVolume', microstructure: 'catMicrostructure',
  fundamental: 'domainFundamental', other: 'catOther',
}
const domainLabel = v => DOMAIN_LABEL_KEY[v] ? t('factors.' + DOMAIN_LABEL_KEY[v]) : v
const TYPE_LABEL_KEY = { bar_factor: 'typeBarFactor', tick_factor: 'typeTickFactor', dsl: 'typeDsl' }
const typeLabel = v => TYPE_LABEL_KEY[v] ? t('factors.' + TYPE_LABEL_KEY[v]) : v
const factors = ref([])
const workspaceOpen = ref(false)
const isEditing = ref(false)
const editingRow = ref(null)
const saving = ref(false)
const validating = ref(false)
const codeValid = ref(null)
const codeError = ref('')

const DEFAULT_CODE = `def compute(ctx, n=20):
    """计算因子值。

    ctx 可用属性/方法：
      ctx.close, ctx.high, ctx.low, ctx.open, ctx.volume  — 当前 bar 值
      ctx.series(freq, n) — 历史 bar 列表（纯历史窗，freq 用 ctx.drive_freq）
      ctx.sma(n)  — 简单移动平均
    """
    closes = [h.get("close", 0) for h in ctx.series(ctx.drive_freq, n)[-(n-1):]] + [ctx.close]
    sma = sum(closes) / len(closes)
    return ctx.close / sma - 1
`

const form = ref({
  name: '', category: 'custom', description: '', code: DEFAULT_CODE, paramsStr: '{}',
  displayName: '', ftype: 'bar_factor', displayNameLocale: locale.value, nameVal: {},
})

const snapshotOf = () => JSON.stringify({
  name: form.value.name, category: form.value.category, description: form.value.description,
  code: form.value.code, paramsStr: form.value.paramsStr, ftype: form.value.ftype,
  displayName: form.value.displayName,
})
const initialSnapshot = ref('')
const markClean = () => { initialSnapshot.value = snapshotOf() }
const formDirty = computed(() => workspaceOpen.value && snapshotOf() !== initialSnapshot.value)

const preview = ref({ symbol: '600000.XSHG', freq: '1D', bars: 60 })
const previewing = ref(false)
const previewData = ref(null)
const previewError = ref('')
const previewChart = ref(null)
let previewChartInst = null

const disposePreviewChart = () => {
  if (previewChartInst) { previewChartInst.dispose(); previewChartInst = null }
}
const resetPreview = () => {
  disposePreviewChart()
  previewData.value = null
  previewError.value = ''
}

const load = async () => {
  try {
    const r = await getFactorList()
    factors.value = r.items || []
  } catch (e) { ElMessage.error(t('factors.loadFailed')) }
}

const openCreate = () => {
  isEditing.value = false
  editingRow.value = null
  form.value = {
    name: '', category: 'custom', description: '', code: DEFAULT_CODE, paramsStr: '{}',
    displayName: '', ftype: 'bar_factor', displayNameLocale: locale.value, nameVal: {},
  }
  codeValid.value = null
  codeError.value = ''
  resetPreview()
  workspaceOpen.value = true
  markClean()
}

const openEdit = (row) => {
  isEditing.value = true
  editingRow.value = row
  form.value = {
    name: row.identifier,
    category: row.domain || 'custom',
    description: row.description || '',
    code: row.code || '',
    paramsStr: JSON.stringify(row.params || {}, null, 2),
    ftype: row.type || 'bar_factor',
    displayName: (row.name && row.name[locale.value]) || '',
    displayNameLocale: locale.value,
    nameVal: row.name || {},
  }
  codeValid.value = null
  codeError.value = ''
  resetPreview()
  workspaceOpen.value = true
  markClean()
}

const finishWorkspace = () => {
  workspaceOpen.value = false
  editingRow.value = null
  isEditing.value = false
  codeValid.value = null
  codeError.value = ''
  resetPreview()
}
const onWorkspaceWheel = (e) => {
  if (!e.deltaY) return
  const tgt = e.target
  const main = document.querySelector('.el-main')
  if (!main || !tgt?.closest) return
  if (tgt.closest('.monaco-editor')) {
    const mon = tgt.closest('.monaco-editor')
    const vl = mon.querySelector('.view-lines')
    const contentH = vl ? vl.getBoundingClientRect().height : 0
    if (contentH > mon.clientHeight - 4) return   // 代码超出编辑区：让 Monaco 内部滚动
  }
  if (tgt.closest('.monaco-editor') || tgt.closest('.ws-preview')) {
    main.scrollTop += e.deltaY
    e.preventDefault()
    e.stopPropagation()
  }
}

const backToList = async () => {
  if (formDirty.value) {
    try {
      await ElMessageBox.confirm(t('factors.unsavedConfirm'), t('common.confirm'), { type: 'warning' })
    } catch { return }
  }
  finishWorkspace()
}

const renderPreviewChart = async (res) => {
  await nextTick()
  disposePreviewChart()
  if (!previewChart.value) return
  const echarts = (await import('echarts')).default || (await import('echarts'))
  previewChartInst = echarts.init(previewChart.value)
  const vals = res.values || []
  const bars = res.bars || []
  const xData = vals.map(v => fmtTime.s(v.ts))
  const factorData = vals.map(v => v.value)
  const candles = bars.map(b => [b.open, b.close, b.low, b.high])
  const hasKline = bars.length === vals.length && candles.length > 0 && candles.every(c => c.every(v => v != null))
  const up = cssVar('--up')
  const down = cssVar('--down')
  const xAxis = { type: 'category', data: xData, boundaryGap: true }
  if (hasKline) {
    previewChartInst.setOption({
      tooltip: { trigger: 'axis', axisPointer: { type: 'cross' } },
      legend: { data: [t('factors.chartKline'), t('factors.chartFactor')], top: 0 },
      grid: { left: 60, right: 60, top: 36, bottom: 36 },
      xAxis,
      yAxis: [
        { type: 'value', scale: true, name: t('factors.chartPrice'), position: 'left' },
        { type: 'value', scale: true, name: t('factors.chartFactor'), position: 'right', splitLine: { show: false } },
      ],
      series: [
        { name: t('factors.chartKline'), type: 'candlestick', data: candles,
          itemStyle: { color: up, color0: down, borderColor: up, borderColor0: down } },
        { name: t('factors.chartFactor'), type: 'line', yAxisIndex: 1, data: factorData,
          showSymbol: false, connectNulls: false, lineStyle: { width: 2 } },
      ],
    })
  } else {
    previewChartInst.setOption({
      tooltip: { trigger: 'axis' },
      xAxis,
      yAxis: { type: 'value', scale: true },
      series: [{ name: t('factors.chartFactor'), type: 'line', data: factorData, showSymbol: false }],
      grid: { left: 50, right: 20, top: 20, bottom: 30 },
    })
  }
}

const previewFactor = async () => {
  previewing.value = true
  try {
    const res = await api.post('/factors/preview', {
      code: form.value.code, symbol: preview.value.symbol, freq: preview.value.freq, bars: preview.value.bars,
      type: form.value.ftype,
      params: (() => { try { return JSON.parse(form.value.paramsStr || '{}') } catch { return {} } })(),
    })
    if (res.error) {
      disposePreviewChart()
      previewError.value = res.error
      previewData.value = null
    } else {
      previewError.value = ''
      previewData.value = res
      await renderPreviewChart(res)
    }
  } catch (e) {
    disposePreviewChart()
    previewError.value = apiErr(e, String(e))
    previewData.value = null
  } finally { previewing.value = false }
}

const validateCode = async () => {
  validating.value = true
  codeValid.value = null
  codeError.value = ''
  try {
    const res = await validateFactorCode(form.value.code, form.value.name || 'test')
    if (res.valid) {
      codeValid.value = true
      ElMessage.success(t('factors.codeValid'))
    } else {
      codeValid.value = false
      codeError.value = res.error || t('factors.validateFailed')
      ElMessage.error(t('factors.codeInvalid') + ': ' + (res.error || ''))
    }
  } catch (e) {
    codeValid.value = false
    codeError.value = e?.message || t('factors.validateReqFailed')
  }
  finally { validating.value = false }
}

const save = async () => {
  if (editingRow.value?.read_only) return
  if (!form.value.name) { ElMessage.warning(t('factors.nameRequired')); return }
  saving.value = true
  try {
    let params = {}
    try { params = JSON.parse(form.value.paramsStr || '{}') }
    catch { ElMessage.error(t('factors.paramsInvalid')); saving.value = false; return }
    const dn = { ...(form.value.nameVal || {}) }
    const _dl = form.value.displayNameLocale || locale.value
    if (form.value.displayName && form.value.displayName.trim()) dn[_dl] = form.value.displayName.trim()
    else delete dn[_dl]
    const data = {
      identifier: form.value.name,
      name: Object.keys(dn).length ? dn : null,
      domain: form.value.category,
      description: form.value.description,
      code: form.value.code,
      params,
      type: form.value.ftype,
    }
    if (isEditing.value) {
      await updateFactor(form.value.name, data)
      ElMessage.success(t('common.updateSuccess'))
    } else {
      await createFactor(data)
      ElMessage.success(t('common.createSuccess'))
    }
    finishWorkspace()
    await load()
    await loadUsages()
  } catch (e) { ElMessage.error(t('common.saveFailed') + ': ' + apiErr(e)) }
  finally { saving.value = false }
}

const deleteDisabledReason = (row) => {
  if (row.read_only) return t('factors.deletePresetHint')
  const n = usedByCount(row.identifier)
  if (n > 0) return t('factors.deleteRefHint', { n })
  return ''
}

const onDelete = async (row) => {
  if (deleteDisabledReason(row)) return
  try {
    await ElMessageBox.confirm(t('factors.confirmDelete', { name: row.identifier }), t('common.confirm'), { type: 'warning' })
  } catch { return }
  try {
    await deleteFactor(row.identifier)
    ElMessage.success(t('common.deleteSuccess'))
    await load()
    await loadUsages()
  } catch (e) { ElMessage.error(t('common.deleteFailed') + ': ' + apiErr(e)) }
}

const onClone = async (row) => {
  try {
    const { value } = await ElMessageBox.prompt(t('factors.cloneHint'), t('factors.clone'), {
      inputPattern: /^[A-Za-z_][A-Za-z0-9_]*$/, inputErrorMessage: t('factors.nameInvalid'),
    })
    await cloneFactor(row.identifier, { identifier: value })
    ElMessage.success(t('common.createSuccess'))
    finishWorkspace()
    await load()
    await loadUsages()
  } catch (e) { if (e !== 'cancel' && e?.message) ElMessage.error(t('common.saveFailed') + ': ' + apiErr(e)) }
}

const strategyUsages = ref([])
const usedByCount = (fname) => strategyUsages.value.filter(names => names.includes(fname)).length
const parseFactors = (st) => {
  try { return typeof st?.factors === 'string' ? JSON.parse(st.factors) : (st?.factors || []) } catch { return [] }
}
const loadUsages = async () => {
  try {
    const sts = await api.get('/strategy')
    strategyUsages.value = (sts || []).map(s => parseFactors(s).map(f => f.name))
  } catch { strategyUsages.value = [] }
}
const strategies = ref([])
const loadStrategies = async () => { try { strategies.value = (await api.get('/strategy')) || [] } catch { strategies.value = [] } }
onMounted(() => { load(); loadUsages(); loadStrategies() })
onBeforeUnmount(() => disposePreviewChart())

const refsDlg = ref(false)
const refsList = ref([])
const refsFactor = ref('')
const showRefs = (fname) => {
  refsFactor.value = fname
  refsList.value = (strategies.value || [])
    .map(st => ({ ...st, factors: parseFactors(st) }))
    .filter(st => st.factors.some(f => f.name === fname))
  refsDlg.value = true
}
</script>

<style scoped>
.factor-workspace {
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
.ws-section-title {
  font-size: var(--fs-label);
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: var(--sp-3);
}
.ws-preview {
  margin-top: var(--sp-4);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-weak);
}
@media (max-width: 1024px) {
  .factor-workspace { grid-template-columns: 1fr; }
}
</style>
