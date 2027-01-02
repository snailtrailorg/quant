import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const read = (p) => readFileSync(new URL('../' + p, import.meta.url), 'utf8')
const locale = read('src/locales/index.js')

// 两新码三语齐全
for (const code of ['CREDENTIAL_CONSUMED', 'CREDENTIAL_ISSUANCE_DENIED']) {
  const hits = locale.split(code).length - 1
  assert.ok(hits >= 3, `${code} 缺三语词条 (hits=${hits})`)
}

// AIChat.vue：query token、delta/done、HTTP 同键预检，退役首帧 auth/[DONE]/res.reply/WS→POST fallback
const ai = read('src/views/AIChat.vue')
assert.ok(ai.includes('/ws/chat?token=${encodeURIComponent(token)}'), 'WS 缺 query token')
assert.ok(ai.includes("api.get('/runbook')"), 'WS 开连前缺同键 HTTP 预检')
assert.ok(ai.includes('data.delta') && ai.includes('data.done'), '缺 delta/done 帧消费')
assert.ok(ai.includes('apiErr('), '缺 {detail, code} → apiErr 本地化')
assert.ok(!ai.includes("type: 'auth'"), '残留首帧 auth')
assert.ok(!ai.includes('[DONE]'), '残留 [DONE] 文本协议')
assert.ok(!ai.includes('res.reply'), '残留 res.reply')
assert.ok(!ai.includes('fallback POST'), '残留 WS→POST fallback')
assert.ok(ai.includes("api.post('/chat'"), '工具查询缺 /api/chat 通道')
assert.ok(ai.includes('conversation_id: conversationId.value'), '缺 conversation_id 续聊传递')
assert.ok(ai.includes('res.conversation_id'), '缺 /api/chat 返回 conversation_id 回填')
assert.ok(ai.includes('streamMode') && ai.includes('!streamMode.value'), '缺默认 /api/chat 续聊 + WS 流式开关')

// router.js chat 同键 + api.js 退役死 chat()
assert.ok(/path:\s*'chat'[^}]*meta:\s*\{\s*perm:\s*'strategy_control'/.test(read('src/router.js')))
assert.ok(!/export const chat\s*=/.test(read('src/api.js')), 'api.js 残留死 chat()')

console.log('test-d35-p04-chat OK')
