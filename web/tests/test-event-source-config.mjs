// 批232：策略/因子事件源配置前端守门（source/trigger_on/max_age/input/window/错误码三语）
import assert from 'node:assert/strict'
import fs from 'node:fs'

const strat = fs.readFileSync('src/views/Strategy.vue', 'utf8')
const factors = fs.readFileSync('src/views/Factors.vue', 'utf8')
const loc = fs.readFileSync('src/locales/index.js', 'utf8')

for (const token of ['sourceOptionsFor', 'trigger_on', 'max_age_ms', 'factorSlotSummary', 'triggerSourceOptions']) {
  assert.ok(strat.includes(token), 'Strategy.vue 缺 ' + token)
}
assert.ok(!strat.includes('bar_30min'), 'Strategy.vue 不应出现 bar_30min')
assert.match(strat, /const FREQ_OPTIONS = \['bar_1min', 'bar_5min', 'bar_15min', 'bar_1h', 'bar_4h'\]/)
assert.ok(!factors.includes('bar_30min'), 'Factors.vue 不应出现 bar_30min')
for (const token of ['form.input', 'form.window', 'inputOptions', 'tick_orderbook']) {
  assert.ok(factors.includes(token), 'Factors.vue 缺 ' + token)
}
for (const key of ['inputSource', 'window', 'triggerOn', 'triggerAny', 'sourceRequired', 'triggerRequired']) {
  const n = (loc.match(new RegExp(key + ':', 'g')) || []).length +
            (loc.match(new RegExp('"' + key + '":', 'g')) || []).length
  assert.equal(n, 3, key + ' 应三语言各一条，实得 ' + n)
}
for (const key of ['FACTOR_SOURCE_REQUIRED', 'FACTOR_SOURCE_INVALID', 'FACTOR_SOURCE_VIOLATION',
  'FACTOR_WINDOW_INVALID', 'FACTOR_NEEDS_DEPRECATED', 'STRATEGY_TRIGGER_REQUIRED',
  'STRATEGY_TRIGGER_INVALID', 'TICK_NOT_BACKTESTABLE', 'TICK_LIVE_REQUIRES_HISTORICAL_REPLAY',
  'FREQ_INVALID']) {
  const n = (loc.match(new RegExp(key + ':', 'g')) || []).length +
            (loc.match(new RegExp('"' + key + '":', 'g')) || []).length
  assert.equal(n, 3, key + ' 错误码应三语言各一条，实得 ' + n)
}
console.log('event source config UI assertions passed')
