<template>
  <!-- V2-5：数据检查页——sid 页签做顶级（单级 TabsShell；quality 页签整链删） -->
  <!-- v-if=tabs.length：异步加载完再挂载 TabsShell，否则 initial() 读空 tabs → sessionStorage 记忆失效（审稿 P2-1） -->
  <TabsShell v-if="tabs.length" :tabs="tabs" default-tab="" memory-key="datacheck.sid-tab" v-slot="sp">
    <DataIntegrity v-if="sp.tab" :sid="sp.tab" :freq="freqOf(sp.tab)" />
  </TabsShell>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import TabsShell from '../components/TabsShell.vue'
import DataIntegrity from './DataIntegrity.vue'
import { getCheckableSids } from '../api'

// 页签从注册真源派生（checkable-sids 端点），label 用 market_key 走 i18n——禁硬编码、禁中文 name
const tabs = ref([])
const freqOf = (sid) => tabs.value.find(x => x.key === sid)?.freq || '1D'
onMounted(async () => {
  try {
    const list = await getCheckableSids() || []
    // 保留 freq 供 DataIntegrity 用（不再前端写死 '1D'——审稿 P2-2）
    tabs.value = list.map(x => ({ key: x.sid, i18nKey: x.market_key, freq: x.freq }))
  } catch {
    tabs.value = []
  }
})
</script>
