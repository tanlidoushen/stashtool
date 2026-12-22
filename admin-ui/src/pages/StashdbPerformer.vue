<script setup>
// StashDB 演员详情页（docs/90 §13.4）：返回头 → 信息卡 / 照片两栏 → 标签页（场景 / 场景搭档 / 链接）。
// 页面只由地址栏驱动：route.params.id 决定演员，route.query.tab 决定标签；
// 切换标签不重载详情，某个标签第一次被打开时才请求它的数据。
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api, token } from '../api'
import AppIcon from '../components/AppIcon.vue'
import { useRoute, useRouter } from '../router'
import { createCardContext, renderCardHTML } from '../stashdb/card'
import { renderTpdbCardHTML } from '../stashdb/tpdbCard'
import StashdbPerformerFilter from '../stashdb/StashdbPerformerFilter.vue'
import '../stashdb/cards.css'
import '../stashdb/filters.css'
import { createListLoader, pageList, totalPages } from '../stashdb/detailList'
import { detailMediaTools, mapApiError } from '../stashdb/uiUtils'

const route = useRoute()
const router = useRouter()

const API_BASE = '/admin/api/stashdb'
const ROUTE_NAME = 'stashdb-performer'
const PERF_PATH = '/stashdb/performer/'
// TPDB 场景（docs/90 §34）：点这个页签才去本地 Stash 找 theporndb 链接、拉 TPDB 上的场景
const TABS = ['scenes', 'tpdb', 'pairings', 'links']
const TAB_LABELS = { scenes: '场景', tpdb: 'TPDB 场景', pairings: '场景搭档', links: '链接' }
const PER_PAGE_OPTIONS = [24, 40, 60]
const MAX_THUMBS = 12
const SCENE_PER_PAGE = 40
const PAIR_PER_PAGE = 24
// TPDB API 的 per_page 实测上限 25（30 起直接 422），所以只在 12/24 里选
const TPDB_PER_PAGE = 24
const TPDB_PER_PAGE_OPTIONS = [12, 24]
// TPDB 上游没有筛选接口：这几个排序都由后端拉全量后本地算（复用详情页那套「排序轨道」）
const TPDB_SORTS = [
  { value: 'default', label: '默认' },
  { value: 'date', label: '发行日期' },
  { value: 'duration', label: '时长' },
  { value: 'title', label: '标题' },
]

// 排序白名单（与后端 §13.2 一致）；共同作品数上游不支持排序，只能逐行显示
// 「人气」已移除：上游 `PerformerSortEnum.POPULARITY` 不暴露原始字段，前端也无从本地复现
const SORTS = [
  { value: 'scene_count', label: '作品数' },
  { value: 'name', label: '名字' },
  { value: 'birthdate', label: '生日' },
  { value: 'career_start_year', label: '出道年份' },
  { value: 'debut', label: '首次登场' },
  { value: 'last_scene', label: '最近出场' },
  { value: 'created_at', label: '创建时间' },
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

const performerId = computed(() => String((route.params && route.params.id) || '').trim())
const detail = ref(null)          // { siteUrl, performer }
const config = ref(null)          // /stashdb/config（在库比对、播放地址、搜索链接）
const loading = ref(false)
const loadError = ref(null)       // { code, detail }
const activeTab = ref(normalizeTab(route.query && route.query.tab))
const imageIndex = ref(0)
const resolveMap = ref({})
const favBusy = ref(false)
const favError = ref('')

const performer = computed(() => (detail.value && detail.value.performer) || null)

function normalizeTab(value) {
  const tab = String(value || '').trim()
  return TABS.includes(tab) ? tab : 'scenes'
}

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

const externalUrl = computed(() => (performer.value ? `${siteUrl.value}/performers/${performer.value.id}` : siteUrl.value))

// 图片地址（api_key 鉴权）/ 国旗 / favicon：统一实现在 stashdb/uiUtils.js
const { withKey, imageSrc, flagUrl, faviconUrl } = detailMediaTools(() => imgBase.value, () => token())

// ---------------------------------------------------------------- 照片

const images = computed(() => {
  const list = performer.value && performer.value.images
  return Array.isArray(list) ? list.filter((item) => item && item.id) : []
})

const thumbImages = computed(() => images.value.slice(0, MAX_THUMBS))

const mainImage = computed(() => images.value[imageIndex.value] || images.value[0] || null)

const initial = computed(() => {
  const name = text(performer.value && performer.value.name).trim()
  return name ? name.charAt(0).toUpperCase() : '?'
})

// ---------------------------------------------------------------- 头部 / 信息卡

const aliasesText = computed(() => {
  const list = performer.value && performer.value.aliases
  return Array.isArray(list) ? list.filter(Boolean).join('、') : ''
})

const mergedId = computed(() => {
  const merged = performer.value && performer.value.mergedInto
  if (!merged) return ''
  return typeof merged === 'string' ? merged : text(merged.id)
})

const mergedName = computed(() => {
  const merged = performer.value && performer.value.mergedInto
  return merged && typeof merged === 'object' ? text(merged.name) : ''
})

// ---------------------------------------------------------------- 场景标签页

const sceneState = reactive({
  list: [], count: 0, page: 1, perPage: SCENE_PER_PAGE,
  loading: false, error: null, loaded: false, truncated: false,
})
// 场景筛选（docs/90 §20）：标签 / 工作室 / 排序 / 发行日期 收在一个面板里，
// 面板内改草稿、点「应用筛选」才生效；面板外的已选条件可单条摘除（立即重查）。
const filters = reactive({
  tags: [],
  tagModifier: 'ALL',
  tagGroup: '',           // 筛选标签组（语料组 key；与单个标签互斥）
  studios: [],
  parent: null,
  sort: 'date',
  dir: 'DESC',
  from: 0,
  to: 0,
  localFilter: 'none',   // 本地库：none / hide / only（与浏览页同名同义）
})

/** 设置里「本地库比对」开着才能用本地库筛选（关着时下拉禁用，且后端也不筛）。 */
const localMatchEnabled = computed(() => !!(config.value && config.value.localMatch))

function onFilterApply(next) {
  if (!next) return
  filters.tagGroup = String(next.tagGroup || '')
  filters.tags = filters.tagGroup ? [] : (Array.isArray(next.tags) ? next.tags : [])
  filters.tagModifier = filters.tagGroup ? 'ALL' : (next.tagModifier || 'ALL')
  filters.studios = Array.isArray(next.studios) ? next.studios : []
  filters.parent = next.parent || null
  filters.sort = next.sort || 'date'
  filters.dir = next.dir || 'DESC'
  filters.from = Number(next.from) || 0
  filters.to = Number(next.to) || 0
  filters.localFilter = ['hide', 'only'].includes(next.localFilter) ? next.localFilter : 'none'
  sceneState.page = 1
  loadScenes()
}

/** 筛选面板读的「已应用」值（草稿状态在面板组件自己里面）。 */
const appliedFilters = computed(() => ({
  tags: filters.tags,
  tagModifier: filters.tagModifier,
  tagGroup: filters.tagGroup,
  studios: filters.studios,
  parent: filters.parent,
  sort: filters.sort,
  dir: filters.dir,
  from: filters.from,
  to: filters.to,
  localFilter: filters.localFilter,
}))

/** 空态里「清空条件」：只清条件，排序/方向保持不动。 */
const hasSceneFilters = computed(() => !!(
  filters.tags.length || filters.tagGroup || filters.studios.length || filters.parent || filters.from || filters.to
  || filters.localFilter !== 'none'
))

function resetSceneFilters() {
  filters.tags = []
  filters.tagModifier = 'ALL'
  filters.tagGroup = ''
  filters.studios = []
  filters.parent = null
  filters.from = 0
  filters.to = 0
  filters.localFilter = 'none'
  sceneState.page = 1
  loadScenes()
}

const sceneTotalPages = computed(() => totalPages(sceneState.count, sceneState.perPage))
const scenePages = computed(() => pageList(sceneState.page, sceneTotalPages.value))

const cardCtx = computed(() => createCardContext({
  base: imgBase.value,
  apiKey: token(),
  siteUrl: siteUrl.value,
  localUrl: (config.value && config.value.playerUrl) || '',
  resolveMap: resolveMap.value,
  searchLinks: (config.value && config.value.search) || {},
  performerPath: PERF_PATH,
  studioPath: '/stashdb/studio/',
  scenePath: '/stashdb/scene/',
}))

const cardsHtml = computed(() => sceneState.list.map((scene) => renderCardHTML(scene, cardCtx.value)).join(''))

const sceneStatus = computed(() => {
  if (!sceneState.loaded && sceneState.loading) return '正在读取场景…'
  // 已加载过再点排序/方向：本地排序（年龄 / 提交数）要先拉全量，几十秒内列表不会动，
  // 不给提示就会像「点了没作用」
  if (sceneState.loading) return '正在重新排序…（本地排序先拉全量，可能要几十秒）'
  if (!sceneState.count) return '共 0 部'
  const tail = sceneState.truncated ? ' · 只对前 5000 部排序' : ''
  return `共 ${sceneState.count} 部 · 第 ${sceneState.page}/${sceneTotalPages.value} 页${tail}`
})

const sceneEmptyText = computed(() => {
  if (filters.tags.length || filters.tagGroup) return '这组标签下没有场景（可换「任一」或去掉部分标签）。'
  if (filters.studios.length || filters.parent) return '该工作室条件下没有场景。'
  if (filters.from || filters.to) return '这个发行日期区间内没有场景。'
  if (filters.localFilter === 'only') return '当前条件下没有已入库的场景（换「全部」看上游全集）。'
  return '上游暂无该演员的场景。'
})

// ---------------------------------------------------------------- TPDB 场景标签页

// 用户口径（docs/90 §34）：点这个页签 → 用本地 Stash 里这位演员的 theporndb 链接
// → 拉 TPDB 上的场景卡。数据源是 ThePornDB，不是 StashDB 上游、也不是本地库。
const tpdbState = reactive({
  list: [], count: 0, page: 1, perPage: TPDB_PER_PAGE, pages: 0,
  loading: false, error: null, loaded: false, filtered: false, truncated: false,
  totalAll: 0, collected: 0,
  linked: false, reason: '', detail: '',
  link: null,            // { kind: 'stash_id'|'url', id, url }
  stashPerformer: null,  // { id, name, sceneCount }：本地 Stash 里那条演员
})

// 筛选条件（与「场景」页签同一套形状：草稿在面板里，这里存已应用的）
const tpdbFilters = reactive({
  q: '', tags: [], tagModifier: 'ALL', studios: [],
  sort: 'default', dir: 'DESC', from: 0, to: 0, localFilter: 'none',
})
// 面板候选项（站点/标签 + 总条数）：TPDB 没有标签搜索接口，候选来自该演员的全量场景
const tpdbFacets = reactive({ sites: [], tags: [], total: 0, loading: false, loaded: false })

const tpdbApplied = computed(() => ({
  q: tpdbFilters.q,
  tags: tpdbFilters.tags,
  tagModifier: tpdbFilters.tagModifier,
  studios: tpdbFilters.studios,
  parent: null,
  sort: tpdbFilters.sort,
  dir: tpdbFilters.dir,
  from: tpdbFilters.from,
  to: tpdbFilters.to,
  localFilter: tpdbFilters.localFilter,
}))

const tpdbHasFilters = computed(() => !!(
  tpdbFilters.q.trim() || tpdbFilters.tags.length || tpdbFilters.studios.length
  || tpdbFilters.from || tpdbFilters.to || tpdbFilters.localFilter !== 'none'
))

const tpdbTotalPages = computed(
  () => Math.max(1, Number(tpdbState.pages) || totalPages(tpdbState.count, tpdbState.perPage)),
)
const tpdbPages = computed(() => pageList(tpdbState.page, tpdbTotalPages.value))
// 卡片封面走服务端代取（TPDB 图床在浏览器侧可能取不到），token 只能挂查询串
const tpdbCardCtx = computed(() => ({
  base: imgBase.value,
  apiKey: token(),
  // 磁力搜索/全局搜索前缀与 PornoLab 弹窗开关：与「场景」页签的卡片同一份配置
  searchLinks: (config.value && config.value.search) || {},
}))
const tpdbCardsHtml = computed(
  () => tpdbState.list.map((scene) => renderTpdbCardHTML(scene, tpdbCardCtx.value)).join(''),
)

const tpdbStatus = computed(() => {
  if (tpdbState.loading) {
    // 带条件/排序时后端要先拉 TPDB 全量（上游没有筛选接口），几十秒内列表不动，必须给提示
    if (tpdbHasFilters.value || tpdbFilters.sort !== 'default') {
      return '正在按条件读取…（首次要拉 TPDB 全量，可能要几十秒，之后秒开）'
    }
    return tpdbState.loaded ? '正在重新读取…' : '正在读取 TPDB 场景…'
  }
  if (!tpdbState.linked) return ''
  // 全量拉取被限流/时间预算截断时，说清「筛的是哪一批」，别让人以为结果就是全部
  let tail = ''
  if (tpdbState.truncated) {
    const got = tpdbState.collected || tpdbState.totalAll
    tail = ` · 只对已取到的 ${got} 部筛选${tpdbState.totalAll > got ? `（TPDB 共 ${tpdbState.totalAll} 部）` : ''}，可点 ↻ 再试`
  } else if (tpdbFacets.loading && !tpdbFacets.loaded) {
    tail = ' · 正在准备筛选候选…'
  }
  const mark = tpdbState.filtered ? '（已筛选）' : ''
  return `共 ${tpdbState.count} 部${mark} · 第 ${tpdbState.page}/${tpdbTotalPages.value} 页${tail}`
})

/** 没链路的三种原因（后端 `reason`）；都没命中时用后端 detail 兜底。 */
const tpdbReasonText = computed(() => {
  switch (tpdbState.reason) {
    case 'not_in_stash':
      return '本地 Stash 里没有这位演员：按 StashDB 的 stash_id 反查不到它。'
    case 'stash_unavailable':
      return '本地 Stash 客户端不可用：先确认「设置 → 连接」里的 Stash 地址与 API Key。'
    case 'no_tpdb_link':
      return '这位演员在本地 Stash 里还没有 theporndb 链接。刮削一次（来源勾 ThePornDB）就会写进演员条目。'
    default:
      return tpdbState.detail || '没有可用的 TPDB 链接。'
  }
})

const tpdbErrorInfo = computed(() => {
  const err = tpdbState.error
  if (!err) return null
  if (err.code === 'tpdb_key_missing') {
    return { cls: 'warn', text: err.detail || 'TPDB 的 API Key 不可用。', retry: false }
  }
  return tabErrorInfo(err)
})

const tpdbLoader = createListLoader()

async function loadTpdb(force = false) {
  const id = performerId.value
  if (!id) return
  if (force) tpdbFacets.loaded = false      // ↻ 连候选一起重取（后端有 30 分钟 TTL）
  await tpdbLoader.load('tpdb', () => api.stashdbPerformerTpdb(id, {
    page: tpdbState.page,
    per_page: tpdbState.perPage,
    // force = 工具栏「↻」：绕过缓存，重新问本地 Stash 的链接 + TPDB
    refresh: force ? 1 : '',
    // 筛选/搜索/排序：TPDB 上游不支持，后端拉全量后本地过滤（见 docs/90 §34）
    q: tpdbFilters.q.trim(),
    tags: tpdbFilters.tags.map((tag) => tag.id).filter(Boolean).join(','),
    tagmod: tpdbFilters.tags.length ? tpdbFilters.tagModifier : '',
    sites: tpdbFilters.studios.map((site) => site.id).filter(Boolean).join(','),
    sort: tpdbFilters.sort,
    dir: tpdbFilters.dir,
    date_from: tpdbFilters.from,
    date_to: tpdbFilters.to,
    local: tpdbFilters.localFilter !== 'none' ? tpdbFilters.localFilter : '',
  }), {
    onStart: () => { tpdbState.loading = true; tpdbState.error = null },
    onData: (res) => {
      if (res && res.error) {
        tpdbState.list = []
        tpdbState.count = 0
        tpdbState.linked = false
        tpdbState.error = { code: res.error, detail: text(res.detail) }
        return
      }
      tpdbState.link = (res && res.link) || null
      tpdbState.stashPerformer = (res && res.stashPerformer) || null
      tpdbState.linked = !!(res && res.linked)
      tpdbState.reason = text(res && res.reason)
      tpdbState.detail = text(res && res.detail)
      tpdbState.list = (res && Array.isArray(res.scenes)) ? res.scenes : []
      tpdbState.count = Number(res && res.count) || 0
      tpdbState.pages = Number(res && res.pages) || 0
      tpdbState.filtered = !!(res && res.filtered)
      tpdbState.truncated = !!(res && res.truncated)
      tpdbState.totalAll = Number(res && res.totalAll) || 0
      tpdbState.collected = Number(res && res.collected) || 0
      if (res && Number(res.page)) tpdbState.page = Number(res.page)
      if (res && Number(res.perPage)) tpdbState.perPage = Number(res.perPage)
      tpdbState.loaded = true
      // 站点/标签候选：第一页回来后再后台取（面板打开时通常已经齐了）
      if (tpdbState.linked && !tpdbFacets.loaded && !tpdbFacets.loading) loadTpdbFacets()
    },
    onError: (err) => {
      tpdbState.list = []
      tpdbState.count = 0
      tpdbState.linked = false
      tpdbState.error = mapError(err)
    },
    onFinally: () => { tpdbState.loading = false },
  })
}

function onTpdbApply(next) {
  if (!next) return
  tpdbFilters.q = String(next.q || '')
  tpdbFilters.tags = Array.isArray(next.tags) ? next.tags : []
  tpdbFilters.tagModifier = next.tagModifier || 'ALL'
  tpdbFilters.studios = Array.isArray(next.studios) ? next.studios : []
  tpdbFilters.sort = next.sort || 'default'
  tpdbFilters.dir = String(next.dir || 'DESC').toUpperCase() === 'ASC' ? 'ASC' : 'DESC'
  tpdbFilters.from = Number(next.from) || 0
  tpdbFilters.to = Number(next.to) || 0
  tpdbFilters.localFilter = ['hide', 'only'].includes(next.localFilter) ? next.localFilter : 'none'
  tpdbState.page = 1
  loadTpdb()
}

/** 候选项预取：后端有 TTL（30 分钟），这里只负责「第一次进页面拉一次」。 */
async function loadTpdbFacets(force = false) {
  const id = performerId.value
  if (!id || tpdbFacets.loading) return
  if (tpdbFacets.loaded && !force) return
  tpdbFacets.loading = true
  try {
    const res = await api.stashdbPerformerTpdbFacets(id, force)
    const facets = (res && res.facets) || {}
    tpdbFacets.sites = Array.isArray(facets.sites) ? facets.sites : []
    tpdbFacets.tags = Array.isArray(facets.tags) ? facets.tags : []
    tpdbFacets.total = Number(facets.total) || 0
    tpdbFacets.loaded = !!(res && res.linked)
  } catch {
    tpdbFacets.loaded = false      // 候选拿不到只影响面板里的候选，不影响筛选本身
  } finally {
    tpdbFacets.loading = false
  }
}

function goTpdbPage(page) {
  const next = Math.min(Math.max(1, Number(page) || 1), tpdbTotalPages.value)
  if (next === tpdbState.page && tpdbState.loaded) return
  tpdbState.page = next
  loadTpdb()
}

function setTpdbPerPage(event) {
  const value = Number(event && event.target && event.target.value)
  if (!TPDB_PER_PAGE_OPTIONS.includes(value)) return
  tpdbState.perPage = value
  tpdbState.page = 1
  loadTpdb()
}

// ---------------------------------------------------------------- 场景搭档标签页

const pairState = reactive({
  list: [], count: 0, page: 1, perPage: PAIR_PER_PAGE,
  loading: false, error: null, loaded: false,
})
const pairForm = reactive({ q: '', gender: '', sort: 'scene_count', dir: 'DESC' })

const pairTotalPages = computed(() => totalPages(pairState.count, pairState.perPage))
const pairPages = computed(() => pageList(pairState.page, pairTotalPages.value))

const pairStatus = computed(() => {
  if (!pairState.loaded && pairState.loading) return '正在读取场景搭档…'
  if (!pairState.count) return '共 0 位搭档'
  return `共 ${pairState.count} 位搭档 · 第 ${pairState.page}/${pairTotalPages.value} 页`
})

function initialOf(name) {
  const value = text(name).trim()
  return value ? value.charAt(0).toUpperCase() : '?'
}

function partnerImage(item) {
  const list = (item && item.images) || []
  return list.length && list[0] && list[0].id ? imageSrc(list[0].id, 200) : ''
}

const pairDirLabel = computed(() => (pairForm.dir === 'DESC' ? '↓ 降序' : '↑ 升序'))
const pairDirHint = computed(() => (pairForm.dir === 'DESC' ? '当前降序，点击切换为升序' : '当前升序，点击切换为降序'))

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
  sceneState.list = []
  sceneState.count = 0
  sceneState.page = 1
  sceneState.error = null
  sceneState.loaded = false
  sceneState.truncated = false
  filters.tags = []
  filters.tagModifier = 'ALL'
  filters.studios = []
  filters.parent = null
  filters.sort = 'date'
  filters.dir = 'DESC'
  filters.from = 0
  filters.to = 0
  filters.localFilter = 'none'
  tpdbState.list = []
  tpdbState.count = 0
  tpdbState.page = 1
  tpdbState.pages = 0
  tpdbState.error = null
  tpdbState.loaded = false
  tpdbState.filtered = false
  tpdbState.truncated = false
  tpdbState.totalAll = 0
  tpdbState.collected = 0
  tpdbState.linked = false
  tpdbState.reason = ''
  tpdbState.detail = ''
  tpdbState.link = null
  tpdbState.stashPerformer = null
  tpdbFilters.q = ''
  tpdbFilters.tags = []
  tpdbFilters.tagModifier = 'ALL'
  tpdbFilters.studios = []
  tpdbFilters.sort = 'default'
  tpdbFilters.dir = 'DESC'
  tpdbFilters.from = 0
  tpdbFilters.to = 0
  tpdbFilters.localFilter = 'none'
  tpdbFacets.sites = []
  tpdbFacets.tags = []
  tpdbFacets.total = 0
  tpdbFacets.loaded = false
  tpdbFacets.loading = false
  pairState.list = []
  pairState.count = 0
  pairState.page = 1
  pairState.error = null
  pairState.loaded = false
  pairForm.q = ''
  pairForm.gender = ''
  pairForm.sort = 'scene_count'
  pairForm.dir = 'DESC'
  resolveMap.value = {}
  imageIndex.value = 0
  favError.value = ''
}

let detailSeq = 0

async function loadDetail(options = {}) {
  const id = performerId.value
  const mine = ++detailSeq
  resetTabs()
  if (!id) {
    detail.value = null
    loadError.value = { code: 'missing_id', detail: '' }
    loading.value = false
    return
  }
  activeTab.value = normalizeTab(route.query && route.query.tab)
  detail.value = null
  loading.value = true
  loadError.value = null
  try {
    const res = await api.stashdbPerformer(id, !!(options && options.refresh))
    if (mine !== detailSeq) return
    if (res && res.error) {
      loadError.value = { code: res.error, detail: text(res.detail) }
      return
    }
    if (!res || !res.performer) {
      loadError.value = { code: 'not_found', detail: '' }
      return
    }
    detail.value = res
    ensureTab(activeTab.value)
  } catch (err) {
    if (mine !== detailSeq) return
    loadError.value = mapError(err)
  } finally {
    if (mine === detailSeq) loading.value = false
  }
}

const sceneLoader = createListLoader()

async function loadScenes(force = false) {
  const id = performerId.value
  if (!id) return
  await sceneLoader.load('scenes', () => api.stashdbPerformerScenes(id, {
    // force = 页脚「刷新」：绕过场景页与全量缓存的 TTL，重拉并重写落盘（人手刷新时才付这个成本）
    refresh: force ? 1 : '',
    page: sceneState.page,
    per_page: sceneState.perPage,
    studios: filters.studios.map((studio) => studio.id).filter(Boolean).join(','),
    tags: filters.tags.map((tag) => tag.id).filter(Boolean).join(','),
    tagmod: filters.tags.length ? filters.tagModifier : '',
    tag_group: filters.tagGroup || '',
    sort: filters.sort,
    dir: filters.dir,
    date_from: filters.from,
    date_to: filters.to,
    parent: filters.parent && filters.parent.id ? filters.parent.id : '',
    local: filters.localFilter !== 'none' ? filters.localFilter : '',
  }), {
    onStart: () => { sceneState.loading = true; sceneState.error = null },
    onData: async (res) => {
      if (res && res.error) {
        sceneState.list = []
        sceneState.count = 0
        sceneState.error = { code: res.error, detail: text(res.detail) }
        return
      }
      const scenes = (res && Array.isArray(res.scenes)) ? res.scenes : []
      sceneState.list = scenes
      sceneState.count = Number(res && res.count) || 0
      sceneState.truncated = !!(res && res.truncated)
      if (res && Number(res.page)) sceneState.page = Number(res.page)
      if (res && Number(res.perPage)) sceneState.perPage = Number(res.perPage)
      sceneState.loaded = true
      await resolveLocal(scenes)
    },
    onError: (err) => {
      sceneState.list = []
      sceneState.count = 0
      sceneState.error = mapError(err)
    },
    onFinally: () => { sceneState.loading = false },
  })
}

/** 「在库」角标：只拿当前页的 id 换本地场景 id / 播放地址；本地比对关掉就整段跳过。 */
async function resolveLocal(scenes) {
  const localMatch = !!(config.value && config.value.localMatch)
  const ids = (scenes || []).map((scene) => scene && scene.id).filter(Boolean)
  if (!localMatch || !ids.length) {
    resolveMap.value = {}
    return
  }
  try {
    const data = await api.stashdbResolveScenes(ids)
    if (data && data.enabled === false) {
      resolveMap.value = {}
      return
    }
    const map = {}
    for (const row of (data && data.results) || []) {
      if (row && row.id && row.found) map[row.id] = { url: row.url || '', localId: row.localId || '' }
    }
    resolveMap.value = map
  } catch {
    resolveMap.value = {}   // 在库标记是增强信息，失败不影响浏览
  }
}

const pairLoader = createListLoader()

async function loadPairings() {
  const id = performerId.value
  if (!id) return
  await pairLoader.load('pairings', () => api.stashdbPerformerPairings(id, {
    page: pairState.page,
    per_page: pairState.perPage,
    q: pairForm.q.trim(),
    gender: pairForm.gender,
    sort: pairForm.sort,
    dir: pairForm.dir,
  }), {
    onStart: () => { pairState.loading = true; pairState.error = null },
    onData: (res) => {
      if (res && res.error) {
        pairState.list = []
        pairState.count = 0
        pairState.error = { code: res.error, detail: text(res.detail) }
        return
      }
      pairState.list = (res && Array.isArray(res.performers)) ? res.performers : []
      pairState.count = Number(res && res.count) || 0
      if (res && Number(res.page)) pairState.page = Number(res.page)
      if (res && Number(res.perPage)) pairState.perPage = Number(res.perPage)
      pairState.loaded = true
    },
    onError: (err) => {
      pairState.list = []
      pairState.count = 0
      pairState.error = mapError(err)
    },
    onFinally: () => { pairState.loading = false },
  })
}

/** 某个标签第一次被打开时才请求它的数据（详情没到手前不发请求，避免与详情加载抢）。 */
function ensureTab(tab) {
  if (!performerId.value || !detail.value) return
  if (tab === 'scenes' && !sceneState.loaded && !sceneState.loading) loadScenes()
  if (tab === 'tpdb' && !tpdbState.loaded && !tpdbState.loading) loadTpdb()
  if (tab === 'pairings' && !pairState.loaded && !pairState.loading) loadPairings()
}

// ---------------------------------------------------------------- 收藏

/** 收藏/取消收藏（写上游，用 API Key 的账号身份）；失败只提示、不改本地状态。 */
async function toggleFavorite() {
  const current = performer.value
  if (!current || favBusy.value) return
  favBusy.value = true
  favError.value = ''
  try {
    const res = await api.stashdbPerformerFavorite(current.id, !current.isFavorite)
    if (res && res.ok) {
      detail.value.performer.isFavorite = !!res.isFavorite
    } else {
      favError.value = (res && (res.detail || res.error)) || '收藏没有生效'
    }
  } catch (err) {
    favError.value = err && err.status === 401
      ? '管理 Token 无效：先在概览页填一次 ACCESS_TOKEN。'
      : `收藏失败：${text(err && err.message) || '网络或上游不可用'}`
  } finally {
    favBusy.value = false
  }
}

// ---------------------------------------------------------------- 交互

function selectTab(tab) {
  if (!TABS.includes(tab) || tab === activeTab.value) return
  activeTab.value = tab
  pushTab(tab)
  ensureTab(tab)
}

function pushTab(tab) {
  const id = performerId.value
  if (!id) return
  const target = tab === 'scenes' ? `${PERF_PATH}${id}` : `${PERF_PATH}${id}?tab=${tab}`
  router.push(target, { force: true })
}

function goScenePage(page) {
  const next = Math.min(Math.max(1, Number(page) || 1), sceneTotalPages.value)
  if (next === sceneState.page && sceneState.loaded) return
  sceneState.page = next
  loadScenes()
}

function setScenePerPage(event) {
  const value = Number(event && event.target && event.target.value)
  if (!PER_PAGE_OPTIONS.includes(value)) return
  sceneState.perPage = value
  sceneState.page = 1
  loadScenes()
}

function goPairPage(page) {
  const next = Math.min(Math.max(1, Number(page) || 1), pairTotalPages.value)
  if (next === pairState.page && pairState.loaded) return
  pairState.page = next
  loadPairings()
}

function setPairPerPage(event) {
  const value = Number(event && event.target && event.target.value)
  if (!PER_PAGE_OPTIONS.includes(value)) return
  pairState.perPage = value
  pairState.page = 1
  loadPairings()
}

let pairTimer = 0
function onPairQuery() {
  window.clearTimeout(pairTimer)
  pairTimer = window.setTimeout(() => {
    pairState.page = 1
    loadPairings()
  }, 300)
}

function reloadPairings() {
  pairState.page = 1
  loadPairings()
}

function togglePairDir() {
  pairForm.dir = pairForm.dir === 'DESC' ? 'ASC' : 'DESC'
  reloadPairings()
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
      return { cls: 'bad', text: '地址里缺少演员 ID：请从「StashDB 浏览」的卡片进入。', action: 'back' }
    case 'not_configured':
      return { cls: 'warn', text: '还没有可用的 StashDB 连接：先在「StashDB 浏览」页的连接卡填站点与 API Key，再回到这里。', action: 'back' }
    case 'not_authorized':
      return { cls: 'warn', text: 'API Key 无效或已重置：在「StashDB 浏览」页的连接卡重新粘贴一把后再打开。', action: 'back' }
    case 'unauthorized':
      return { cls: 'bad', text: '管理 Token 无效（401）：在概览页填一次与 ACCESS_TOKEN 相同的值。', action: 'back' }
    case 'bad_request':
      return { cls: 'bad', text: `演员 ID 无效（应为 StashDB 的 UUID）：${err.detail || '请求被拒绝'}`, action: 'back' }
    case 'not_found':
      return { cls: 'warn', text: '上游找不到这个演员：可能已被删除，或 ID 有误。', action: 'back' }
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
  return { cls: 'bad', text: `StashDB 上游失败：${err.detail || '网络或代理不可用，稍后重试'}`, link: false }
}

const sceneErrorInfo = computed(() => tabErrorInfo(sceneState.error))
const pairErrorInfo = computed(() => tabErrorInfo(pairState.error))

// ---------------------------------------------------------------- 路由同步

// 浏览器前进/后退或手改地址：地址栏说了算（只同步标签，不重载详情）
watch(
  () => route.query,
  (query) => {
    if (route.name && route.name !== ROUTE_NAME) return
    if (String((route.params && route.params.id) || '') !== performerId.value) return
    const next = normalizeTab(query && query.tab)
    if (next === activeTab.value) return
    activeTab.value = next
    ensureTab(next)
  },
)

// 换演员：整页重读
watch(performerId, () => {
  if (route.name && route.name !== ROUTE_NAME) return
  loadDetail()
})

onMounted(async () => {
  await loadConfig()
  await loadDetail()
})

onBeforeUnmount(() => {
  window.clearTimeout(pairTimer)
})
</script>

<template>
  <div class="sdb-perf">
    <a class="sdb-perf-back" href="#/stashdb">← StashDB 浏览</a>

    <div v-if="loading && !performer" class="sdb-perf-loading">正在读取演员信息…</div>

    <div v-else-if="errorInfo" class="banner" :class="errorInfo.cls">
      <span>{{ errorInfo.text }}</span>
      <button
        v-if="errorInfo.action === 'retry'"
        type="button"
        class="btn quiet sdb-perf-retry"
        @click="loadDetail()"
      >
        重试
      </button>
      <a v-else class="sdb-perf-back-inline" href="#/stashdb">返回 StashDB 浏览</a>
    </div>

    <template v-else-if="performer">
      <header class="sdb-perf-head">
        <div class="sdb-perf-title">
          <h1>{{ performer.name }}</h1>
          <span v-if="performer.genderIcon || performer.genderLabel" class="sdb-perf-gender">
            <span v-if="performer.genderIcon" aria-hidden="true">{{ performer.genderIcon }}</span>
            <span>{{ performer.genderLabel }}</span>
          </span>
          <button
            type="button"
            class="sdb-perf-fav-btn"
            :class="{ on: performer.isFavorite }"
            :aria-pressed="!!performer.isFavorite"
            :disabled="favBusy"
            :title="performer.isFavorite ? '取消收藏（写入 StashDB 账号）' : '收藏到 StashDB 账号'"
            @click="toggleFavorite"
          >
            <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"
                 :fill="performer.isFavorite ? 'currentColor' : 'none'"
                 stroke="currentColor" stroke-width="1.7" stroke-linejoin="round">
              <path d="m12 3.2 2.7 5.5 6 .9-4.35 4.2 1.03 6L12 16.95 6.62 19.8l1.03-6L3.3 9.6l6-.9L12 3.2Z" />
            </svg>
            <span>{{ performer.isFavorite ? '已收藏' : '收藏' }}</span>
          </button>
          <span v-if="performer.disambiguation" class="sdb-perf-disamb">{{ performer.disambiguation }}</span>
          <a
            class="btn quiet sdb-perf-ext"
            :href="externalUrl"
            target="_blank"
            rel="noopener noreferrer"
            :aria-label="`在 StashDB 打开 ${performer.name} 的原页面`"
          >在 StashDB 打开 ↗</a>
        </div>
        <p v-if="aliasesText" class="sdb-perf-alias">别名：{{ aliasesText }}</p>
      </header>

      <div v-if="favError" class="banner bad sdb-perf-faverr">{{ favError }}</div>

      <div v-if="performer.deleted" class="banner warn">该演员在 StashDB 上已被删除。</div>
      <div v-else-if="mergedId" class="banner warn">
        <span>该演员已被合并到</span>
        <a :href="'#/stashdb/performer/' + mergedId">{{ mergedName || mergedId }}</a>
        <span>，建议查看合并后的条目。</span>
      </div>

      <section class="sdb-perf-main">
        <div class="card sdb-perf-info">
          <table>
            <tbody>
              <tr v-if="performer.career">
                <th scope="row">职业生涯</th>
                <td>{{ performer.career }}</td>
              </tr>
              <tr v-if="performer.birthDate">
                <th scope="row">出生日期</th>
                <td>
                  {{ performer.birthDate }}
                  <span v-if="performer.age" class="sdb-perf-age">（{{ performer.age }} 岁）</span>
                </td>
              </tr>
              <tr v-if="performer.deathDate">
                <th scope="row">逝世日期</th>
                <td>{{ performer.deathDate }}</td>
              </tr>
              <tr v-if="performer.height">
                <th scope="row">身高</th>
                <td>{{ performer.height }}</td>
              </tr>
              <tr v-if="performer.measurements">
                <th scope="row">三围</th>
                <td>{{ performer.measurements }}</td>
              </tr>
              <tr v-if="performer.breastLabel">
                <th scope="row">胸型</th>
                <td>{{ performer.breastLabel }}</td>
              </tr>
              <tr v-if="performer.country || performer.countryName">
                <th scope="row">国籍</th>
                <td>
                  <img
                    v-if="performer.country"
                    class="sdb-perf-self-flag"
                    :src="flagUrl(performer.country)"
                    alt=""
                    width="22"
                    height="16"
                    loading="lazy"
                  >
                  <span>{{ performer.countryName || performer.country }}</span>
                </td>
              </tr>
              <tr v-if="performer.ethnicityLabel">
                <th scope="row">族裔</th>
                <td>{{ performer.ethnicityLabel }}</td>
              </tr>
              <tr v-if="performer.eyeColorLabel">
                <th scope="row">瞳色</th>
                <td>{{ performer.eyeColorLabel }}</td>
              </tr>
              <tr v-if="performer.hairColorLabel">
                <th scope="row">发色</th>
                <td>{{ performer.hairColorLabel }}</td>
              </tr>
              <tr v-if="performer.tattooText">
                <th scope="row">纹身</th>
                <td>{{ performer.tattooText }}</td>
              </tr>
              <tr v-if="performer.piercingText">
                <th scope="row">穿孔</th>
                <td>{{ performer.piercingText }}</td>
              </tr>
              <tr v-if="aliasesText">
                <th scope="row">别名</th>
                <td>{{ aliasesText }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <figure class="sdb-perf-photo">
          <a
            v-if="mainImage"
            class="sdb-perf-photo-main"
            :href="imageSrc(mainImage.id, 2000)"
            target="_blank"
            rel="noopener noreferrer"
            :aria-label="`在新窗口查看 ${performer.name} 的原图`"
          >
            <img :src="imageSrc(mainImage.id, 900)" :alt="performer.name" loading="lazy">
            <span v-if="images.length > 1" class="sdb-perf-photo-count" aria-hidden="true">
              {{ imageIndex + 1 }} / {{ images.length }}
            </span>
          </a>
          <div v-else class="sdb-perf-photo-main sdb-perf-photo-empty" aria-hidden="true">
            <span>{{ initial }}</span>
          </div>

          <div v-if="thumbImages.length > 1" class="sdb-perf-thumbs">
            <button
              v-for="(img, index) in thumbImages"
              :key="img.id"
              type="button"
              class="sdb-perf-thumb"
              :class="{ active: index === imageIndex }"
              :aria-label="`查看第 ${index + 1} 张照片`"
              :title="`点击切换大图：第 ${index + 1} 张`"
              :aria-pressed="index === imageIndex"
              @click="imageIndex = index"
            >
              <img :src="imageSrc(img.id, 200)" alt="" loading="lazy">
            </button>
          </div>
        </figure>
      </section>

      <div class="tabs sdb-perf-tabs" role="tablist" aria-label="演员详情分区">
        <button
          v-for="tab in TABS"
          :key="tab"
          :id="`sdb-perf-tab-${tab}`"
          type="button"
          role="tab"
          class="tab"
          :class="{ active: activeTab === tab }"
          :aria-selected="activeTab === tab"
          :aria-controls="`sdb-perf-panel-${tab}`"
          @click="selectTab(tab)"
        >
          {{ TAB_LABELS[tab] }}
          <span v-if="tab === 'scenes' && performer.sceneCount" class="sdb-perf-tab-n">{{ performer.sceneCount }}</span>
          <span v-else-if="tab === 'tpdb' && tpdbState.loaded && tpdbState.count" class="sdb-perf-tab-n">{{ tpdbState.count }}</span>
        </button>
      </div>

      <section
        v-if="activeTab === 'scenes'"
        id="sdb-perf-panel-scenes"
        role="tabpanel"
        aria-labelledby="sdb-perf-tab-scenes"
        class="sdb-perf-panel"
      >
        <StashdbPerformerFilter
          :studios="(performer && performer.studios) || []"
          :model-value="appliedFilters"
          :show-local="true"
          :local-enabled="localMatchEnabled"
          @apply="onFilterApply"
        />

        <!-- 列表头：条数归列表、条件归筛选卡（与浏览页 .workspace-toolbar 同款） -->
        <div class="workspace-toolbar">
          <div>
            <strong>场景</strong>
            <span class="muted num" role="status" aria-live="polite">
              <span v-if="sceneState.loading" class="sdb-perf-spin" aria-hidden="true"></span>
              {{ sceneStatus }}
            </span>
          </div>
          <div class="actions">
            <button
              type="button"
              class="btn icon-only"
              :disabled="sceneState.loading"
              title="重新回源（绕过缓存，会重拉该演员的全量）"
              aria-label="刷新场景"
              @click="loadScenes(true)"
            >↻</button>
          </div>
        </div>

        <div v-if="sceneErrorInfo" class="banner" :class="sceneErrorInfo.cls">
          <span>{{ sceneErrorInfo.text }}</span>
          <button v-if="!sceneErrorInfo.link" type="button" class="btn quiet sdb-perf-retry" @click="loadScenes()">重试</button>
          <a v-else class="sdb-perf-back-inline" href="#/stashdb">去连接 / 验证 Key</a>
        </div>

        <template v-else>
          <div v-if="sceneState.loading && !sceneState.list.length" class="sdb-perf-loading">正在抓取该演员的场景…</div>
          <div v-else-if="!sceneState.loading && !sceneState.list.length" class="empty-state">
            <h2>没有符合条件的场景</h2>
            <p>{{ sceneEmptyText }}</p>
            <button v-if="hasSceneFilters" type="button" class="btn" @click="resetSceneFilters">清空条件</button>
          </div>

          <div v-else class="sdb-root">
            <div class="row" v-html="cardsHtml"></div>
          </div>

          <nav v-if="sceneState.count > 0" class="sdb-perf-pager" aria-label="翻页">
            <button
              type="button"
              class="btn sdb-perf-pg"
              :disabled="sceneState.page <= 1 || sceneState.loading"
              aria-label="上一页"
              @click="goScenePage(sceneState.page - 1)"
            >‹</button>
            <button
              v-for="page in scenePages"
              :key="'sp-' + page"
              type="button"
              class="btn sdb-perf-pg"
              :class="{ on: page === sceneState.page }"
              :aria-label="`第 ${page} 页`"
              :aria-current="page === sceneState.page ? 'page' : undefined"
              @click="goScenePage(page)"
            >{{ page }}</button>
            <button
              type="button"
              class="btn sdb-perf-pg"
              :disabled="sceneState.page >= sceneTotalPages || sceneState.loading"
              aria-label="下一页"
              @click="goScenePage(sceneState.page + 1)"
            >›</button>
            <select
              class="sdb-perf-perpage"
              :value="String(sceneState.perPage)"
              aria-label="每页条数"
              @change="setScenePerPage"
            >
              <option v-for="size in PER_PAGE_OPTIONS" :key="'sps-' + size" :value="String(size)">每页 {{ size }}</option>
            </select>
          </nav>
        </template>
      </section>

      <section
        v-if="activeTab === 'tpdb'"
        id="sdb-perf-panel-tpdb"
        role="tabpanel"
        aria-labelledby="sdb-perf-tab-tpdb"
        class="sdb-perf-panel"
      >
        <!-- 复用演员页「场景」页签那张筛选卡（同一套 排序轨道 + 草稿/应用 + chips），
             字段按 TPDB 的数据面换：搜索 / 标签 / 站点 / 发行日期 / 在库。 -->
        <StashdbPerformerFilter
          v-if="tpdbState.linked"
          :studios="tpdbFacets.sites"
          :model-value="tpdbApplied"
          :sort-choices="TPDB_SORTS"
          :show-local="true"
          :local-enabled="localMatchEnabled"
          studio-label="站点"
          studio-placeholder="搜索站点名字（只列这位演员出演过的）"
          :show-parent="false"
          :show-search="true"
          search-placeholder="标题 / 演员 / 站点 / 标签，包含匹配"
          :all-sorts-local="true"
          :tag-candidates="tpdbFacets.tags"
          preset-kind="tpdb"
          @apply="onTpdbApply"
        />

        <div class="workspace-toolbar">
          <div>
            <strong>TPDB 场景</strong>
            <span class="muted num" role="status" aria-live="polite">
              <span v-if="tpdbState.loading" class="sdb-perf-spin" aria-hidden="true"></span>
              {{ tpdbStatus }}
            </span>
          </div>
          <div class="actions">
            <a
              v-if="tpdbState.link"
              class="btn quiet"
              :href="tpdbState.link.url"
              target="_blank"
              rel="noopener noreferrer"
            >TPDB 原页 ↗</a>
            <button
              type="button"
              class="btn icon-only"
              :disabled="tpdbState.loading"
              title="重新回源（绕过 5 分钟缓存，重问本地 Stash 的链接与 TPDB）"
              aria-label="刷新 TPDB 场景"
              @click="loadTpdb(true)"
            >↻</button>
          </div>
        </div>

        <p v-if="tpdbState.link" class="sdb-tpdb-src">
          <span>来源：本地 Stash 演员
            <template v-if="tpdbState.stashPerformer && tpdbState.stashPerformer.id">
              #{{ tpdbState.stashPerformer.id }}
              <template v-if="tpdbState.stashPerformer.name">（{{ tpdbState.stashPerformer.name }}）</template>
            </template>
            的 theporndb 链接
          </span>
          <a :href="tpdbState.link.url" target="_blank" rel="noopener noreferrer">{{ tpdbState.link.url }}</a>
        </p>

        <div v-if="tpdbErrorInfo" class="banner" :class="tpdbErrorInfo.cls">
          <span>{{ tpdbErrorInfo.text }}</span>
          <button
            v-if="tpdbErrorInfo.retry !== false && !tpdbErrorInfo.link"
            type="button"
            class="btn quiet sdb-perf-retry"
            @click="loadTpdb(true)"
          >重试</button>
        </div>

        <template v-else>
          <div v-if="tpdbState.loading && !tpdbState.list.length" class="sdb-perf-loading">
            正在读取 TPDB 场景…
          </div>

          <div v-else-if="!tpdbState.loading && !tpdbState.linked" class="empty-state">
            <h2>没有可用的 TPDB 链接</h2>
            <p>{{ tpdbReasonText }}</p>
            <a class="btn" href="#/scrape">去「文件刮削」补 TPDB 链接</a>
          </div>

          <div v-else-if="!tpdbState.loading && !tpdbState.list.length" class="empty-state">
            <h2>{{ tpdbState.filtered ? '没有符合条件的场景' : 'TPDB 上还没有这位演员的场景' }}</h2>
            <p>{{ tpdbState.filtered
              ? '换个关键词，或把站点 / 标签 / 日期条件放宽一点。'
              : 'ThePornDB 没登记这个演员的场景。' }}</p>
          </div>

          <div v-else class="sdb-root">
            <div class="row" v-html="tpdbCardsHtml"></div>
          </div>

          <nav v-if="tpdbState.linked && tpdbState.count > 0" class="sdb-perf-pager" aria-label="翻页">
            <button
              type="button"
              class="btn sdb-perf-pg"
              :disabled="tpdbState.page <= 1 || tpdbState.loading"
              aria-label="上一页"
              @click="goTpdbPage(tpdbState.page - 1)"
            >‹</button>
            <button
              v-for="page in tpdbPages"
              :key="'tp-' + page"
              type="button"
              class="btn sdb-perf-pg"
              :class="{ on: page === tpdbState.page }"
              :aria-label="`第 ${page} 页`"
              :aria-current="page === tpdbState.page ? 'page' : undefined"
              @click="goTpdbPage(page)"
            >{{ page }}</button>
            <button
              type="button"
              class="btn sdb-perf-pg"
              :disabled="tpdbState.page >= tpdbTotalPages || tpdbState.loading"
              aria-label="下一页"
              @click="goTpdbPage(tpdbState.page + 1)"
            >›</button>
            <select
              class="sdb-perf-perpage"
              :value="String(tpdbState.perPage)"
              aria-label="每页条数"
              @change="setTpdbPerPage"
            >
              <option v-for="size in TPDB_PER_PAGE_OPTIONS" :key="'tps-' + size" :value="String(size)">每页 {{ size }}</option>
            </select>
          </nav>
        </template>
      </section>

      <section
        v-if="activeTab === 'pairings'"
        id="sdb-perf-panel-pairings"
        role="tabpanel"
        aria-labelledby="sdb-perf-tab-pairings"
        class="sdb-perf-panel"
      >
        <!-- 搭档页签的筛选：三种条件都是即时生效，所以整块就是一张「工具条卡」，
             与场景页签的筛选卡同一副骨架（filters.css），只是没有草稿/应用条。 -->
        <section class="card sdb-fcard">
          <div class="sdb-fbar">
            <span class="sdb-flabel">查找</span>
            <input
              v-model="pairForm.q"
              type="search"
              class="sdb-psearch"
              placeholder="按搭档名字筛选"
              aria-label="按搭档名字筛选"
              spellcheck="false"
              @input="onPairQuery"
            >
            <span class="sdb-flabel">性别</span>
            <select v-model="pairForm.gender" class="sdb-pselect" aria-label="性别筛选" @change="reloadPairings()">
              <option value="">全部</option>
              <option v-for="gender in GENDERS" :key="gender.value" :value="gender.value">{{ gender.label }}</option>
            </select>
            <span class="sdb-flabel">排序</span>
            <select v-model="pairForm.sort" class="sdb-pselect" aria-label="排序字段" @change="reloadPairings()">
              <option v-for="item in SORTS" :key="item.value" :value="item.value">{{ item.label }}</option>
            </select>
            <button
              type="button"
              class="btn sdb-pdir"
              :aria-label="pairDirHint"
              :title="pairDirHint"
              @click="togglePairDir"
            >{{ pairDirLabel }}</button>
            <small class="sdb-fnote">共同作品数逐行现算（上游不支持按它排序）</small>
          </div>
        </section>

        <div class="workspace-toolbar">
          <div>
            <strong>场景搭档</strong>
            <span class="muted num" role="status" aria-live="polite">
              <span v-if="pairState.loading" class="sdb-perf-spin" aria-hidden="true"></span>
              {{ pairStatus }}
            </span>
          </div>
          <div class="actions">
            <button
              type="button"
              class="btn icon-only"
              :disabled="pairState.loading"
              title="重新读取这一页"
              aria-label="刷新场景搭档"
              @click="loadPairings()"
            >↻</button>
          </div>
        </div>

        <div v-if="pairErrorInfo" class="banner" :class="pairErrorInfo.cls">
          <span>{{ pairErrorInfo.text }}</span>
          <button v-if="!pairErrorInfo.link" type="button" class="btn quiet sdb-perf-retry" @click="loadPairings()">重试</button>
          <a v-else class="sdb-perf-back-inline" href="#/stashdb">去连接 / 验证 Key</a>
        </div>

        <template v-else>
          <div v-if="pairState.loading && !pairState.list.length" class="sdb-perf-loading">正在读取场景搭档…</div>
          <div v-else-if="!pairState.loading && !pairState.list.length" class="empty-state">
            <h2>没有符合条件的场景搭档</h2>
            <p>换个名字，或放宽性别条件。</p>
          </div>

          <ul v-else class="sdb-perf-partners">
            <li v-for="partner in pairState.list" :key="partner.id" class="sdb-perf-partner">
              <button
                type="button"
                class="sdb-perf-partner-link"
                :aria-label="`打开 ${partner.name} 的详情页`"
                @click="openPerformer(partner.id)"
              >
                <span class="sdb-perf-self-avatar">
                  <img v-if="partnerImage(partner)" :src="partnerImage(partner)" alt="" loading="lazy">
                  <span v-else>{{ initialOf(partner.name) }}</span>
                </span>
                <span class="sdb-perf-partner-body">
                  <span class="sdb-perf-partner-name">{{ partner.name }}</span>
                  <span class="sdb-perf-partner-shared">共同 {{ partner.sharedCount || 0 }} 部</span>
                  <span v-if="partner.genderIcon" class="sdb-perf-partner-gender">
                    <span aria-hidden="true">{{ partner.genderIcon }}</span>
                  </span>
                </span>
              </button>
            </li>
          </ul>

          <nav v-if="pairState.count > 0" class="sdb-perf-pager" aria-label="翻页">
            <button
              type="button"
              class="btn sdb-perf-pg"
              :disabled="pairState.page <= 1 || pairState.loading"
              aria-label="上一页"
              @click="goPairPage(pairState.page - 1)"
            >‹</button>
            <button
              v-for="page in pairPages"
              :key="'pp-' + page"
              type="button"
              class="btn sdb-perf-pg"
              :class="{ on: page === pairState.page }"
              :aria-label="`第 ${page} 页`"
              :aria-current="page === pairState.page ? 'page' : undefined"
              @click="goPairPage(page)"
            >{{ page }}</button>
            <button
              type="button"
              class="btn sdb-perf-pg"
              :disabled="pairState.page >= pairTotalPages || pairState.loading"
              aria-label="下一页"
              @click="goPairPage(pairState.page + 1)"
            >›</button>
            <select
              class="sdb-perf-perpage"
              :value="String(pairState.perPage)"
              aria-label="每页条数"
              @change="setPairPerPage"
            >
              <option v-for="size in PER_PAGE_OPTIONS" :key="'pps-' + size" :value="String(size)">每页 {{ size }}</option>
            </select>
          </nav>
        </template>
      </section>

      <section
        v-if="activeTab === 'links'"
        id="sdb-perf-panel-links"
        role="tabpanel"
        aria-labelledby="sdb-perf-tab-links"
        class="sdb-perf-panel"
      >
        <ul v-if="performer.urls && performer.urls.length" class="sdb-perf-links">
          <li v-for="(item, index) in performer.urls" :key="'link-' + index">
            <a class="sdb-perf-link" :href="item.url" target="_blank" rel="noopener noreferrer">
              <img
                v-if="item.domain"
                class="sdb-perf-link-icon"
                :src="faviconUrl(item.domain)"
                alt=""
                width="28"
                height="28"
                loading="lazy"
                @error="onFaviconError"
              >
              <span v-else class="sdb-perf-link-icon sdb-perf-link-icon-empty" aria-hidden="true"><AppIcon name="link" :size="14" /></span>
              <span class="sdb-perf-link-body">
                <span class="sdb-perf-link-site">{{ item.site || item.domain || '链接' }}</span>
                <span class="sdb-perf-link-url">{{ item.url }}</span>
              </span>
            </a>
          </li>
        </ul>
        <div v-else class="empty-state">
          <h2>该演员没有外链</h2>
          <p>上游没有登记这个演员的站点链接。</p>
        </div>
      </section>
    </template>
  </div>
</template>

<style>
/* 页面级样式：全部挂在 .sdb-perf 下，只用语义令牌，深色主题自动生效 */
.sdb-perf { max-width: 100%; }
.sdb-perf .sdb-perf-back {
  display: inline-flex; align-items: center; gap: 6px;
  margin-bottom: 10px; color: var(--fg-muted); font-size: 12px; text-decoration: none;
}
.sdb-perf .sdb-perf-back:hover { color: var(--link); text-decoration: underline; }
.sdb-perf .sdb-perf-head { margin-bottom: 16px; }
.sdb-perf .sdb-perf-title { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; min-width: 0; }
.sdb-perf .sdb-perf-title h1 {
  margin: 0; font-size: 25px; line-height: 1.25; font-weight: 680; letter-spacing: -.02em;
  overflow-wrap: anywhere;
}
.sdb-perf .sdb-perf-gender {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 2px 9px; border-radius: 999px;
  color: var(--fg-muted); background: var(--surface-3); font-size: 12px; white-space: nowrap;
}
.sdb-perf .sdb-perf-self-fav { color: var(--warn); font-size: 17px; line-height: 1; }
.sdb-perf .sdb-perf-fav-btn {
  display: inline-flex; align-items: center; gap: 5px;
  min-height: 32px; margin-left: 2px; padding: 4px 12px;
  border: 1px solid var(--border); border-radius: 999px;
  color: var(--fg-muted); background: var(--surface);
  font-size: 12px; white-space: nowrap;
}
.sdb-perf .sdb-perf-fav-btn:hover:not(:disabled) { border-color: var(--warn); color: var(--fg); }
.sdb-perf .sdb-perf-fav-btn.on {
  color: var(--warn); border-color: var(--warn); background: var(--warn-soft); font-weight: 600;
}
.sdb-perf .sdb-perf-fav-btn:disabled { opacity: .6; cursor: progress; }
.sdb-perf .sdb-perf-faverr { margin: -6px 0 14px; }
.sdb-perf .sdb-perf-disamb { color: var(--fg-muted); font-size: 13px; }
.sdb-perf .sdb-perf-ext { margin-left: auto; }
.sdb-perf .sdb-perf-alias { margin: 6px 0 0; color: var(--fg-muted); font-size: 12px; overflow-wrap: anywhere; }
.sdb-perf .sdb-perf-age { color: var(--fg-muted); font-size: 12px; }
/* TPDB 场景页签（docs/90 §34）：来源行 —— 卡片是哪条 theporndb 链接换来的 */
.sdb-perf .sdb-tpdb-src {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 8px;
  margin: 0 0 12px; color: var(--fg-muted); font-size: 12px; line-height: 1.5;
}
/* 中文不拆词：窄屏下「链接」不会被拆成两行各一个字（URL 仍可任意断行） */
.sdb-perf .sdb-tpdb-src > span { word-break: keep-all; }
.sdb-perf .sdb-tpdb-src a { color: var(--link); text-decoration: none; overflow-wrap: anywhere; }
.sdb-perf .sdb-tpdb-src a:hover { text-decoration: underline; }

.sdb-perf .sdb-perf-main {
  display: grid; grid-template-columns: minmax(0, 1fr) minmax(280px, 380px);
  gap: 16px; align-items: start;
}
.sdb-perf .sdb-perf-info { padding: 2px 0; overflow: hidden; }
.sdb-perf .sdb-perf-info table { font-size: 13px; }
.sdb-perf .sdb-perf-info th {
  width: 104px; padding: 9px 14px;
  color: var(--fg-muted); font-size: 12px; font-weight: 550; white-space: nowrap; vertical-align: top;
}
.sdb-perf .sdb-perf-info td { padding: 9px 14px 9px 0; color: var(--fg); vertical-align: top; overflow-wrap: anywhere; }
.sdb-perf .sdb-perf-self-flag {
  width: 22px; height: 16px; margin-right: 6px; border-radius: 2px;
  object-fit: cover; vertical-align: -2px; background: var(--surface-3);
}

.sdb-perf .sdb-perf-photo { display: flex; flex-direction: column; gap: 10px; min-width: 0; margin: 0; }
.sdb-perf .sdb-perf-photo-main {
  position: relative;
  display: block; overflow: hidden; aspect-ratio: 3 / 4; max-height: 640px;
  border: 1px solid var(--border); border-radius: var(--radius);
  background: var(--surface-3); box-shadow: var(--shadow-card);
}
.sdb-perf .sdb-perf-photo-count {
  position: absolute; right: 8px; bottom: 8px;
  padding: 2px 8px; border-radius: 999px;
  color: #fff; background: rgba(24, 20, 17, .62);
  font-size: 11px; font-variant-numeric: tabular-nums; pointer-events: none;
}
.sdb-perf .sdb-perf-photo-main img {
  display: block; width: 100%; height: 100%; object-fit: cover; object-position: top;
}
.sdb-perf .sdb-perf-photo-empty {
  display: grid; place-items: center;
  color: var(--primary-soft-fg);
  background: linear-gradient(135deg, var(--primary-soft) 0%, var(--surface-3) 100%);
  font-size: 72px; font-weight: 700;
}
.sdb-perf .sdb-perf-thumbs {
  display: flex; gap: 8px; overflow-x: auto; padding-bottom: 4px;
  scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent;
}
.sdb-perf .sdb-perf-thumb {
  flex: 0 0 auto; width: 64px; height: 64px; min-height: 0; padding: 0; overflow: hidden;
  border: 2px solid transparent; border-radius: 8px; background: var(--surface-3);
}
.sdb-perf .sdb-perf-thumb img { display: block; width: 100%; height: 100%; object-fit: cover; object-position: top; }
.sdb-perf .sdb-perf-thumb:hover { border-color: var(--border-strong); }
.sdb-perf .sdb-perf-thumb.active { border-color: var(--primary); }

.sdb-perf .sdb-perf-tabs { margin: 20px 0 14px; }
.sdb-perf .sdb-perf-tab-n { color: var(--fg-faint); font-size: 11px; font-variant-numeric: tabular-nums; }
.sdb-perf .sdb-perf-tabs .tab.active .sdb-perf-tab-n { color: var(--fg-muted); }

.sdb-perf .sdb-perf-spin {
  width: 12px;
  height: 12px;
  flex: none;
  border-radius: 50%;
  border: 2px solid var(--border-strong);
  border-top-color: var(--primary);
  animation: sdb-perf-spin .8s linear infinite;
}
@keyframes sdb-perf-spin { to { transform: rotate(360deg); } }

/* 翻页条：与浏览页 `.sdb-pager` 同一套尺寸（34px 页码 + 右侧每页条数），
   按钮本体走全局 .btn，不再自建 32px 小方角。 */
.sdb-perf .sdb-perf-pager {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 16px;
}
.sdb-perf .sdb-perf-pg {
  min-width: 34px;
  min-height: 34px;
  padding: 4px 8px;
  justify-content: center;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.sdb-perf .sdb-perf-pg.on {
  color: var(--primary-fg);
  border-color: var(--primary);
  background: var(--primary);
  font-weight: 600;
}
.sdb-perf .sdb-perf-pg.on:hover:not(:disabled) { background: var(--primary-hover); border-color: var(--primary-hover); }
.sdb-perf .sdb-perf-perpage {
  width: auto;
  min-height: 34px;
  margin-left: auto;
  padding: 3px 8px;
  font-size: 12px;
}

/* 搭档页签的工具条卡：搜索占满剩余宽度，两个下拉按内容宽 */
.sdb-perf .sdb-psearch { flex: 1 1 240px; min-width: 0; }
.sdb-perf .sdb-pselect { flex: 0 1 150px; width: auto; }
.sdb-perf .sdb-pdir { flex: none; min-width: 44px; font-variant-numeric: tabular-nums; }

.sdb-perf .sdb-perf-partners {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
  gap: 10px; margin: 0; padding: 0; list-style: none;
}
.sdb-perf .sdb-perf-partner { min-width: 0; }
.sdb-perf .sdb-perf-partner-link {
  display: flex; align-items: center; justify-content: flex-start; gap: 10px;
  width: 100%; min-height: 0; padding: 8px; border: 1px solid var(--border); border-radius: var(--radius);
  color: var(--fg); background: var(--surface); text-align: left;
}
.sdb-perf .sdb-perf-partner-link:hover { border-color: var(--primary); background: var(--surface-2); }
.sdb-perf .sdb-perf-self-avatar {
  position: relative; display: grid; place-items: center; flex: 0 0 70px;
  width: 70px; height: 90px; overflow: hidden; border-radius: 8px;
  color: var(--primary-soft-fg);
  background: linear-gradient(135deg, var(--primary-soft) 0%, var(--surface-3) 100%);
  font-size: 24px; font-weight: 700;
}
.sdb-perf .sdb-perf-self-avatar img {
  position: absolute; inset: 0; width: 100%; height: 100%;
  object-fit: cover; object-position: top;
}
.sdb-perf .sdb-perf-partner-body { display: grid; gap: 3px; min-width: 0; }
.sdb-perf .sdb-perf-partner-name {
  overflow: hidden; font-size: 13px; font-weight: 600; text-overflow: ellipsis; white-space: nowrap;
}
.sdb-perf .sdb-perf-partner-shared { color: var(--fg-muted); font-size: 11px; font-variant-numeric: tabular-nums; }
.sdb-perf .sdb-perf-partner-gender { color: var(--fg-muted); font-size: 12px; }

.sdb-perf .sdb-perf-links { display: grid; gap: 8px; margin: 0; padding: 0; list-style: none; }
.sdb-perf .sdb-perf-link {
  display: flex; align-items: center; gap: 10px; min-height: 44px; padding: 8px 12px;
  border: 1px solid var(--border); border-radius: 10px;
  color: var(--fg); background: var(--surface); text-decoration: none;
}
.sdb-perf .sdb-perf-link:hover { border-color: var(--primary); background: var(--surface-2); }
.sdb-perf .sdb-perf-link-icon { flex: 0 0 28px; width: 28px; height: 28px; border-radius: 6px; object-fit: contain; background: var(--surface-3); }
.sdb-perf .sdb-perf-link-icon-empty { display: grid; place-items: center; font-size: 14px; }
.sdb-perf .sdb-perf-link-body { display: grid; gap: 2px; min-width: 0; }
.sdb-perf .sdb-perf-link-site { font-size: 13px; font-weight: 550; }
.sdb-perf .sdb-perf-link-url {
  overflow: hidden; color: var(--fg-muted); font-size: 11px;
  text-overflow: ellipsis; white-space: nowrap;
}

.sdb-perf .sdb-perf-retry { margin-left: auto; min-height: 28px; padding: 2px 10px; font-size: 11px; }
.sdb-perf .sdb-perf-back-inline { margin-left: auto; color: var(--link); font-size: 12px; }
.sdb-perf .sdb-perf-loading { padding: 40px 0; color: var(--fg-muted); font-size: 13px; text-align: center; }

@media (max-width: 1023px) {
  .sdb-perf .sdb-perf-main { grid-template-columns: 1fr; }
  .sdb-perf .sdb-perf-photo { order: -1; }
  /* 单列时照片横在上方：保持与桌面同款竖版 3:4。
     之前写死 16/10 横版，2:3 的竖幅人像被 cover 裁得只剩额头（手机端实测），
     换成竖版后点小图能看出大图确实换成了那一张。 */
  .sdb-perf .sdb-perf-photo-main { aspect-ratio: 3 / 4; max-height: 58svh; }
  .sdb-perf .sdb-perf-photo-empty { font-size: 52px; }
}
@media (max-width: 640px) {
  .sdb-perf .sdb-perf-title h1 { font-size: 21px; }
  .sdb-perf .sdb-perf-ext { margin-left: 0; width: 100%; min-height: 44px; }
  .sdb-perf .sdb-perf-info th { width: 84px; padding: 8px 10px; }
  .sdb-perf .sdb-perf-info td { padding: 8px 10px 8px 0; }
  .sdb-perf .sdb-perf-thumbs { gap: 6px; }
  .sdb-perf .sdb-perf-thumb { width: 48px; height: 48px; }
  .sdb-perf .sdb-perf-tabs .tab { min-height: 44px; padding: 8px 12px; }
  .sdb-perf .sdb-perf-fav-btn { min-height: 40px; padding: 6px 14px; }
  /* 搭档页签：标签行省掉，搜索 / 两个下拉 / 方向各占一整行（16px 防 iOS 聚焦缩放） */
  .sdb-perf .sdb-psearch { flex: 1 1 100%; min-height: 44px; font-size: 16px; }
  .sdb-perf .sdb-pselect { flex: 1 1 100%; width: 100%; min-height: 44px; font-size: 16px; }
  .sdb-perf .sdb-pdir { flex: 1 1 100%; min-height: 44px; }
  .sdb-perf .sdb-perf-pg { min-width: 44px; min-height: 44px; }
  .sdb-perf .sdb-perf-perpage { min-height: 44px; font-size: 16px; margin-left: 0; }
  .sdb-perf .sdb-perf-partners { grid-template-columns: 1fr; }
  .sdb-perf .sdb-perf-partner-link { min-height: 44px; }
  .sdb-perf .sdb-perf-back { min-height: 44px; }
  /* 卡片网格交给 cards.css 统一管（三页同一条规则），本页不再覆盖列数 */
}
</style>
