// 因子类型标签映射——三语言同译 + 未收录回退原值（适配域概念已删除）
import assert from 'node:assert/strict'
import fs from 'node:fs'

const src = fs.readFileSync('src/views/Factors.vue', 'utf8')
assert.ok(!src.includes('DOMAIN_LABEL_KEY'), '适配域映射应已删除')
assert.match(src, /TYPE_LABEL_KEY = \{/)
assert.ok(!src.includes("t('factors.' + (TYPE_LABEL_KEY"), '不得拼未收录 key')
const loc = fs.readFileSync('src/locales/index.js', 'utf8')
for (const key of ['typeBarFactor', 'typeTickFactor']) {
  const n = (loc.match(new RegExp(key + ':', 'g')) || []).length +
            (loc.match(new RegExp('"' + key + '":', 'g')) || []).length
  assert.equal(n, 3, key + ' 应三语言各一条，实得 ' + n)
}
for (const key of ['adaptDomain', 'adaptCategory', 'domainFundamental']) {
  assert.ok(!loc.includes(key), key + ' 应已删除')
}
console.log('factor labels mapping assertions passed')
