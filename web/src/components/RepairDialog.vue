<template>
  <!-- 统一修复确认框（重构 §4 M8）：三页复用；打开即告知耗时，确认即提交，零评估请求 -->
  <el-dialog :model-value="modelValue" :title="title" width="520px"
             @update:model-value="v => emit('close', v)" :close-on-click-modal="false">
    <div class="repair-notice">
      <el-alert type="info" :closable="false">
        {{ t('dataManage.repairConfirmLong') }}
      </el-alert>
    </div>
    <el-descriptions v-if="symbol" :column="1" border size="small" style="margin-top: var(--sp-3)">
      <el-descriptions-item :label="t('common.symbol')">{{ symbol }}</el-descriptions-item>
      <el-descriptions-item v-if="name" :label="t('common.name')">{{ name }}</el-descriptions-item>
    </el-descriptions>
    <template #footer>
      <el-button @click="emit('close', false)">{{ t('common.cancel') }}</el-button>
      <el-button type="primary" :loading="busy" @click="emit('submit')">{{ t('dataManage.strategyRepair') }}</el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { useI18n } from 'vue-i18n'
const props = defineProps({
  modelValue: { type: Boolean, default: false },
  sid: { type: String, default: '' },
  context: { type: String, default: 'dataset' },  // dataset|symbol|integrity
  symbol: { type: String, default: '' },
  name: { type: String, default: '' },
  temporal: { type: String, default: 'auto' },    // auto|history|rebuild（系统全权时为 auto）
  busy: { type: Boolean, default: false },
})
const emit = defineEmits(['submit', 'close'])
const { t } = useI18n()
const title = props.temporal === 'rebuild' ? t('dataManage.fullRebuild') : t('dataManage.strategyRepair')
</script>

<style scoped>
.repair-notice { margin-bottom: var(--sp-2); }
</style>
