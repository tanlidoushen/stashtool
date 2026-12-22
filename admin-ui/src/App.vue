<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import AppIcon from './components/AppIcon.vue'
import { useViewport } from './composables/useViewport'
import { useTheme } from './composables/useTheme'
import { bindScrollRestore, loadViewState } from './composables/useViewState'
import { GROUP_DESCRIPTIONS, sectionOf } from './config-ui'
import { NAV, navItems } from './nav'
import { currentRoute, push, route, settingsPath, startRouter } from './router'
import { GATEWAY_TABS } from './routes.meta'
import { loadAll, saveToken, store } from './store'
import { usePublicMask } from './stashdb/publicMask'

const { isCompact } = useViewport()
const { resolved: themeResolved, toggle: toggleTheme } = useTheme()

const tokenInput = ref('')
const navOpen = ref(false)                       // 手机端抽屉
// 桌面端侧边栏折叠（图标模式）：按设备记住，刷新后保持
const NAV_COLLAPSE_KEY = 'stash_nav_collapsed'
const navCollapsed = ref(localStorage.getItem(NAV_COLLAPSE_KEY) === '1')
function toggleNavCollapsed() {
  navCollapsed.value = !navCollapsed.value
  try { localStorage.setItem(NAV_COLLAPSE_KEY, navCollapsed.value ? '1' : '0') } catch { /* 隐私模式忽略 */ }
}
const paletteOpen = ref(false)
const commandQuery = ref('')
const commandIndex = ref(0)
const commandInput = ref(null)

const page = computed(() => currentRoute.value)
const pageTitle = computed(() => route.meta?.title || '概览')
const pageSection = computed(() => route.meta?.group === '系统' ? '系统' : '工作区')

// 侧栏高亮：详情页 / 语料页这类隐藏子路由没有自己的导航项，按 path 前缀归属到父导航
// （取最长前缀，避免 /scrape 把 /scrape/duplicates 一起点亮）。
const activeNavId = computed(() => {
  const items = navItems()
  const exact = items.find(item => item.id === route.name)
  if (exact) return exact.id
  const path = String(route.path || '')
  let hit = ''
  let hitLen = -1
  for (const item of items) {
    const base = String(item.path || '')
    if (!base || base === '/') continue
    if (path !== base && !path.startsWith(`${base}/`)) continue
    if (base.length > hitLen) { hit = item.id; hitLen = base.length }
  }
  return hit
})

const commands = computed(() => {
  const base = navItems().map(item => ({
    id: `page-${item.id}`, name: item.name, detail: '页面', icon: item.icon, path: item.path,
  }))
  const tabs = GATEWAY_TABS.filter(t => t.id !== 'gateway').map(tab => ({
    id: `gateway-${tab.id}`, name: tab.name, detail: 'Emby 网关', icon: tab.icon,
    path: `/gateway?tab=${tab.id}`,
  }))
  const groups = (store.schema.groups || [])
    .filter(g => sectionOf(g.id) !== 'page')
    .map(g => ({
      id: `group-${g.id}`, name: g.name, detail: GROUP_DESCRIPTIONS[g.id] || '设置分组',
      icon: 'settings', path: settingsPath(g.id),
    }))
  const groupNames = Object.fromEntries((store.schema.groups || []).map(g => [g.id, g.name]))
  const fields = (store.schema.fields || [])
    .filter(f => sectionOf(f.group) !== 'page')
    .map(f => ({
      id: `field-${f.key}`, name: f.label, detail: `${groupNames[f.group] || '设置'} · ${f.key}`,
      icon: 'settings', path: settingsPath(f.group, f.key), keywords: f.key,
    }))
  return [...base, ...tabs, ...groups, ...fields]
})
const filteredCommands = computed(() => {
  const q = commandQuery.value.trim().toLowerCase()
  if (!q) return commands.value.slice(0, 10)
  return commands.value.filter(c => `${c.name} ${c.detail} ${c.keywords || ''}`.toLowerCase().includes(q)).slice(0, 12)
})

function go(item) {
  if (item.id === route.name && !Object.keys(route.query || {}).length) return
  if (push(item.path) && isCompact.value) navOpen.value = false
}

function submitToken() {
  saveToken(tokenInput.value)
}

function openPalette() {
  if (store.needsToken) return
  paletteOpen.value = true
  commandQuery.value = ''
  commandIndex.value = 0
  nextTick(() => commandInput.value?.focus())
}
function closePalette() { paletteOpen.value = false }
function runCommand(command) {
  if (!command) return
  closePalette()
  push(command.path)
}

function onGlobalKeydown(event) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    paletteOpen.value ? closePalette() : openPalette()
    return
  }
  if (!paletteOpen.value) return
  if (event.key === 'Escape') closePalette()
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    commandIndex.value = Math.min(commandIndex.value + 1, filteredCommands.value.length - 1)
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault()
    commandIndex.value = Math.max(commandIndex.value - 1, 0)
  }
  if (event.key === 'Enter') {
    event.preventDefault()
    runCommand(filteredCommands.value[commandIndex.value])
  }
}

watch(commandQuery, () => { commandIndex.value = 0 })
watch([navOpen, paletteOpen], ([nav, palette]) => {
  document.body.style.overflow = nav || palette ? 'hidden' : ''
})
watch(() => route.name, () => { navOpen.value = false })

function onBeforeUnload(event) {
  if (!store.formDirty) return
  event.preventDefault()
  event.returnValue = ''
}

let unbindScroll = null
onMounted(async () => {
  startRouter()
  await loadAll()
  const saved = loadViewState()
  if (saved?.scrollY) {
    requestAnimationFrame(() => window.scrollTo({ top: saved.scrollY, behavior: 'instant' }))
  } else {
    window.scrollTo(0, 0)
  }
  unbindScroll = bindScrollRestore(() => document.scrollingElement || document.body)
  window.addEventListener('beforeunload', onBeforeUnload)
  window.addEventListener('keydown', onGlobalKeydown)
})
const stopPublicMask = usePublicMask()

onUnmounted(() => {
  stopPublicMask()
  unbindScroll?.()
  window.removeEventListener('beforeunload', onBeforeUnload)
  window.removeEventListener('keydown', onGlobalKeydown)
  document.body.style.overflow = ''
})

function onSwMessage(event) {
  if (event.data?.type === 'SW_UPDATED') console.info('[stashtool] 新版本已缓存，下次刷新生效')
}
if ('serviceWorker' in navigator) navigator.serviceWorker.addEventListener('message', onSwMessage)
</script>

<template>
  <div :class="['shell', { compact: isCompact, 'nav-collapsed': navCollapsed && !isCompact }]">
    <button v-if="isCompact && navOpen" class="nav-mask" aria-label="关闭导航" @click="navOpen = false" />

    <aside :class="['sidebar', { open: navOpen }]">
      <div class="brand">
        <span class="brand-mark"><AppIcon name="box" :size="20" :stroke-width="1.7" /></span>
        <div><strong>stashtool</strong><small>媒体服务控制台</small></div>
        <button v-if="isCompact" class="sidebar-close" aria-label="关闭导航" @click="navOpen = false">
          <AppIcon name="x" :size="18" />
        </button>
      </div>

      <nav class="main-nav" aria-label="主导航">
        <template v-for="block in NAV" :key="block.header">
          <p class="nav-label">{{ block.header === '总览' ? '工作区' : block.header }}</p>
          <button v-for="item in block.items" :key="item.id" class="nav-item"
                  :class="{ active: activeNavId === item.id }" :title="item.name"
                  :aria-label="item.name" @click="go(item)">
            <AppIcon :name="item.icon" :size="18" />
            <span class="nav-text">{{ item.name }}</span>
          </button>
        </template>
      </nav>

      <footer class="side-foot">
        <div class="system-status">
          <span :class="['status-dot', { bad: store.status && !store.status.stash.connected }]" />
          <div>
            <strong>{{ store.status ? (store.status.stash.connected ? '系统运行正常' : 'Stash 连接断开') : '正在读取状态' }}</strong>
            <small>{{ store.status ? 'Stash 数据源' : '请稍候' }}</small>
          </div>
        </div>
        <div class="version-row"><span>stashtool</span><span>v{{ store.status?.version || '…' }}</span></div>
      </footer>
    </aside>

    <div class="main">
      <header class="topbar">
        <button v-if="isCompact" class="icon-btn mobile-menu" aria-label="打开导航" @click="navOpen = true">
          <AppIcon name="menu" :size="20" />
        </button>
        <button v-else class="icon-btn nav-toggle"
                :aria-label="navCollapsed ? '展开侧边栏' : '收起侧边栏'"
                :aria-expanded="!navCollapsed"
                :title="navCollapsed ? '展开侧边栏' : '收起侧边栏'"
                @click="toggleNavCollapsed">
          <AppIcon name="menu" :size="19" />
        </button>
        <div class="crumb"><span>{{ pageSection }}</span><span class="crumb-separator">/</span><strong>{{ pageTitle }}</strong></div>
        <div class="top-actions">
          <button class="search-trigger" :disabled="store.needsToken" aria-label="搜索设置与功能" @click="openPalette">
            <AppIcon name="search" :size="16" /><span>搜索设置与功能</span><kbd>Ctrl K</kbd>
          </button>
          <button class="icon-btn" :aria-label="themeResolved === 'dark' ? '切到浅色' : '切到深色'"
                  :title="themeResolved === 'dark' ? '切到浅色' : '切到深色'" @click="toggleTheme">
            <AppIcon :name="themeResolved === 'dark' ? 'sun' : 'moon'" :size="17" />
          </button>
        </div>
      </header>

      <main class="content">
        <div v-if="store.needsToken" class="card auth-card">
          <span class="auth-icon"><AppIcon name="shield" :size="24" /></span>
          <h1>需要管理 Token</h1>
          <p class="muted">填写 ACCESS_TOKEN 后进入管理界面。</p>
          <label class="field"><span>管理 Token</span><input v-model="tokenInput" type="password" placeholder="ACCESS_TOKEN" @keyup.enter="submitToken" /></label>
          <button class="btn primary" @click="submitToken"><AppIcon name="arrow-right" :size="16" />保存并进入</button>
        </div>

        <div v-else-if="store.error" class="card auth-card">
          <span class="auth-icon bad"><AppIcon name="alert-circle" :size="24" /></span>
          <h1>加载失败</h1>
          <p class="error">{{ store.error }}</p>
          <button class="btn primary" @click="loadAll"><AppIcon name="refresh" :size="16" />重试</button>
        </div>

        <component :is="page.component" v-else :key="page.name" />
      </main>
    </div>

    <Teleport to="body">
      <div v-if="paletteOpen" class="palette-backdrop" @click.self="closePalette">
        <div class="command-palette" role="dialog" aria-modal="true" aria-label="搜索设置与功能">
          <div class="palette-input">
            <AppIcon name="search" :size="19" />
            <input ref="commandInput" v-model="commandQuery" placeholder="输入页面、设置名称或配置键…" />
            <button class="icon-btn" aria-label="关闭搜索" @click="closePalette"><AppIcon name="x" :size="16" /></button>
          </div>
          <div class="palette-list">
            <button v-for="(command, index) in filteredCommands" :key="command.id"
                    :class="['palette-item', { selected: index === commandIndex }]"
                    @mouseenter="commandIndex = index" @click="runCommand(command)">
              <span class="palette-item-icon"><AppIcon :name="command.icon" :size="17" /></span>
              <span><strong>{{ command.name }}</strong><small>{{ command.detail }}</small></span>
              <AppIcon name="arrow-right" :size="15" />
            </button>
            <div v-if="!filteredCommands.length" class="palette-empty">没有匹配的页面或设置</div>
          </div>
          <div class="palette-foot"><span>↑↓ 选择</span><span>Enter 打开</span><span>Esc 关闭</span></div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
