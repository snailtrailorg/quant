import { createRouter, createWebHistory } from 'vue-router'

const routes = [
  { path: '/login', name: 'login', component: () => import('./views/Login.vue') },
  { path: '/register', name: 'register', component: () => import('./views/Register.vue') },
  { path: '/help', name: 'help', component: () => import('./views/Help.vue') },
  { path: '/forgot-password', name: 'forgot-password', component: () => import('./views/ForgotPassword.vue') },
  { path: '/reset-password', name: 'reset-password', component: () => import('./views/ResetPassword.vue') },
  { path: '/email-confirm', name: 'email-confirm', component: () => import('./views/EmailConfirm.vue') },   // 批20：改邮箱确认（免登录）
  {
    path: '/',
    component: () => import('./layouts/MainLayout.vue'),
    children: [
      // 总览
      { path: '', name: 'dashboard', component: () => import('./views/Dashboard.vue') },
      // 批16 五批：个人中心弹窗唯一入口——独立路由页退役，redirect 链统一落 /?profile=<tab>（MainLayout 读 query 开弹窗定位）
      { path: 'profile', redirect: { path: '/', query: { profile: 'basic' } } },

      // 交易
      { path: 'trading', name: 'trading', component: () => import('./views/Trading.vue') },
      // 批189：手动交易页（独立菜单项，实盘组策略交易下方）；路由门与后端 require_perm("trade") 同键
      { path: 'manual-trade', name: 'manual-trade', component: () => import('./views/ManualTrade.vue'), meta: { perm: 'trade' } },
      { path: 'monitoring', redirect: '/live-task' },

      // 策略
      { path: 'strategy', name: 'strategy', component: () => import('./views/Strategy.vue') },
      // 批 86-B：两页读写同门分档——实盘任务面=live_control（analyst/viewer 连只读都不可见，
      // 治理裁定「造策略的人≠验策略的人」）；纸上交易面=paper_trade（analyst 的前测主场）。
      // meta.perm 是**路由门**（第二层），API 闸在后端（第三层），nav hidden 行在 DB（第一层）。
      { path: 'live-task', name: 'live-task', component: () => import('./views/LiveTask.vue'), meta: { perm: 'live_control' } },
      { path: 'paper-trade', name: 'paper-trade', component: () => import('./views/PaperTrade.vue'), meta: { perm: 'paper_trade' } },
      // 批76 F2：IM 发起解冻 → Web 登录态确认页（token 一次性；perm 门与后端端点同键）
      { path: 'unfreeze-confirm', name: 'unfreeze-confirm', component: () => import('./views/UnfreezeConfirm.vue'), meta: { perm: 'strategy_control' } },
      { path: 'backtest', name: 'backtest', component: () => import('./views/Backtest.vue') },
      { path: 'backtest/:id', name: 'backtest-run', component: () => import('./views/BacktestRun.vue') },
      { path: 'backtest/:id/view/:symbol', name: 'backtest-view', component: () => import('./views/BacktestView.vue') },
      { path: 'pool', name: 'pool', component: () => import('./views/Pool.vue') },
      { path: 'factors', name: 'factors', component: () => import('./views/Factors.vue') },

      // 分析
      { path: 'analysis', name: 'analysis', component: () => import('./views/Analysis.vue') },
      { path: 'stock/:symbol', name: 'stock-detail', component: () => import('./views/StockDetail.vue') },
      { path: 'integrations', name: 'integrations', component: () => import('./views/Integrations.vue'), meta: { perm: 'llm_config' } },   // 批39 A-P1-2：路由门（任一集成 tab 权限可进；空 tabs 组件侧空态兜底）
      { path: 'users', name: 'users', component: () => import('./views/UserManagement.vue'), meta: { admin: true } },   // 批11：用户管理（系统管理第一项；user_mgmt=admin-only 同 permissions 守卫）
      // 批166：数据管理侧栏二级菜单——/dataops 子路径化（旧 ?tab= 兼容 redirect 收口）
      { path: 'dataops', component: () => import('./views/DataOps.vue'), meta: { perm: 'data_sync' },   // 批87：门=data_sync 三层对齐
        children: [
          { path: '', redirect: to => ({ path: '/dataops/' + ({ integrity: 'quality', quality: 'quality', sched: 'sched', routing: 'routing', security: 'security' }[to.query.tab] || 'sync'), query: {} }) },   // 批166：旧 ?tab= 兼容（integrity→quality 合并）
          { path: 'sync', name: 'dataops-sync', component: () => import('./views/DataManage.vue') },
          { path: 'quality', name: 'dataops-quality', component: () => import('./views/DataCheck.vue') },
          { path: 'sched', name: 'dataops-sched', component: () => import('./views/TaskManager.vue') },
          { path: 'routing', name: 'dataops-routing', component: () => import('./views/RoutingPolicy.vue') },
          { path: 'security', name: 'dataops-security', component: () => import('./views/SecurityMaster.vue') },
        ] },
      { path: 'routing', redirect: '/dataops/routing' },   // 批88 迁入；批166 子路径化
      { path: 'observe', name: 'observe', component: () => import('./views/Observe.vue') },
      { path: 'permissions', redirect: '/users?tab=groups' },   // 批33a：权限页退役——权限单入口=用户管理·用户群组（PermMatrix 组弹窗）；旧深链归位
      { path: 'settings', name: 'settings', component: () => import('./views/Settings.vue') },
      { path: 'perm-resources', name: 'perm-resources', component: () => import('./views/PermResources.vue'), meta: { perm: 'system_config' } },   // 批33b：门=system_config（与菜单/端点一致——B-P2-1）
      { path: 'screener', name: 'screener', component: () => import('./views/Screener.vue') },   // P2-8 三合一（旧三路由保留兼容直链）
      { path: 'ascreen', redirect: '/screener?tab=astock' },
      { path: 'cbscreen', redirect: '/screener?tab=cb' },
      { path: 'etfscreen', redirect: '/screener?tab=etf' },
      { path: 'chat', name: 'chat', component: () => import('./views/AIChat.vue') },

      // 风控
      { path: 'risk', name: 'risk', component: () => import('./views/Risk.vue') },
      { path: 'emergency', name: 'emergency', component: () => import('./views/Emergency.vue'), meta: { perm: 'halt' } },   // 批 171o：admin 独占（halt 键）
      { path: 'reconcile', name: 'reconcile', component: () => import('./views/Reconcile.vue') },

      // 系统 (Admin)
      { path: 'account', redirect: '/integrations?tab=tradeInterfaces' },  // 批189 R2：账户/密钥归交易接口页
      { path: 'logs', redirect: '/observe?tab=logs' },
      { path: 'data-manage', redirect: '/dataops/sync' },   // 批166 子路径化
      { path: 'data-integrity', redirect: '/dataops/quality' },   // 批166：并入数据检查页
      { path: 'data-manage/:syncId', name: 'symbol-manage', component: () => import('./views/SymbolManage.vue'), meta: { admin: true } },
      { path: 'audit', redirect: '/observe?tab=audit' },
      { path: 'llm-models', redirect: '/integrations?tab=llm' },
      { path: 'data-sources', redirect: '/integrations?tab=dataSources' },
      { path: 'tasks', redirect: '/dataops/sched' },   // 批166 子路径化
      { path: 'channels', redirect: '/integrations?tab=push' },
      { path: 'brokers', redirect: '/integrations?tab=brokers' },
      { path: 'risk-rules', name: 'risk-rules', component: () => import('./views/RiskRules.vue'), meta: { admin: true } },
      { path: 'im-bots', redirect: { path: '/', query: { profile: 'im' } } },   // 批16：个人中心弹窗化——旧路由指弹窗 IM tab
      { path: 'feishu', redirect: { path: '/', query: { profile: 'im' } } },   // arch-19 批 2:旧路由重定向（批16 收口弹窗）
      { path: 'system-config', redirect: '/settings?tab=run' },
    ],
  },
]

const router = createRouter({ history: createWebHistory(), routes })

// W5 nav 守卫:模块级 me promise 缓存(首航 await,刷新不丢;盲审 A-P1 时序方案)
import { meOnce } from './api'   // W6 修:meOnce 落户 api.js(动态导入 chunk 吞导出的真凶)

router.beforeEach(async (to, from, next) => {
  const token = localStorage.getItem('token')
  const publicPages = ['login', 'register', 'forgot-password', 'reset-password', 'email-confirm']   // 批20：邮件链接免登录进入
  if (!publicPages.includes(to.name) && !token) {
    // 批76：未登录时保留原目标（IM 解冻深链 → 登录 → 回确认页；原实现一律丢回 /login 无回跳）
    next(to.fullPath && to.fullPath !== '/login' ? { path: '/login', query: { redirect: to.fullPath } } : '/login')
    return
  }
  // nav 维:hidden 拒路由+readonly 放行(标志经 me 消费方读取)。nav=UI 提示层,
  // 执行面在 api 维(直连 API 不受 nav 限=设计)
  if (token && !publicPages.includes(to.name)) {
    const me = await meOnce()
    // 批11B：admin 页守卫双条件——admin 角色 OR user_mgmt 权限（纯角色判断=动态组授 user_mgmt 后
    // 菜单可见点进被弹回,盲审 A/B 同判 P1-3；admin 角色短路优先,meOnce 失败 fail-closed）
    if (to.meta?.admin && localStorage.getItem('role') !== 'admin'
        && !(me?.permissions || []).includes('user_mgmt')) { next('/'); return }
    if (to.meta?.perm && !(me?.permissions || []).includes(to.meta.perm)) { next('/'); return }   // 批33b：perm 级路由门（B-P2-1 对齐）
    const nav = me?.nav || {}
    // 路由 path→菜单 id 映射(菜单 id=注册表 NAV 条目;route.path 去斜杠首段)
    // 批33b：经 me.nav_aliases 归一（与 MainLayout navReadonly 同一张表——两套映射合一）
    const aliases = me?.nav_aliases || {}
    const seg = to.path.replace(/^\/+/, '').split('/')[0] || 'dashboard'
    const menuId = aliases[seg] || seg
    const state = nav[menuId]
    if (state === 'hidden') { next('/'); return }
  }
  next()
})

export default router