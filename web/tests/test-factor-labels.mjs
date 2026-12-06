// 批213：DOMAIN_LABEL_KEY / TYPE_LABEL_KEY 显式映射——三语言同译 + 未收录回退原值
import assert from 'node:assert/strict'
import fs from 'node:fs'

const src = fs.readFileSync('src/views/Factors.vue', 'utf8')
// 映射表存在且未拼 t('factors.'+v) 的错误路径
assert.match(src, /DOMAIN_LABEL_KEY = \{/)
assert.match(src, /TYPE_LABEL_KEY = \{/)
assert.match(src, /DOMAIN_LABEL_KEY\[v\] \? t\('factors\.args|DOMAIN_LABEL_KEY\[v\] \? t\(/)
assert.ok(!src.includes("t('factors.' + (DOMAIN_LABEL_KEY"), '不得拼未收录 key')
// 三语言词条键齐全（zh/en/zh-tw 各出现一次 adaptDomain/typeBarFactor/typeTickFactor）
const loc = fs.readFileSync('src/locales/index.js', 'utf8')
for (const key of ['adaptDomain', 'typeBarFactor', 'typeTickFactor', 'domainFundamental']) {
  const n = (loc.match(new RegExp(key + ':', 'g')) || []).length +
            (loc.match(new RegExp('"' + key + '":', 'g')) || []).length
  assert.equal(n, 3, key + ' 应三语言各一条，实得 ' + n)
}
console.log('factor labels mapping assertions passed')
