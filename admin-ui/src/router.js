// 路由机制 + 组件映射。
//
// 真相源是 routes.meta.js（纯数据）；这里只负责把 name 映射到组件、
// 解析 hash、提供导航 API（形状对齐 vue-router，日后要换只改这个文件）。
import { computed, defineAsyncComponent, reactive } from 'vue'
import { store } from './store'
import { NAV_GROUPS, ROUTE_META } from './routes.meta'

// 首屏页面同步加载，其余按需拆包（照 MP 的 defineAsyncComponent 做法）
import Dashboard from './pages/Dashboard.vue'

const page = (loader) => defineAsyncComponent(loader)

const COMPONENTS = {
  dashboard: Dashboard,
  gateway: page(() => import('./pages/Gateway.vue')),
  stashdb: page(() => import('./pages/StashDB.vue')),
  'stashdb-performer': page(() => import('./pages/StashdbPerformer.vue')),
  'stashdb-studio': page(() => import('./pages/StashdbStudio.vue')),
  'stashdb-scene': page(() => import('./pages/StashdbScene.vue')),
  'stashdb-corpus': page(() => import('./pages/StashdbCorpus.vue')),
  diagnostics: page(() => import('./pages/Diagnostics.vue')),
  'stream-link': page(() => import('./pages/StreamLink.vue')),
  downloads: page(() => import('./pages/Downloads.vue')),
  scrape: page(() => import('./pages/Scrape.vue')),
  'scrape-duplicates': page(() => import('./pages/ScrapeDuplicates.vue')),
  settings: page(() => import('./pages/Settings.vue')),
  logs: page(() => import('./pages/Logs.vue')),
}

export const ROUTES = ROUTE_META.map(meta => {
  const component = COMPONENTS[meta.name]
  if (!component) console.warn(`[stashtool] 路由 ${meta.name} 没有对应组件`)
  return { ...meta, component }
})

export { NAV_GROUPS }

export const route = reactive({
  name: '',
  params: {},
  query: {},
  meta: null,      // 命中的路由定义
  path: '/',
})

export const currentRoute = computed(
  () => route.meta || ROUTES.find(r => r.name === route.name) || ROUTES[0],
)

function splitPath(pathname) {
  return String(pathname || '/').split('/').filter(Boolean)
}

function matchRoute(pathname) {
  const segs = splitPath(pathname)
  for (const r of ROUTES) {
    const pat = splitPath(r.path)
    if (pat.length !== segs.length) continue
    const params = {}
    let ok = true
    for (let i = 0; i < pat.length; i += 1) {
      if (pat[i].startsWith(':')) params[pat[i].slice(1)] = decodeURIComponent(segs[i])
      else if (pat[i] !== segs[i]) { ok = false; break }
    }
    if (ok) return { route: r, params }
  }
  return null
}

function parseHash(hash) {
  const raw = String(hash || '').replace(/^#/, '') || '/'
  const [pathname, search = ''] = raw.split('?')
  const query = Object.fromEntries(new URLSearchParams(search))
  const hit = matchRoute(pathname)
  if (!hit) return null
  return { ...hit, path: pathname, query }
}

// 旧书签/深链：这些页面已并进「Emby 网关」的标签，重定向过去而不是回落到概览
const LEGACY_PATHS = {
  '/customcss': '/gateway?tab=customcss',
  '/covers': '/gateway?tab=covers',
  '/public': '/gateway?tab=public',
  '/avdb': '/gateway',
  '/features': '/gateway',
  '/stash': '/',
}

function applyLocation({ initial = false } = {}) {
  let hash = window.location.hash
  const legacy = LEGACY_PATHS[String(hash || '').replace(/^#/, '').split('?')[0]]
  if (legacy) {
    window.location.replace('#' + legacy)   // 同步渲染，同时把地址栏改过去
    hash = '#' + legacy
  }
  const hit = parseHash(hash)
    || { route: ROUTES[0], params: {}, path: '/', query: {} }
  const changedPage = hit.path !== route.path || !route.name
  route.name = hit.route.name
  route.params = hit.params
  route.query = hit.query
  route.meta = hit.route
  route.path = hit.path
  if (changedPage && !initial) window.scrollTo({ top: 0, behavior: 'instant' })
}

function stripHash(hash) {
  return String(hash || '').replace(/^#/, '')
}

// 统一导航入口：脏表单在这里拦截（照 MP 的 router.beforeEach）
export function push(path, { force = false } = {}) {
  if (!path) return false
  if (!force && store.formDirty) {
    if (!window.confirm('当前设置还没保存，确定离开？')) return false
    store.formDirty = false
  }
  const target = path.startsWith('#') ? path.slice(1) : path
  if (stripHash(window.location.hash) === target) {
    applyLocation()
    return true
  }
  window.location.hash = target
  return true
}

export const replace = push

// 深链：`push('/settings?group=libraries')`；可选 field 用于全局搜索定位字段。
export function settingsPath(group, field = '') {
  if (!group) return '/settings'
  const params = new URLSearchParams({ group })
  if (field) params.set('field', field)
  return `/settings?${params.toString()}`
}

let started = false
export function startRouter() {
  if (started) return
  started = true
  window.addEventListener('hashchange', () => applyLocation())
  applyLocation({ initial: true })
}

export function useRoute() {
  return route
}

export function useRouter() {
  return { route, push, replace, settingsPath }
}
