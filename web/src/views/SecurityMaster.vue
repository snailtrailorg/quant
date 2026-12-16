<template>
  <!-- 批 56a·M1：标的属性查询页（只读——主档+时变时间线+时段表；29 号 §四面三件套）。
       批 88：自集成中心 security tab 迁入数据管理页（域对齐——security_master 是数据域真源，非集成配置）。 -->
  <div>
    <el-card style="margin-bottom: var(--sp-3)">
      <div style="display: flex; gap: 8px; align-items: center">
        <el-input v-model="symbol" :placeholder="t('interfaces.secPh')" style="width: 260px"
                  @keyup.enter="load" clearable />
        <el-button type="primary" @click="load" :loading="loading">{{ t('interfaces.secSearch') }}</el-button>
      </div>
    </el-card>

    <el-alert v-if="errMsg" type="warning" :title="errMsg" show-icon :closable="false"
              style="margin-bottom: var(--sp-3)" />

    <template v-if="data">
      <el-card style="margin-bottom: var(--sp-3)">
        <template #header><span style="font-weight: 600">{{ t('interfaces.secTitle') }}</span></template>
        <el-descriptions :column="4" border size="small">
          <el-descriptions-item :label="t('interfaces.secColName')">{{ data.attr.name || '—' }}</el-descriptions-item>
          <el-descriptions-item label="Code">{{ data.attr.vt_symbol }}</el-descriptions-item>
          <el-descriptions-item :label="t('interfaces.secColMarket')">{{ t('interfaces.market' + cap(data.attr.market)) }}</el-descriptions-item>
          <el-descriptions-item :label="t('interfaces.secColExchange')">{{ data.attr.exchange }}</el-descriptions-item>
          <el-descriptions-item :label="t('interfaces.secColCategory')">{{ catLabel(data.attr.category) }}</el-descriptions-item>
          <el-descriptions-item :label="t('interfaces.secColIndustry')">{{ data.attr.industry || '—' }}</el-descriptions-item>
          <el-descriptions-item :label="t('interfaces.secColMultiplier')">
            <span>{{ data.attr.multiplier }}</span>
            <el-tooltip :content="t('interfaces.secMultiplierTip')" placement="top">
              <el-icon style="margin-left: var(--sp-1); color: var(--text-secondary)"><InfoFilled /></el-icon>
            </el-tooltip>
          </el-descriptions-item>
          <el-descriptions-item :label="t('interfaces.secColTick')">{{ data.attr.tick_size }}</el-descriptions-item>
          <el-descriptions-item :label="t('interfaces.secColPhase')">{{ data.attr.trade_phase }}</el-descriptions-item>
        </el-descriptions>
      </el-card>

      <el-card style="margin-bottom: var(--sp-3)">
        <template #header><span style="font-weight: 600">{{ t('interfaces.secTimelineTitle') }}</span></template>
        <el-timeline v-if="data.states.length" style="padding-left: var(--sp-1)">
          <el-timeline-item v-for="(s, i) in data.states" :key="i" :timestamp="s.effective_from" placement="top">
            <el-tag size="small" style="margin-right: var(--sp-15)">{{ s.kind }}</el-tag>
            <code style="font-size: var(--fs-foot)">{{ JSON.stringify(s.value) }}</code>
          </el-timeline-item>
        </el-timeline>
        <div v-else class="empty-note">{{ t('interfaces.secTimelineEmpty') }}</div>
        <div v-if="data.states_truncated" class="empty-note" style="padding-top: 0">
          {{ t('interfaces.secStatesTruncated') }}
        </div>
      </el-card>

      <el-card>
        <template #header><span style="font-weight: 600">{{ t('interfaces.secSessionsTitle') }}</span></template>
        <!-- 批 56a 盲审修：TableShell 壳（29 号 §一第四铁律——新页表格禁裸 el-table） -->
        <TableShell :data="data.sessions" storage-key="security-sessions" size="small">
          <el-table-column prop="phase" :label="t('interfaces.secSesPhase')" min-width="130"
                           :formatter="(r) => phaseLabel(r.phase)" />
          <el-table-column prop="start" :label="t('interfaces.secSesStart')" min-width="90" />
          <el-table-column prop="end" :label="t('interfaces.secSesEnd')" min-width="90" />
        </TableShell>
      </el-card>
    </template>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { InfoFilled } from '@element-plus/icons-vue'
import api, { apiErr } from '../api'
import TableShell from '../components/TableShell.vue'
import { ElMessage } from 'element-plus'

const { t, te } = useI18n()
const symbol = ref('')
const data = ref(null)
const loading = ref(false)
const errMsg = ref('')

const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s)

const CAT_KEYS = {
  Stock: 'interfaces.catStock', Etf: 'interfaces.catEtf', Convertible: 'interfaces.catConvertible',
  Fund: 'interfaces.catFund', Reits: 'interfaces.catReits', Perp: 'interfaces.catPerp',
}
const catLabel = (category) => {
  const key = CAT_KEYS[cap(category)]
  return key && te(key) ? t(key) : category
}

const PHASE_KEYS = {
  Pre: 'interfaces.secPhPre', Auction: 'interfaces.secPhAuction', Open: 'interfaces.secPhOpen',
  Lunch: 'interfaces.secPhLunch', CloseAuct: 'interfaces.secPhCloseAuct', PostFix: 'interfaces.secPhPostFix',
}

// 阶段枚举→用户可读名（snake_case→camelCase 键；词条缺 key 回退原值——防未来新枚举裸奔）
const phaseLabel = (phase) => {
  const camel = String(phase).split('_').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join('')
  const key = PHASE_KEYS[camel] || `interfaces.secPh${camel}`
  return te(key) ? t(key) : phase
}

const load = async () => {
  if (!symbol.value.trim()) return
  loading.value = true
  errMsg.value = ''
  data.value = null
  try {
    data.value = await api.get(`/security/${symbol.value.trim()}`)
  } catch (e) {
    const code = e?.response?.data?.code
    if (code === 'SECURITY_NOT_FOUND') errMsg.value = t('interfaces.secEmpty', { sym: symbol.value.trim() })
    else ElMessage.error(apiErr(e))
  } finally { loading.value = false }
}
</script>

<style scoped>
.empty-note { color: var(--text-secondary); padding: var(--sp-4) 0; text-align: center; font-size: var(--fs-foot); }
</style>
