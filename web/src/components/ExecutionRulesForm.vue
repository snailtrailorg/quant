<template>
  <div>
    <el-form-item :label="t('execRules.execTiming')">
      <el-select :model-value="modelValue.exec_timing ?? ''" @update:model-value="v => set('exec_timing', v)" style="width: 230px">
        <el-option :label="t('execRules.timingAuto')" value="" />
        <el-option :label="t('execRules.timingImmediate')" value="immediate" />
        <el-option :label="t('execRules.timingNextOpen')" value="next_open" />
        <el-option :label="t('execRules.timingNextVwap')" value="next_vwap" />
      </el-select>
      <template v-if="modelValue.exec_timing === 'next_vwap'">
        <el-input-number :model-value="modelValue.exec_vwap_min ?? 5" @update:model-value="v => set('exec_vwap_min', v)"
                         :min="1" :max="60" :step="1" style="width: 130px; margin-left: var(--sp-2)" />
        <span style="margin-left: var(--sp-15); color: var(--text-secondary); font-size: var(--fs-foot)">{{ t('execRules.minutesUnit') }}</span>
      </template>
      <span style="margin-left: var(--sp-2); color: var(--text-secondary); font-size: var(--fs-foot)">{{ t('execRules.timingHint') }}</span>
    </el-form-item>
    <el-form-item :label="t('execRules.volumeType')">
      <el-select :model-value="modelValue.volume_type" @update:model-value="v => set('volume_type', v)" style="width: 230px">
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
      <el-select :model-value="modelValue.price_type" @update:model-value="v => set('price_type', v)" style="width: 230px">
        <el-option :label="t('execRules.limit')" value="LIMIT" />
        <el-option :label="t('execRules.market')" value="MARKET" />
      </el-select>
    </el-form-item>
    <el-form-item :label="t('execRules.validity')">
      <el-select :model-value="modelValue.order_validity" @update:model-value="v => set('order_validity', v)" style="width: 230px">
        <el-option :label="t('execRules.day')" value="DAY" />
        <el-option :label="t('execRules.gtc')" value="GTC" />
      </el-select>
      <span style="margin-left: var(--sp-2); color: var(--text-secondary); font-size: var(--fs-foot)">{{ t('execRules.gtcHint') }}</span>
    </el-form-item>
    <el-form-item :label="t('execRules.marketDefault')">
      <el-button link type="primary" size="small" @click="emit('reset')">{{ t('execRules.resetDefault') }}</el-button>
      <span v-if="market" style="margin-left: var(--sp-2); color: var(--text-secondary); font-size: var(--fs-foot)">{{ t('execRules.marketHint', { market }) }}</span>
    </el-form-item>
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