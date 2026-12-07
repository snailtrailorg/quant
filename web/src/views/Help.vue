<template>
  <el-container style="height: 100vh; background: var(--bg-canvas)">
    <el-aside width="200px" style="background: var(--bg-surface); border-right: 1px solid var(--border-weak); padding: var(--sp-3) 0">
      <div style="font-weight: 600; padding: var(--sp-2) var(--sp-4) var(--sp-3); color: var(--brand-600)">{{ t('help.title') }}</div>
      <el-menu :default-active="topic" @select="onSelect" style="border-right: none; --el-menu-item-height: 40px">
        <el-menu-item v-for="tp in TOPICS" :key="tp.key" :index="tp.key">
          <el-icon><Document /></el-icon>{{ tp.label() }}
        </el-menu-item>
      </el-menu>
    </el-aside>
    <el-main v-loading="loading" style="padding: var(--sp-5) var(--sp-6); overflow-y: auto">
      <article class="help-md" v-html="html"></article>
      <el-empty v-if="!loading && !html" :description="t('help.empty')" />
    </el-main>
  </el-container>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { Document } from '@element-plus/icons-vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'
import api, { apiErr } from '../api'
import { ElMessage } from 'element-plus'

const { t, locale } = useI18n()
const route = useRoute()
const router = useRouter()
const TOPICS = [
  { key: 'index', label: () => t('help.index') },
  { key: 'factors', label: () => t('help.factors') },
  { key: 'strategy', label: () => t('help.strategy') },
  { key: 'backtest', label: () => t('help.backtest') },
  { key: 'live', label: () => t('help.live') },
  { key: 'programming', label: () => t('help.programming') },
]
const topic = computed(() => TOPICS.some(x => x.key === route.query.topic) ? route.query.topic : 'index')
const loading = ref(false)
const html = ref('')

marked.setOptions({ gfm: true, breaks: true })

const load = async () => {
  loading.value = true
  html.value = ''
  try {
    const d = await api.get(`/help/${topic.value}`)
    html.value = DOMPurify.sanitize(marked.parse(d.content || ''))
  } catch (e) {
    ElMessage.error(apiErr(e, t('help.loadFailed')))
  } finally {
    loading.value = false
  }
}
const onSelect = (key) => router.replace({ query: { topic: key } })
onMounted(load)
watch([topic, locale], load)
</script>

<style scoped>
.help-md :deep(h1) { font-size: var(--fs-page); color: var(--brand-600); margin: var(--sp-4) 0 var(--sp-3); }
.help-md :deep(h2) { font-size: var(--fs-card); margin: var(--sp-5) 0 var(--sp-2); border-bottom: 1px solid var(--border-weak); padding-bottom: var(--sp-2); }
.help-md :deep(h3) { font-size: var(--fs-label); margin: var(--sp-4) 0 var(--sp-2); }
.help-md :deep(p), .help-md :deep(li) { line-height: 1.7; font-size: var(--fs-body); }
.help-md :deep(pre) { background: var(--bg-surface); padding: var(--sp-3); border-radius: 6px; overflow-x: auto; }
.help-md :deep(code) { font-family: monospace; }
.help-md :deep(table) { border-collapse: collapse; width: 100%; margin: var(--sp-3) 0; }
.help-md :deep(th), .help-md :deep(td) { border: 1px solid var(--border-weak); padding: var(--sp-2) var(--sp-3); text-align: left; font-size: var(--fs-foot); }
.help-md :deep(th) { background: var(--bg-surface); }
.help-md :deep(a) { color: var(--brand-600); }
</style>
