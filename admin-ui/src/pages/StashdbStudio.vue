<script setup>
// StashDB 工作室详情页（docs/90 §14.3）：返回头 → 信息 + logo 两栏 → 统计行 → 标签页
// （场景 / 本店场景 / 子工作室 / 演员 / 链接）。
// 页面只由地址栏驱动：route.params.id 决定工作室，route.query.tab 决定标签；
// 切标签不重载详情，某个标签第一次被打开时才请求它的数据（场景两个 scope 各自缓存一页）。
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api, token } from '../api'
import AppIcon from '../components/AppIcon.vue'
import { useRoute, useRouter } from '../router'
import { createCardContext, renderCardHTML } from '../stashdb/card'
import StashdbPerformerFilter from '../stashdb/StashdbPerformerFilter.vue'
import '../stashdb/cards.css'
import { createListLoader, pageList, totalPages } from '../stashdb/detailList'
import { detailMediaTools, mapApiError } from '../stashdb/uiUtils'

const route = useRoute()
const router = useRouter()

const API_BASE = '/admin/api/stashdb'
const ROUTE_NAME = 'stashdb-studio'
const STUDIO_PATH = '/stashdb/studio/'
const PERF_PATH = '/stashdb/performer/'
const TABS = ['scenes', 'self', 'substudios', 'performers', 'links']
const TAB_LABELS = {
  scenes: '场景',
  self: '本店场景',
  substudios: '子工作室',
  performers: '演员',
  links: '链接',
}
// 上游 React 页的 hash 名（studio-scenes / sub-studios）也认，方便旧链接
const TAB_ALIASES = { 'all-scenes': 'scenes', 'studio-scenes': 'self', 'sub-studios': 'substudios' }
const PER_PAGE_OPTIONS = [24, 40, 60]
const SCENE_PER_PAGE = 40
const PERF_PER_PAGE = 24
const SUB_PER_PAGE = 24

// 演员排序白名单（后端 §14.2，与演员页同口径）
const PERF_SORTS = [
  { value: 'scene_count', label: '作品数' },
  { value: 'name', label: '名字' },
  { value: 'birthdate', label: '生日' },
  { value: 'career_start_year', label: '出道年份' },
  { value: 'debut', label: '首次登场' },
]

const GENDERS = [
  { value: 'FEMALE', label: '女' },
  { value: 'MALE', label: '男' },
  { value: 'TRANSGENDER_FEMALE', label: '跨性别女' },
  { value: 'TRANSGENDER_MALE', label: '跨性别男' },
  { value: 'INTERSEX', label: '间性' },
  { value: 'NON_BINARY', label: '非二元' },
  { value: 'UNKNOWN', label: '未知' },
]

// ---------------------------------------------------------------- 基础状态

const studioId = computed(() => String((route.params && route.params.id) || '').trim())
const detail = ref(null)          // { siteUrl, studio }
const config = ref(null)          // /stashdb/config（在库比对、播放地址、搜索链接）
const loading = ref(false)
const loadError = ref(null)       // { code, detail }
const activeTab = ref(normalizeTab(route.query && route.query.tab))

const studio = computed(() => (detail.value && detail.value.studio) || null)
const hasSubs = computed(() => (Number(studio.value && studio.value.subStudioCount) || 0) > 0)

function normalizeTab(value) {
  const raw = String(value || '').trim()
  const tab = TAB_ALIASES[raw] || raw
  return TABS.includes(tab) ? tab : 'scenes'
}

/** 子工作室相关的标签只在有子店时存在；地址里写了也回落到场景。 */
function availableTab(tab) {
  if (!TABS.includes(tab)) return 'scenes'
  if ((tab === 'self' || tab === 'substudios') && !hasSubs.value) return 'scenes'
  return tab
}

const tabs = computed(() => TABS.filter((tab) => (
  (tab === 'self' || tab === 'substudios') ? hasSubs.value : true
)))

function text(value) {
  return value === null || value === undefined ? '' : String(value)
}

// ---------------------------------------------------------------- 地址与图片

const siteUrl = computed(() => {
  const raw = (detail.value && detail.value.siteUrl) || (config.value && config.value.base) || 'https://stashdb.org'
  return String(raw).replace(/\/+$/, '')
})

const imgBase = computed(() => {
  const raw = (config.value && config.value.imageBase) || API_BASE
  return String(raw).replace(/\/+$/, '')
})

const externalUrl = computed(() => (studio.value ? `${siteUrl.value}/studios/${studio.value.id}` : siteUrl.value))

// 图片地址（api_key 鉴权）/ favicon：统一实现在 stashdb/uiUtils.js
const { withKey, imageSrc, faviconUrl } = detailMediaTools(() => imgBase.value, () => token())

// ---------------------------------------------------------------- 头部

const aliasesText = computed(() => {
  const list = studio.value && studio.value.aliases
  return Array.isArray(list) ? list.filter(Boolean).join('、') : ''
})

const parentId = computed(() => {
  const parent = studio.value && studio.value.parent
  return parent ? text(parent.id) : ''
})

const parentName = computed(() => {
  const parent = studio.value && studio.value.parent
  return (parent && text(parent.name)) || parentId.value
})

const homeUrl = computed(() => {
  const item = studio.value && studio.value.homeUrl
  return item && item.url ? item : null
})

const homeSite = computed(() => {
  const item = homeUrl.value
  return item && item.site && item.site !== 'Home' ? text(item.site) : ''
})

const imageList = computed(() => {
  const list = studio.value && studio.value.images
  return Array.isArray(list) ? list.filter((item) => item && item.id) : []
})

// 上游 width/height 可能是 -1（未知尺寸）：不做宽高比，logo 容器固定高度 + object-fit: contain
const logoId = computed(() => (imageList.value[0] ? imageList.value[0].id : ''))

const initial = computed(() => {
  const name = text(studio.value && studio.value.name).trim()
  return name ? name.charAt(0).toUpperCase() : '?'
})

const urls = computed(() => {
  const list = studio.value && studio.value.urls
  return Array.isArray(list) ? list.filter((item) => item && item.url) : []
})

// ---------------------------------------------------------------- 统计行

const stats = computed(() => {
  if (!studio.value) return []
  const items = [{ label: '作品', value: Number(studio.value.sceneCount) || 0, hint: '含子工作室' }]
  if (hasSubs.value) {
    items.push({ label: '本店', value: Number(studio.value.ownSceneCount) || 0, hint: '' })
    items.push({ label: '子工作室', value: Number(studio.value.subStudioCount) || 0, hint: '' })
  }
  items.push({ label: '演员', value: Number(studio.value.performerCount) || 0, hint: '' })
  return items
})

// ---------------------------------------------------------------- 场景标签页（两个 scope 各一份）

function blankScenes(scope) {
  return {
    scope, list: [], count: 0, page: 1, perPage: SCENE_PER_PAGE,
    loading: false, error: null, loaded: false, truncated: false, resolve: {},
  }
}

const sceneStates = reactive({ all: blankScenes('all'), self: blankScenes('self') })
const listLoader = createListLoader()

// 场景筛选（docs/90 §25）：与演员页同一个组件、同一套口径——标签 / 排序 / 发行日期，
// 两个 scope（场景 / 本店场景）共用一份条件，切 tab 时按同一条件重新取。
// 「工作室」那块在工作室页没有意义，组件里用 :show-studios="false" 关掉。
const sceneFilters = reactive({
  tags: [],
  tagModifier: 'ALL',
  tagGroup: '',           // 筛选标签组（语料组 key；与单个标签互斥）
  sort: 'date',
  dir: 'DESC',
  from: 0,
  to: 0,
})

/** 筛选面板读的「已应用」值（草稿状态在面板组件自己里面）。 */
const appliedSceneFilters = computed(() => ({
  tags: sceneFilters.tags,
  tagModifier: sceneFilters.tagModifier,
  tagGroup: sceneFilters.tagGroup,
  studios: [],
  parent: null,
  sort: sceneFilters.sort,
  dir: sceneFilters.dir,
  from: sceneFilters.from,
  to: sceneFilters.to,
}))

function onSceneFilterApply(next) {
  if (!next) return
  sceneFilters.tagGroup = String(next.tagGroup || '')
  sceneFilters.tags = sceneFilters.tagGroup ? [] : (Array.isArray(next.tags) ? next.tags : [])
  sceneFilters.tagModifier = sceneFilters.tagGroup ? 'ALL' : (next.tagModifier || 'ALL')
  sceneFilters.sort = next.sort || 'date'
  sceneFilters.dir = next.dir || 'DESC'
  sceneFilters.from = Number(next.from) || 0
  sceneFilters.to = Number(next.to) || 0
  sceneStates.all.page = 1
  sceneStates.self.page = 1
  loadScenes(activeScope.value)
}

const activeScope = computed(() => (activeTab.value === 'self' ? 'self' : 'all'))
const sceneState = computed(() => sceneStates[activeScope.value])
const sceneTotalPages = computed(() => totalPages(sceneState.value.count, sceneState.value.perPage))
const scenePages = computed(() => pageList(sceneState.value.page, sceneTotalPages.value))

const cardCtx = computed(() => createCardContext({
  base: imgBase.value,
  apiKey: token(),
  siteUrl: siteUrl.value,
  localUrl: (config.value && config.value.playerUrl) || '',
  resolveMap: sceneState.value.resolve,
  searchLinks: (config.value && config.value.search) || {},
  performerPath: PERF_PATH,
  studioPath: STUDIO_PATH,
  scenePath: '/stashdb/scene/',
}))

const cardsHtml = computed(() => sceneState.value.list.map((scene) => renderCardHTML(scene, cardCtx.value)).join(''))

const sceneStatus = computed(() => {
  const state = sceneState.value
  if (!state.loaded && state.loading) return '正在读取场景…'
  if (!state.count) return '共 0 部'
  const tail = state.truncated ? ' · 只对前 5000 部排序' : ''
  return `共 ${state.count} 部 · 第 ${state.page}/${sceneTotalPages.value} 页${tail}`
})

const sceneEmptyText = computed(() => {
  if (sceneFilters.tags.length || sceneFilters.tagGroup) return '这组标签下没有场景（可换「任一」或去掉部分标签）。'
  if (sceneFilters.from || sceneFilters.to) return '这个发行日期区间内没有场景。'
  return activeScope.value === 'self'
    ? '该工作室本身没有直接挂的场景（场景都挂在子工作室下）。'
    : '上游暂无该工作室的场景。'
})

// ---------------------------------------------------------------- 演员标签页

const perfState = reactive({
  list: [], count: 0, page: 1, perPage: PERF_PER_PAGE,
  loading: false, error: null, loaded: false,
})
const perfForm = reactive({ q: '', gender: '', sort: 'scene_count', dir: 'DESC' })

const perfTotalPages = computed(() => totalPages(perfState.count, perfState.perPage))
const perfPages = computed(() => pageList(perfState.page, perfTotalPages.value))

const perfStatus = computed(() => {
  if (!perfState.loaded && perfState.loading) return '正在读取演员…'
  if (!perfState.count) return '共 0 位演员'
  return `共 ${perfState.count} 位演员 · 第 ${perfState.page}/${perfTotalPages.value} 页`
})

const perfDirLabel = computed(() => (perfForm.dir === 'DESC' ? '↓ 降序' : '↑ 升序'))
const perfDirHint = computed(() => (perfForm.dir === 'DESC' ? '当前降序，点击切换为升序' : '当前升序，点击切换为降序'))

const perfFiltered = computed(() => !!(perfForm.q.trim() || perfForm.gender || perfForm.sort !== 'scene_count' || perfForm.dir !== 'DESC'))

// 父工作室（演员都挂在子店上）：只在没有筛选时给提示，免得挡住筛选结果
const perfParentHint = computed(() => (
  !perfFiltered.value
  && (Number(studio.value && studio.value.performerCount) || 0) === 0
  && hasSubs.value
))

const perfEmptyText = computed(() => (
  perfFiltered.value
    ? '没有符合条件的演员。'
    : '上游暂无该工作室的演员。'
))

function initialOf(name) {
  const value = text(name).trim()
  return value ? value.charAt(0).toUpperCase() : '?'
}

function performerAvatar(item) {
  const list = (item && item.images) || []
  return list.length && list[0] && list[0].id ? imageSrc(list[0].id, 200) : ''
}

// ---------------------------------------------------------------- 子工作室标签页

const subState = reactive({
  list: [], count: 0, page: 1, perPage: SUB_PER_PAGE,
  loading: false, error: null, loaded: false,
})
const subForm = reactive({ q: '' })

const subTotalPages = computed(() => totalPages(subState.count, subState.perPage))
const subPages = computed(() => pageList(subState.page, subTotalPages.value))

const subStatus = computed(() => {
  if (!subState.loaded && subState.loading) return '正在读取子工作室…'
  if (!subState.count) return '共 0 个子工作室'
  return `共 ${subState.count} 个子工作室 · 第 ${subState.page}/${subTotalPages.value} 页`
})

const subEmptyText = computed(() => (
  subForm.q.trim() ? '没有符合条件的子工作室。' : '该工作室没有子工作室。'
))

function subLogo(item) {
  const list = (item && item.images) || []
  return list.length && list[0] && list[0].id ? imageSrc(list[0].id, 200) : ''
}

// ---------------------------------------------------------------- 请求

const mapError = mapApiError

async function loadConfig() {
  try {
    config.value = await api.stashdbConfig()
  } catch {
    config.value = null    // 只影响「在库」角标与播放地址，不挡详情
  }
}

function resetTabs() {
  sceneStates.all = blankScenes('all')
  sceneStates.self = blankScenes('self')
  sceneFilters.tags = []
  sceneFilters.tagModifier = 'ALL'
  sceneFilters.tagGroup = ''
  sceneFilters.sort = 'date'
  sceneFilters.dir = 'DESC'
  sceneFilters.from = 0
  sceneFilters.to = 0
  perfState.list = []
  perfState.count = 0
  perfState.page = 1
  perfState.error = null
  perfState.loaded = false
  perfForm.q = ''
  perfForm.gender = ''
  perfForm.sort = 'scene_count'
  perfForm.dir = 'DESC'
  subState.list = []
  subState.count = 0
  subState.page = 1
  subState.error = null
  subState.loaded = false
  subForm.q = ''
}

let detailSeq = 0

async function loadDetail(options = {}) {
  const id = studioId.value
  const mine = ++detailSeq
  resetTabs()
  if (!id) {
    detail.value = null
    loadError.value = { code: 'missing_id', detail: '' }
    loading.value = false
    return
  }
  detail.value = null
  loading.value = true
  loadError.value = null
  try {
    const res = await api.stashdbStudio(id, !!(options && options.refresh))
    if (mine !== detailSeq) return
    if (res && res.error) {
      loadError.value = { code: res.error, detail: text(res.detail) }
      return
    }
    if (!res || !res.studio) {
      loadError.value = { code: 'not_found', detail: '' }
      return
    }
    detail.value = res
    const wanted = normalizeTab(route.query && route.query.tab)
    activeTab.value = availableTab(wanted)
    if (wanted !== activeTab.value) {
      pushTab(activeTab.value)     // 地址里的标签在当前工作室不存在：把地址栏拉回场景
    }
    ensureTab(activeTab.value)
  } catch (err) {
    if (mine !== detailSeq) return
    loadError.value = mapError(err)
  } finally {
    if (mine === detailSeq) loading.value = false
  }
}

async function loadScenes(scope = activeScope.value) {
  const id = studioId.value
  if (!id) return
  const state = sceneStates[scope]
  await listLoader.load(`scenes:${scope}`, () => api.stashdbStudioScenes(id, {
    page: state.page,
    per_page: state.perPage,
    scope,
    tags: sceneFilters.tags.map((tag) => tag.id).filter(Boolean).join(','),
    tagmod: sceneFilters.tags.length ? sceneFilters.tagModifier : '',
    tag_group: sceneFilters.tagGroup || '',
    sort: sceneFilters.sort,
    dir: sceneFilters.dir,
    date_from: sceneFilters.from,
    date_to: sceneFilters.to,
  }), {
    onStart: () => { state.loading = true; state.error = null },
    onData: async (res) => {
      if (res && res.error) {
        state.list = []
        state.count = 0
        state.resolve = {}
        state.error = { code: res.error, detail: text(res.detail) }
        return
      }
      const scenes = (res && Array.isArray(res.scenes)) ? res.scenes : []
      state.list = scenes
      state.count = Number(res && res.count) || 0
      state.truncated = !!(res && res.truncated)
      if (res && Number(res.page)) state.page = Number(res.page)
      if (res && Number(res.perPage)) state.perPage = Number(res.perPage)
      state.loaded = true
      await resolveLocal(scope, scenes)
    },
    onError: (err) => {
      state.list = []
      state.count = 0
      state.resolve = {}
      state.error = mapError(err)
    },
    onFinally: () => { state.loading = false },
  })
}

/** 「在库」角标：只拿当前页的 id 换本地场景 id / 播放地址；本地比对关掉就整段跳过。 */
async function resolveLocal(scope, scenes) {
  const state = sceneStates[scope]
  const localMatch = !!(config.value && config.value.localMatch)
  const ids = (scenes || []).map((scene) => scene && scene.id).filter(Boolean)
  if (!localMatch || !ids.length) {
    state.resolve = {}
    return
  }
  try {
    const data = await api.stashdbResolveScenes(ids)
    if (data && data.enabled === false) {
      state.resolve = {}
      return
    }
    const map = {}
    for (const row of (data && data.results) || []) {
      if (row && row.id && row.found) map[row.id] = { url: row.url || '', localId: row.localId || '' }
    }
    state.resolve = map
  } catch {
    state.resolve = {}   // 在库标记是增强信息，失败不影响浏览
  }
}

async function loadPerformers() {
  const id = studioId.value
  if (!id) return
  await listLoader.load('performers', () => api.stashdbStudioPerformers(id, {
    page: perfState.page,
    per_page: perfState.perPage,
    q: perfForm.q.trim(),
    gender: perfForm.gender,
    sort: perfForm.sort,
    dir: perfForm.dir,
  }), {
    onStart: () => { perfState.loading = true; perfState.error = null },
    onData: (res) => {
      if (res && res.error) {
        perfState.list = []
        perfState.count = 0
        perfState.error = { code: res.error, detail: text(res.detail) }
        return
      }
      perfState.list = (res && Array.isArray(res.performers)) ? res.performers : []
      perfState.count = Number(res && res.count) || 0
      if (res && Number(res.page)) perfState.page = Number(res.page)
      if (res && Number(res.perPage)) perfState.perPage = Number(res.perPage)
      perfState.loaded = true
    },
    onError: (err) => {
      perfState.list = []
      perfState.count = 0
      perfState.error = mapError(err)
    },
    onFinally: () => { perfState.loading = false },
  })
}

async function loadSubstudios() {
  const id = studioId.value
  if (!id) return
  await listLoader.load('substudios', () => api.stashdbStudioSubstudios(id, {
    page: subState.page,
    per_page: subState.perPage,
    q: subForm.q.trim(),
    sort: 'name',
    dir: 'ASC',
  }), {
    onStart: () => { subState.loading = true; subState.error = null },
    onData: (res) => {
      if (res && res.error) {
        subState.list = []
        subState.count = 0
        subState.error = { code: res.error, detail: text(res.detail) }
        return
      }
      subState.list = (res && Array.isArray(res.studios)) ? res.studios : []
      subState.count = Number(res && res.count) || 0
      if (res && Number(res.page)) subState.page = Number(res.page)
      if (res && Number(res.perPage)) subState.perPage = Number(res.perPage)
      subState.loaded = true
    },
    onError: (err) => {
      subState.list = []
      subState.count = 0
      subState.error = mapError(err)
    },
    onFinally: () => { subState.loading = false },
  })
}


/** 某个标签第一次被打开时才请求它的数据（详情没到手前不发请求，避免与详情加载抢）。 */
function ensureTab(tab) {
  if (!studioId.value || !detail.value) return
  if (tab === 'scenes' && !sceneStates.all.loaded && !sceneStates.all.loading) loadScenes('all')
  if (tab === 'self' && !sceneStates.self.loaded && !sceneStates.self.loading) loadScenes('self')
  if (tab === 'substudios' && !subState.loaded && !subState.loading) loadSubstudios()
  if (tab === 'performers' && !perfState.loaded && !perfState.loading) loadPerformers()
}

// ---------------------------------------------------------------- 交互

function selectTab(tab) {
  if (!tabs.value.includes(tab) || tab === activeTab.value) return
  activeTab.value = tab
  pushTab(tab)
  ensureTab(tab)
}

function pushTab(tab) {
  const id = studioId.value
  if (!id) return
  const target = tab === 'scenes' ? `${STUDIO_PATH}${id}` : `${STUDIO_PATH}${id}?tab=${tab}`
  router.push(target, { force: true })
}

function goScenePage(page) {
  const state = sceneState.value
  const next = Math.min(Math.max(1, Number(page) || 1), sceneTotalPages.value)
  if (next === state.page && state.loaded) return
  state.page = next
  loadScenes(activeScope.value)
}

function setScenePerPage(event) {
  const value = Number(event && event.target && event.target.value)
  if (!PER_PAGE_OPTIONS.includes(value)) return
  const state = sceneState.value
  state.perPage = value
  state.page = 1
  loadScenes(activeScope.value)
}

function goPerfPage(page) {
  const next = Math.min(Math.max(1, Number(page) || 1), perfTotalPages.value)
  if (next === perfState.page && perfState.loaded) return
  perfState.page = next
  loadPerformers()
}

function setPerfPerPage(event) {
  const value = Number(event && event.target && event.target.value)
  if (!PER_PAGE_OPTIONS.includes(value)) return
  perfState.perPage = value
  perfState.page = 1
  loadPerformers()
}

let perfTimer = 0
function onPerfQuery() {
  window.clearTimeout(perfTimer)
  perfTimer = window.setTimeout(() => {
    perfState.page = 1
    loadPerformers()
  }, 300)
}

function reloadPerformers() {
  perfState.page = 1
  loadPerformers()
}

function togglePerfDir() {
  perfForm.dir = perfForm.dir === 'DESC' ? 'ASC' : 'DESC'
  reloadPerformers()
}

function goSubPage(page) {
  const next = Math.min(Math.max(1, Number(page) || 1), subTotalPages.value)
  if (next === subState.page && subState.loaded) return
  subState.page = next
  loadSubstudios()
}

function setSubPerPage(event) {
  const value = Number(event && event.target && event.target.value)
  if (!PER_PAGE_OPTIONS.includes(value)) return
  subState.perPage = value
  subState.page = 1
  loadSubstudios()
}

let subTimer = 0
function onSubQuery() {
  window.clearTimeout(subTimer)
  subTimer = window.setTimeout(() => {
    subState.page = 1
    loadSubstudios()
  }, 300)
}

function reloadSubstudios() {
  subState.page = 1
  loadSubstudios()
}

function openStudio(id) {
  if (!id) return
  router.push(`${STUDIO_PATH}${id}`)
}

function openPerformer(id) {
  if (!id) return
  router.push(`${PERF_PATH}${id}`)
}

function onFaviconError(event) {
  const node = event && event.target
  if (node && node.style) node.style.visibility = 'hidden'
}

// ---------------------------------------------------------------- 错误文案

const errorInfo = computed(() => {
  const err = loadError.value
  if (!err) return null
  switch (err.code) {
    case 'missing_id':
      return { cls: 'bad', text: '地址里缺少工作室 ID：请从「StashDB 浏览」的卡片进入。', action: 'back' }
    case 'not_configured':
      return { cls: 'warn', text: '还没有可用的 StashDB 连接：先在「StashDB 浏览」页的连接卡填站点与 API Key，再回到这里。', action: 'back' }
    case 'not_authorized':
      return { cls: 'warn', text: 'API Key 无效或已重置：在「StashDB 浏览」页的连接卡重新粘贴一把后再打开。', action: 'back' }
    case 'unauthorized':
      return { cls: 'bad', text: '管理 Token 无效（401）：在概览页填一次与 ACCESS_TOKEN 相同的值。', action: 'back' }
    case 'bad_request':
      return { cls: 'bad', text: `工作室 ID 无效（应为 StashDB 的 UUID）：${err.detail || '请求被拒绝'}`, action: 'back' }
    case 'not_found':
      return { cls: 'warn', text: '上游找不到这个工作室：可能已被删除，或 ID 有误。', action: 'back' }
    case 'upstream_failed':
      return { cls: 'bad', text: `StashDB 上游失败：${err.detail || '网络或代理不可用，稍后点「重试」。'}`, action: 'retry' }
    default:
      return { cls: 'bad', text: `加载失败：${err.detail || err.code}`, action: 'retry' }
  }
})

function tabErrorInfo(err) {
  if (!err) return null
  if (err.code === 'not_configured') {
    return { cls: 'warn', text: '还没有可用的 StashDB 连接：先去「StashDB 浏览」页连接。', link: true }
  }
  if (err.code === 'not_authorized') {
    return { cls: 'warn', text: 'API Key 无效或已重置：去「StashDB 浏览」页的连接卡重新验证。', link: true }
  }
  if (err.code === 'unauthorized') {
    return { cls: 'bad', text: '管理 Token 无效（401）：在概览页填一次与 ACCESS_TOKEN 相同的值。', link: false }
  }
  if (err.code === 'bad_request') {
    return { cls: 'bad', text: `请求参数被拒绝：${err.detail || '未知原因'}`, link: false }
  }
  if (err.code === 'not_found') {
    return { cls: 'warn', text: '上游找不到这个工作室：可能已被删除，或 ID 有误。', link: false }
  }
  return { cls: 'bad', text: `StashDB 上游失败：${err.detail || '网络或代理不可用，稍后重试'}`, link: false }
}

const sceneErrorInfo = computed(() => tabErrorInfo(sceneState.value.error))
const perfErrorInfo = computed(() => tabErrorInfo(perfState.error))
const subErrorInfo = computed(() => tabErrorInfo(subState.error))

// ---------------------------------------------------------------- 路由同步

// 浏览器前进/后退或手改地址：地址栏说了算（只同步标签，不重载详情）
watch(
  () => route.query,
  (query) => {
    if (route.name && route.name !== ROUTE_NAME) return
    if (String((route.params && route.params.id) || '') !== studioId.value) return
    const next = availableTab(normalizeTab(query && query.tab))
    if (next === activeTab.value) return
    activeTab.value = next
    ensureTab(next)
  },
)

// 换工作室：整页重读
watch(studioId, () => {
  if (route.name && route.name !== ROUTE_NAME) return
  loadDetail()
})

onMounted(async () => {
  await loadConfig()
  await loadDetail()
})

onBeforeUnmount(() => {
  window.clearTimeout(perfTimer)
  window.clearTimeout(subTimer)
})
</script>

<template>
  <div class="sdb-studio">
    <a class="sdb-studio-back" href="#/stashdb">← StashDB 浏览</a>

    <div v-if="loading && !studio" class="sdb-studio-loading">正在读取工作室信息…</div>

    <div v-else-if="errorInfo" class="banner" :class="errorInfo.cls">
      <span>{{ errorInfo.text }}</span>
      <button
        v-if="errorInfo.action === 'retry'"
        type="button"
        class="btn quiet sdb-studio-retry"
        @click="loadDetail()"
      >
        重试
      </button>
      <a v-else class="sdb-studio-back-inline" href="#/stashdb">返回 StashDB 浏览</a>
    </div>

    <template v-else-if="studio">
      <header class="sdb-studio-head">
        <div class="sdb-studio-info">
          <div class="sdb-studio-title">
            <h1 :class="{ 'is-deleted': studio.deleted }">{{ studio.name }}</h1>
            <span
              v-if="studio.isFavorite"
              class="sdb-studio-fav"
              role="img"
              title="StashDB 收藏"
              aria-label="StashDB 收藏"
            >★</span>
            <a
              class="btn quiet sdb-studio-ext"
              :href="externalUrl"
              target="_blank"
              rel="noopener noreferrer"
              :aria-label="`在 StashDB 打开 ${studio.name} 的原页面`"
            >在 StashDB 打开 ↗</a>
          </div>

          <p v-if="parentId" class="sdb-studio-parent">
            属于
            <a
              :href="`#${STUDIO_PATH}${parentId}`"
              :aria-label="`打开父工作室 ${parentName}`"
              @click.prevent="openStudio(parentId)"
            >{{ parentName }}</a>
          </p>

          <p v-if="homeUrl" class="sdb-studio-home">
            <span v-if="homeSite" class="sdb-studio-home-site">{{ homeSite }}：</span>
            <a :href="homeUrl.url" target="_blank" rel="noopener noreferrer">{{ homeUrl.url }}</a>
          </p>

          <p v-if="aliasesText" class="sdb-studio-alias">别名：{{ aliasesText }}</p>
        </div>

        <figure class="sdb-studio-logo">
          <img
            v-if="logoId"
            :src="imageSrc(logoId, 400)"
            :alt="`${studio.name} 的 logo`"
            loading="lazy"
          >
          <span v-else class="sdb-studio-logo-empty" aria-hidden="true">{{ initial }}</span>
        </figure>
      </header>

      <div v-if="studio.deleted" class="banner warn">该工作室在 StashDB 上已被删除。</div>

      <ul class="sdb-studio-stats" aria-label="工作室统计">
        <li v-for="item in stats" :key="item.label">
          <span class="sdb-studio-stat-label">{{ item.label }}</span>
          <strong class="sdb-studio-stat-value">{{ item.value }}</strong>
          <span v-if="item.hint" class="sdb-studio-stat-hint">{{ item.hint }}</span>
        </li>
      </ul>

      <div class="sdb-studio-tabs" role="tablist" aria-label="工作室详情分区">
        <button
          v-for="tab in tabs"
          :key="tab"
          :id="`sdb-studio-tab-${tab}`"
          type="button"
          role="tab"
          class="sdb-studio-tab"
          :class="{ active: activeTab === tab }"
          :aria-selected="activeTab === tab"
          :aria-controls="`sdb-studio-panel-${tab}`"
          @click="selectTab(tab)"
        >
          {{ TAB_LABELS[tab] }}
          <span v-if="tab === 'scenes' && studio.sceneCount" class="sdb-studio-tab-n">{{ studio.sceneCount }}</span>
          <span v-else-if="tab === 'substudios' && studio.subStudioCount" class="sdb-studio-tab-n">{{ studio.subStudioCount }}</span>
          <span v-else-if="tab === 'performers' && studio.performerCount" class="sdb-studio-tab-n">{{ studio.performerCount }}</span>
        </button>
      </div>

      <section
        v-if="activeTab === 'scenes' || activeTab === 'self'"
        :id="`sdb-studio-panel-${activeTab}`"
        role="tabpanel"
        :aria-labelledby="`sdb-studio-tab-${activeTab}`"
        class="sdb-studio-panel"
      >
        <StashdbPerformerFilter
          :show-studios="false"
          :model-value="appliedSceneFilters"
          @apply="onSceneFilterApply"
        />

        <div class="sdb-studio-status" role="status" aria-live="polite">
          <span v-if="sceneState.loading" class="sdb-studio-spin" aria-hidden="true"></span>
          <span>{{ sceneStatus }}</span>
        </div>

        <div v-if="sceneErrorInfo" class="banner" :class="sceneErrorInfo.cls">
          <span>{{ sceneErrorInfo.text }}</span>
          <button
            v-if="!sceneErrorInfo.link"
            type="button"
            class="btn quiet sdb-studio-retry"
            @click="loadScenes(activeScope)"
          >重试</button>
          <a v-else class="sdb-studio-back-inline" href="#/stashdb">去连接 / 验证 Key</a>
        </div>

        <template v-else>
          <div v-if="sceneState.loading && !sceneState.list.length" class="sdb-studio-loading">正在抓取该工作室的场景…</div>
          <div v-else-if="!sceneState.loading && !sceneState.list.length" class="sdb-studio-empty">
            {{ sceneEmptyText }}
          </div>

          <div v-else class="sdb-root">
            <div class="row" v-html="cardsHtml"></div>
          </div>

          <div v-if="sceneState.count > 0" class="sdb-studio-pager">
            <button
              type="button"
              class="sdb-studio-pg"
              :disabled="sceneState.page <= 1 || sceneState.loading"
              aria-label="上一页"
              @click="goScenePage(sceneState.page - 1)"
            >上一页</button>
            <button
              v-for="page in scenePages"
              :key="'sc-' + page"
              type="button"
              class="sdb-studio-pg"
              :class="{ on: page === sceneState.page }"
              :aria-label="`第 ${page} 页`"
              :aria-current="page === sceneState.page ? 'page' : undefined"
              @click="goScenePage(page)"
            >{{ page }}</button>
            <button
              type="button"
              class="sdb-studio-pg"
              :disabled="sceneState.page >= sceneTotalPages || sceneState.loading"
              aria-label="下一页"
              @click="goScenePage(sceneState.page + 1)"
            >下一页</button>
            <select
              class="sdb-studio-perpage"
              :value="String(sceneState.perPage)"
              aria-label="每页条数"
              @change="setScenePerPage"
            >
              <option v-for="size in PER_PAGE_OPTIONS" :key="'scs-' + size" :value="String(size)">每页 {{ size }}</option>
            </select>
          </div>
        </template>
      </section>

      <section
        v-if="activeTab === 'performers'"
        id="sdb-studio-panel-performers"
        role="tabpanel"
        aria-labelledby="sdb-studio-tab-performers"
        class="sdb-studio-panel"
      >
        <div class="sdb-studio-filters">
          <input
            v-model="perfForm.q"
            type="search"
            placeholder="按演员名字筛选"
            aria-label="按演员名字筛选"
            spellcheck="false"
            @input="onPerfQuery"
          >
          <select v-model="perfForm.gender" aria-label="性别筛选" @change="reloadPerformers()">
            <option value="">全部性别</option>
            <option v-for="gender in GENDERS" :key="gender.value" :value="gender.value">{{ gender.label }}</option>
          </select>
          <select v-model="perfForm.sort" aria-label="排序字段" @change="reloadPerformers()">
            <option v-for="item in PERF_SORTS" :key="item.value" :value="item.value">{{ item.label }}</option>
          </select>
          <button
            type="button"
            class="sdb-studio-dir"
            :aria-label="perfDirHint"
            :title="perfDirHint"
            @click="togglePerfDir"
          >{{ perfDirLabel }}</button>
        </div>

        <p v-if="perfParentHint" class="sdb-studio-hint">
          父工作室不直接挂演员，点上面的「子工作室」查看。
        </p>

        <div class="sdb-studio-status" role="status" aria-live="polite">
          <span v-if="perfState.loading" class="sdb-studio-spin" aria-hidden="true"></span>
          <span>{{ perfStatus }}</span>
        </div>

        <div v-if="perfErrorInfo" class="banner" :class="perfErrorInfo.cls">
          <span>{{ perfErrorInfo.text }}</span>
          <button
            v-if="!perfErrorInfo.link"
            type="button"
            class="btn quiet sdb-studio-retry"
            @click="loadPerformers()"
          >重试</button>
          <a v-else class="sdb-studio-back-inline" href="#/stashdb">去连接 / 验证 Key</a>
        </div>

        <template v-else>
          <div v-if="perfState.loading && !perfState.list.length" class="sdb-studio-loading">正在读取演员…</div>
          <div v-else-if="!perfState.loading && !perfState.list.length" class="sdb-studio-empty">
            {{ perfEmptyText }}
          </div>

          <ul v-else class="sdb-studio-grid">
            <li v-for="person in perfState.list" :key="person.id" class="sdb-studio-cell">
              <button
                type="button"
                class="sdb-studio-perf"
                :aria-label="`打开 ${person.name} 的详情页`"
                @click="openPerformer(person.id)"
              >
                <span class="sdb-studio-avatar">
                  <img v-if="performerAvatar(person)" :src="performerAvatar(person)" alt="" loading="lazy">
                  <span v-else>{{ initialOf(person.name) }}</span>
                </span>
                <span class="sdb-studio-perf-body">
                  <span class="sdb-studio-perf-name">
                    {{ person.name }}
                    <span v-if="person.isFavorite" class="sdb-studio-perf-fav" aria-hidden="true">★</span>
                  </span>
                  <span class="sdb-studio-perf-meta">
                    <span v-if="person.genderIcon || person.genderLabel" class="sdb-studio-perf-gender">
                      <span v-if="person.genderIcon" aria-hidden="true">{{ person.genderIcon }}</span>
                      <span>{{ person.genderLabel }}</span>
                    </span>
                    <span v-if="person.age" class="sdb-studio-perf-age">{{ person.age }} 岁</span>
                    <span v-if="person.countryName || person.country" class="sdb-studio-perf-country">
                      {{ person.countryName || person.country }}
                    </span>
                  </span>
                  <span class="sdb-studio-perf-meta">
                    <span class="sdb-studio-perf-scenes">作品 {{ person.sceneCount || 0 }}</span>
                    <span v-if="person.breastLabel" class="sdb-studio-perf-breast">胸型 {{ person.breastLabel }}</span>
                  </span>
                  <span v-if="person.deleted" class="sdb-studio-perf-deleted">已删除</span>
                </span>
              </button>
            </li>
          </ul>

          <div v-if="perfState.count > 0" class="sdb-studio-pager">
            <button
              type="button"
              class="sdb-studio-pg"
              :disabled="perfState.page <= 1 || perfState.loading"
              aria-label="上一页"
              @click="goPerfPage(perfState.page - 1)"
            >上一页</button>
            <button
              v-for="page in perfPages"
              :key="'pf-' + page"
              type="button"
              class="sdb-studio-pg"
              :class="{ on: page === perfState.page }"
              :aria-label="`第 ${page} 页`"
              :aria-current="page === perfState.page ? 'page' : undefined"
              @click="goPerfPage(page)"
            >{{ page }}</button>
            <button
              type="button"
              class="sdb-studio-pg"
              :disabled="perfState.page >= perfTotalPages || perfState.loading"
              aria-label="下一页"
              @click="goPerfPage(perfState.page + 1)"
            >下一页</button>
            <select
              class="sdb-studio-perpage"
              :value="String(perfState.perPage)"
              aria-label="每页条数"
              @change="setPerfPerPage"
            >
              <option v-for="size in PER_PAGE_OPTIONS" :key="'pfs-' + size" :value="String(size)">每页 {{ size }}</option>
            </select>
          </div>
        </template>
      </section>

      <section
        v-if="activeTab === 'substudios'"
        id="sdb-studio-panel-substudios"
        role="tabpanel"
        aria-labelledby="sdb-studio-tab-substudios"
        class="sdb-studio-panel"
      >
        <div class="sdb-studio-filters">
          <input
            v-model="subForm.q"
            type="search"
            placeholder="按子工作室名字筛选"
            aria-label="按子工作室名字筛选"
            spellcheck="false"
            @input="onSubQuery"
          >
        </div>

        <div class="sdb-studio-status" role="status" aria-live="polite">
          <span v-if="subState.loading" class="sdb-studio-spin" aria-hidden="true"></span>
          <span>{{ subStatus }}</span>
        </div>

        <div v-if="subErrorInfo" class="banner" :class="subErrorInfo.cls">
          <span>{{ subErrorInfo.text }}</span>
          <button
            v-if="!subErrorInfo.link"
            type="button"
            class="btn quiet sdb-studio-retry"
            @click="loadSubstudios()"
          >重试</button>
          <a v-else class="sdb-studio-back-inline" href="#/stashdb">去连接 / 验证 Key</a>
        </div>

        <template v-else>
          <div v-if="subState.loading && !subState.list.length" class="sdb-studio-loading">正在读取子工作室…</div>
          <div v-else-if="!subState.loading && !subState.list.length" class="sdb-studio-empty">
            {{ subEmptyText }}
          </div>

          <ul v-else class="sdb-studio-grid">
            <li v-for="child in subState.list" :key="child.id" class="sdb-studio-cell">
              <button
                type="button"
                class="sdb-studio-sub"
                :aria-label="`打开子工作室 ${child.name}`"
                @click="openStudio(child.id)"
              >
                <span class="sdb-studio-sub-logo">
                  <img v-if="subLogo(child)" :src="subLogo(child)" alt="" loading="lazy">
                  <span v-else aria-hidden="true">{{ initialOf(child.name) }}</span>
                </span>
                <span class="sdb-studio-sub-body">
                  <span class="sdb-studio-sub-name">
                    {{ child.name }}
                    <span v-if="child.isFavorite" class="sdb-studio-sub-fav" aria-hidden="true">★</span>
                  </span>
                  <span v-if="child.deleted" class="sdb-studio-sub-deleted">已删除</span>
                </span>
              </button>
            </li>
          </ul>

          <div v-if="subState.count > 0" class="sdb-studio-pager">
            <button
              type="button"
              class="sdb-studio-pg"
              :disabled="subState.page <= 1 || subState.loading"
              aria-label="上一页"
              @click="goSubPage(subState.page - 1)"
            >上一页</button>
            <button
              v-for="page in subPages"
              :key="'sb-' + page"
              type="button"
              class="sdb-studio-pg"
              :class="{ on: page === subState.page }"
              :aria-label="`第 ${page} 页`"
              :aria-current="page === subState.page ? 'page' : undefined"
              @click="goSubPage(page)"
            >{{ page }}</button>
            <button
              type="button"
              class="sdb-studio-pg"
              :disabled="subState.page >= subTotalPages || subState.loading"
              aria-label="下一页"
              @click="goSubPage(subState.page + 1)"
            >下一页</button>
            <select
              class="sdb-studio-perpage"
              :value="String(subState.perPage)"
              aria-label="每页条数"
              @change="setSubPerPage"
            >
              <option v-for="size in PER_PAGE_OPTIONS" :key="'sbs-' + size" :value="String(size)">每页 {{ size }}</option>
            </select>
          </div>
        </template>
      </section>

      <section
        v-if="activeTab === 'links'"
        id="sdb-studio-panel-links"
        role="tabpanel"
        aria-labelledby="sdb-studio-tab-links"
        class="sdb-studio-panel"
      >
        <ul v-if="urls.length" class="sdb-studio-links">
          <li v-for="(item, index) in urls" :key="'link-' + index">
            <a class="sdb-studio-link" :href="item.url" target="_blank" rel="noopener noreferrer">
              <img
                v-if="item.domain"
                class="sdb-studio-link-icon"
                :src="faviconUrl(item.domain)"
                alt=""
                width="28"
                height="28"
                loading="lazy"
                @error="onFaviconError"
              >
              <span v-else class="sdb-studio-link-icon sdb-studio-link-icon-empty" aria-hidden="true"><AppIcon name="link" :size="14" /></span>
              <span class="sdb-studio-link-body">
                <span class="sdb-studio-link-site">{{ item.site || item.domain || '链接' }}</span>
                <span class="sdb-studio-link-url">{{ item.url }}</span>
              </span>
            </a>
          </li>
        </ul>
        <div v-else class="sdb-studio-empty">该工作室没有外链。</div>
      </section>
    </template>
  </div>
</template>

<style>
/* 页面级样式：全部挂在 .sdb-studio 下，只用语义令牌，深色主题自动生效 */
.sdb-studio { max-width: 100%; }
.sdb-studio .sdb-studio-back {
  display: inline-flex; align-items: center; gap: 6px;
  margin-bottom: 10px; color: var(--fg-muted); font-size: 12px; text-decoration: none;
}
.sdb-studio .sdb-studio-back:hover { color: var(--link); text-decoration: underline; }

.sdb-studio .sdb-studio-head {
  display: grid; grid-template-columns: minmax(0, 1fr) minmax(220px, 300px);
  gap: 18px; align-items: start; margin-bottom: 14px;
}
.sdb-studio .sdb-studio-info { display: grid; gap: 6px; min-width: 0; }
.sdb-studio .sdb-studio-title { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; min-width: 0; }
.sdb-studio .sdb-studio-title h1 {
  margin: 0; font-size: 25px; line-height: 1.25; font-weight: 680; letter-spacing: -.02em;
  overflow-wrap: anywhere;
}
.sdb-studio .sdb-studio-title h1.is-deleted { color: var(--fg-muted); text-decoration: line-through; }
.sdb-studio .sdb-studio-fav { color: var(--warn); font-size: 17px; line-height: 1; }
.sdb-studio .sdb-studio-ext { margin-left: auto; }
.sdb-studio .sdb-studio-parent { margin: 0; color: var(--fg-muted); font-size: 13px; overflow-wrap: anywhere; }
.sdb-studio .sdb-studio-parent a { color: var(--link); text-decoration: none; font-weight: 550; }
.sdb-studio .sdb-studio-parent a:hover { text-decoration: underline; }
.sdb-studio .sdb-studio-home { margin: 0; color: var(--fg-muted); font-size: 12px; overflow-wrap: anywhere; }
.sdb-studio .sdb-studio-home a { color: var(--link); text-decoration: none; }
.sdb-studio .sdb-studio-home a:hover { text-decoration: underline; }
.sdb-studio .sdb-studio-home-site { color: var(--fg-muted); }
.sdb-studio .sdb-studio-alias { margin: 0; color: var(--fg-muted); font-size: 12px; overflow-wrap: anywhere; }

.sdb-studio .sdb-studio-logo {
  display: grid; place-items: center; width: 100%; height: 140px; margin: 0;
  padding: 10px; overflow: hidden;
  border: 1px solid var(--border); border-radius: var(--radius);
  background: var(--surface-3); box-shadow: var(--shadow-card);
}
.sdb-studio .sdb-studio-logo img {
  display: block; max-width: 100%; max-height: 100%;
  object-fit: contain;
}
.sdb-studio .sdb-studio-logo-empty {
  color: var(--primary-soft-fg); font-size: 44px; font-weight: 700; line-height: 1;
}

.sdb-studio .sdb-studio-stats {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px 22px;
  margin: 0 0 16px; padding: 10px 14px;
  border: 1px solid var(--border); border-radius: var(--radius);
  background: var(--surface); box-shadow: var(--shadow-card); list-style: none;
}
.sdb-studio .sdb-studio-stats li { display: inline-flex; align-items: baseline; gap: 6px; min-width: 0; }
.sdb-studio .sdb-studio-stat-label { color: var(--fg-muted); font-size: 12px; }
.sdb-studio .sdb-studio-stat-value { color: var(--fg); font-size: 15px; font-variant-numeric: tabular-nums; }
.sdb-studio .sdb-studio-stat-hint { color: var(--fg-faint); font-size: 11px; }

.sdb-studio .sdb-studio-tabs {
  display: flex; gap: 4px; max-width: 100%; margin: 0 0 14px; padding: 4px;
  overflow-x: auto; border-radius: 10px; background: var(--surface-3);
  scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent;
  -webkit-overflow-scrolling: touch;
}
.sdb-studio .sdb-studio-tab {
  display: inline-flex; align-items: center; gap: 6px; flex: 0 0 auto;
  min-height: 32px; padding: 6px 14px; border: 0; border-radius: 7px;
  color: var(--fg-muted); background: transparent; font-size: 13px; white-space: nowrap;
}
.sdb-studio .sdb-studio-tab:hover { color: var(--fg); background: var(--surface-2); }
.sdb-studio .sdb-studio-tab.active {
  color: var(--fg); background: var(--surface); font-weight: 600; box-shadow: var(--shadow-card);
}
.sdb-studio .sdb-studio-tab-n { color: var(--fg-faint); font-size: 11px; font-variant-numeric: tabular-nums; }
.sdb-studio .sdb-studio-tab.active .sdb-studio-tab-n { color: var(--fg-muted); }

.sdb-studio .sdb-studio-panel { min-width: 0; }

.sdb-studio .sdb-studio-status {
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
  min-height: 30px; margin-bottom: 10px; color: var(--fg-muted);
  font-size: 12px; font-variant-numeric: tabular-nums;
}
.sdb-studio .sdb-studio-spin {
  width: 12px; height: 12px; flex: none; border-radius: 50%;
  border: 2px solid var(--border-strong); border-top-color: var(--primary);
  animation: sdb-studio-spin .8s linear infinite;
}
@keyframes sdb-studio-spin { to { transform: rotate(360deg); } }

.sdb-studio .sdb-studio-pager { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 14px; }
.sdb-studio .sdb-studio-pg {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 34px; min-height: 32px; padding: 4px 10px;
  border: 1px solid var(--border); border-radius: 8px;
  color: var(--fg); background: var(--surface); font-size: 12px; font-variant-numeric: tabular-nums;
}
.sdb-studio .sdb-studio-pg:hover:not(:disabled) { border-color: var(--border-strong); background: var(--surface-2); }
.sdb-studio .sdb-studio-pg.on { color: var(--primary-fg); border-color: var(--primary); background: var(--primary); }
.sdb-studio .sdb-studio-pg:disabled { opacity: .45; cursor: not-allowed; }
.sdb-studio .sdb-studio-perpage {
  width: auto; min-height: 32px; margin-left: auto; padding: 3px 8px; font-size: 12px;
}

.sdb-studio .sdb-studio-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 8px; }
.sdb-studio .sdb-studio-filters input[type=search] { flex: 1 1 220px; min-width: 0; }
.sdb-studio .sdb-studio-filters select { flex: 0 1 150px; width: auto; }
.sdb-studio .sdb-studio-dir {
  display: inline-flex; align-items: center; justify-content: center;
  min-height: 32px; padding: 4px 12px; border: 1px solid var(--border); border-radius: 8px;
  color: var(--fg); background: var(--surface); font-size: 12px; white-space: nowrap;
}
.sdb-studio .sdb-studio-dir:hover { border-color: var(--border-strong); background: var(--surface-2); }
.sdb-studio .sdb-studio-hint { margin: 0 0 10px; color: var(--fg-muted); font-size: 12px; }

.sdb-studio .sdb-studio-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 10px; margin: 0; padding: 0; list-style: none;
}
.sdb-studio .sdb-studio-cell { min-width: 0; }

.sdb-studio .sdb-studio-perf {
  display: flex; align-items: flex-start; justify-content: flex-start; gap: 10px;
  width: 100%; min-height: 0; padding: 8px; border: 1px solid var(--border); border-radius: var(--radius);
  color: var(--fg); background: var(--surface); text-align: left;
}
.sdb-studio .sdb-studio-perf:hover { border-color: var(--primary); background: var(--surface-2); }
.sdb-studio .sdb-studio-avatar {
  position: relative; display: grid; place-items: center; flex: 0 0 70px;
  width: 70px; height: 90px; overflow: hidden; border-radius: 8px;
  color: var(--primary-soft-fg);
  background: linear-gradient(135deg, var(--primary-soft) 0%, var(--surface-3) 100%);
  font-size: 24px; font-weight: 700;
}
.sdb-studio .sdb-studio-avatar img {
  position: absolute; inset: 0; width: 100%; height: 100%;
  object-fit: cover; object-position: top;
}
.sdb-studio .sdb-studio-perf-body { display: grid; gap: 4px; min-width: 0; }
.sdb-studio .sdb-studio-perf-name {
  overflow: hidden; font-size: 13px; font-weight: 600; text-overflow: ellipsis; white-space: nowrap;
}
.sdb-studio .sdb-studio-perf-fav { color: var(--warn); font-size: 12px; }
.sdb-studio .sdb-studio-perf-meta {
  display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px;
  color: var(--fg-muted); font-size: 11px; font-variant-numeric: tabular-nums;
}
.sdb-studio .sdb-studio-perf-gender { display: inline-flex; align-items: center; gap: 3px; }
.sdb-studio .sdb-studio-perf-scenes { color: var(--fg); }
.sdb-studio .sdb-studio-perf-deleted {
  justify-self: start; padding: 1px 6px; border-radius: 999px;
  color: var(--bad); background: var(--bad-soft); font-size: 10px;
}

.sdb-studio .sdb-studio-sub {
  display: flex; align-items: center; justify-content: flex-start; gap: 10px;
  width: 100%; min-height: 0; padding: 8px 10px; border: 1px solid var(--border); border-radius: var(--radius);
  color: var(--fg); background: var(--surface); text-align: left;
}
.sdb-studio .sdb-studio-sub:hover { border-color: var(--primary); background: var(--surface-2); }
.sdb-studio .sdb-studio-sub-logo {
  display: grid; place-items: center; flex: 0 0 84px; width: 84px; height: 70px;
  padding: 6px; overflow: hidden; border-radius: 8px;
  color: var(--primary-soft-fg); background: var(--surface-3);
  font-size: 22px; font-weight: 700;
}
.sdb-studio .sdb-studio-sub-logo img {
  display: block; max-width: 100%; max-height: 100%; object-fit: contain;
}
.sdb-studio .sdb-studio-sub-body { display: grid; gap: 3px; min-width: 0; }
.sdb-studio .sdb-studio-sub-name {
  overflow: hidden; font-size: 13px; font-weight: 600; text-overflow: ellipsis; white-space: nowrap;
}
.sdb-studio .sdb-studio-sub-fav { color: var(--warn); font-size: 12px; }
.sdb-studio .sdb-studio-sub-deleted { color: var(--fg-faint); font-size: 11px; }

.sdb-studio .sdb-studio-links { display: grid; gap: 8px; margin: 0; padding: 0; list-style: none; }
.sdb-studio .sdb-studio-link {
  display: flex; align-items: center; gap: 10px; min-height: 44px; padding: 8px 12px;
  border: 1px solid var(--border); border-radius: 10px;
  color: var(--fg); background: var(--surface); text-decoration: none;
}
.sdb-studio .sdb-studio-link:hover { border-color: var(--primary); background: var(--surface-2); }
.sdb-studio .sdb-studio-link-icon {
  flex: 0 0 28px; width: 28px; height: 28px; border-radius: 6px;
  object-fit: contain; background: var(--surface-3);
}
.sdb-studio .sdb-studio-link-icon-empty { display: grid; place-items: center; font-size: 14px; }
.sdb-studio .sdb-studio-link-body { display: grid; gap: 2px; min-width: 0; }
.sdb-studio .sdb-studio-link-site { font-size: 13px; font-weight: 550; }
.sdb-studio .sdb-studio-link-url {
  overflow: hidden; color: var(--fg-muted); font-size: 11px;
  text-overflow: ellipsis; white-space: nowrap;
}

.sdb-studio .sdb-studio-retry { margin-left: auto; min-height: 28px; padding: 2px 10px; font-size: 11px; }
.sdb-studio .sdb-studio-back-inline { margin-left: auto; color: var(--link); font-size: 12px; }
.sdb-studio .sdb-studio-loading { padding: 40px 0; color: var(--fg-muted); font-size: 13px; text-align: center; }
.sdb-studio .sdb-studio-empty {
  padding: 36px 16px; border: 1px dashed var(--border-strong); border-radius: var(--radius);
  color: var(--fg-muted); background: var(--surface-2); font-size: 13px; text-align: center;
}

@media (max-width: 1023px) {
  .sdb-studio .sdb-studio-head { grid-template-columns: minmax(0, 1fr); gap: 12px; }
  .sdb-studio .sdb-studio-logo { height: 110px; }
  .sdb-studio .sdb-studio-logo-empty { font-size: 36px; }
}
@media (max-width: 640px) {
  .sdb-studio .sdb-studio-title h1 { font-size: 21px; }
  .sdb-studio .sdb-studio-ext { margin-left: 0; width: 100%; min-height: 44px; }
  .sdb-studio .sdb-studio-stats { gap: 6px 16px; padding: 9px 12px; }
  .sdb-studio .sdb-studio-tab { min-height: 44px; padding: 8px 12px; }
  .sdb-studio .sdb-studio-filters input[type=search] { flex: 1 1 100%; font-size: 16px; min-height: 44px; }
  .sdb-studio .sdb-studio-filters select { flex: 1 1 100%; width: 100%; font-size: 16px; min-height: 44px; }
  .sdb-studio .sdb-studio-dir { flex: 1 1 100%; min-height: 44px; }
  .sdb-studio .sdb-studio-pg { min-width: 44px; min-height: 44px; }
  .sdb-studio .sdb-studio-perpage { min-height: 44px; font-size: 16px; }
  .sdb-studio .sdb-studio-grid { grid-template-columns: 1fr; }
  .sdb-studio .sdb-studio-perf { min-height: 44px; }
  .sdb-studio .sdb-studio-sub { min-height: 44px; }
  .sdb-studio .sdb-studio-back { min-height: 44px; }
  /* 卡片网格交给 cards.css 统一管（三页同一条规则），本页不再覆盖列数 */
}
</style>
