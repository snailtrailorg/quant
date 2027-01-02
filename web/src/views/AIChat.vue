<template>
  <el-card style="height: calc(100vh - 140px); display: flex; flex-direction: column">
    <template #header>
      <div style="display: flex; justify-content: space-between; align-items: center">
        <span>{{ t('chat.title') }}</span>
        <div style="display: flex; align-items: center; gap: var(--sp-2)">
          <el-switch v-model="streamMode" active-text="流式" />
          <el-tag>{{ t('chat.tag') }}</el-tag>
        </div>
      </div>
    </template>
    <div class="chat-body" ref="body">
      <div v-for="(msg, i) in messages" :key="i" :class="['msg', msg.role]">
        <!-- P2-12（05 §5.9）：Markdown 渲染——量化回复必含代码与表格，纯文本不可读 -->
        <div class="bubble md" v-html="renderMd(msg.content)"></div>
      </div>
      <div v-if="loading" class="msg assistant"><div class="bubble">{{ streamingText || t('chat.thinking') }}</div></div>
    </div>
    <div class="chat-input">
      <el-input
        v-model="input" :placeholder="t('chat.ph')" type="textarea" :rows="2"
        @keydown.enter.exact.prevent="onSend" :disabled="loading">
        <template #append>
          <el-button v-if="!loading" type="primary" @click="onSend" :icon="Promotion">{{ t('chat.send') }}</el-button>
          <el-button v-else type="warning" @click="onStop">{{ t('chat.stopGen') }}</el-button>
        </template>
      </el-input>
      <div style="margin-top: var(--sp-2)">
        <el-button type="primary" @click="quick(t('chat.qPosition'))">{{ t('chat.qPosition') }}</el-button>
        <el-button type="primary" @click="quick(t('chat.qPnl'))">{{ t('chat.qPnl') }}</el-button>
        <el-button type="primary" @click="quick(t('chat.qStatus'))">{{ t('chat.qStatus') }}</el-button>
      </div>
    </div>
  </el-card>
</template>

<script setup>
import { ref, nextTick, onUnmounted } from 'vue'
import { useI18n } from 'vue-i18n'
import { Promotion } from '@element-plus/icons-vue'
import api, { apiErr } from '../api'
import { isLoginExpired401 } from '../auth401.js'

const { t } = useI18n()
const messages = ref([
  { role: 'assistant', content: t('chat.greeting') }
])
const input = ref('')
const loading = ref(false)
const sending = ref(false)
const body = ref(null)
const streamingText = ref('')
const conversationId = ref(null)
// 默认 /api/chat（工具 + conversation_id 续聊）；流式开关切 /ws/chat 零工具纯文本流
const streamMode = ref(false)
let ws = null

const scroll = () => nextTick(() => { if (body.value) body.value.scrollTop = body.value.scrollHeight })

const esc = (x) => String(x).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
const renderMd = (src) => {
  const parts = String(src ?? '').split(/```/)
  return parts.map((seg, i) => {
    if (i % 2 === 1) return `<pre class="md-code">${esc(seg.replace(/^\w*\n/, ''))}</pre>`
    let h = esc(seg)
      .replace(/`([^`\n]+)`/g, '<code>$1</code>')
      .replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
    const outRows = []
    let tbl = []
    const flush = () => { if (tbl.length) { outRows.push('<table class="md-tab">' + tbl.join('') + '</table>'); tbl = [] } }
    for (const line of h.split('\n')) {
      if (line.trim().startsWith('|') && line.trim().endsWith('|')) {
        tbl.push('<tr>' + line.trim().slice(1, -1).split('|').map(c => `<td>${c.trim()}</td>`).join('') + '</tr>')
      } else { flush(); outRows.push(line) }
    }
    flush()
    return outRows.join('<br>')
  }).join('')
}
const onStop = () => { try { ws?.close() } catch {} loading.value = false }
onUnmounted(() => { if (ws) { ws.close(); ws = null } })

const fail = (e) => {
  console.error('[D35 P0-4 chat]', e)
  const code = e?.code
  if (e?.status === 401 || e?.statusCode === 401) {
    if (code && isLoginExpired401(code)) { localStorage.removeItem('token'); window.location.href = '/login' }
  }
  messages.value.push({ role: 'assistant', content: apiErr(e, t('chat.failed')) })
}

const openStream = (token, text, retries = 2) => new Promise((resolve, reject) => {
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
  let done = false
  let attempt = 0
  let businessError = null
  const start = () => {
    ws = new WebSocket(`${protocol}//${location.host}/ws/chat?token=${encodeURIComponent(token)}`)
    ws.onopen = () => {
      ws.send(JSON.stringify({ content: text, conversation_id: conversationId.value }))
    }
    ws.onmessage = (e) => {
      let data
      try { data = JSON.parse(e.data) } catch { done = true; resolve(false); return }
      if (data && (data.detail || data.code)) { businessError = data; done = true; try { ws?.close() } catch {}; return }
      if (data && data.done) { done = true; resolve(true); return }
      if (data && typeof data.delta === 'string') { streamingText.value += data.delta; scroll() }
    }
    ws.onerror = () => { console.error('[D35 P0-4 chat] WS 传输错误') }
    ws.onclose = (ev) => {
      if (businessError) { reject(businessError); return }
      if (done) { resolve(true); return }
      // 1006 仅作传输层有界重试；绝不把缺码喂 isLoginExpired401
      if (ev.code === 1006 && attempt < retries) {
        attempt += 1
        setTimeout(start, 300 * attempt)
        return
      }
      console.error('[D35 P0-4 chat] WS 关闭', ev.code)
      resolve(false)
    }
    setTimeout(() => { if (!done) { try { ws?.close() } catch {} } }, 60000)
  }
  start()
})

// 工具查询走 /api/chat（M14/M16 五只读工具 + conversation_id 续聊），非 WS 失败回退
const sendTool = async (text) => {
  const res = await api.post('/chat', { content: text, conversation_id: conversationId.value })
  if (res && typeof res.conversation_id === 'string') conversationId.value = res.conversation_id
  return res?.content || ''
}

const onSend = async (opts = {}) => {
  const text = input.value.trim()
  if (!text || sending.value) return
  const token = localStorage.getItem('token')
  if (!token) { fail({ detail: t('chat.failed') }); return }
  sending.value = true
  messages.value.push({ role: 'user', content: text })
  input.value = ''
  loading.value = true
  streamingText.value = ''
  scroll()
  try {
    if (opts.tool || !streamMode.value) {
      const reply = await sendTool(text)
      messages.value.push({ role: 'assistant', content: reply || t('chat.failed') })
    } else {
      if (!window.WebSocket) { fail({ detail: t('chat.failed') }); return }
      // 浏览器读不到 WS 握手拒绝体：开 WS 前经同键 HTTP GET /api/runbook 预检取 {detail, code}
      try { await api.get('/runbook') } catch (e) { fail(e); return }
      const ok = await openStream(token, text)
      if (ok && streamingText.value) {
        messages.value.push({ role: 'assistant', content: streamingText.value })
        streamingText.value = ''
      } else if (!ok) {
        throw new Error('WS 流未完成')
      }
    }
  } catch (e) {
    fail(e)
  } finally {
    loading.value = false
    sending.value = false
    scroll()
  }
}
const quick = q => { input.value = q; onSend({ tool: true }) }
</script>

<style scoped>
.chat-body { flex: 1; overflow-y: auto; padding: var(--sp-3); background: var(--bg-canvas); border-radius: 4px; }
.msg { margin-bottom: var(--sp-3); display: flex; }
.msg.user { justify-content: flex-end; }
.msg.assistant { justify-content: flex-start; }
.bubble { max-width: 70%; padding: var(--sp-25) var(--sp-4); border-radius: 10px; line-height: 1.5; white-space: pre-wrap; word-break: break-word; }
.msg.user .bubble { background: var(--brand-600); color: #fff; }
.msg.assistant .bubble { background: var(--bg-surface); color: var(--text-primary); border: 1px solid var(--border-weak); }
.chat-input { margin-top: var(--sp-3); }
/* P2-12：Markdown 渲染样式（v-html 需 :deep）——批24 盲审A-P1-1：原位于 style 块外被 SFC 静默丢弃（自 671375f 起死码），本批归位块内使其生效 */
.bubble.md :deep(pre.md-code) { background: #1e2430; color: #e6eaf2; padding: var(--sp-25); border-radius: 6px; overflow-x: auto; font-family: var(--font-num); font-size: var(--fs-foot); }
.bubble.md :deep(code) { background: rgba(31, 79, 216, 0.08); padding: 1px var(--sp-1); border-radius: 3px; font-family: var(--font-num); }
.bubble.md :deep(table.md-tab) { border-collapse: collapse; margin: var(--sp-15) 0; }
.bubble.md :deep(table.md-tab td) { border: 1px solid var(--border-weak); padding: 3px var(--sp-2); font-size: var(--fs-foot); }
</style>
