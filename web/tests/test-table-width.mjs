// TableShell 列宽验收（真实浏览器）：拖拽→刷新保持、双击回声明宽、缺省总宽合理
// 前置：bash scripts/dev-start.sh start（dev 栈 5173/8000，admin/admin123）
// 用法：cd web && node tests/test-table-width.mjs
import assert from 'node:assert/strict'
import puppeteer from 'puppeteer-core'

const BASE = 'http://127.0.0.1:5173'
const browser = await puppeteer.launch({
  executablePath: '/usr/bin/google-chrome',
  headless: true,
  args: ['--no-sandbox', '--disable-dev-shm-usage'],
})
const pause = ms => new Promise(r => setTimeout(r, ms))
try {
  const page = await browser.newPage()
  await page.setViewport({ width: 1440, height: 900 })
  await page.goto(`${BASE}/login`, { waitUntil: 'networkidle0' })
  const [user, pass] = await page.$$('input')
  await user.type('admin')
  await pass.type('admin123')
  await page.click('button[type=submit]')
  await page.waitForFunction(() => location.pathname !== '/login', { timeout: 20000 })

  const openFactors = async () => {
    await page.goto(`${BASE}/factors`, { waitUntil: 'networkidle0' })
    await page.waitForSelector('.el-table th', { timeout: 20000 })
    await pause(500)
  }
  const widths = () => page.$$eval('.el-table th',
    ths => ths.map(th => Math.round(th.getBoundingClientRect().width)))

  await openFactors()
  const initial = await widths()
  // 缺省列宽按内容下限弹性分配：9 列、总宽落在可用空间内、每列不低于内容下限
  assert.equal(initial.length, 9)
  const total = initial.reduce((a, b) => a + b, 0)
  assert.ok(total >= 900 && total <= 1250, `缺省总宽 ${total}px 超出合理区间`)
  assert.ok(initial[1] >= 145 && initial[6] >= 155, '标识/描述列窄于内容下限')

  // 拖 identifier 列右边界 +70px
  const box = await (await page.$$('.el-table th'))[1].boundingBox()
  const y = box.y + box.height / 2
  await page.mouse.move(box.x + box.width - 2, y)
  await page.mouse.down()
  await page.mouse.move(box.x + box.width + 70, y, { steps: 12 })
  await page.mouse.up()
  await pause(400)
  const dragged = await widths()
  assert.ok(dragged[1] > initial[1] + 40, '拖拽未改变列宽')
  assert.ok(await page.evaluate(() => localStorage.getItem('colw.factors-main')), '拖拽未写入 localStorage')

  await page.reload({ waitUntil: 'networkidle0' })
  await page.waitForSelector('.el-table th', { timeout: 20000 })
  await pause(500)
  const reloaded = await widths()
  assert.equal(reloaded[1], dragged[1], '刷新后列宽未保持（持久化失效）')

  // 双击表头回声明宽（dispatchEvent 避开 puppeteer 双击坐标差异）
  await page.evaluate(() => document.querySelectorAll('.el-table th')[1]
    .dispatchEvent(new MouseEvent('dblclick', { bubbles: true })))
  await pause(300)
  const reverted = await widths()
  assert.equal(reverted[1], initial[1], '双击未回声明宽')
  assert.equal(await page.evaluate(() => localStorage.getItem('colw.factors-main')), '{}', '双击未清存档')

  console.log(`PASS 缺省总宽 ${total}px；拖拽 ${initial[1]}→${dragged[1]} 刷新保持；双击回 ${reverted[1]}`)
} finally {
  await browser.close()
}
