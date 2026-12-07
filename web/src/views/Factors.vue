<template>
  <el-card>
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center">
        <span>{{ t('factors.title') }}</span>
        <IconBtn :icon="Plus" :title="t('factors.create')" @click="openCreate" />
      </div>
    </template>
    <!-- 批17 17A：TableShell 列宽拖拽+持久化 -->
    <TableShell :data="factors" storage-key="factors-main">
      <!-- 列宽用 min-width：EP 按各列最小宽比例自动分配剩余空间，宽屏铺满、窄屏收缩到下限后滚动。
           下限依据：内容实测 + 三语言表头（英文最长），超长内容由 show-overflow-tooltip 兜底。 -->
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
      <el-table-column prop="needs_history" :label="t('factors.staticFactor') + '/' + t('factors.dynamicFactor')" min-width="130">
        <template #default="{ row }">
          <el-tag v-if="row.needs_history === 0" type="success">{{ t('factors.staticFactor') }}</el-tag>
          <el-tag v-else type="danger">{{ t('factors.dynamicFactor') }}({{ row.needs_history }})</el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="used_by" :label="t('factors.usedBy')" min-width="75">
        <template #default="{ row }">
          <el-link v-if="usedByCount(row.identifier)" type="primary" @click="showRefs(row.identifier)">{{ usedByCount(row.identifier) }} ↗</el-link>
          <span v-else>0</span>
        </template>
      </el-table-column>
      <el-table-column prop="description" :label="t('common.description')" min-width="160" show-overflow-tooltip />
      <el-table-column prop="params" :label="t('factors.paramsCol')" min-width="120">
        <template #default="{ row }">
          <el-tag v-for="(v, k) in (row.params || {})" :key="k" size="small" style="margin: 2px">{{ k }}={{ v }}</el-tag>
          <span v-if="!row.params || !Object.keys(row.params).length"></span>
        </template>
      </el-table-column>
      <el-table-column prop="actions" :label="t('common.action')" min-width="70" fixed="right">
        <template #default="{ row }">
          <IconBtn size="small" :icon="Edit" :title="t('common.edit')" @click="openEdit(row)" />
        </template>
      </el-table-column>
    </TableShell>

    <!-- 被引用策略列表弹窗(P2-7) -->
    <el-dialog v-model="refsDlg" :title="t('factors.refsTitle', { name: refsFactor })" width="560px">
      <!-- 批17 17A：TableShell 列宽拖拽+持久化 -->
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

    <!-- 编辑弹窗 -->
    <el-dialog v-model="dialogVisible" :title="isEditing ? t('factors.editFactor') : t('factors.createFactor')" width="720px" :close-on-click-modal="false">
      <el-form :model="form" label-width="100px" v-loading="saving">
        <el-form-item :label="t('factors.factorType')">
          <el-radio-group v-model="form.ftype" :disabled="isEditing">
            <el-radio value="bar_factor">{{ t('factors.typeBarFactor') }}</el-radio>
            <el-radio value="dsl">{{ t('factors.typeDsl') }}</el-radio>
            <el-radio value="tick_factor">{{ t('factors.typeTickFactor') }}</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item :label="t('factors.factorName')">
          <el-input v-model="form.name" :disabled="isEditing" />
        </el-form-item>
        <el-form-item :label="t('factors.displayName')">
          <el-input v-model="form.displayName" :placeholder="t('factors.displayNamePh')" />
          <span style="color:var(--text-secondary);font-size:var(--fs-foot)">{{ t('factors.displayNameHint') }}</span>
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
          <JsonInput v-model="form.paramsStr" :rows="2" :placeholder="t('factors.phParams')" />   <!-- 批36b-β：JSON 校验组件（dsl 禁用态由提交侧守卫） -->
        </el-form-item>
        <el-form-item :label="t('factors.historyWindow')">
          <el-input-number v-model="form.needsHistory" :min="0" :step="1" :disabled="form.ftype === 'dsl'" />
          <div style="color: var(--text-secondary); font-size: var(--fs-foot); margin-top: var(--sp-1)">
            {{ form.ftype === 'dsl' ? t('factors.dslHistoryHint') : t('factors.historyHint') }}
          </div>
        </el-form-item>
        <el-form-item :label="t('factors.pvParams')">
          <el-input v-model="preview.symbol" style="width: 150px" placeholder="600000.XSHG" />
          <el-select v-model="preview.freq" style="width: 80px; margin-left: var(--sp-15)">
            <el-option v-for="f in ['1D','1min','5min']" :key="f" :value="f" :label="f" />
          </el-select>
          <el-input-number v-model="preview.bars" :min="20" :max="500" :step="20" style="margin-left: var(--sp-15)" />
        </el-form-item>
        <el-form-item v-if="form.ftype === 'dsl'" :label="t('factors.exprLabel')">
          <div style="width: 100%">
            <DslEditor v-model="form.code" :placeholder="t('factors.dslPlaceholder')" />
            <div style="margin-top: var(--sp-15); font-size: var(--fs-foot); color: var(--el-text-color-secondary)">
              {{ t('factors.dslHint') }}
            </div>
            <div style="margin-top: var(--sp-2); display: flex; gap: 8px; align-items: center">
              <el-button type="success" size="small" @click="previewFactor" :loading="previewing">{{ t('factors.preview') }}</el-button>
              <span style="font-size: var(--fs-foot); color: var(--el-text-color-secondary)">{{ t('factors.dslPreviewHint') }}</span>
            </div>
          </div>
        </el-form-item>
        <el-form-item v-else :label="t('factors.pythonCode')">
          <div style="width: 100%">
            <div style="margin-bottom: var(--sp-2); font-size: var(--fs-foot); color: var(--el-text-color-secondary)">
              {{ t('factors.codeHint') }}
            </div>
            <PythonEditor v-model="form.code" :height="300" />
            <div style="margin-top: var(--sp-2); display: flex; gap: 8px; align-items: center">
              <el-button type="primary" @click="validateCode" :loading="validating">{{ t('factors.validate') }}</el-button>
              <el-button type="success" @click="previewFactor" :loading="previewing">{{ t('factors.preview') }}</el-button>
              <span v-if="codeValid === true" style="color: var(--el-color-success); display: inline-flex; align-items: center; gap: 4px"><el-icon :size="14"><CircleCheckFilled /></el-icon>{{ t('factors.codeValid') }}</span>
              <span v-else-if="codeValid === false" style="color: var(--el-color-danger); display: inline-flex; align-items: center; gap: 4px"><el-icon :size="14"><CircleCloseFilled /></el-icon>{{ codeError }}</span>
            </div>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <!-- 批16 操作收编：试算/删除自行内移入（编辑态才显示） -->
        <div v-if="isEditing" style="display: flex; justify-content: space-between; width: 100%">
          <div>
            <el-button v-if="form.code && !editingRow?.read_only" size="small" @click="previewFactorFor(editingRow)">{{ t('factors.preview') }}</el-button>
            <el-button v-if="editingRow?.read_only" size="small" type="primary" plain @click="onClone(editingRow)">{{ t('factors.clone') }}</el-button>
            <el-button v-else-if="editingRow?.is_custom" size="small" type="danger" plain @click="onDelete(form.name)">{{ t('common.delete') }}</el-button>
          </div>
          <div>
            <el-button @click="dialogVisible = false">{{ t('common.cancel') }}</el-button>
            <el-button v-if="!editingRow?.read_only" type="primary" @click="save" :loading="saving">{{ t('factors.save') }}</el-button>
          </div>
        </div>
        <template v-else>
          <el-button type="primary" @click="dialogVisible = false">{{ t('common.cancel') }}</el-button>
          <el-button type="primary" @click="save" :loading="saving">{{ t('factors.save') }}</el-button>
        </template>
      </template>
    </el-dialog>

    <!-- 链条打磨#5：试算结果抽屉 -->
    <el-drawer v-model="previewVisible" :title="t('factors.previewTitle')" size="50%">
      <div v-if="previewError" style="color: var(--el-color-danger)">{{ previewError }}</div>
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
    </el-drawer>
  </el-card>
</template>

<script setup>
import { ref, computed, onMounted, nextTick } from 'vue'
import { fmtTime } from '../utils/fmtTime'
import { useI18n } from 'vue-i18n'
import { Lock } from '@element-plus/icons-vue'
import { pickLocalized } from '../utils/localized'
import { ElMessage, ElMessageBox } from 'element-plus'
import { getFactorList, createFactor, updateFactor, deleteFactor, cloneFactor, validateFactorCode , apiErr } from '../api'
import JsonInput from '../components/JsonInput.vue'
import api from '../api'
import PythonEditor from '../components/PythonEditor.vue'
import DslEditor from '../components/DslEditor.vue'
import TableShell from '../components/TableShell.vue'
import IconBtn from '../components/IconBtn.vue'
import { Plus, Edit, CircleCheckFilled, CircleCloseFilled } from '@element-plus/icons-vue'

const { t, locale } = useI18n()

// 批213：固定词表显式映射（复用现有 cat* 词条；未收录回退原值）
const DOMAIN_LABEL_KEY = {
  trend: 'catTrend', meanrev: 'catMeanrev', volatility: 'catVolatility',
  volume: 'catVolume', microstructure: 'catMicrostructure',
  fundamental: 'domainFundamental', other: 'catOther',
}
const domainLabel = v => DOMAIN_LABEL_KEY[v] ? t('factors.' + DOMAIN_LABEL_KEY[v]) : v
const TYPE_LABEL_KEY = { bar_factor: 'typeBarFactor', tick_factor: 'typeTickFactor', dsl: 'typeDsl' }
const typeLabel = v => TYPE_LABEL_KEY[v] ? t('factors.' + TYPE_LABEL_KEY[v]) : v
const factors = ref([])
const dialogVisible = ref(false)
const isEditing = ref(false)
const editingRow = ref(null)   // 批16：编辑弹窗 footer 试算/删除条件渲染用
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
  name: '', category: 'custom', description: '', code: DEFAULT_CODE, paramsStr: '{}', needsHistory: 0, displayName: '',
})

const hasCustom = computed(() => factors.value.some(f => f.is_custom))

const load = async () => {
  try {
    const r = await getFactorList()
    factors.value = r.items || []
  } catch (e) { ElMessage.error(t('factors.loadFailed')) }
}

const openCreate = () => {
  isEditing.value = false
  editingRow.value = null
  form.value = { name: '', category: 'custom', description: '', code: DEFAULT_CODE, paramsStr: '{}', needsHistory: 0, ftype: 'bar_factor', displayName: '' }
  codeValid.value = null
  codeError.value = ''
  dialogVisible.value = true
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
    needsHistory: row.needs_history || 0,
    ftype: row.type || 'bar_factor',   // 保留 tick_factor/bar_factor，不硬编码 python
    displayName: (row.name && row.name[locale.value]) || '',
    displayNameLocale: locale.value,   // 冻结打开弹窗时的语言——切界面语言后不串写
    nameVal: row.name || {},   // 保留其他语言键，提交时合并
  }
  codeValid.value = null
  codeError.value = ''
  dialogVisible.value = true
}

const previewing = ref(false)
const previewVisible = ref(false)
const previewData = ref(null)
const strategies = ref([])
const loadStrategies = async () => { try { strategies.value = (await api.get('/strategy')) || [] } catch {} }
onMounted(loadStrategies)
// P2-7（05 §5.5 要点 1）：试算三参数放开——不同标的/频率的行为差异正是研究内容
const preview = ref({ symbol: '600000.XSHG', freq: '1D', bars: 60 })
const previewError = ref('')
const previewChart = ref(null)
const previewFactor = async () => {
  previewing.value = true
  try {
    const res = await api.post('/factors/preview', {
      code: form.value.code, symbol: preview.symbol, freq: preview.freq, bars: preview.bars,
      type: form.value.ftype,
      params: (() => { try { return JSON.parse(form.value.params || '{}') } catch { return {} } })(),
    })
    if (res.error) {
      previewError.value = res.error
      previewData.value = null
    } else {
      previewError.value = ''
      previewData.value = res
      previewVisible.value = true
      await nextTick()
      const echarts = (await import('echarts')).default || (await import('echarts'))
      const chart = echarts.init(previewChart.value)
      const vals = res.values.filter(v => v.value !== null)
      chart.setOption({
        tooltip: { trigger: 'axis' },
        xAxis: { type: 'category', data: vals.map(v => fmtTime.s(v.ts)) },
        yAxis: { type: 'value', scale: true },
        series: [{ type: 'line', data: vals.map(v => v.value), showSymbol: false }],
        grid: { left: 50, right: 20, top: 20, bottom: 30 },
      })
    }
  } catch (e) {
    previewError.value = apiErr(e, String(e))
    previewData.value = null
    previewVisible.value = true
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
  if (!form.value.name) { ElMessage.warning(t('factors.nameRequired')); return }
  saving.value = true
  try {
    let params = {}
    try { params = JSON.parse(form.value.paramsStr || '{}') }
    catch { ElMessage.error(t('factors.paramsInvalid')); saving.value = false; return }
    // 批212：只覆盖当前语言键，保留其他语言；空串=删除该键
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
      needs_history: form.value.needsHistory,
      type: form.value.ftype,
    }
    if (isEditing.value) {
      await updateFactor(form.value.name, data)
      ElMessage.success(t('common.updateSuccess'))
    } else {
      await createFactor(data)
      ElMessage.success(t('common.createSuccess'))
    }
    dialogVisible.value = false
    await load()
  } catch (e) { ElMessage.error(t('common.saveFailed') + ': ' + apiErr(e)) }
  finally { saving.value = false }
}

const onDelete = async (name) => {
  try {
    // wd-20 §2.6：confirm 带被引用数（数据已有——usedByCount）
    const n = usedByCount(name)
    const msg = n ? t('factors.confirmDeleteRef', { name, n }) : t('factors.confirmDelete', { name })
    await ElMessageBox.confirm(msg, t('common.confirm'), { type: n ? 'warning' : undefined })
    await deleteFactor(name)
    ElMessage.success(t('common.deleteSuccess'))
    dialogVisible.value = false   // 盲审A-P2-1：删完关编辑弹窗（防对已删对象再保存）
    await load()
  } catch { /* 取消 */ }
}

const onClone = async (row) => {
  try {
    const { value } = await ElMessageBox.prompt(t('factors.cloneHint'), t('factors.clone'), {
      inputPattern: /^[A-Za-z_][A-Za-z0-9_]*$/, inputErrorMessage: t('factors.nameInvalid'),
    })
    await cloneFactor(row.identifier, { identifier: value })
    ElMessage.success(t('common.createSuccess'))
    dialogVisible.value = false
    await load()
  } catch (e) { if (e !== 'cancel' && e?.message) ElMessage.error(t('common.saveFailed') + ': ' + apiErr(e)) }
}

const strategyUsages = ref([])
const usedByCount = (fname) => strategyUsages.value.filter(names => names.includes(fname)).length
const loadUsages = async () => {
  try {
    const sts = await api.get('/strategy')
    strategyUsages.value = (sts || []).map(s => {
      try { return ((typeof s.factors === 'string' ? JSON.parse(s.factors) : s.factors) || []).map(f => f.name) }
      catch { return [] }
    })
  } catch { strategyUsages.value = [] }
}
onMounted(() => { load(); loadUsages() })

// P2-7(05 §5.5):被引用可点(弹策略列表+各策略权重)+操作列预设因子试算
const refsDlg = ref(false)
const refsList = ref([])
const refsFactor = ref('')
const showRefs = (fname) => {
  refsFactor.value = fname
  refsList.value = (strategies.value || []).filter(st =>
    (st.factors || []).some(f => f.name === fname))
  refsDlg.value = true
}
const previewFactorFor = async (row) => {
  try {
    const res = await api.post('/factors/preview', {
      // W1(盲审 B-P1-2):registry entry 现带 code/type(python 自定义/dsl 通吃;
      // 预置因子无 code 不给试算入口)
      code: row.code || '', type: row.code ? (row.type || 'python') : undefined,
      symbol: preview.value.symbol, freq: preview.value.freq, bars: preview.value.bars,
      params: row.params || {},
    })
    if (res.error) { ElMessage.error(res.error); return }
    previewData.value = res; previewVisible.value = true
  } catch (e) { ElMessage.error(String(e)) }
}
import { ElMessage as _EM } from 'element-plus'

// P2-7(05 §5.5):被引用可点(弹策略列表+各策略权重)+操作列预设因子试算

</script>
