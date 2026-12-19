<template>
  <div>
    <el-form-item :label="t('execRules.volumeType')">
      <el-select :model-value="modelValue.volume_type" @update:model-value="v => set('volume_type', v)" style="width: 190px">
        <el-option :label="t('execRules.shares')" value="SHARES" />
        <el-option :label="t('execRules.percent')" value="PERCENT" />
        <el-option :label="t('execRules.allIn')" value="ALL_IN" />
      </el-select>
      <template v-if="modelValue.volume_type === 'SHARES'">
        <el-input-number :model-value="modelValue.volume" @update:model-value="v => set('volume', v)"
                         :min="0.0001" :step="1" style="width: 140px; margin-left: var(--sp-2)" />
        <span style="margin-left: var(--sp-15); color: var(--text-secondary); font-size: var(--fs-foot)">{{ t('execRules.volumeUnit') }}</span>
      </template>
      <template v-else-if="modelValue.volume_type === 'PERCENT'">
        <el-input-number :model-value="modelValue.volume_pct" @update:model-value="v => set('volume_pct', v)"
                         :min="0.01" :max="100" :step="1" style="width: 140px; margin-left: var(--sp-2)" />
        <span style="margin-left: var(--sp-15); color: var(--text-secondary); font-size: var(--fs-foot)">%</span>
      </template>
      <span v-else style="margin-left: var(--sp-2); color: var(--text-secondary); font-size: var(--fs-foot)">{{ t('execRules.allInHint') }}</span>
    </el-form-item>
    <el-form-item :label="t('execRules.priceType')">
      <el-select :model-value="modelValue.price_type" @update:model-value="v => set('price_type', v)" style="width: 190px">
        <el-option :label="t('execRules.limit')" value="LIMIT" />
        <el-option :label="t('execRules.market')" value="MARKET" />
      </el-select>
    </el-form-item>
    <el-form-item :label="t('execRules.validity')">
      <el-select :model-value="modelValue.order_validity" @update:model-value="v => set('order_validity', v)" style="width: 190px">
        <el-option :label="t('execRules.day')" value="DAY" />
        <el-option :label="t('execRules.gtc')" value="GTC" />
      </el-select>
      <span style="margin-left: var(--sp-2); color: var(--text-secondary); font-size: var(--fs-foot)">{{ t('execRules.gtcHint') }}</span>
    </el-form-item>
    <div style="padding-left: var(--sp-5); margin-bottom: var(--sp-2); font-size: var(--fs-foot); color: var(--text-secondary)">
      <el-button link type="primary" size="small" @click="emit('reset')">{{ t('execRules.resetDefault') }}</el-button>
      <span v-if="market" style="margin-left: var(--sp-2)">{{ t('execRules.marketHint', { market }) }}</span>
    </div>
  </div>
</template>

<script setup>
import { useI18n } from 'vue-i18n'
const { t } = useI18n()
const props = defineProps({
  modelValue: { type: Object, required: true },
  market: { type: String, default: '' },
})
const emit = defineEmits(['update:modelValue', 'reset'])
const set = (k, v) => emit('update:modelValue', { ...props.modelValue, [k]: v })
</script>