<template>
  <div>
    <el-card v-if="currentSync" style="margin-bottom: var(--sp-3)">
      <div style="display: flex; align-items: center; gap: 12px">
        <span style="font-size: var(--fs-label); white-space: nowrap">{{ currentSync.name }}</span>
        <el-progress :percentage="Number(progress.pct || 0)" :status="progress.status === 'error' ? 'exception' : ''" style="flex: 1" />
        <span style="font-size: var(--fs-foot); color: var(--text-secondary); white-space: nowrap">
          {{ progress.done || 0 }} / {{ progress.total || 0 }} · {{ progress.current || '' }}
          <span v-if="progress.status === 'error'" style="color: var(--critical)">{{ progress.error }}</span>
        </span>
      </div>
    </el-card>
    <!-- 批166：按数据源分页签（dev 实测分布 tushare 25/binance 4/okx 4/joinquant 1）——任务表过滤渲染 -->
    <TabsShell :tabs="providerTabs" :default-tab="activeProvider" v-slot="sp">
      <!-- D24 §8.2/8.3：页签栏裸放→工作区内容卡（默认阴影+卡头左标题右动作+动作归位）；列宽贴内容(设计 §5) -->
      <ContentCard :title="t('dataManage.syncTasks')">
        <template #actions>
          <ColumnSettings storage-key="cols.sync-config" :columns="syncColDefs" v-model:visible="syncVisible" />
          <RefreshBtn :loading="loading" @refresh="load" />
          <IconBtn size="small" :icon="Filter" :title="t('dataManage.manageTask')" @click="openAdd(sp.tab)" />
        </template>
      <TableShell :data="configsByProvider(sp.tab)" :loading="loading" storage-key="sync-config">
      <el-table-column prop="name" :label="t('dataManage.dataType')" min-width="160" show-overflow-tooltip />
      <el-table-column v-if="colOn('mode')" prop="sync_mode" :label="t('common.mode')" min-width="110" />
      <el-table-column v-if="colOn('schedule')" prop="schedule" :label="t('dataManage.cronSchedule')" min-width="130">
        <template #default="{ row }">
          <el-link type="primary" @click="openCron(row)">{{ row.schedule }}</el-link>
        </template>
      </el-table-column>
      <el-table-column v-if="colOn('trade_day_filter')" prop="trade_day_filter" :label="t('dataManage.tradeDayFilter')" min-width="120">
        <template #default="{ row }">
          <span>{{ row.trade_day_filter }}</span>
        </template>
      </el-table-column>
      <el-table-column v-if="colOn('tushare_api')" prop="tushare_api" :label="t('cols.apiName')" min-width="130" show-overflow-tooltip />
      <el-table-column v-if="colOn('pg_table')" prop="pg_table" :label="t('cols.targetTable')" min-width="130" show-overflow-tooltip />
      <el-table-column v-if="colOn('last_sync_date')" prop="last_sync_date" :label="t('cols.cursorDate')" min-width="110">
        <template #default="{ row }">{{ row.last_sync_date || '-' }}</template>
      </el-table-column>
      <el-table-column v-if="colOn('status')" prop="status" :label="t('common.status')" min-width="90">
        <template #default="{ row }">
          <StatusTag :value="row.status" />
        </template>
      </el-table-column>
      <el-table-column v-if="colOn('last_sync_count')" prop="last_sync_count" :label="t('dataManage.lastSync')" min-width="100">
        <template #default="{ row }">{{ t('dataManage.rowsCount', { n: row.last_sync_count || 0 }) }}</template>
      </el-table-column>
      <el-table-column v-if="colOn('last_sync_ts')" prop="last_sync_ts" :label="t('dataManage.syncTime')" min-width="150">
        <template #default="{ row }">{{ row.last_sync_ts ? fmtTime.s(row.last_sync_ts) : '-' }}</template>
      </el-table-column>
      <el-table-column prop="integrity" :label="t('dataManage.integrityRate')" min-width="130">
        <template #default="{ row }">
          <template v-if="row.integrity">
            <span :style="{ color: row.integrity.pct >= 99 ? 'var(--success)' : row.integrity.pct > 0 ? 'var(--warn-fill)' : 'var(--critical)' }">{{ row.integrity.pct }}%</span>
            <div style="color: var(--text-secondary); font-size: var(--fs-xs)">{{ row.integrity.scanned_at ? fmtTime.s(row.integrity.scanned_at) : '-' }}</div>
          </template>
          <span v-else style="color: var(--text-secondary)">—</span>
        </template>
      </el-table-column>
      <el-table-column v-if="colOn('enabled')" prop="enabled" :label="t('common.enable')" min-width="70">
        <template #default="{ row }">
          <el-switch v-model="row.enabled" @change="onToggle(row)" />
        </template>
      </el-table-column>
      <!-- 操作列：同步+策略回补(按缺口显隐)+全量重建+编辑+管理标的 -->
      <el-table-column prop="actions" :label="t('common.action')" width="200" class-name="action-col">
        <template #default="{ row }">
          <IconBtn size="small" :icon="Refresh" :title="t('dataManage.syncBtn')" @click="onTrigger(row)" :loading="busy(row.id) === 'increment'" :disabled="navReadonly || !!busy(row.id)" />
          <IconBtn v-if="row.integrity && (row.integrity.pct < 100 || row.status !== 'complete')" size="small" :icon="MagicStick"
                   :title="t('dataManage.strategyRepair') + (row.integrity.pct != null ? ' ' + row.integrity.pct + '%' : '')"
                   @click="openRepairDialog(row, 'auto')" :loading="busy(row.id) === 'auto' || busy(row.id) === 'history'" :disabled="navReadonly || row.integrity.stale || !!busy(row.id)" />
          <IconBtn size="small" :icon="RefreshRight" :title="t('dataManage.fullRebuild')" @click="openRepairDialog(row, 'rebuild')" v-if="hasFullRebuild(row.id)" :loading="busy(row.id) === 'rebuild'" :disabled="navReadonly || !!busy(row.id)" />
          <IconBtn size="small" :icon="Edit" :title="t('common.edit')" @click="openCron(row)" />
          <IconBtn size="small" :icon="Setting" :title="t('dataManage.manageSymbols')" @click="goSymbols(row)" v-if="isPerSymbol(row.id)" />
        </template>
      </el-table-column>
      </TableShell>
      </ContentCard>

      <el-card style="margin-top: var(--sp-3)">
        <template #header>
          <div style="display: flex; justify-content: space-between; align-items: center">
            <span>{{ t('dataManage.syncLogs') }}</span>
            <ColumnSettings storage-key="cols.sync-logs" :columns="logColDefs" v-model:visible="logVisible" />
          </div>
        </template>
        <TableShell :data="logsByProvider(sp.tab)" max-height="300" storage-key="sync-logs">
        <el-table-column v-if="logColOn('task')" prop="sync_id" :label="t('dataManage.task')" min-width="120" />
        <el-table-column v-if="logColOn('ts')" prop="ts" :label="t('common.time')" min-width="220">
          <template #default="{ row }">{{ fmtTime.full(row.ts) }}</template>
        </el-table-column>
        <el-table-column v-if="logColOn('mode')" prop="mode" :label="t('common.mode')" min-width="80" />
        <el-table-column v-if="logColOn('pulled')" prop="rows_pulled" :label="t('dataManage.pulled')" min-width="80" />
        <el-table-column v-if="logColOn('saved')" prop="rows_saved" :label="t('dataManage.saved')" min-width="80" />
        <el-table-column v-if="logColOn('duration')" prop="duration_ms" :label="t('dataManage.duration')" min-width="100">
          <template #default="{ row }">{{ row.duration_ms }}ms</template>
        </el-table-column>
        <el-table-column v-if="logColOn('status')" prop="status" :label="t('common.status')" min-width="100">
          <template #default="{ row }">
            <StatusTag :value="row.status" />
          </template>
        </el-table-column>
        <el-table-column v-if="logColOn('trade_day')" prop="trade_day" :label="t('dataManage.tradeDay')" min-width="120">
          <template #header>
            <!-- 裁定 v2：列头 tooltip 说明"92% 行 '-' 属正常"语义（盲审A-P2-7 词条早备未绑） -->
            <el-tooltip :content="t('dataManage.tradeDayGapTip')" placement="top">
              <span class="hdr-hint">{{ t('dataManage.tradeDay') }}</span>
            </el-tooltip>
          </template>
          <template #default="{ row }">
            <span v-if="row.expected_days != null">{{ row.actual_days }}/{{ row.expected_days }}</span>
            <span v-else style="color:var(--text-secondary)">-</span>
          </template>
        </el-table-column>
        <el-table-column v-if="logColOn('gap')" prop="gap" :label="t('dataManage.gap')" min-width="180" show-overflow-tooltip>
          <template #header>
            <el-tooltip :content="t('dataManage.tradeDayGapTip')" placement="top">
              <span class="hdr-hint">{{ t('dataManage.gap') }}</span>
            </el-tooltip>
          </template>
          <template #default="{ row }">
            <span v-if="row.failed_dates" style="color: var(--critical); font-size: var(--fs-foot)">{{ row.failed_dates }}</span>
            <span v-else style="color:var(--text-secondary)">-</span>
          </template>
        </el-table-column>
      </TableShell>
    </el-card>
    </TabsShell>

    <!-- 批166：添加任务弹窗——数据源列显承载方；checkbox 状态=已接入（勾选+禁用），黄标=能力由他源也提供 -->
    <el-dialog v-model="addDialog" :title="t('dataManage.addTask') + ' · ' + addProvider" width="560px">
      <div style="display: flex; justify-content: flex-end; margin-bottom: var(--sp-1)">
        <RowFilter v-model="addFilter" :options="addFilterOptions" :title="t('common.filter')" />
      </div>
      <div v-if="!filteredAddRows.length" style="color: var(--text-secondary); padding: var(--sp-3) 0; text-align: center">{{ t('dataManage.allCapsIn') }}</div>
      <div v-for="r in filteredAddRows" :key="r.sid" class="add-row" :class="{ readonly: r.exists && r.currentProvider !== addProvider }">
        <el-checkbox v-model="r.checked" :disabled="r.exists && r.currentProvider !== addProvider" />
        <span style="flex: 1">{{ r.sid }}</span>
        <span style="width: 90px; font-size: var(--fs-foot); color: var(--text-secondary)">{{ r.currentProvider || '—' }}</span>
      </div>
      <template #footer>
        <el-button @click="addDialog = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :disabled="!addRows.some(r => r.checked !== r.exists || (r.exists && r.currentProvider === addProvider && !r.checked))" @click="submitAdd">{{ t('common.confirm') }}</el-button>
      </template>
    </el-dialog>

    <!-- 编辑弹窗（批16 操作收编：调度+回补进弹窗，删除进 footer；吸收原 cron/回补双弹窗） -->
    <el-dialog v-model="cronDialog" :close-on-click-modal="false" :title="t('dataManage.editTitle')" width="560px">
      <el-form label-width="80px">
        <!-- 批 93：结构化编辑器（频率/时间/重复日）——提交时编译回 cron，库里仍存 cron -->
        <el-form-item :label="t('dataManage.provider')">
          <el-select v-model="cronForm.provider" :disabled="providerOptions(cronRow || {}).length <= 1" style="width: 100%">
            <el-option v-for="p in providerOptions(cronRow || {})" :key="p" :value="p" :label="p" />
          </el-select>
          <div style="font-size: var(--fs-foot); color: var(--text-secondary)">{{ t('dataManage.providerSwitchHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('dataManage.freq')">
          <el-radio-group v-model="cronForm.freq" @change="syncModelToCron">
            <el-radio-button value="scheduled">{{ t('dataManage.freqScheduled') }}</el-radio-button>
            <el-radio-button value="interval">{{ t('dataManage.freqInterval') }}</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <template v-if="cronForm.freq === 'scheduled'">
          <el-form-item :label="t('dataManage.timeLabel')">
            <el-time-select v-model="cronForm.time" start="00:00" step="00:05" end="23:55"
                            style="width: 100%" @change="syncModelToCron" />
          </el-form-item>
          <el-form-item :label="t('dataManage.repeatDays')">
            <el-select v-model="cronForm.days" multiple collapse-tags style="width: 100%"
                       :placeholder="t('cronText.everyDay')" @change="syncModelToCron">
              <el-option v-for="d in 7" :key="d" :value="d" :label="wdName(d, t)" />
            </el-select>
          </el-form-item>
        </template>
        <el-form-item v-else-if="cronForm.freq === 'interval'" :label="t('dataManage.intervalMin')">
          <el-select v-model="cronForm.minutes" style="width: 100%" @change="syncModelToCron">
            <el-option v-for="m in [5, 10, 15, 30, 60, 120, 240, 1440]" :key="m"
                       :value="m" :label="t('cronText.everyNMin', { n: m })" />
          </el-select>
        </el-form-item>
        <el-form-item v-else label="Cron">
          <!-- raw 兜底：表达式超出图形编辑器表达范围（如 0 9 1 1 *）→ 原文编辑，绝不锁死 -->
          <el-input v-model="cronForm.schedule" placeholder="30 16 * * 1-5" />
          <div class="cron-raw-hint">{{ t('dataManage.cronRawHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('dataManage.tpl')">
          <el-button v-for="tpl in cronTemplates" :key="tpl.expr" size="small" text type="primary" @click="applyTemplate(tpl)">{{ tpl.label }}</el-button>
        </el-form-item>
        <el-form-item :label="t('dataManage.cronPreview')">
          <code class="cron-code">{{ cronForm.schedule || '-' }}</code>
        </el-form-item>
        <el-form-item :label="t('dataManage.tradeDay')">
          <el-select v-model="cronForm.trade_day_filter" style="width: 100%">
            <el-option value="none" :label="t('dataManage.filterNone')" />
            <el-option value="workday" :label="t('dataManage.filterWorkday')" />
            <el-option value="trade_day" :label="t('dataManage.filterTradeDay')" />
          </el-select>
        </el-form-item>
        <!-- 批 99：门由「形态标签 sync_mode」改判「能力真源 supports_backfill」——
             该键 = 后端 handler 是否真消费 backfill_from（sync_config 列，迁移 0131）。
             旧门两个方向都错：trade_cal(sync_mode=full) 该有入口却没有（prod 回补链第一环卡死）；
             pool_data(incremental) 不该有却渲染了假按钮（点了只跑常规增量、还报成功）。 -->
        <el-form-item :label="t('dataManage.retentionDays')">
          <el-input-number v-model="cronForm.retention_days" :min="1" :max="3650" style="width: 100%" />
          <div class="cron-raw-hint">{{ t('dataManage.retentionDaysHint') }}</div>
        </el-form-item>
        <template v-if="cronForm.supports_backfill">
          <el-divider style="margin: var(--sp-1) 0 var(--sp-3)" />
          <el-form-item :label="t('dataManage.backfillFrom')">
            <div style="display: flex; gap: 8px; width: 100%">
              <!-- el-date-picker 组件级校验天然只出合法日期（value-format=YYYYMMDD 对齐后端契约）；
                   下限＝retention（保留策略下界）——早于它的请求上游无数据 / 我们主动不保留 -->
              <el-date-picker v-model="cronForm.date" type="date" value-format="YYYYMMDD"
                              :disabled-date="backfillDisabledDate" :clearable="false" style="flex: 1" />
              <el-button type="warning" :disabled="!cronForm.date" @click="submitBackfill">{{ t('symbol.backfill') }}</el-button>
            </div>
            <div class="cron-raw-hint" v-if="cronForm.retention">{{ t('dataManage.retentionHint', { date: cronForm.retention }) }}</div>
          </el-form-item>
        </template>
      </el-form>
      <template #footer>
        <el-button type="danger" @click="onDelete(cronRow)" v-if="role === 'admin'" :disabled="navReadonly">{{ t('common.delete') }}</el-button>
        <el-button @click="cronDialog = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" @click="saveCron" :disabled="navReadonly">{{ t('common.save') }}</el-button>
      </template>
    </el-dialog>

    <!-- 统一修复确认框（三页复用组件）：打开即告知耗时，确认即提交 -->
    <RepairDialog v-model="repairDlg.open" :sid="repairDlg.row?.id || ''" :symbol="repairDlg.row?.id || ''"
                  :temporal="repairDlg.temporal" :busy="!!busy(repairDlg.row?.id)"
                  @submit="onConfirmRepair" @close="v => repairDlg.open = v" />
  </div>
</template>

<script setup>
import ContentCard from '../components/ContentCard.vue'
import StatusTag from '../components/StatusTag.vue'
import ColumnSettings from '../components/ColumnSettings.vue'
import TableShell from '../components/TableShell.vue'
import TabsShell from '../components/TabsShell.vue'   // 批166：源页签壳
import RefreshBtn from '../components/RefreshBtn.vue'
import IconBtn from '../components/IconBtn.vue'
import RowFilter from '../components/RowFilter.vue'   // 批166：添加弹窗行筛选
import { Refresh, RefreshRight, Setting, Edit, Plus, Filter, MagicStick } from '@element-plus/icons-vue'
import { fmtTime } from '../utils/fmtTime'
import { cronToModel, modelToCron, describeCron, wdName } from '../utils/cronText'   // 批170：周名 helper 单一来源（原在此复制第二份数组）
import { ref, computed, onMounted, onUnmounted, inject } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useRouter } from 'vue-router'
import api, { meOnce, submitJob as submitJobApi, getJobProgress, apiErr } from '../api'
import RepairDialog from '../components/RepairDialog.vue'

const { t, te } = useI18n()
const navReadonly = inject('navReadonly', ref(false))
const router = useRouter()
const configs = ref([])
// 批166：源页签（provider distinct 稳定序；计数走 TabsShell badge）
const _PROVIDER_ORDER = ['tushare', 'binance', 'okx', 'joinquant', 'xtp']
const activeProvider = ref('tushare')
const providerTabs = computed(() => {
  const present = [...new Set(configs.value.map(c => c.provider || 'tushare'))]
  const ordered = _PROVIDER_ORDER.filter(p => present.includes(p)).concat(present.filter(p => !_PROVIDER_ORDER.includes(p)))
  // provider 页签 label 走 interfaces.provider.* 真源（中文名），缺失回退技术名（t(技术名) 回显自身）——
  // 与 InterfacesCard.providerLabel 同模式。src_* 旧键的值是 provider 原文，翻译结果等于没翻译。
  return ordered.map(p => ({ key: p, i18nKey: te('interfaces.provider.' + p) ? 'interfaces.provider.' + p : p,
                             badge: String(configs.value.filter(c => (c.provider || 'tushare') === p).length) }))
})
const configsByProvider = p => configs.value.filter(c => (c.provider || 'tushare') === p)
// 批166：日志按源拆分（log.sync_id → config.id → provider；未知 id 归「其他」不丢行）
const logsByProvider = p => {
  const ids = new Set(configsByProvider(p).map(c => c.id))
  return logs.value.filter(l => ids.has(l.sync_id))
}
// 批166：添加任务——该源能力三态（已接入/他源也提供/可添加）；重复能力显式提示
const addDialog = ref(false)
const addProvider = ref('')
const addRows = ref([])
const openAdd = (p) => {
  addProvider.value = p
  addFilter.value = []
  const caps = (providers.value[p] || []).map(String)
  const cfgById = new Map(configs.value.map(c => [String(c.id), c]))
  addRows.value = caps.map(sid => {
    const cfg = cfgById.get(sid)
    const mine = cfg && (cfg.provider || 'tushare') === p
    return { sid, exists: !!cfg, enabled: !!cfg && cfg.enabled !== false,
            checked: !!cfg && cfg.enabled !== false, currentProvider: cfg ? (cfg.provider || 'tushare') : '' }
  })
  addDialog.value = true
}
const addFilter = ref([])
const addFilterOptions = computed(() => [
  { value: 'addable', label: t('dataManage.fAddable') },
  { value: 'mine', label: t('dataManage.fMine') },
  { value: 'others', label: t('dataManage.fOthers') },
])
const filteredAddRows = computed(() => {
  if (!addFilter.value.length) return addRows.value
  const match = r => {
    if (r.exists) return r.currentProvider === addProvider.value ? addFilter.value.includes('mine') : addFilter.value.includes('others')
    return addFilter.value.includes('addable')
  }
  return addRows.value.filter(match)
})
const submitAdd = async () => {
  const toCreate = addRows.value.filter(r => !r.exists && r.checked).map(r => r.sid)
  const toEnable = addRows.value.filter(r => r.exists && r.currentProvider === addProvider.value && !r.enabled && r.checked).map(r => r.sid)
  const toDisable = addRows.value.filter(r => r.exists && r.currentProvider === addProvider.value && r.enabled && !r.checked).map(r => r.sid)
  if (!toCreate.length && !toEnable.length && !toDisable.length) { addDialog.value = false; return }
  if (toDisable.length) {
    try {
      await ElMessageBox.confirm(t('dataManage.removeTaskConfirm', { n: toDisable.length }), t('common.confirm'), { type: 'warning' })
    } catch { return }
  }
  try {
    if (toCreate.length) await api.post('/sync/config', { provider: addProvider.value, items: toCreate.map(s => ({ sid: s, name: s })) })
    for (const sid of toEnable) await api.post(`/sync/config/${sid}`, { enabled: true })
    if (toDisable.length) await api.delete('/sync/config', { data: { provider: addProvider.value, ids: toDisable } })
    addDialog.value = false; ElMessage.success(t('common.success')); load()
  } catch (e) { ElMessage.error(t('common.failed')) }
}
const logs = ref([])
const providers = ref({})   // {provider: [sync_ids]} 能力矩阵（26 号收尾批 C provider 下拉数据源）
const loading = ref(false)
const currentSync = ref(null)  // 当前异步同步任务 {sid, name, task_id}
const progress = ref({})
let pollTimer = null
const role = ref(localStorage.getItem('role') || 'viewer')
// 批27-24：role 双源统一——删除钮显隐改 /auth/me（DB role，降级即时生效），
// localStorage 快照仅作首帧兜底；对齐 MainLayout 同源
meOnce().then(me => { if (me?.role) role.value = me.role })
const _pollingActive = ref(false)
const busyBySid = ref({})  // 按 sid 记当前 temporal：同步/回补/全量按钮各自转，互不串
const busy = id => busyBySid.value[id] || ''
const setRowStatus = (id, status) => { configs.value = configs.value.map(c => c.id === id ? { ...c, status } : c) }

// 批16 列显示配置（新列默认隐）：colDefs 不含名称/操作两锁定列
const syncColDefs = computed(() => [
  { key: 'provider', label: t('dataManage.provider') },
  { key: 'mode', label: t('common.mode') },
  { key: 'schedule', label: t('dataManage.cronSchedule') },
  { key: 'trade_day_filter', label: t('dataManage.tradeDayFilter') },
  { key: 'status', label: t('common.status') },
  { key: 'last_sync_count', label: t('dataManage.lastSync') },
  { key: 'last_sync_ts', label: t('dataManage.syncTime') },
  { key: 'enabled', label: t('common.enable') },
  { key: 'tushare_api', label: t('cols.apiName'), hidden: true },
  { key: 'pg_table', label: t('cols.targetTable'), hidden: true },
  { key: 'last_sync_date', label: t('cols.cursorDate'), hidden: true },
])
const syncVisible = ref([])
const colOn = k => syncVisible.value.includes(k)

// 批17 同步日志表列显示配置：交易日/缺口默认隐（92% 行 '-' 属正常，按需展开）
const logColDefs = computed(() => [
  { key: 'task', label: t('dataManage.task') },
  { key: 'ts', label: t('common.time') },
  { key: 'mode', label: t('common.mode') },
  { key: 'pulled', label: t('dataManage.pulled') },
  { key: 'saved', label: t('dataManage.saved') },
  { key: 'duration', label: t('dataManage.duration') },
  { key: 'status', label: t('common.status') },
  { key: 'trade_day', label: t('dataManage.tradeDay'), hidden: true },
  { key: 'gap', label: t('dataManage.gap'), hidden: true },
])
const logVisible = ref([])
const logColOn = k => logVisible.value.includes(k)

const PER_SYMBOL_IDS = ['astock_daily', 'listed_fund_daily', 'cb_daily', 'astock_minute', 'astock_minute_5min']
// 全量重建能力＝per-symbol 族 + crypto perp（sync_all 均支持；批量侧无 per-symbol 维度不显示）
// 分钟族 sid（*_1min/_15min）不走 job 契约的 rebuild（submit.py 正则拒绝，per-api 3600s 超任务时限）
// ——不纳入全量重建按钮，避免点了必 400 的死按钮。
const FULL_REBUILD_IDS = [...PER_SYMBOL_IDS, 'binance_perp_daily', 'binance_perp_hourly',
  'okx_perp_daily', 'okx_perp_hourly']
const isPerSymbol = id => PER_SYMBOL_IDS.includes(id)
const hasFullRebuild = id => FULL_REBUILD_IDS.includes(id)
const goSymbols = row => router.push(`/data-manage/${row.id}`)

const load = async () => {
  loading.value = true
  try {
    // 批9 内存治理：三源互不依赖→并发（原串行=耗时相加，慢机上 10s+ 的主因之一）
    const [cfg, lg, caps] = await Promise.all([
      api.get('/sync/config'),
      api.get('/sync/log'),
      api.get('/datasource/capabilities'),
    ])
    // 批 91：停用任务不显示残留 last_status（concept_sync 停采后 last_status='failed' 恒留
    // ⇒ 界面永远挂一个红「失败」，让人误以为系统有病）。disabled 优先于 last_status。
    configs.value = cfg.map(c => ({
      ...c,
      status: c.enabled === false ? 'disabled' : (c.last_status ?? 'idle'),
      _prevSchedule: c.schedule, _prevFilter: c.trade_day_filter,
    }))
    logs.value = lg
    providers.value = caps.providers || {}
  } finally { loading.value = false }
}

const providerOptions = row => Object.keys(providers.value).filter(p => (providers.value[p] || []).includes(row.id))
const changeProvider = async (row, newProvider) => {
  if (!newProvider || newProvider === (row.provider || 'tushare')) return
  try {
    await ElMessageBox.confirm(
      t('dataManage.providerSwitchConfirm', { sid: row.name, provider: newProvider }),
      t('dataManage.providerSwitch'), { type: 'warning' })
  } catch { return }   // 取消
  try {
    // 批27-23：后端事务化（原子：改 provider+删旧数据一次提交）→ 前端只两步（切换→全历史重建）
    const r = await api.post(`/sync/switch-provider/${row.id}`, { provider: newProvider })
    if (r.status !== 'success') throw new Error(r.error || 'switch failed')
    await submitJobApi({ sid: row.id, action: 'rebuild', scope: 'dataset' })   // 重建走统一作业端点
    ElMessage.success(t('dataManage.providerSwitched'))
    await load()
  } catch (e) { ElMessage.error(apiErr(e, t('common.saveFailed'))) }
}
const onScheduleChange = async (row) => {
  // H10（01 §3.2）：表内裸输入不再直写库——confirm+取消回滚旧值（弹窗化编辑留 P3-4）
  const prev = { schedule: row._prevSchedule ?? row.schedule, filter: row._prevFilter ?? row.trade_day_filter }
  try {
    await ElMessageBox.confirm(
      t('dataManage.confirmSchedule', { name: row.name, cron: row.schedule }), t('common.confirm'), { type: 'warning' })
  } catch {
    row.schedule = prev.schedule; row.trade_day_filter = prev.filter   // 回滚,表内值还原
    return
  }
  try {
    await api.post(`/sync/config/${row.id}`, { schedule: row.schedule, enabled: row.enabled, trade_day_filter: row.trade_day_filter })
    row._prevSchedule = row.schedule; row._prevFilter = row.trade_day_filter
    ElMessage.success(t('dataManage.scheduleUpdated', { name: row.name }))
  } catch (e) {
    row.schedule = prev.schedule; row.trade_day_filter = prev.filter
    ElMessage.error(t('dataManage.scheduleUpdateFailed'))
  }
}
const onToggle = async (row) => {
  // 批27-17：失败回滚开关态——UI 与 DB 不脱节（开关先翻转 optimistic）
  try {
    await api.post(`/sync/config/${row.id}`, { schedule: row.schedule, enabled: row.enabled })
    ElMessage.success(`${row.name} ${row.enabled ? t('common.enabled') : t('common.disabled')}`)
  } catch (e) {
    row.enabled = !row.enabled
    ElMessage.error(apiErr(e, t('common.failed')))
  }
}

// 异步同步完成提示（适配轮询 progress 结果，用 failed_dates_count）
const notifyResult = (row, p, prefix) => {
  if (p.status === 'error') { ElMessage.error(t('dataManage.syncFailedMsg', { name: prefix, error: p.error || '' })); return }
  // 状态说人话：cancelled=用户取消；skipped=已追平（游标≥today），不再伪装成"拉取0 入库0"
  if (p.status === 'cancelled') { ElMessage.info(`${prefix}: ${p.note || t('dataManage.cancelled')}`); return }
  if (p.status === 'skipped') {
    ElMessage.info(p.note
      ? `${prefix}: ${p.note}`
      : (row.last_sync_date
        ? t('dataManage.syncUpToDate', { name: prefix, date: row.last_sync_date })
        : t('dataManage.syncUpToDateNoDate', { name: prefix })))
    return
  }
  let msg = t('dataManage.syncResultMsg', { name: prefix, pulled: p.rows_pulled || 0, saved: p.rows_saved || 0 })
  if (p.expected_days) msg += t('dataManage.tradeDayPart', { actual: p.actual_days, expected: p.expected_days })
  if (p.failed_dates_count) msg += t('dataManage.gapPart', { n: p.failed_dates_count })
  // 批 171d-A：截断反馈——clamped 提示 + 续跑入口（容错：坏 JSON/缺键静默不示）。
  try {
    const cl = typeof p.clamped === 'string' ? JSON.parse(p.clamped) : p.clamped
    if (cl && cl.span && p.next_from) {
      msg += t('dataManage.clampedSpan', { next: p.next_from })
      ElMessageBox.confirm(msg, t('dataManage.clampedTitle'), {
        confirmButtonText: t('dataManage.clampedResume', { next: p.next_from }),
        cancelButtonText: t('common.cancel'), type: 'info',
      }).then(async () => {
        setRowStatus(row.id, 'running')
        try {
          const r = await submitJobApi({ sid: row.id, action: 'backfill', scope: 'dataset', target: { window: { from: p.next_from } } })
          if (r.status === 'submitted') startPoll(row, t('dataManage.backfillTaskName', { name: row.name, value: p.next_from }), r.job_id)
          else { notifyResult(row, r, t('dataManage.backfillTaskName', { name: row.name, value: p.next_from })); setRowStatus(row.id, 'idle') }
        } catch { ElMessage.error(t('dataManage.submitFailed')); setRowStatus(row.id, 'idle') }
      }).catch(() => {})
      return
    }
  } catch { /* clamped 坏 JSON：静默不示（171 fail-open 留痕在后端日志） */ }
  ElMessage[p.failed_dates_count ? 'warning' : 'success'](msg)
}

// 轮询统一作业进度（V2：path 参数即 job_id，轮询 /api/sync/jobs/{job_id}/progress）
// repairMode=true（回补/全量）时不写 row.status——避免同步按钮误转，loading 由 busyBySid 管
// payload=本次提交载荷，awaiting_input 采纳执行时复用其 scope/target 重新提交
const startPoll = (row, name, task_id, onFinish = null, repairMode = false, payload = null) => {
  stopPoll()
  _pollingActive.value = true
  currentSync.value = { sid: row.id, name, task_id }
  let idleTicks = 0
  pollTimer = setInterval(async () => {
    try {
      const p = await getJobProgress(task_id)
      progress.value = p
      if (p.status === 'running' || p.status === 'queued') {
        // queued=已入队未领取（生命周期真源），与 running 同为进行中，继续轮询
        if (!repairMode) setRowStatus(row.id, 'running')  // 回补模式：只让回补按钮转，同步按钮不动
        idleTicks = 0
      } else if (p.status === 'idle') {
        if (++idleTicks > 15) {
          stopPoll()
          if (onFinish) onFinish()
          ElMessage.warning(t('dataManage.pollTimeout', { name }))
          currentSync.value = null; progress.value = {}; setRowStatus(row.id, 'idle')
        }
      } else if (p.status === 'stale') {
        // 批 157 步4盲审（A/B 同撞）：stale=锁已释放但进度键未收尾（任务被杀/中断）——
        // 不是成功。二次确认（防释锁到写终态的 ms 级瞬态误报）后定性。
        await new Promise(r => setTimeout(r, 1500))
        const p2 = await getJobProgress(task_id)
        if (p2.status !== 'stale') return   // 瞬态：下轮轮询自然走正常分支
        stopPoll()
        if (onFinish) onFinish()
        ElMessage.warning(name + ': ' + (p2.stale_reason || t('dataManage.staleFallback')))
        currentSync.value = null; progress.value = {}
        setRowStatus(row.id, 'idle')
        await load()
      } else if (p.status === 'awaiting_input') {
        // V2：系统判定全量/超预算不可自动——停轮询，展示计划摘要让用户决定
        stopPoll()
        const plan = p.plan || {}
        const detail = t('dataManage.planSummary', {
          calls: plan.api_calls ?? 0, rows: plan.rows ?? 0, reason: plan.reason || '',
        })
        ElMessageBox.confirm(t('dataManage.awaitingConfirm') + '\n' + detail, name, {
          confirmButtonText: t('dataManage.adoptAndRun'),
          cancelButtonText: t('dataManage.changeAction'),
          distinguishCancelAndClose: true, type: 'warning',
        }).then(async () => {
          // 采纳执行：复用 submitJob 端点，带 confirm_token 重新提交
          try {
            const rr = await submitJobApi({
              sid: row.id, action: 'auto-repair', confirm_token: p.confirm_token,
              scope: (payload && payload.scope) || 'dataset',
              ...(payload && payload.target ? { target: payload.target } : {}),
            })
            if (rr.status === 'submitted') startPoll(row, name, rr.job_id, onFinish, repairMode, payload)
            else { if (onFinish) onFinish(); notifyResult(row, rr, name) }
          } catch (e) { if (onFinish) onFinish(); ElMessage.error(apiErr(e, t('common.failed'))) }
        }).catch((action) => {
          // V2：改为显式动作≠回到 auto-repair（那会 can_auto 再 false→死循环）。
          // 主界面已有增量/回补/全量三个显式按钮——释放 busy 后提示用户直接选。
          // close（点 X）同样必须释放 busy，否则该行按钮永久 loading。
          if (onFinish) onFinish()
          if (action === 'cancel') ElMessage.info(t('dataManage.chooseExplicitAction'))
        })
        return
      } else {
        stopPoll()
        if (onFinish) onFinish()
        notifyResult(row, p, name)
        currentSync.value = null; progress.value = {}
        if (!repairMode) setRowStatus(row.id, 'idle')
        await load()
      }
    } catch (e) { /* ignore 单次轮询失败 */ }
  }, 2000)
}
const stopPoll = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null }; _pollingActive.value = false }

// 策略回补（批205）：按系统建议路由三接口；作用域/成本明示，逐标的串行不新建端点
// 统一作业提交（重构 §4 M9）：四入口合一；轻操作一键，重操作走 RepairDialog 确认。
// busyBySid 按 temporal 绑定——回补转回补钮、全量转全量钮、同步转同步钮，互不串。
const submitJob = async (row, payload, nameKey, busyTemporal) => {
  if (_pollingActive.value) return
  busyBySid.value = { ...busyBySid.value, [row.id]: busyTemporal }
  const release = () => {
    const m = { ...busyBySid.value }; delete m[row.id]; busyBySid.value = m
  }
  try {
    const r = await submitJobApi(payload)
    if (r.status === 'submitted') {
      startPoll(row, nameKey, r.job_id, release, busyTemporal !== 'increment', payload)
    } else {
      release(); ElMessage.success(t('status.submitted')); await load()
    }
  } catch (e) {
    release(); ElMessage.error(apiErr(e, t('common.failed')))
  }
}

// 轻操作：增量一键提交
const onTrigger = (row) => submitJob(
  row,
  { sid: row.id, action: 'sync', scope: 'dataset' },
  t('dataManage.syncTaskName', { name: row.name }), 'increment')

// 重操作：统一确认框（打开零评估请求），确认后提交
const repairDlg = ref({ open: false, row: null, temporal: 'auto', from: '' })
const openRepairDialog = (row, temporal) => {
  if (_pollingActive.value) return
  repairDlg.value = { open: true, row, temporal, from: '' }
}
const onConfirmRepair = () => {
  const { row, temporal, from } = repairDlg.value
  if (!row) return
  repairDlg.value = { ...repairDlg.value, open: false }
  // UI temporal 仅作弹窗意图；V2 payload 统一改 action（auto→auto-repair / rebuild→rebuild / history→backfill）
  const action = temporal === 'auto' ? 'auto-repair' : temporal === 'rebuild' ? 'rebuild' : 'backfill'
  const payload = { sid: row.id, action, scope: 'dataset' }
  if (from) payload.target = { window: { from } }
  const nameKey = temporal === 'rebuild' ? t('dataManage.fullRebuild') : t('dataManage.strategyRepair')
  submitJob(row, payload, nameKey, temporal)
}

// 编辑弹窗内回补：打开确认框，带 history 区间
const submitBackfill = () => {
  const { id, date } = cronForm.value
  const row = configs.value.find(c => c.id === id)
  if (!row || !date) return
  cronDialog.value = false
  repairDlg.value = { open: true, row, temporal: 'history', from: date }
}

const onDelete = async (row) => {
  try {
    await ElMessageBox.confirm(t('dataManage.confirmDeleteAll', { name: row.name }), t('task.highRiskConfirm'), { type: 'warning' })
    await api.delete(`/sync/data/${row.id}`)
    ElMessage.success(t('dataManage.dataDeleted'))
    cronDialog.value = false
    await load()
  } catch {}
}
onMounted(load)
onUnmounted(stopPoll)

// 编辑弹窗（批16 操作收编，吸收原 Cron 弹窗；footer 删除用的行对象按 id 反查）
const cronDialog = ref(false)
const cronForm = ref({ id: '', name: '', sync_mode: '', schedule: '', trade_day_filter: 'none', date: '',
                       freq: 'scheduled', time: '09:00', days: [], minutes: 15,
                       supports_backfill: false, retention: null, retention_days: null, provider: '' })
const _cronProvider0 = ref('')   // 批166：打开时快照——保存时 diff 触发切源流
const cronRow = computed(() => configs.value.find(c => c.id === cronForm.value.id))
const cronTemplates = [
  { label: t('dataManage.tplDaily'), expr: '30 16 * * 1-5' },
  { label: t('dataManage.tplMorning'), expr: '0 9 * * 1-5' },
  { label: t('dataManage.tplWeekly'), expr: '0 9 * * 1' },
]
// 批 93：结构化模型 ⇄ cron（schedule 仍是保存的真源；raw 档不回编译）
const syncModelToCron = () => {
  const f = cronForm.value
  if (f.freq !== 'raw') f.schedule = modelToCron({ freq: f.freq, time: f.time, days: f.days, minutes: f.minutes })
}
const applyTemplate = (tpl) => {
  const m = cronToModel(tpl.expr)
  Object.assign(cronForm.value, {
    freq: m.freq, time: m.time || '09:00', days: m.days || [], minutes: m.minutes || 15,
    ...(m.freq === 'raw' ? { schedule: tpl.expr } : {}),
  })
  syncModelToCron()
}
const openCron = (row) => {
  const d = new Date(); d.setDate(d.getDate() - 30)   // 回补默认起始：30 天前
  const m = cronToModel(row.schedule || '')
  cronForm.value = { id: row.id, name: row.name, sync_mode: row.sync_mode, schedule: row.schedule || '',
                     trade_day_filter: row.trade_day_filter || 'none', date: d.toISOString().slice(0, 10).replace(/-/g, ''),
                     freq: m.freq, time: m.time || '09:00', days: m.days || [], minutes: m.minutes || 15,
                     // 批 99：能力真源（后端 /sync/config 返回）——门与日期下限都由它决定
                     // 批 108·步 3：下限列由 start_floor 换为 retention（一列三义已拆正名）
                     supports_backfill: row.supports_backfill === true,
                     retention: row.retention || null,
                     // 批 158：滚动保留窗（天，null=不裁；与 retention 起点地板正交）
                     retention_days: row.retention_days ?? null,
                     provider: row.provider || 'tushare' }
  _cronProvider0.value = cronForm.value.provider
  cronDialog.value = true
}
// 批 99／批 108·步 3：回补日期下限＝`retention`（保留策略下界，YYYYMMDD）。早于它的请求
// 上游必空返回（源界）或我们主动不保留（策略）——都属纯空调用（对齐「不机械空跑」立法）；
// 未声明（null）则不设下限。拆出纯函数便于复刻单测（组件无测试框架）；floor=null/非法长度＝不设下限。
const floorDisabled = (dTs, floor, nowTs) => {
  if (dTs > nowTs) return true
  if (!floor || String(floor).length !== 8) return false
  return dTs < new Date(+String(floor).slice(0, 4), +String(floor).slice(4, 6) - 1,
                        +String(floor).slice(6, 8)).getTime()
}
const backfillDisabledDate = (d) => floorDisabled(d.getTime(), cronForm.value.retention, Date.now())
const saveCron = async () => {
  // 批166：源变更先走切源确认（清空重建），取消则整体不保存
  if (cronForm.value.provider && cronForm.value.provider !== _cronProvider0.value) {
    const row = cronRow.value
    if (row) {
      const ok = await changeProvider(row, cronForm.value.provider).then(() => true).catch(() => false)
      if (!ok) return
      _cronProvider0.value = cronForm.value.provider
    }
  }
  try {
    // 批27-16：透传原 enabled——编辑停用行的 cron 不再被强制启用
    // 批 158：retention_days 随存（滚动保留窗——清道夫每轮实时读，改小即清多余数据）
    await api.post(`/sync/config/${cronForm.value.id}`, { schedule: cronForm.value.schedule, enabled: cronForm.value.enabled, trade_day_filter: cronForm.value.trade_day_filter, retention_days: cronForm.value.retention_days ?? null })
    cronDialog.value = false; ElMessage.success(t('common.success')); load()
  } catch { ElMessage.error(t('common.failed')) }
}
</script>
<style scoped>
/* 设计 §5 操作列：按按钮数预留 200px、内容 nowrap 不换行（中英文都不折行） */
:deep(.action-col) .cell { white-space: nowrap; }
.add-row { display: flex; align-items: center; gap: var(--sp-2); padding: var(--sp-1) 0; border-bottom: 1px solid var(--border-weak); }
.add-row.readonly { opacity: 0.55; }   /* 他源承载=行只读（视觉灰化；checkbox 已禁用） */
/* 列头 tooltip 提示可交互（虚线下划线=hover 有说明） */
.hdr-hint { cursor: help; border-bottom: 1px dashed var(--text-secondary); }
</style>
