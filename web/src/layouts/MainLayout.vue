<template>
  <el-container style="height: 100vh">
    <!-- 主界面框架改版（2026-09-09 用户裁定）：顶栏全宽顶到最左 + 标题居左；侧栏移出文档流改 hover 覆盖式 -->
    <el-header height="48px" :class="{ 'pinned-shift': railPinned }" style="background: var(--bg-surface); border-bottom: 1px solid var(--border-weak); display: flex; align-items: center; justify-content: space-between" @mouseenter="railOpen = false">
      <div style="display: flex; align-items: center; gap: 12px">
        <!-- 钉死态隐藏（2026-09-10 四轮裁定）：侧栏 title 到顶顶替,避免双标题 -->
        <span v-show="!railPinned" class="app-title">{{ t('app.title') }}</span>
      </div>
      <div style="display: flex; align-items: center; gap: 24px">
          <!-- 批21 标题栏圆钮统一（2026-09-14 用户五裁定）：功能分组 + 全站圆钮统一 32px（IconBtn）；组内 gap 16px、组间 gap 24px -->
          <!-- ═ 安全组 ═ -->
          <!-- P1-4（05 §5.2 要点 9）：⛔ 急停常驻顶栏（火警时不该先找消防栓在几楼） -->
          <!-- 批 171o：红钮=跳转紧急处置页（用户裁定——处置动作进操作台再动手）；
               halted 红点全员可见（30s 轮询 getRiskState——read 键四角色可得） -->
          <span style="position:relative; display:inline-flex">
            <IconBtn type="danger" :icon="SwitchButton" :title="halted ? t('risk.halted') : t('nav.emergency')"
                     @click="$router.push('/emergency')" />
            <span v-if="halted" class="halt-dot" />
          </span>

          <!-- ═ 告警（批22：admin-only，角标=活跃告警数，点击进系统监控页） ═ -->
          <el-badge v-if="role === 'admin'" :value="alertCount" :hidden="!alertCount" :max="99"
                    :type="alertLevel === 'critical' ? 'danger' : 'warning'" class="alert-badge">
            <IconBtn :icon="Bell" :title="t('sysmon.title')" @click="$router.push('/observe')" />
          </el-badge>

          <!-- ═ 冻结入口（批114：独立图标，read 四角色可见；角标=未闭合冻结事件数，
               点击下拉列出冻着的任务，逐条跳 LiveTask 展开行——不是 /observe） ═
               不复用铃铛/el-badge 组件实例：铃铛点击目标=/observe（admin-only 告警面），
               冻结面=read、点击目标=冻结任务下拉，两者来源/门/目标全不同，合并即「两类并发无解」。 -->
          <el-dropdown v-if="has('read')" trigger="click" @command="onFreezeCommand">
            <span class="freeze-trigger" :title="t('liveTask.freezeEntry')">
              <IconBtn :icon="Lock" :title="t('liveTask.freezeEntry')" />
              <span v-if="freezeCount" class="freeze-badge">{{ freezeCount > 99 ? '99+' : freezeCount }}</span>
            </span>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item v-for="e in freezeEvents" :key="e.id" :command="e.task_id">
                  <span style="margin-right: var(--sp-2)">{{ e.symbol || ('#' + e.task_id) }}</span>
                  <span style="color: var(--text-secondary)">{{ t(FT[e.freeze_type] || 'liveTask.ftUnknown') }}</span>
                </el-dropdown-item>
                <el-dropdown-item v-if="!freezeEvents.length" disabled>{{ t('liveTask.freezeNone') }}</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>

          <!-- ═ 偏好组（语言/暗色乒乓，恢复到标题栏） ═ -->
          <div style="display: flex; align-items: center; gap: 16px">
            <!-- 批167：语言下拉（注册表驱动——加语言零 UI 改动；当前语言打勾） -->
            <el-dropdown trigger="click" @command="setLang">
              <IconBtn :title="t('layout.language')" style="font-size: 15px">{{ langLabel }}</IconBtn>   <!-- token-ok：语言钮拉丁短标光学补偿（用户裁定 15px，全站唯一特例——见 D24 §1b 注） -->
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item v-for="lg in LANGUAGES" :key="lg.code" :command="lg.code">
                    {{ lg.label }}<el-icon v-if="locale === lg.code" style="margin-left: auto"><Check /></el-icon>
                  </el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
            <IconBtn :icon="dark ? Sunny : Moon" :title="dark ? t('layout.toLight') : t('layout.toDark')" @click="onDark(!dark)" />
          </div>

          <!-- ═ 用户区（32px 头像圆钮触发下拉，最小暴露不显昵称） ═ -->
          <el-dropdown trigger="click" @command="onSystemCommand">
            <IconBtn :title="t('profile.title')">
              <Avatar :url="avatarUrl" :name="nickname || username" size="icon" />
            </IconBtn>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="profile"><el-icon><User /></el-icon>{{ t('profile.title') }}</el-dropdown-item>
                <el-dropdown-item command="ai"><el-icon><ChatDotRound /></el-icon>{{ t('nav.aiChat') }}</el-dropdown-item>
                <el-dropdown-item command="help"><el-icon><QuestionFilled /></el-icon>{{ t('nav.help') }}</el-dropdown-item>
                <el-dropdown-item command="logout" divided><el-icon><Back /></el-icon>{{ t('user.logout') }}</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </el-header>
      <!-- 内层容器（图钉批补回）：root 因 el-header 判为纵向——钉死态 aside 需与 main 横排,
           显式 horizontal 包住工作区（2026-09-10 lc47 实证 column 下 order 无效） -->
      <el-container direction="horizontal" :class="{ 'pinned-shift': railPinned }" style="flex: 1 1 0%; min-height: 0">
      <!-- mouseenter 兜底关：Chrome 边界事件状态机下,指针停热区、侧栏滑到指针下方后直接跳主区,
           aside 自身从未 mouseenter→mouseleave 永不触发=卡死不收（快甩鼠标真实场景）。主区/顶栏进入=焦点离开侧栏→收 -->
      <el-main style="padding-bottom: 30px" @mouseenter="railOpen = false">
        <router-view />
      </el-main>
      <!-- 主界面框架改版：hover 热区 + 覆盖式侧栏（fixed 出文档流；z 分层 1800/1801——侧栏盖住热区,防开合抖动） -->
      <!-- 图钉（2026-09-10 用户裁定）：缺省钉死=推挤式常驻显示；拔钉=hover 覆盖式。hotzone 仅浮动态有意义 -->
      <div v-if="!railPinned" class="rail-hotzone" @mouseenter="railOpen = true"></div>
      <el-aside class="overlay-aside" :class="{ open: railOpen || railPinned, pinned: railPinned }"
                width="200px" @mouseleave="!railPinned && (railOpen = false)">
        <!-- 2026-09-10 四轮裁定：title 恢复+到顶（钉死推挤顶栏时顶替其 title）；图钉 title 右侧右对齐；
             配色恢复深底浅字（同色一体方案撤回） -->
        <el-header class="aside-brand" height="48px">
          <span class="aside-brand-text">{{ t('app.title') }}</span>
          <button class="rail-pin" :class="{ active: railPinned }" :title="railPinned ? t('layout.unpin') : t('layout.pin')"
                  @click="togglePin" @mouseenter.stop @mouseleave.stop>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"
                 stroke-linecap="round" stroke-linejoin="round" :style="{ transform: railPinned ? 'none' : 'rotate(45deg)' }">
              <line x1="12" y1="17" x2="12" y2="22" />
              <path d="M5 17h14l-1.5-6.5a2 2 0 0 0-2-1.5h-7a2 2 0 0 0-2 1.5Z" fill="currentColor" stroke="none" />
              <circle cx="12" cy="3.5" r="2" />
            </svg>
          </button>
        </el-header>
        <el-menu :default-active="route.path" router background-color="var(--bg-sidebar)" text-color="#bfcbd9" active-text-color="#FFFFFF" style="padding-bottom: var(--sp-3); --el-menu-item-height: 40px; --el-menu-sub-item-height: 40px">
          <!-- P3-9（web-design 03 v2.1）：菜单 v2.1 四组 16 项——组标题与菜单项同字号;组内流程序 -->
          <el-menu-item index="/"><el-icon><DataBoard /></el-icon>{{ t('nav.dashboard') }}</el-menu-item>

          <!-- 批 87：数据中心迁组（用户 2026-10-03 裁决方案 A）——数据获取=研究链第一环，提为一级
               菜单项（总揽下、策略研究上）。可见性自挂 has('data_sync')：终结「骑 ops 组门」的隐性耦合，
               与路由 meta.perm、后端写键三层同锚 data_sync（analyst 可见可用；viewer/trader 关门外）。 -->
          <!-- 批166：数据管理侧栏二级菜单（原一级单页六页签 → 五子页） -->
          <el-sub-menu v-if="has('data_sync')" index="datagrp">
            <template #title><el-icon><FolderOpened /></el-icon>{{ t('nav.gDataOps') }}</template>
            <el-menu-item index="/dataops/sync"><el-icon><Refresh /></el-icon>{{ t('nav.dataSync') }}</el-menu-item>
            <el-menu-item index="/dataops/quality"><el-icon><CircleCheck /></el-icon>{{ t('nav.dataCheck') }}</el-menu-item>
            <el-menu-item index="/dataops/sched"><el-icon><Timer /></el-icon>{{ t('nav.taskSched') }}</el-menu-item>
            <el-menu-item index="/dataops/routing"><el-icon><Guide /></el-icon>{{ t('nav.routingPolicy') }}</el-menu-item>
            <el-menu-item index="/dataops/security"><el-icon><Coin /></el-icon>{{ t('nav.securityMaster') }}</el-menu-item>
          </el-sub-menu>

          <el-sub-menu index="research">
            <template #title><el-icon><DataAnalysis /></el-icon>{{ t('nav.gResearch') }}</template>
            <!-- 批189 IA：每日研判提首位；实盘测试（原纸上交易）从实盘组迁入置于末位 -->
            <el-menu-item index="/analysis"><el-icon><TrendCharts /></el-icon>{{ t('nav.dailyInsight') }}</el-menu-item>
            <el-menu-item index="/screener"><el-icon><Search /></el-icon>{{ t('nav.screener') }}</el-menu-item>
            <el-menu-item index="/pool"><el-icon><Collection /></el-icon>{{ t('nav.stockPool') }}</el-menu-item>
            <el-menu-item index="/factors"><el-icon><MagicStick /></el-icon>{{ t('nav.factors') }}</el-menu-item>
            <el-menu-item index="/strategy"><el-icon><SetUp /></el-icon>{{ t('nav.strategy') }}</el-menu-item>
            <el-menu-item index="/backtest"><el-icon><Timer /></el-icon>{{ t('nav.backtest') }}</el-menu-item>
            <el-menu-item index="/paper-trade" v-if="canPerm('paper_trade')"><el-icon><Document /></el-icon>{{ t('nav.paperTrade') }}</el-menu-item>
          </el-sub-menu>

          <el-sub-menu index="live">
            <template #title><el-icon><Monitor /></el-icon>{{ t('nav.gLive') }}</template>
            <!-- 批189 IA：交易看板提首位；策略交易（原实盘任务）→ 手动交易（新增）→ 紧急处置 -->
            <el-menu-item index="/trading"><el-icon><Coin /></el-icon>{{ t('nav.tradingDesk') }}</el-menu-item>
            <el-menu-item index="/live-task" v-if="canPerm('live_control')"><el-icon><VideoPlay /></el-icon>{{ t('nav.liveTasks') }}</el-menu-item>
            <el-menu-item index="/manual-trade" v-if="canPerm('trade')"><el-icon><EditPen /></el-icon>{{ t('nav.manualTrade') }}</el-menu-item>
            <el-menu-item v-if="canHalt" index="/emergency"><el-icon><AlarmClock /></el-icon>{{ t('nav.emergency') }}</el-menu-item>
          </el-sub-menu>

          <el-sub-menu index="riskgrp">
            <template #title><el-icon><Warning /></el-icon>{{ t('nav.gRisk') }}</template>
            <el-menu-item index="/risk"><el-icon><CircleCheck /></el-icon>{{ t('nav.risk') }}</el-menu-item>
            <el-menu-item index="/reconcile"><el-icon><ScaleToOriginal /></el-icon>{{ t('nav.reconcile') }}</el-menu-item>
            <el-menu-item index="/risk-rules"><el-icon><List /></el-icon>{{ t('nav.riskRules') }}</el-menu-item>
          </el-sub-menu>

          <el-sub-menu index="ops" v-if="has('data_sync') || has('system_config')">
            <template #title><el-icon><Setting /></el-icon>{{ t('nav.gOps') }}</template>
            <el-menu-item v-if="has('user_mgmt')" index="/users"><el-icon><User /></el-icon>{{ t('nav.userMgmt') }}</el-menu-item>
            <el-menu-item v-if="has('llm_config') || has('im_bots_config')" index="/integrations"><el-icon><Link /></el-icon>{{ t('nav.gIntegrations') }}</el-menu-item>
            <el-menu-item index="/observe"><el-icon><FirstAidKit /></el-icon>{{ t('nav.healthLogs') }}</el-menu-item>
            <el-menu-item v-if="has('system_config')" index="/perm-resources"><el-icon><Grid /></el-icon>{{ t('nav.permResources') }}</el-menu-item>
            <el-menu-item v-if="has('system_config')" index="/settings"><el-icon><Tools /></el-icon>{{ t('nav.settings') }}</el-menu-item>   <!-- 批37：系统设置置底 -->
          </el-sub-menu>
        </el-menu>

      </el-aside>
      </el-container>
    </el-container>
    <!-- 批16 五批：个人中心弹窗唯一入口（v-if 挂载——关闭即卸载，Profile 内清理链随 onUnmounted 走） -->
    <Profile v-if="profileDlg" :initial-tab="profileTab" @close="onProfileClosed" @updated="onProfileUpdated" />
  <!-- ⌘K 全局搜索(P1-4/03 §3.3；wd-20 §2.6 WAI-ARIA combobox：roving ↑↓/Enter/Esc) -->
  <el-dialog v-model="cmdkVisible" :title="t('layout.search')" width="480px" :show-close="false" @opened="focusCmdk">
    <div role="combobox" aria-expanded="true" aria-haspopup="listbox" aria-label="global search">
      <el-input ref="cmdkInputRef" v-model="cmdkQuery" :placeholder="t('layout.searchPh')"
                role="searchbox" aria-controls="cmdk-listbox" aria-activedescendant="cmdk-opt-active"
                @input="filterCmdk" @keydown="onCmdkKeys" />
      <div id="cmdk-listbox" role="listbox" aria-label="results" style="max-height: 300px; overflow-y: auto; margin-top: var(--sp-2)">
        <div v-for="(item, i) in cmdkResults" :key="item.path" role="option" :aria-selected="i === cmdkActive"
             :id="i === cmdkActive ? 'cmdk-opt-active' : undefined" :class="['cmdk-opt', { active: i === cmdkActive }]"
             @click="$router.push(item.path); cmdkVisible = false" @mouseenter="cmdkActive = i">
          <span>{{ item.label }}</span>
          <span style="color: var(--text-secondary); font-size: var(--fs-foot)">{{ item.path }}</span>
        </div>
        <div v-if="!cmdkResults.length" style="color: var(--text-secondary); text-align: center; padding: var(--sp-5)">{{ t('layout.noResults') }}</div>
      </div>
    </div>
  </el-dialog>
</template>

<script setup>
import { DataBoard, DataAnalysis, Search, MagicStick, SetUp, Timer,
         TrendCharts, Collection, Monitor, Coin, VideoPlay, Odometer, Warning, CircleCheck,
         ScaleToOriginal, List, Setting, FolderOpened, Link, FirstAidKit, Lock, Document,
         ChatDotRound, Bell, User, SwitchButton, Back, Grid, Refresh, Guide, Check, AlarmClock, EditPen } from '@element-plus/icons-vue'   // 批 171o：AlarmClock（紧急处置菜单）；批189：EditPen（手动交易菜单）   // 批166 数据组；批167 Check（语言菜单当前项）
import { ref, computed, onMounted, onUnmounted, watch , provide } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { pickLocalized } from '../utils/localized'
import { getMe, meOnce, resetMeCache, getSystemAlerts, getOpenFreezeEvents, getRiskState } from '../api'
import api, { getStrategies, getFactorList } from '../api'
import { setLang as i18nSetLang, LANGUAGES } from '../i18n'   // 批167：注册表驱动语言菜单
import Avatar from '../components/Avatar.vue'
import IconBtn from '../components/IconBtn.vue'
import Profile from '../views/Profile.vue'

const { t, locale } = useI18n()
const route = useRoute()
const router = useRouter()

const username = ref('')
const nickname = ref('')
const avatarUrl = ref('')
const role = ref('')
// W4 产出 0（白屏修复,wd-15 批四虚报落地）:loadPerms 实现——/auth/me → permissions/role 双回填
// 菜单由 perms 驱动(见 has());此前 L252 调用无定义,setup ReferenceError=登入白屏(盲审 A-P0)
const perms = ref([])
const has = k => perms.value.includes(k)
// W5:复用 router 的 meOnce(守卫已拉过则零二次请求);readonly 供页面写按钮灰(UI 提示层)
const navMap = ref({})
const loadPerms = async () => {
  try {
    const me = await meOnce()
    if (!me) return
    perms.value = me.permissions || []
    navAliases.value = me.nav_aliases || {}   // 批33b：别名随 me（守卫同源）
    role.value = me.role || role.value
    navMap.value = me.nav || {}
  } catch {}
  loadFreezeEntry()   // 批114：perms 就绪后立刻拉角标（否则首屏要等 30s 轮询）
}
// 批27-18（全局检视 B-P2 面修）：路由首段 ≠ NAV_ITEMS 键的子页全部补映射——原只按首段直查，
// data-manage/:syncId（SymbolManage）等子页 readonly 守卫失效（首段 'data-manage' 查 navMap 恒 undefined）
// 批33b P0-2：别名表动态化——真源 GET /auth/me 的 nav_aliases（注册表下发；本地硬编码表退役）。
// me 未回时空表=行为等同现状（fail-open 先例）。
const navAliases = ref({})
const navReadonly = computed(() => {
  const seg = route.path.replace(/^\/+/, '').split('/')[0] || 'dashboard'
  return navMap.value[navAliases.value[seg] || seg] === 'readonly'
})
provide('navReadonly', navReadonly)
// 批 77：动作级权限注入——`canPerm(k)` 判 API 权限键（与后端 `require_perm` 同源）。
// 用途：页面可进（nav 维允许）但**动作**另有更严档位时（如实盘任务页对 analyst 可读、
// 起停/解冻须 `live_control`），按钮按此显隐——否则「看得到按钮→点了报 403」=死胡同
// （批 76 P1 同类病）。**仅 UI 提示层，不放宽任何东西**：后端闸独立，前端漏改只是体验差。
const canPerm = k => perms.value.includes(k)
provide('canPerm', canPerm)

getMe().then(me => { username.value = me.username; role.value = me.role; nickname.value = me.nickname || ''; avatarUrl.value = me.avatar_url || '' }).catch(e => { console.error(e); username.value = ''; role.value = '' })
// 用户下拉（批21：头像触发；个人中心/AI/退出）
const onSystemCommand = (cmd) => {
  if (cmd === 'profile') { profileTab.value = 'basic'; profileDlg.value = true }
  else if (cmd === 'ai') router.push('/chat')
  else if (cmd === 'help') window.open('/help', '_blank', 'noopener,noreferrer')
  else if (cmd === 'logout') logout()
}

// 个人中心弹窗：头像下拉直开 + 深链 /?profile=<tab>（redirect 链 /profile /im-bots /feishu 收口于此）
const profileDlg = ref(false)
const profileTab = ref('basic')
let openedByQuery = false   // 盲审A-P2-10：深链开的弹窗随 query 消失而关（后退语义）；下拉开的与 URL 无关不受牵连
watch(() => route.query.profile, v => {
  if (v && ['basic', 'im', 'pwd', 'perms'].includes(v)) {   // 批20：第四权限 tab 入深链白名单
    profileTab.value = v; profileDlg.value = true; openedByQuery = true
  } else if (!v && openedByQuery) {
    profileDlg.value = false; openedByQuery = false
  }
}, { immediate: true })   // immediate：直链落地/刷新即开
const onProfileClosed = () => {
  profileDlg.value = false; openedByQuery = false
  if (route.query.profile) router.replace({ query: { ...route.query, profile: undefined } })   // 关后清参：刷新/后退不再重开
}
const onProfileUpdated = (u) => {
  if (u?.nickname != null) nickname.value = u.nickname
  if (u?.avatar_url != null) avatarUrl.value = u.avatar_url
}

// ——— 告警角标（批22：活跃告警数，30s 轮询；admin-only） ———
const alertCount = ref(0)
const alertLevel = ref('warning')
let alertTimer = null
let haltTimer = null   // 批 171o：熔断红点轮询
const loadAlerts = async () => {
  if (role.value !== 'admin') return
  try {
    const r = await getSystemAlerts()
    const items = r.items || []
    alertCount.value = items.length
    alertLevel.value = items.some(x => x.severity === 'critical') ? 'critical' : 'warning'
  } catch {}
}
// ——— 冻结入口角标（批114：未闭合冻结事件数，30s 轮询；read 四角色可见，独立于铃铛） ———
const freezeCount = ref(0)
const freezeEvents = ref([])
let freezeTimer = null
// 三类冻结类型词条映射（枚举由后端 0123 CHECK 锁死，与 LiveTask.vue 同源）
const FT = { ts_gap: 'liveTask.ftTsGap', seq_gap: 'liveTask.ftSeqGap', untrusted: 'liveTask.ftUntrusted' }
const loadFreezeEntry = async () => {
  if (!perms.value.includes('read')) { freezeCount.value = 0; freezeEvents.value = []; return }
  try {
    const r = await getOpenFreezeEvents()
    const events = r?.events || []
    freezeEvents.value = events
    freezeCount.value = events.length
  } catch { freezeCount.value = 0; freezeEvents.value = [] }
}
// 批114：下拉项点击 → LiveTask 该任务展开行（query.freeze 深链，LiveTask onMounted 自动展开）
const onFreezeCommand = (tid) => router.push({ name: 'live-task', query: { freeze: tid } })
// 类别 → 页面路由（点击通知直达）
// P3-2/P3-8：暗色+帮助抽屉+我的权限玻璃盒
// 主界面框架改版（2026-09-09 用户裁定）：侧栏平时隐藏,hover 热区向右展开/失焦左滑收起（覆盖式）——
// 折叠按钮/collapsed/localStorage/matchMedia 1706px 自动折叠全退役
// 2026-09-10 图钉：缺省钉死（推挤式常驻）；拔钉=hover 覆盖式。localStorage 记忆（'0'=未钉）
const railOpen = ref(false)
const railPinned = ref(localStorage.getItem('rail-pinned') !== '0')
const togglePin = () => {
  railPinned.value = !railPinned.value
  if (!railPinned.value) railOpen.value = false   // 拔钉即收回（浮动态缺省隐藏）
  localStorage.setItem('rail-pinned', railPinned.value ? '1' : '0')
}
const dark = ref(localStorage.getItem('theme-dark') === '1')
const onDark = v => { dark.value = v; document.documentElement.classList.toggle('dark', v); localStorage.setItem('theme-dark', v ? '1' : '0') }
if (dark.value) document.documentElement.classList.add('dark')
import { Moon, Sunny } from '@element-plus/icons-vue'

// 批 171o：顶栏红钮=跳转紧急处置页；halted 红点 + 菜单 halt 门（30s 轮询 getRiskState）
// ⚠ 2026-11-08 修：模板引用的 halted/canHalt 此前未声明（v-if 恒 falsy ⇒ 菜单不显示）
const halted = ref(false)
const canHalt = computed(() => (perms.value || []).includes('halt'))
const loadHalted = async () => {
  try { const s = await getRiskState(); halted.value = !!s.halted } catch (e) { /* 静默 */ }
}
// 批22：告警角标初始化 + 30s 轮询（健康/通知逻辑迁至系统监控页与 NotificationList 组件）
loadPerms()
onMounted(() => { loadAlerts(); alertTimer = setInterval(loadAlerts, 30000); loadDynamicIndex(); loadFreezeEntry(); freezeTimer = setInterval(loadFreezeEntry, 30000); loadHalted(); haltTimer = setInterval(loadHalted, 30000) })
onUnmounted(() => { if (alertTimer) clearInterval(alertTimer); if (freezeTimer) clearInterval(freezeTimer); if (haltTimer) clearInterval(haltTimer) })

// 批167：语言菜单注册表驱动（按钮标签=当前语言本族语名缩略；乒乓与 toEn/toZh 词条退役）
const langLabel = computed(() => (LANGUAGES.find(l => l.code === locale.value) || {}).short || locale.value)   // 批167：按钮短标签（简/繁/EN——用户裁定）
const setLang = (code) => { i18nSetLang(code) }
const logout = async () => {
  try { await api.post('/auth/logout') } catch {}
  try { resetMeCache() } catch {}
  perms.value = []; navMap.value = {}; role.value = ''   // 盲审 A/B-P1:换人登录不串旧权限
  localStorage.removeItem('token')
  localStorage.removeItem('role')
  router.push('/login')
}

// ⌘K 全局搜索
const cmdkVisible = ref(false)
const cmdkQuery = ref('')
const cmdkResults = ref([])
const cmdkActive = ref(0)          // roving index（wd-20 §2.6）
const cmdkInputRef = ref(null)
const focusCmdk = () => cmdkInputRef.value?.focus?.()
const onCmdkKeys = (e) => {
  const n = cmdkResults.value.length
  if (!n) return
  if (e.key === 'ArrowDown') { e.preventDefault(); cmdkActive.value = (cmdkActive.value + 1) % n }
  else if (e.key === 'ArrowUp') { e.preventDefault(); cmdkActive.value = (cmdkActive.value - 1 + n) % n }
  else if (e.key === 'Enter') { e.preventDefault(); const it = cmdkResults.value[cmdkActive.value]; if (it) { cmdkVisible.value = false; $routerPush(it.path) } }
  else if (e.key === 'Escape') { cmdkVisible.value = false }
}
const $routerPush = p => router.push(p)
// 批27-25：改 computed + t()——原模块级 const 硬编码中文，en 语言下 ⌘K 索引仍中文且不随语言变
const searchIndex = computed(() => [
  { label: t('nav.screener'), path: '/screener' }, { label: t('nav.pool'), path: '/pool' },
  { label: t('nav.factors'), path: '/factors' }, { label: t('nav.strategy'), path: '/strategy' },
  { label: t('nav.backtest'), path: '/backtest' }, { label: t('nav.analysis'), path: '/analysis' },
  { label: t('nav.liveTasks'), path: '/live-task' }, { label: t('nav.tradingDesk'), path: '/trading' },
  { label: t('nav.manualTrade'), path: '/manual-trade' },   // 批189：手动交易
  { label: t('nav.risk'), path: '/risk' }, { label: t('nav.reconcile'), path: '/reconcile' },
  { label: t('nav.dataSync'), path: '/dataops/sync' }, { label: t('nav.dataCheck'), path: '/dataops/quality' }, { label: t('nav.integrations'), path: '/integrations' },   // 批166：数据组两项（sync/quality 常用）
  { label: t('nav.observe'), path: '/observe' }, { label: t('nav.settings'), path: '/settings' },
  { label: t('nav.chat'), path: '/chat' },
])
// wd-20 §2.6 索引扩展：策略/因子/标的名（API 拉取，标签前缀区分；空态回落导航项）
const dynamicIndex = ref([])
const loadDynamicIndex = async () => {
  try {
    const [strategies, factors] = await Promise.all([getStrategies(), getFactorList()])
    dynamicIndex.value = [
      ...(strategies || []).map(s => ({ label: `▸ ${s.name}`, path: `/strategy` })),
      ...(factors?.items || factors || []).map(f => ({ label: `ƒ ${pickLocalized(f.name, locale.value, f.identifier)}`, path: `/factors`, id: f.identifier })),
    ]
  } catch { dynamicIndex.value = [] }
}
const filterCmdk = () => {
  const q = cmdkQuery.value.toLowerCase()
  const pool = [...searchIndex.value, ...dynamicIndex.value]   // 批27-25：computed 消费 .value
  cmdkResults.value = q ? pool.filter(i => i.label.toLowerCase().includes(q) || i.path.includes(q) || (i.id || '').toLowerCase().includes(q)) : pool
  cmdkActive.value = 0
}
const onKeydown = (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === 'k') { e.preventDefault(); cmdkVisible.value = !cmdkVisible.value; filterCmdk() }
}
onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => window.removeEventListener('keydown', onKeydown))
</script>

<style scoped>
/* 主界面框架改版（2026-09-09 用户裁定）：顶栏全宽+标题居左;侧栏到顶 hover 覆盖式。
   .aside-brand 用 el-header 组件（padding/高度=EP 默认,与顶栏同源）;去 .el-menu 自带 border-right 消 1px 宽差 */
.app-title { font-size: var(--fs-page); font-weight: 700; color: var(--brand-600); }
/* 批114：冻结入口独立图标角标（不复用 el-badge——与铃铛告警面解耦，角标自绘） */
.freeze-trigger { position: relative; display: inline-flex; align-items: center; }
.freeze-badge { position: absolute; top: -3px; right: -3px; min-width: 16px; height: 16px;
  padding: 0 var(--sp-1); border-radius: 8px; box-sizing: border-box;
  background: var(--warn-fill); color: #fff; font-size: var(--fs-foot); line-height: 16px; text-align: center;
  font-family: var(--font-num); font-weight: 600; pointer-events: none; }
/* 批 141：告警角标对齐冻结角标标准（尺寸/位置统一——用户裁定；红/橙语义色仍由 EP type 提供） */
.alert-badge :deep(.el-badge__content) {
  top: -3px; right: -3px; transform: none;
  min-width: 16px; height: 16px; line-height: 16px; padding: 0 var(--sp-1);
  border-radius: 8px; font-size: var(--fs-foot); font-family: var(--font-num); font-weight: 600;
  box-sizing: border-box;
}
.aside-brand { display: flex; align-items: center; gap: 8px; }
.aside-brand-text { color: #fff; font-size: var(--fs-page); font-weight: 700; }
/* 图钉（2026-09-10）：标题后右对齐——flex 布局 text 撑开+margin-left:auto；钉死=竖直针高亮,浮动=斜 45°灰 */
.rail-pin { margin-left: auto; display: inline-flex; align-items: center; justify-content: center;
  width: 28px; height: 28px; border-radius: 6px; border: none; cursor: pointer;
  background: transparent; color: var(--text-secondary, #8a94a6); transition: color .15s, background .15s; }
.rail-pin:hover { color: #fff; background: rgba(255, 255, 255, .12); }
.rail-pin.active { color: #fff; }
.overlay-aside .el-menu { border-right: none; }   /* EP 默认 1px 右边框→与标题区宽度差 1px,去掉 */
.rail-hotzone { position: fixed; left: 0; top: 0; bottom: 0; width: 12px; z-index: var(--z-rail); }
.rail-hotzone::after {
  /* 把手指示：左缘可划出菜单的视觉暗示（平时侧栏完全隐藏,无指示=不可发现） */
  content: ''; position: absolute; right: 0; top: 50%; transform: translateY(-50%);
  width: 3px; height: 48px; border-radius: 2px;
  background: var(--text-secondary); opacity: .35;
}
.overlay-aside {
  position: fixed; left: 0; top: 0; bottom: 0;      /* 到顶：滑出时连顶栏左段一并遮盖 */
  background: var(--bg-sidebar);   /* 2026-09-10 四轮裁定：恢复深底（同色一体方案撤回） */
  transform: translateX(-100%);            /* 平时隐藏,左滑出视口 */
  visibility: hidden;                      /* 盲审 P1：出 Tab 焦点序（仅 transform 出视口时键盘 Tab 仍会聚焦不可见菜单） */
  transition: transform .25s ease, visibility .25s;   /* visibility 离散：收起=滑完再隐,展开=立即可见,动画不受影响 */
  z-index: var(--z-rail-aside);                  /* 盖住热区(--z-rail)与顶栏(el-header 无定位),防开↔合抖动。EP 弹层 2000+ 之下/页面 --z-sticky 100 之上（批26-2 令牌化） */
  overflow-y: auto;
  display: flex; flex-direction: column;   /* 菜单 flex:1 内滚,图钉贴底（2026-09-10 三轮） */
}
.overlay-aside .el-menu { flex: 1; }
.overlay-aside.open { transform: translateX(0); visibility: visible; box-shadow: 4px 0 16px rgba(0, 0, 0, .18); }
/* 图钉钉死态（2026-09-10 四轮）：fixed 常驻到顶（左列全高）——顶栏/工作区经 .pinned-shift margin 让位缩窄 */
.overlay-aside.pinned { transform: none; visibility: visible; box-shadow: none; }
.pinned-shift { margin-left: 200px; }   /* 顶栏+inner 容器同让位（推挤式缩范围） */

/* 通知级别色点：critical 深红 / warn 橙 / info 灰（走 tokens：--critical/--warn-fill/--text-secondary） */
.dot { display: inline-block; width: var(--dot); height: var(--dot); border-radius: 50%; margin-right: var(--sp-15); }
.dot.critical { background: var(--critical); }
.dot.warn { background: var(--warn-fill); }
.dot.info { background: var(--text-secondary); }
.notif-body { white-space: pre-wrap; color: var(--text-secondary); font-size: var(--fs-foot); line-height: 1.5; margin: var(--sp-1) 0 2px var(--sp-4); max-height: 4.5em; overflow: hidden; }
.notif-guide { color: var(--el-color-primary); font-size: var(--fs-foot); line-height: 1.5; margin: 2px 0 2px var(--sp-4); }
/* wd-20 §2.6 ⌘K combobox 选项 */
.cmdk-opt { padding: var(--sp-2) var(--sp-3); cursor: pointer; border-bottom: 1px solid var(--border-weak);
  display: flex; justify-content: space-between; }
.cmdk-opt.active { background: var(--el-fill-color-light); }
.cmdk-opt.active span:first-child { color: var(--brand-600); font-weight: 600; }
/* 批 171o：顶栏熔断红点（freeze-badge 泛化 16px 标准同款） */
.halt-dot { position:absolute; top:-2px; right:-2px; width:10px; height:10px;
  border-radius:50%; background: var(--critical); border:2px solid var(--bg-canvas); }
</style>
