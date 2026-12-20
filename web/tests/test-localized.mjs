// 批212：pickLocalized 三分支——真实 import 调用（非字符串断言）
import assert from 'node:assert/strict'
import { pickLocalized, PICK_ORDER } from '../src/utils/localized.js'

assert.deepEqual(PICK_ORDER, ['zh', 'en', 'zh-tw'])
assert.equal(pickLocalized({ zh: '均线偏离', en: 'MA Deviation' }, 'zh', 'preset_ma_dev'), '均线偏离')
assert.equal(pickLocalized({ zh: '均线偏离', en: 'MA Deviation' }, 'en', 'preset_ma_dev'), 'MA Deviation')
assert.equal(pickLocalized({ zh: '均线偏离', en: 'MA Deviation' }, 'fr', 'preset_ma_dev'), '均线偏离', '第一个非空')
assert.equal(pickLocalized({ 'zh-tw': '均線偏離', en: 'MA' }, 'fr', 'preset_ma_dev'), 'MA', '固定序：en 先于 zh-tw')
assert.equal(pickLocalized({ en: '', zh: '  ' }, 'fr', 'preset_ma_dev'), 'preset_ma_dev', '全空回退 name')
assert.equal(pickLocalized(null, 'zh', 'preset_ma_dev'), 'preset_ma_dev')
console.log('localized 7 assertions passed')

// locale 切换保存用例：冻结 language 写键，不串写
const frozen = { zh: '均线偏离', en: 'MA Deviation' }
const edited = { ...frozen }
edited.en = 'New MA'
assert.equal(pickLocalized(edited, 'zh', 'preset_ma_dev'), '均线偏离', '切英文编辑不覆盖 zh')
assert.equal(pickLocalized(edited, 'en', 'preset_ma_dev'), 'New MA', '英文键被更新')
console.log('locale-switch case passed')
