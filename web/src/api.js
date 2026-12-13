import axios from 'axios'
import i18n from './i18n'

const api = axios.create({ baseURL: '/api', timeout: 30000 })
// 批32 A-P0-1：数组参数序列化为重复键（level=ERROR&level=WARN）——axios 缺省带方括号
// （level[]=?）FastAPI list[str] 收不到=筛选静默失效；实例级统一，四处调用零适配
api.defaults.paramsSerializer = { indexes: null }

// 请求拦截：带 token
api.interceptors.request.use(config => {
  const token = localStorage.getItem('token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

// 响应拦截：401 跳登录
api.interceptors.response.use(
  res => res.data,
  err => {
    if (err.response?.status === 401) {
      localStorage.removeItem('token')
      window.location.href = '/login'
    }
    return Promise.reject(err.response?.data || err)
  }
)

// 错误码本地化：后端返回 code 时显示 err.<CODE> 翻译（N 语言），无映射回落 detail/消息
// 批 71：params 插值通道——词条 {max} 占位与后端配置值联动（无占位词条多传参数 vue-i18n 自动忽略，存量零回归）
export function apiErr(e, fallback = '') {
  const g = i18n.global
  if (e?.code && g.te('err.' + e.code)) return g.t('err.' + e.code, e?.params || {})
  // 批37（用户裁定）：裸英文错误串不上屏——后端默认 404 与 axios 网络层错误双语化
  if (e?.detail === 'Not Found' || e?.message === 'Not Found')
    return g.t('common.apiNotFound')
  const m = /^Request failed with status code (\d+)$/.exec(e?.message || '')
  if (m) return g.t('common.httpError', { code: m[1] })
  return e?.detail || e?.message || fallback
}

export default api

export const login = (username, password) =>
  api.post('/auth/login', { username, password })

// W6 修(运维菜单真凶):meOnce 原居 router.js,经 `import('../router')` 动态导入时
// chunk 拆分下 meOnce 导出丢失(undefined→TypeError 被静默吞→perms 恒空→权限门控
// 菜单组全隐)——落户 api.js(无环),router/MainLayout/Reconcile 一律静态导入
let _mePromise = null
export const meOnce = () => (_mePromise ??= getMe().catch(() => { _mePromise = null; return null }))
export const resetMeCache = () => { _mePromise = null }

export const getMe = () => api.get('/auth/me')

export const getDataIntegrity = (freq, page = 1, size = 200) => api.get('/data-integrity', { params: { freq, page, size } })
// 批205：扫描持久化 + 策略回补
export const scanDataIntegrity = freq => api.post('/data-integrity/scan', null, { params: { freq } })
export const getIntegrityGaps = (symbol, freq) => api.get('/data-integrity/gaps', { params: { symbol, freq } })

export const getDataSourceUsage = () => api.get('/data-source-usage')

// H12（01 P0#7）：双重编码回填契约统一——api 层反序列化 factors/aggregator/params，
// 字符串化 JSON 不再泄漏到视图（策略页直取对象/因子页防御 parse 并存的历史分叉在此收敛）
const _parseIfStr = v => {
  if (typeof v !== 'string' || !v) return v ?? null
  try { return JSON.parse(v) } catch { return null }
}
export const getStrategies = async () => (await api.get('/strategy')).map(s => ({
  ...s,
  factors: _parseIfStr(s.factors) || [],
  aggregator: _parseIfStr(s.aggregator) || {},
  params: _parseIfStr(s.params) || {},
}))
export const startStrategy = id => api.post(`/strategy/${id}/start`)
export const stopStrategy = id => api.post(`/strategy/${id}/stop`)

export const getAstockSelection = date => api.get('/astock/selection', { params: { date } })

export const getRiskState = () => api.get('/risk/state')
export const riskHalt = () => api.post('/risk/halt')
export const riskResume = () => api.post('/risk/resume')
// 批 171n/171o：急停补全（accounts=勾选集缺省全部；全平 CONFIRM 强确认在页面）
export const riskCancelAll = (accounts) => api.post('/risk/cancel-all', accounts ? { accounts } : {})
export const riskCloseAll = (accounts) => api.post('/risk/close-all', { confirm: 'CONFIRM', ...(accounts ? { accounts } : {}) })
export const getRiskExposure = () => api.get('/risk/exposure')
// 批 171s：急停终局清单——零内容 SSE 信号帧 emergency_close_final 触发重拉，清单只走鉴权端点
export const getRiskCloseResult = (reqId) => api.get('/risk/close-result/' + encodeURIComponent(reqId))
export const getRiskCloseResultsRecent = () => api.get('/risk/close-result/recent')
// 批187（v11）：进度看板——进行中任务/逐单进展/取消（统一处置状态卡片）
export const getRiskActive = () => api.get('/risk/active')
export const getRiskProgress = (reqId) => api.get('/risk/progress/' + encodeURIComponent(reqId))
export const riskCancel = (reqIds) => api.post('/risk/cancel', { req_ids: reqIds })

// 批23：审计批量删（{ids:[int]} / {all:true}，后端留痕 audit_delete）
export const getUsers = () => api.get('/user')
export const createUser = (username, password, role) =>
  api.post('/user', { username, password, role })

export const getNotifications = (status = 'active', limit = 50) => api.get('/notifications', { params: { status, limit } })
// 批28-3：deleteNotifications 退役（NotificationTable 删除后 UI 无消费；后端 /notifications/delete 端点保留——require_perm 保护，UI 孤儿无害）
export const listSmtpProviders = () => api.get('/smtp-providers')
export const createSmtpProvider = (data) => api.post('/smtp-providers', data)
export const updateSmtpProvider = (id, data) => api.post(`/smtp-providers/${id}`, data)
export const deleteSmtpProvider = (id) => api.delete(`/smtp-providers/${id}`)
export const reorderSmtpProviders = (ids) => api.post('/smtp-providers/reorder', { ids })   // 批47：多通道 failover（旧 /smtp-config 单实例端点退役）
export const sendTestEmail = (data) => api.post('/email/test', data)

// 批 102a：代理配置面（全局池 + 按消费方绑定 + 测连通）。
// 端点形态见 server/src/web_api/routes/proxies.py；写端点为 POST/DELETE（PUT→POST 硬切）。
// 注意 `bindings` 是**静态段**——后端把它注册在 `{name}` 之前（遮蔽防御），前端照抄即可。
export const listProxies = () => api.get('/proxies')
export const upsertProxy = (data) => api.post('/proxies', data)
export const deleteProxy = (name) => api.delete(`/proxies/${encodeURIComponent(name)}`)
export const listProxyBindings = () => api.get('/proxies/bindings')
export const setProxyBinding = (consumer, data) =>
  api.post(`/proxies/bindings/${encodeURIComponent(consumer)}`, data)
export const deleteProxyBinding = (consumer) =>
  api.delete(`/proxies/bindings/${encodeURIComponent(consumer)}`)
export const probeProxy = (name, target) =>
  api.post(`/proxies/${encodeURIComponent(name)}/probe`, target ? { target } : {})

export const chat = message => api.post('/chat', { message })

export const getLLMModels = () => api.get('/llm-models')
export const createLLMModel = (data) => api.post('/llm-models', data)
export const updateLLMModel = (id, data) => api.post(`/llm-models/${id}`, data)
export const deleteLLMModel = (id) => api.delete(`/llm-models/${id}`)
export const testLLMModel = (id) => api.post(`/llm-models/${id}/test`)
export const reorderLLMModels = (ids) => api.post('/llm-models/reorder', { ids })   // 批50：拖拽行序=容灾链序
export const getLLMUsageSeries = () => api.get('/llm-usage/series')   // 批54 追加三:单档日粒度全历史(两档退役)

// 批 83a：配置面两族（域=表=端点族——kind ∈ data_source|trading_account，与后端 markets.DOMAIN_* 同源）
const IFACE_PATH = { data_source: '/data-sources', trading_account: '/trading-accounts' }
// M6a：交易族新 code API（LiveTask 绑定下拉用；旧 /trading-accounts 管理族待整体退役）
export const getTdInterfaces = () => api.get('/td-interfaces')
export const getInterfaces = (kind, cap) => api.get(IFACE_PATH[kind], { params: cap ? { cap } : {} })
export const getInterfaceProviders = (kind) => api.get(`${IFACE_PATH[kind]}/providers`)
export const createInterface = (kind, data) => api.post(IFACE_PATH[kind], data)
export const updateInterface = (kind, id, data) => api.post(`${IFACE_PATH[kind]}/${id}`, data)
export const deleteInterface = (kind, id) => api.delete(`${IFACE_PATH[kind]}/${id}`)
export const testInterface = (kind, id) => api.post(`${IFACE_PATH[kind]}/${id}/test`)
export const reorderInterfaces = (kind, ids) => api.post(`${IFACE_PATH[kind]}/reorder`, { ids })
// 积分档四层限流（2026-08-27）：预设表/切档/单参数覆写+熔断参数（写端点走项目 PUT→POST 硬切约定）
export const getRateLimits = (provider) => api.get(`/datasource/${provider}/rate-limits`)
export const setRateLimitOverride = (provider, data) => api.post(`/datasource/${provider}/rate-limit-override`, data)

export const getTasks = (status) => api.get('/tasks', { params: status ? { status } : {} })
export const getBacktests = () => api.get('/backtest')
export const createBacktest = (data) => api.post('/backtest', data)
export const getBacktestRun = (runId) => api.get(`/backtest/${runId}`)
export const getPools = () => api.get('/pool')
export const createPoolApi = (data) => api.post('/pool', data)
export const deletePoolApi = (id) => api.delete(`/pool/${id}`)
export const getBacktestStream = (runId, symbol) => api.get(`/backtest/${runId}/${symbol}/stream`)
export const getTaskDetail = (id) => api.get(`/tasks/${id}`)
export const terminateTask = (id) => api.post(`/tasks/${id}/terminate`)
export const forceDeleteTask = (id) => api.post(`/tasks/${id}/force-delete`)
export const detectStuck = () => api.post('/tasks/detect-stuck')

export const getRiskRules = () => api.get('/risk-rules')
export const getRiskRuleTypes = () => api.get('/risk-rules/types')
export const createRiskRule = (data) => api.post('/risk-rules', data)
export const updateRiskRule = (id, data) => api.post(`/risk-rules/${id}`, data)
export const deleteRiskRule = (id) => api.delete(`/risk-rules/${id}`)

// IM 统一接入(arch-19 批 2)
export const getImBotProviders = () => api.get('/im-bots/providers')
export const createImBot = data => api.post('/im-bots', data)
export const deleteImBot = id => api.delete(`/im-bots/${id}`)
export const testImBot = id => api.post(`/im-bots/${id}/test`)

export const getHealthComponents = () => api.get('/health/components')
export const getHealthEvents = (limit = 100) => api.get('/health/events', { params: { limit } })
export const getSystemMetrics = () => api.get('/system/metrics')
export const getSystemAlerts = () => api.get('/system/alerts')
export const verifyStrategy = id => api.post(`/strategy/${id}/verify`)
export const createStrategy = data => api.post('/strategy', data)
export const getFactorList = () => api.get('/factors')
export const getReconcile = () => api.get('/reconcile')
export const getDashboard = () => api.get('/dashboard')
export const updateStrategy = (id, data) => api.post(`/strategy/${id}`, data)
export const validatePythonCode = code => api.post('/strategy/validate-python', { code })
export const validateParams = (parameter_defs, params) => api.post('/strategy/validate-params', { parameter_defs, params })
export const validateFactorCode = (code, identifier) => api.post('/factors/validate', { code, identifier })
export const createFactor = data => api.post('/factors', data)
export const updateFactor = (name, data) => api.post(`/factors/${name}`, data)
export const deleteFactor = name => api.delete(`/factors/${name}`)
export const cloneFactor = (name, data) => api.post(`/factors/${name}/clone`, data)

// 实盘任务（live_task，策略与标的分离）
export const getLiveTasks = (status) => api.get('/live-task', { params: status ? { status } : {} })
export const createLiveTask = data => api.post('/live-task', data)
export const startLiveTask = id => api.post(`/live-task/${id}/start`)
export const stopLiveTask = id => api.post(`/live-task/${id}/stop`)
export const deleteLiveTask = id => api.delete(`/live-task/${id}`)
// 批 76b：F1 冻结史（进行中= unfrozen_at 为 null）。perm `read`（与解冻动作门分离）
export const getFreezeEvents = (id, limit = 20) => api.get(`/live-task/${id}/freeze-events`, { params: { limit } })
// 批 114：全局未闭合冻结事件（顶栏冻结入口角标/下拉数据源）。perm `read`（四角色可见），
// open_only=true 只取 unfrozen_at IS NULL——角标计数用，区别于 per-task 的 mode 分档端点。
export const getOpenFreezeEvents = () => api.get('/freeze-events', { params: { open_only: true } })
// 批 76b：真解冻入口——写 Valkey 请求键、worker 5s 内消费、**不重启任务**、记 manual_web。
// ⚠️ 勿用 start/stop 替代：那走 restart 闭环（operator 空、方式错记为 restart），是审计失真。
export const unfreezeLiveTask = id => api.post(`/live-task/${id}/unfreeze`)
// 批 86-B：编辑任务（仅 name/initial_capital/params——strategy_id/symbol/account_id/mode 不可改，
// 后端显式 400 FIELD_IMMUTABLE：它们决定已启动进程的身份，改=删掉重建）
export const updateLiveTask = (id, data) => api.put(`/live-task/${id}`, data)

// 批 86-B：纸上交易（paper trading）——实时行情驱动、完整风控链、订单不进市场（影子撮合）。
// 列表只含 mode='paper' 任务；equity 曲线是**已实现**现金流回算（不含浮动盈亏，页面须注明）。
export const getPaperTasks = (status) => api.get('/paper-trade', { params: status ? { status } : {} })
export const getPaperEquity = (id) => api.get(`/paper-trade/${id}/equity`)

// 系统配置（admin 可改，celery_concurrency 支持动态生效）
export const getSystemConfig = () => api.get('/system-config')
export const updateSystemConfig = (key, value) => api.post(`/system-config/${key}`, { value })

export const getSyncConfigs = () => api.get('/sync/config')
export const updateSyncConfig = (id, data) => api.post('/sync/config/' + id, data)
// 重构 M1：统一作业端点（提交/进度/取消）——替代 triggerSync
export const submitJob = payload => api.post('/sync/jobs', payload)
export const getJobProgress = (sid, jobId) => api.get(`/sync/jobs/${sid}/progress`, { params: { job_id: jobId } })
export const cancelJob = (sid, jobId) => api.post(`/sync/jobs/${sid}/cancel`, { job_id: jobId })
export const updateRatePolicy = (code, data) => api.patch(`/data-source/${code}/rate-policy`, data)
export const getSyncLogs = () => api.get('/sync/log')
export const deleteSyncData = id => api.delete('/sync/data/' + id)

// 持仓/订单/盈亏（Trading 看板）
export const getPosition = () => api.get('/position')
export const getOrders = () => api.get('/orders')
export const getOrderEvents = (oid, limit = 500) => api.get(`/orders/${oid}/events`, { params: { limit } })
// 手工下单（批189）：真下单走 /manual-order；场外单登记走 /reconcile/manual-order（不同语义）
export const submitManualOrder = (data) => api.post('/manual-order', data)
export const getManualOrderResult = (reqId) => api.get(`/manual-order/${reqId}`)
export const getPnl = () => api.get('/pnl')

// 邀请制用户管理
export const inviteUser = (email, lang) => api.post('/auth/invite', { email, lang })
export const getInvites = () => api.get('/invites')
export const revokeInvite = id => api.post(`/invites/${id}/revoke`)
export const batchDeleteInvites = ids => api.post('/invites/batch-delete', { ids })   // 批11：批量清理
export const verifyInviteToken = token => api.get(`/auth/invite/verify`, { params: { token } })
export const registerUser = (token, username, password, lang, nickname = '', avatar = '') =>
  api.post('/auth/register', { token, username, password, lang, nickname, avatar })
export const forgotPassword = (email, lang) => api.post('/auth/forgot-password', { email, lang })
export const resetPassword = (token, new_password) => api.post('/auth/reset-password', { token, new_password })
export const changePassword = (old_password, new_password) => api.post('/auth/change-password', { old_password, new_password })
export const getTerms = () => api.get('/terms')
export const getHelp = topic => api.get(`/help/${topic}`)
export const getLiveTrading = () => api.get("/live-trading")
export const updateLiveTrading = (market, enabled) => api.post(`/live-trading/${market}?enabled=${enabled}`)
export const logoutApi = () => api.post('/auth/logout')

// 三档详情页（arch-17 §5）
export const stockSearch = (q) => api.get('/stock/search', { params: { q } })
export const stockDetail = (symbol) => api.get(`/stock/${symbol}/detail`)
export const stockIntraday = (symbol) => api.get(`/stock/${symbol}/intraday`)
export const stockAnalyze = (symbol) => api.post(`/stock/${symbol}/analyze`)
export const getKline = (symbol, days = 0) => api.get(`/kline/${symbol}`, { params: { days } })

// ── 批14：SSE 单例管理器（引用计数+共享退避+帧看门狗）──
// 契约：401 停止重连走既有登出路径；健康=帧到达看门狗（45s 无帧判死重连），
// 非"连接曾建立"布尔（fetch 假活防误判）；解析失败丢帧不断流（缓冲累积按 \n\n 切）。
export const sse = (() => {
  const FRAME_TIMEOUT_MS = 45000
  let ctrl = null
  let refCount = 0
  let handlers = new Set()
  let lastFrameAt = 0
  let watchdog = null
  let retry = 0
  let stopped = false
  let loopGen = 0   // 盲审 B-P1-1：代数计数——退避期 unmount→remount 置回 stopped=false 后，
                    // 旧 loop 醒来仍续跑（双连接/同事件双发）；每 loop 持代数，换代即退出

  const emit = ev => { for (const h of [...handlers]) { try { h(ev) } catch { /* 单 handler 炸不断流 */ } } }

  function noteFrame() { lastFrameAt = Date.now() }

  function startWatchdog() {
    if (watchdog) clearInterval(watchdog)
    watchdog = setInterval(() => {
      if (ctrl && Date.now() - lastFrameAt > FRAME_TIMEOUT_MS) {
        // 帧看门狗判死：abort 触发重连循环（退避）
        ctrl.abort()
      }
    }, 5000)
  }

  async function loop() {
    const my = ++loopGen
    while (!stopped && my === loopGen) {
      try {
        const token = localStorage.getItem('token')
        ctrl = new AbortController()
        const resp = await fetch('/api/events', {
          headers: token ? { Authorization: `Bearer ${token}` } : {},
          signal: ctrl.signal,
        })
        if (resp.status === 401) {   // 停止重连——走既有登出路径（axios 拦截器同款）
          localStorage.removeItem('token')
          window.location.href = '/login'
          return
        }
        if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`)
        // B-P2-1：retry 清零推迟到首帧到达（hello 处 noteFrame）——服务器 accept 即断的
        // 崩溃循环下退避才能增长（HTTP 200 不代表流健康）
        const reader = resp.body.getReader()
        const dec = new TextDecoder()
        let buf = ''
        for (;;) {
          const { done, value } = await reader.read()
          if (done) break
          noteFrame()
          buf += dec.decode(value, { stream: true })
          let i
          while ((i = buf.indexOf('\n\n')) >= 0) {
            const frame = buf.slice(0, i)
            buf = buf.slice(i + 2)
            let evName = 'message', dataLine = ''
            for (const line of frame.split('\n')) {
              if (line.startsWith('event: ')) evName = line.slice(7).trim()
              else if (line.startsWith('data: ')) dataLine = line.slice(6)
            }
            if (evName === 'hello') { noteFrame(); retry = 0; emit({ event: 'hello' }); continue }
            if (evName === 'bye') { noteFrame(); emit({ event: 'bye' }); break }   // max-age——无感重连
            if (dataLine) {
              try { emit({ event: 'data', data: JSON.parse(dataLine) }) }
              catch { /* 单帧解析失败丢帧不断流 */ }
            }
          }
        }
      } catch { /* abort/网络断——落入重连 */ }
      if (stopped || my !== loopGen) return
      const delay = Math.min(1000 * 2 ** retry, 30000)
      retry += 1
      await new Promise(r => setTimeout(r, delay))
    }
  }

  return {
    subscribe(handler) {
      handlers.add(handler)
      if (refCount === 0) { stopped = false; lastFrameAt = Date.now(); startWatchdog(); loop() }
      refCount += 1
      let closed = false   // B-P2-2：退订闭包幂等（多调不至 refCount 负数泄漏连接）
      return () => {
        if (closed) return
        closed = true
        handlers.delete(handler)
        refCount -= 1
        if (refCount === 0) {
          stopped = true
          loopGen += 1   // 配合 P1-1：退避中的旧 loop 立即失效
          if (watchdog) { clearInterval(watchdog); watchdog = null }
          if (ctrl) ctrl.abort()
          ctrl = null
        }
      }
    },
    healthy() { return !!ctrl && !stopped && (Date.now() - lastFrameAt) < FRAME_TIMEOUT_MS },
  }
})()

// 批 61 M6：账号切换会话（nominate/confirm/extend/abort=strategy_control；execute=trade——后端门）
// 批 62c：SM 对账 + 审计血缘（批 79 起 shadow 行情对账已删；http→api 修批 62 存量未定义 bug）
export const getSmReconcile = () => api.get('/api/quality/sm-reconcile')
export const getLineage = (signalId) => api.get(`/api/quality/lineage/${signalId}`)

// 批 120：安全态势（Observe 安全 Tab——快照默认今日；history 近 N 天趋势）
export const getSecuritySnapshot = (date) => api.get('/security/snapshot', { params: date ? { date } : {} })
export const getSecurityHistory = (days = 30) => api.get('/security/history', { params: { days } })
// 批 126：已修复漏洞行显式删除（admin-only，替代隐藏定期清理——用户裁定）
export const deleteSecurityFinding = (pkg, vulnId) => api.delete('/security/finding', { params: { pkg, vuln_id: vulnId } })
export const triggerSecurityScan = () => api.post('/security/scan')   // 批 138：手动触发扫描
export const triggerDepAudit = () => api.post('/security/dep-audit')   // 三任务：依赖审计
export const triggerGrypeDbUpdate = () => api.post('/security/db-update')   // 三任务：漏洞库更新
export const deleteSecuritySummary = (date) => api.delete('/security/summary', { params: { date } })   // 批 140
