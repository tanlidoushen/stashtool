<script setup>
// StashDB 浏览页（docs/90 §15）：连接卡 → 搜索 → 筛选轨道 → 状态行 → 卡片墙（无限滚动）。
// 视觉照 MoviePilot 的 TMDB 查看页（TheMovieDbView + AppFilterBar + MediaCardListView）：
// 筛选是流式胶囊轨道、卡片是 16:9 媒体卡、列表是「滚到底自动续页」而不是点页码。
// 页面只读 store（不 props 穿透）：筛选/排序状态全在 useStashdbView 的单例里，
// 子组件直接读写；页面负责唯二的副作用 —— 请求 /window 与把状态写回地址栏。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, token } from '../api'
import { useRoute, useRouter } from '../router'
import AppIcon from '../components/AppIcon.vue'
import { createCardContext, formatDate as fmtDate, formatDuration, renderCardHTML } from '../stashdb/card'
import { browseSession, clearBrowseSnapshot } from '../stashdb/browseSession'
import '../stashdb/cards.css'
import '../stashdb/filters.css'
import {
  applyQuery, buildResolveMap, buildWindowBody, draft,
  GENDER_RULE_FIELDS, GENDER_RULE_OPS,
  formatDateValue, hasSeen, loadDraft, loadPersisted, markSeen, pageIds, pushSearchHistory,
  quickComboIssue,
  removeGenderRule, removeScopeId, removeTag, requestReload, setAgeRange, setBreast,
  activeFilterGroup, clearTagGroup,
  setFeedSort, setHideYoungFemaleAge, setLocalFilter, setNoAgeFemale,
  setPerPage, setPanelOpen, setQuickKey, setQuickTags, setTagGroups, setReleaseRange, setTagModifier, setText,
  clearSearchHistory, state, toQuery, toQueryString,
  PER_PAGE_CHOICES,
} from '../stashdb/useStashdbView'
import StashdbConnect from '../stashdb/StashdbConnect.vue'
import StashdbEntityPicker from '../stashdb/StashdbEntityPicker.vue'
import StashdbTagPicker from '../stashdb/StashdbTagPicker.vue'
import StashdbToolbar from '../stashdb/StashdbToolbar.vue'

const router = useRouter()
const route = useRoute()

const BATCH = 250          // 窗口扩容步长（与后端 window.py 的 BATCH 对齐）
const WINDOW_MAX = 50000
// 发现流（没有任何条件时的首屏）：从 250 起、最多 1000，绝不触发全爬（全站约 114 万条）
const FEED_COUNT = 250
const FEED_MAX = 1000

const textInput = ref(state.scope.text)
const connectOpen = ref(false)   // Key 有效时连接卡整块收起，只在点「连接」时展开
const bootError = ref('')
const booted = ref(false)

// 无限滚动：list 是已加载出来的场景，state.page 是下一页号（不写进地址栏）
const list = ref([])
const loadingMore = ref(false)
const windowEntries = ref(0)   // 当前窗口里实际抓到的条数（后端 fetched）
const reqCount = ref(state.prefetch.count)
const feedCount = ref(FEED_COUNT)   // 发现流窗口（独立于「全量窗口」设置，永远是有界小窗）
const sentinel = ref(null)
const gridEl = ref(null)
const searchInput = ref(null)
let observer = null

// 浏览体验增强（docs/90 §35）
const kbIndex = ref(-1)          // 键盘选中的卡片下标（-1 = 未选）
const hover = ref({ visible: false, left: 0, top: 0, sceneId: '' })
const lightbox = ref(null)       // { src, large, title, sceneId }
const helpOpen = ref(false)
const historyOpen = ref(false)
let hoverTimer = 0
let scrollRaf = 0
let leaving = false              // 点了站内链接要离开：不再记录滚动位置
let prefetchKey = ''             // 已发出的下一档窗口预取（避免重复）

// ---------------------------------------------------------------- 连接态

async function loadConfig() {
  try {
    const [config, auth] = await Promise.all([api.stashdbConfig(), api.stashdbAuthStatus()])
    state.config = config
    state.auth = auth
    bootError.value = ''
  } catch (e) {
    bootError.value = e.status === 401
      ? '需要管理 Token：在概览页填一次与 ACCESS_TOKEN 相同的值。'
      : `读取 StashDB 连接配置失败：${e.message}`
  }
}

async function loadQuickTags() {
  try {
    const data = await api.stashdbQuickTags()
    applyQuickTags(data)
  } catch {
    setQuickTags([])   // 后端未配置/未实现时不显示这一段，不影响浏览
  }
}

// ---------------------------------------------------------------- 请求

function errorOf(code, detail) {
  return { code: code || 'upstream_failed', detail: detail || '' }
}

/** 在库标记：只拿本次新增的场景 id 换本地场景 id / 播放地址（命中就并进 resolveMap）。 */
async function resolveLocal(scenes) {
  if (!state.config || !state.config.localMatch) return
  const ids = pageIds(scenes)
  if (!ids.length) return
  try {
    const data = await api.stashdbResolveScenes(ids)
    if (data && data.enabled === false) return
    state.resolveMap = { ...state.resolveMap, ...buildResolveMap(data) }
  } catch {
    // 在库标记是增强信息，失败不影响浏览
  }
}

let loadSeq = 0
// 上一份真正发出去的请求体：进页面时 mount 的 load 与几处 watcher 会各触发一次同样的请求
// （实测开局会连发 4 份一模一样的 /window，每份都是一回整窗抓取），重复的直接跳过。
let lastBodyKey = ''

/** 清空列表（换条件 / 换排序 / 换每页条数时调用）。 */
function resetList() {
  list.value = []
  windowEntries.value = 0
  state.page = 1
  state.resolveMap = {}
  reqCount.value = state.prefetch.count
  prefetchKey = ''
  kbIndex.value = -1
  clearGrid()
  clearBrowseSnapshot()
}

// ---------------------------------------------------------------- 网格渲染（增量插入）
// 旧写法是 cardsHtml computed + v-html：每次续页 / 在库标记更新都把整墙卡片 innerHTML
// 重建一次（实测 800 张 = 4.25MB HTML / 4 万节点 / 4580 个 <img>，单解析 110ms）。
// 现在只把新一页 insertAdjacentHTML 追加，旧的卡片节点不动（docs/90 §35）。

function renderAllCards() {
  const el = gridEl.value
  if (!el) return
  el.innerHTML = list.value.map((scene) => renderCardHTML(scene, cardCtx.value)).join('')
  applySeenClasses(0)
  syncKbClass()
}

function appendCards(scenes) {
  const el = gridEl.value
  if (!el || !scenes.length) return
  const start = el.children.length
  el.insertAdjacentHTML('beforeend', scenes.map((scene) => renderCardHTML(scene, cardCtx.value)).join(''))
  applySeenClasses(start)
  if (kbIndex.value >= el.children.length) kbIndex.value = -1
  syncKbClass()
}

function clearGrid() {
  const el = gridEl.value
  if (el) el.innerHTML = ''
}

/** 给已看卡片加 .is-seen（只扫新追加的一段；全量重建时 start=0）。 */
function applySeenClasses(start = 0) {
  const el = gridEl.value
  if (!el || !el.children.length) return
  for (let i = start; i < el.children.length; i += 1) {
    const node = el.children[i]
    const id = node.dataset && node.dataset.sceneId
    if (id && hasSeen(id)) node.classList.add('is-seen')
  }
}

// ---------------------------------------------------------------- 现场缓存（返回不丢进度）

function sessionKey() {
  return JSON.stringify([
    toQueryString(),
    state.pageMode,
    state.perPage,
    state.prefetch.enabled,
    state.prefetch.count,
    (state.quickTags || []).map((tag) => tag && tag.key).join(','),
  ])
}

function syncNavIds() {
  browseSession.navIds = list.value.map((scene) => scene && scene.id).filter(Boolean)
}

/** 记下当前列表/滚动位置（供从详情页返回时恢复）。 */
function saveSnapshot(exactScroll = false) {
  if (!state.result) return
  const prev = browseSession.snapshot
  let scrollY = prev && prev.key === sessionKey() ? Number(prev.scrollY) || 0 : 0
  if (exactScroll) scrollY = window.scrollY
  browseSession.snapshot = {
    key: sessionKey(),
    list: list.value,
    result: state.result,
    resolveMap: { ...state.resolveMap },
    page: state.page,
    windowEntries: windowEntries.value,
    feedCount: feedCount.value,
    reqCount: reqCount.value,
    bodyKey: lastBodyKey,
    scrollY,
  }
  syncNavIds()
}

/** 返回浏览页：同条件就直接恢复列表与滚动位置，不再从第 1 页重抓。 */
function restoreSession() {
  const snap = browseSession.snapshot
  if (!snap || !Array.isArray(snap.list) || !snap.list.length) return false
  if (snap.key !== sessionKey()) return false
  list.value = snap.list
  state.result = snap.result
  state.resolveMap = snap.resolveMap || {}
  state.page = snap.page
  windowEntries.value = snap.windowEntries
  feedCount.value = snap.feedCount
  reqCount.value = snap.reqCount
  lastBodyKey = snap.bodyKey || ''
  syncNavIds()
  renderAllCards()
  nextTick(() => {
    requestAnimationFrame(() => {
      window.scrollTo({ top: Math.max(0, Number(snap.scrollY) || 0), behavior: 'instant' })
    })
  })
  return true
}

function scheduleSnapshotSave() {
  if (leaving) return
  if (scrollRaf) return
  scrollRaf = window.requestAnimationFrame(() => {
    scrollRaf = 0
    if (leaving) return
    const snap = browseSession.snapshot
    if (snap && snap.key === sessionKey()) snap.scrollY = window.scrollY
  })
}

/**
 * 翻页模式要抓多大的窗口：至少盖住 [0, page*perPage)，向上对齐 BATCH（250）。
 * 后端 from 恒 0 时窗口缓存 key 只随 count 变，所以同 250 段内的几页能复用同一份缓存。
 */
function pagerCount(pageNo) {
  const need = Math.max(1, pageNo) * state.perPage
  const cap = feedActive.value ? FEED_MAX : WINDOW_MAX
  return Math.min(cap, Math.max(BATCH, Math.ceil(need / BATCH) * BATCH))
}

/**
 * 拉一页并追加。reset = 从第一页重来（默认）；否则是滚动续页。
 * 窗口耗尽（已加载 == 窗口抓到条数、但总数更多）时按 BATCH 扩容后重取同一页。
 */
async function load(options = {}) {
  if (!state.config) return
  if (!state.config.enabled) {
    state.result = null
    state.error = errorOf('not_configured', '')
    return
  }
  // 空条件走「发现流」：热门 / 最新添加，窗口固定小段（FEED_COUNT 起、FEED_MAX 封顶），
  // 不做 all=true 全爬（全站约 114 万条，全爬又慢又占缓存）。
  const feed = !hasScope.value
  const pager = state.pageMode === 'pager'

  // 翻页模式：每次都是「整页替换」，目标页由 options.page / state.page 指定
  const reset = pager ? true : options.reset !== false
  if (!reset && !hasMore.value) return
  const wanted = pager ? Math.max(1, Number(options.page) || state.page || 1) : 1
  const pageNo = pager ? wanted : (reset ? 1 : state.page)

  // 翻页模式：这一页要求窗口至少盖住 [0, page*perPage)；窗口 from 恒 0（同一段缓存可复用），
  // 按 BATCH 向上对齐，避免每翻一页都换缓存 key 重爬。
  const windowLimit = feed ? FEED_MAX : WINDOW_MAX
  const count = options.count
    ? Math.min(windowLimit, Math.max(BATCH, Number(options.count)))
    : (pager ? pagerCount(pageNo) : (feed ? feedCount.value : reqCount.value))
  // 标签组语料 + 上游表达不了的组合：直接提示，不发「丢了组条件」的请求
  const comboIssue = quickComboIssue({ upstream: !!options.upstream })
  if (comboIssue) {
    state.notice = comboIssue
    loadingMore.value = false
    state.loading = false
    return
  }
  const body = buildWindowBody({
    refresh: !!options.refresh,
    count,
    sort: feed ? state.feedSort : '',
    all: (feed || pager) ? false : undefined,
    upstream: !!options.upstream,
  })

  // 同一份请求体紧接着又来一遍：进页面时 mount 的 load 与几处 watcher 会各触发一次，
  // 每次都是一回整窗抓取（实测开局 4 份一模一样）。这份直接跳过——上面的 resetList
  // 还没动，列表不会被清空；结果由在飞/刚完成的那一份负责。
  const bodyKey = JSON.stringify(body)
  if (!options.refresh && !options.force && bodyKey === lastBodyKey) return
  lastBodyKey = bodyKey

  if (reset) {
    resetList()
    if (pager) state.page = wanted     // resetList 会把页码归 1，翻页模式要停在目标页
  }
  state.page = pageNo
  // loadSeq 在「确认要发」之后才自增：被跳过的请求不能把在飞那一份的结果作废
  let mine = 0
  if (reset) state.loading = true
  else loadingMore.value = true
  state.error = null

  try {
    mine = ++loadSeq
    const res = await api.stashdbWindow(body)
    if (mine !== loadSeq) return          // 后发请求已覆盖本次
    if (!res || res.error) {
      const code = (res && res.error) || 'upstream_failed'
      if (code === 'quick_not_ready') {
        // 语料索引还在加载（一份语料要 8–13 秒）：**别摘页签**。
        // 老做法是 setQuickKey('') 再回上游，条件当场少一层、结果变宽，
        // 看着就是「筛选条件还在、内容却没筛」；这里改成带着语料标签走上游查一遍，
        // 页签留着，下次刷新/重查自然回到本地面板。
        state.notice = '语料面板还没就绪：先按上游窗口查（语料标签仍算条件）'
        loadingMore.value = false
        state.loading = false
        return load({ refresh: options.refresh, upstream: true })
      }
      if (!reset) {
        state.notice = `续页失败：${(res && res.detail) || code}`
        return
      }
      state.result = null
      state.error = errorOf(code, res && res.detail)
      list.value = []
      clearGrid()
      return
    }

    const scenes = Array.isArray(res.scenes) ? res.scenes : []

    // 翻页模式：视图过滤会把窗口内条数砍小，目标页可能越界（但上游还有更多）
    // → 把窗口翻一倍再试一次（倍数增长，必然收敛到 windowLimit）。
    if (pager && !scenes.length && Number(res.truncated) && count < windowLimit) {
      const bigger = Math.min(windowLimit, Math.max(count * 2, pageNo * state.perPage))
      return load({ page: pageNo, count: bigger, refresh: options.refresh })
    }

    state.result = res
    state.notice = ''
    windowEntries.value = Number(res.fetched) || 0

    // 在库标记要在渲染前拿到：每张卡一次画成（含「在库」角标），不再二次重画
    let fresh = scenes
    if (!reset) {
      const seenIds = new Set(list.value.map((scene) => scene && scene.id))
      fresh = scenes.filter((scene) => scene && !seenIds.has(scene.id))
    }
    await resolveLocal(fresh)
    if (mine !== loadSeq) return
    if (reset) {
      list.value = scenes
      renderAllCards()
    } else if (fresh.length) {
      list.value = list.value.concat(fresh)
      appendCards(fresh)
    }
    state.page = pager ? pageNo : pageNo + 1
    syncNavIds()
    saveSnapshot()
    scheduleNextWindowPrefetch()
  } catch (e) {
    if (mine !== loadSeq) return
    if (!reset) {
      state.notice = `续页失败：${e.message}`
      return
    }
    state.result = null
    list.value = []
    clearGrid()
    if (e.status === 401) state.error = errorOf('unauthorized', e.message)
    else if (e.status === 400) state.error = errorOf('bad_request', e.message)
    else state.error = errorOf('upstream_failed', e.message)
  } finally {
    if (mine && mine === loadSeq) {
      state.loading = false
      loadingMore.value = false
    }
  }
}

/** 滚动续页：窗口用完就扩容再取（同一个缓存 key 一直切片，直到必须扩窗）。 */
async function loadMore() {
  if (state.pageMode === 'pager') return    // 翻页模式只能整页换，不做续页
  if (loadingMore.value || state.loading || !hasMore.value) return
  if (feedActive.value) {
    // 发现流也一样：窗口用完了才扩一档（否则每滚一次都换 key、重爬一遍）
    if (list.value.length >= windowEntries.value && feedCount.value < FEED_MAX) {
      feedCount.value = Math.min(FEED_MAX, feedCount.value + FEED_COUNT)
    }
    await load({ reset: false })
    return
  }
  if (list.value.length >= windowEntries.value && windowEntries.value < filteredTotal.value) {
    reqCount.value = Math.min(WINDOW_MAX, Math.max(reqCount.value, windowEntries.value) + BATCH)
  }
  await load({ reset: false })
}

// ---------------------------------------------------------------- 提前预热下一档窗口（docs/90 §35）
// 当前窗口用到快见底时才扩窗（feed 250→500、普通 +250），原来要等用户滚到底才去上游抓，
// 冷的时候要等 1~20 秒。这里在剩余 ≤2 页时后台发一条只取 1 条的 /window 请求把下一档
// 窗口落进磁盘缓存，滚到时直接命中。不改当前列表/状态；本地语料面板（localKey）不走窗口缓存，跳过。

function nextWindowInfo() {
  if (state.pageMode === 'pager' || !state.result || !hasMore.value) return null
  if (feedActive.value) {
    if (feedCount.value >= FEED_MAX) return null
    return { feed: true, count: Math.min(FEED_MAX, feedCount.value + FEED_COUNT) }
  }
  if (windowEntries.value >= WINDOW_MAX) return null
  const nextCount = Math.min(WINDOW_MAX, Math.max(reqCount.value, windowEntries.value) + BATCH)
  if (nextCount <= reqCount.value) return null
  return { feed: false, count: nextCount }
}

async function scheduleNextWindowPrefetch() {
  if (!state.config || !state.config.enabled) return
  const info = nextWindowInfo()
  if (!info) return
  const remaining = windowEntries.value - list.value.length
  const threshold = Math.max(state.perPage * 2, Math.min(200, Math.ceil(windowEntries.value * 0.2)))
  if (remaining > threshold) return
  const feed = !hasScope.value
  const body = buildWindowBody({
    refresh: false,
    count: info.count,
    sort: feed ? state.feedSort : '',
    all: feed ? false : undefined,
  })
  if (body.localKey) return
  body.page = 1
  body.perPage = 1
  const key = JSON.stringify([body.count, body.sort, toQueryString(), state.quickKey])
  if (prefetchKey === key) return
  prefetchKey = key
  try {
    await api.stashdbWindow(body)
  } catch {
    // 预取失败不影响浏览：滚到底时的正常请求还会再试
  }
}

// ---------------------------------------------------------------- 地址栏

let pushed = ''
let loadTimer = 0

function pushHash() {
  const qs = toQueryString()
  if (qs === pushed) return
  pushed = qs
  router.push(qs ? `/stashdb?${qs}` : '/stashdb', { force: true })
}

function scheduleLoad(delay = 160) {
  window.clearTimeout(loadTimer)
  loadTimer = window.setTimeout(() => load({ reset: true }), delay)
}

/** 翻页模式下换页：整页替换 + 页码写进地址栏（深链/刷新能回到这一页）。 */
async function gotoPage(pageNo) {
  const target = Math.max(1, Math.floor(Number(pageNo) || 1))
  if (target === state.page) return
  state.page = target
  await load({ page: target })
  pushHash()
  scrollToResults()
}

/** 换页/换加载方式后把结果区顶到吸顶条下面（否则新一页停在半空）。 */
function scrollToResults() {
  const results = document.querySelector('.sdb-results')
  if (!results) return
  const bar = document.querySelector('.sdb-bar')
  const topbar = document.querySelector('.topbar')
  const barH = bar ? bar.offsetHeight : 0
  const topbarH = topbar ? topbar.offsetHeight : 64
  // 用「文档坐标」算目标位置：吸顶条的 rect 会随滚动变化，不能直接拿来减
  const resultsDocTop = results.getBoundingClientRect().top + window.scrollY
  const target = Math.max(0, resultsDocTop - topbarH - barH - 8)
  window.scrollTo({ top: target })
}

/** 当前状态是否与地址栏一致（逐键比对；page 只在翻页模式出现，所以用双向补齐比）。 */
function queryMatches(query) {
  const mine = toQuery()
  const theirs = {}
  for (const [key, value] of Object.entries(query || {})) {
    if (value === undefined || value === null) continue
    const text = Array.isArray(value) ? String(value[0] ?? '') : String(value)
    if (text !== '') theirs[key] = text
  }
  const mineKeys = Object.keys(mine)
  const theirKeys = Object.keys(theirs)
  if (mineKeys.length !== theirKeys.length) return false
  return mineKeys.every((key) => String(mine[key] ?? '') === String(theirs[key] ?? ''))
}

// 状态变了：先写地址栏（深链可复原），再从第一页重来；合并 160ms 内的抖动。
// 注意：state.page 不在这份依赖里 —— 滚动续页自己改页码，不能再触发「重来」。
watch(
  () => JSON.stringify([
    state.scope.text,
    state.scope.tags.map((t) => t.id),
    state.scope.tagGroup,
    state.scope.performers.map((p) => p.id),
    state.scope.studios.map((s) => s.id),
    state.tagModifier,
    state.view,
    state.perPage,
    state.prefetch.enabled,
    state.prefetch.count,
    state.quickKey,
    // 语料页签的列表（含 tagId）决定 localKey 能不能下发：列表晚到也要重算一次
    state.quickTags.map((tag) => tag.key).join(','),
    state.feedSort,
    state.pageMode,
  ]),
  () => {
    textInput.value = state.scope.text
    reqCount.value = state.prefetch.count
    feedCount.value = FEED_COUNT
    // 启动阶段（mount 里正在 loadConfig → loadQuickTags → load）不跟着抖动：
    // 否则同一份请求会连发好几遍，先发的那份还可能带着没恢复完的条件。
    if (!booted.value) return
    pushHash()
    scheduleLoad()
  },
)

// 浏览器前进/后退或手改地址：地址栏说了算
watch(
  () => route.query,
  (query) => {
    if (route.name !== 'stashdb') return
    if (queryMatches(query)) return
    const before = toQueryString()
    applyQuery(query)
    textInput.value = state.scope.text
    // 地址栏被外部改窄/改空（点侧栏「StashDB 浏览」这类导航会把整段查询串丢掉）时，
    // 状态里还留着条件：把状态写回地址栏，别让「地址栏说的」和「页面上的」变成两套。
    // 不修的话下次刷新会按缺条件的地址重建状态，表现就是「筛选条件还在、内容却像没筛」。
    if (booted.value) pushHash()
    if (state.pageMode !== 'pager') return      // 滚动模式由上面那个 watch 重来
    // 只改了页码时上面那个 watch 不会触发（它不依赖页码），这里补一次整页替换
    const stripPage = (qs) => qs.split('&').filter((part) => part && !part.startsWith('page=')).join('&')
    if (stripPage(toQueryString()) === stripPage(before)) load({ page: state.page })
  },
)

// 连接卡保存/登录成功 → 重读配置再查一次
watch(() => state.authVersion, async () => {
  await loadConfig()
  await load({ reset: true })
})

// 筛选轨道的「刷新窗口 / 清缓存」
watch(() => state.refreshToken, () => {
  reqCount.value = state.prefetch.count
  load({ reset: true, refresh: state.forceRefresh, force: true })
})

// ---------------------------------------------------------------- 搜索行

function commitText() {
  const term = String(textInput.value || '').trim()
  setText(textInput.value)
  if (term) pushSearchHistory(term)
  historyOpen.value = false
  if (state.scope.text === '') load({ reset: true })   // 清空文本 = 立即去掉文本条件
}

/** 最近搜索（按当前输入过滤；输入框聚焦时展示）。 */
const historyList = computed(() => {
  const q = String(textInput.value || '').trim().toLowerCase()
  const list = state.searchHistory || []
  return (q ? list.filter((item) => String(item).toLowerCase().includes(q)) : list).slice(0, 8)
})

function applyHistoryTerm(term) {
  textInput.value = String(term || '')
  historyOpen.value = false
  setText(textInput.value)
  if (String(term || '').trim()) pushSearchHistory(term)
  pushHash()
  load({ reset: true })
}

function clearHistory() {
  clearSearchHistory()
  historyOpen.value = false
}

// ---------------------------------------------------------------- 快捷标签页签

/** 快捷标签现在是「行内页签」（MP 的 tabs 语义），不再是筛选面板里的一行 chip。 */
const quickTabs = computed(() => state.quickTags || [])

function quickLabel(tag) {
  return tag.label || tag.name || tag.key
}

function toggleQuick(key) {
  setQuickKey(state.quickKey === key ? '' : key)
}

/** /quick-tags 的状态 → 页签数据（停用的不出现；key 被删掉时回到「全部」）+ 筛选可选标签组。 */
function applyQuickTags(data) {
  const all = (data && Array.isArray(data.tags) ? data.tags : []).filter((tag) => tag && tag.key)
  const list = all.filter((tag) => tag.enabled !== false)
  setQuickTags(list)
  // 筛选的标签组 = 所有已配置组（含未启用/一次性；条件本身不依赖语料就绪）
  setTagGroups(all.filter((tag) => Array.isArray(tag.tagIds) && tag.tagIds.length > 0))
  if (state.quickKey && !list.some((tag) => tag.key === state.quickKey)) {
    setQuickKey('')
    load({ reset: true })
  }
  // 标签组条件指向已删除的组 → 摘掉（避免留一个「幽灵标签组」）
  if (state.scope.tagGroup && !all.some((tag) => tag.key === state.scope.tagGroup)) {
    state.scope.tagGroup = ''
    loadDraft()
  }
}

/** 语料管理在独立页面（docs/91）：改完返回时页面重新挂载，会自己重取页签。 */
function goCorpus() {
  router.push('/stashdb/corpus')
}

function clearText() {
  textInput.value = ''
  setText('')
  load({ reset: true })
}

function onSearchKey(event) {
  if (event.key !== 'Enter') return
  event.preventDefault()
  commitText()
}

function clearAll() {
  state.scope.text = ''
  state.scope.tags = []
  state.scope.tagGroup = ''
  state.scope.performers = []
  state.scope.studios = []
  setQuickKey('')            // 页签回到「全部」
  state.page = 1
  textInput.value = ''
  loadDraft()                // 草稿跟着退回空条件，面板里不留「幽灵条件」
  pushHash()
  load({ reset: true })
}

// ---------------------------------------------------------------- 渲染

const filteredTotal = computed(() => {
  const value = Number(state.result && state.result.filteredTotal)
  return Number.isFinite(value) ? value : list.value.length
})
/** 条件的全局命中数（total）；窗口装不下时它远大于本地已抓条数。 */
const totalCount = computed(() => {
  const value = Number(state.result && state.result.total)
  return Number.isFinite(value) ? value : filteredTotal.value
})
/** 筛选真的砍掉了一部分时才单独显示。 */
const narrowed = computed(() => {
  if (!state.result) return false
  return filteredTotal.value !== Number(state.result.fetched || 0)
})
/** 发现流：没有任何条件（关键词/标签/演员/工作室/快捷标签）时首屏展示热门或最新。 */
const feedActive = computed(() => !hasScope.value)
/** 已生效的发行日期区间：这时窗口本身就是按日期从上游抓的，「热门 / 最新添加」页签不再起作用。 */
const dateFilterActive = computed(() => !!(state.view.releaseFrom || state.view.releaseTo))

const FEED_CHOICES = [
  { key: 'TRENDING', label: '热门' },
  { key: 'CREATED_AT', label: '最新添加' },
]

const feedLabel = computed(() => (
  (FEED_CHOICES.find((item) => item.key === state.feedSort) || FEED_CHOICES[0]).label
))

/** 标签关系此刻是否真的在起作用（口径与 buildWindowBody 的归一致）：
 *  没有「全是并集」这种坑——任一要求 ≥2 个标签且没选语料页签，排除要求 ≥1 个标签。 */
const relationLive = computed(() => {
  const n = state.scope.tags.length
  if (state.tagModifier === 'EXCLUDE') return n >= 1
  if (state.tagModifier === 'OR') return n >= 2 && !String(state.quickKey || '').trim()
  return false
})

const hasConditions = computed(() => (
  !!state.scope.text.trim()
  || state.scope.tags.length > 0
  || !!String(state.scope.tagGroup || '').trim()
  || state.scope.performers.length > 0
  || state.scope.studios.length > 0
))

/** 当前筛选标签组（chip 展示用；组配置可能还没加载回来）。 */
const activeGroup = computed(() => activeFilterGroup())
const activeGroupLabel = computed(() => {
  const g = activeGroup.value
  if (g) return g.label || g.name || g.key
  return String(state.scope.tagGroup || '')
})
const activeGroupMeta = computed(() => {
  const g = activeGroup.value
  if (!g) return ''
  const n = Array.isArray(g.tagIds) ? g.tagIds.length : 0
  return `${n} 个 · ${String(g.tagMatch || 'OR').toUpperCase() === 'AND' ? '全部' : '任一'}`
})
/** 有没有「可以开始浏览」的条件：文本/标签/演员/工作室，或选中的快捷标签。 */
const hasScope = computed(() => hasConditions.value || !!String(state.quickKey || '').trim())

/** 还有没有下一页：已加载 < 筛选后总数；窗口到上限（5 万）就不再扩容。 */
const hasMore = computed(() => {
  if (!state.result) return false
  if (!list.value.length) return false
  if (list.value.length >= filteredTotal.value) return false
  if (feedActive.value) return feedCount.value < FEED_MAX
  if (windowEntries.value >= WINDOW_MAX) return false
  return true
})

// ---------------------------------------------------------------- 翻页模式
const pagerMode = computed(() => state.pageMode === 'pager')
/** 当前窗口能算出多少页（窗口外还有更多时后面会加「+」）。 */
const pageTotal = computed(() => Math.max(1, Math.ceil(filteredTotal.value / Math.max(1, state.perPage))))
const pageTotalLabel = computed(() => (
  (state.result && Number(state.result.truncated)) ? `${pageTotal.value}+` : String(pageTotal.value)
))
/** 下一页还有没有：本窗口内还有剩，或者窗口还能再扩一档（扩到上限就到底）。 */
const pagerHasNext = computed(() => {
  if (!state.result) return false
  const per = Math.max(1, state.perPage)
  if (state.page * per < filteredTotal.value) return true
  if (!Number(state.result.truncated)) return false
  // 窗口没抓满 = 上游只给这么多（实测「热门」最多就给 250 条），扩窗也变不出新数据
  const fetched = Number(state.result.fetched || 0)
  const count = Number(state.result.count || 0)
  if (count && fetched + 1 < count) return false
  // 发现流窗口上限 1000、普通 5 万：已经顶到上限且窗口内也用完了，就没有下一页了
  return pagerCount(state.page + 1) > pagerCount(state.page)
})

/** 页码按钮（照 Go 反代的 window：1 … cur-1 cur cur+1 … last；总页数 ≤7 时全列）。 */
const pageButtons = computed(() => {
  const total = Math.max(1, pageTotal.value)
  const cur = Math.min(Math.max(1, state.page), total)
  if (total <= 7) return Array.from({ length: total }, (_, i) => ({ type: 'page', n: i + 1 }))
  const out = [{ type: 'page', n: 1 }]
  if (cur > 3) out.push({ type: 'gap' })
  const start = Math.max(2, cur - 1)
  const end = Math.min(total - 1, cur + 1)
  for (let n = start; n <= end; n += 1) out.push({ type: 'page', n })
  if (cur < total - 2) out.push({ type: 'gap' })
  out.push({ type: 'page', n: total })
  return out
})

const jumpPage = ref('')
watch(() => state.page, (n) => { jumpPage.value = String(n) }, { immediate: true })

function gotoPageFromJump() {
  const raw = Number(jumpPage.value)
  if (!Number.isFinite(raw) || raw < 1) {
    jumpPage.value = String(state.page)
    return
  }
  const target = Math.min(Math.floor(raw), Math.max(1, pageTotal.value))
  jumpPage.value = String(target)
  if (target === state.page) return
  gotoPage(target)
}

/** 每页条数：从第一页重来（换 perPage 后旧页码没有意义）。 */
function changePerPage(event) {
  const n = Number(event && event.target && event.target.value)
  if (!n || n === state.perPage) return
  state.page = 1
  setPerPage(n)
}

const cardCtx = computed(() => {
  const config = state.config || {}
  return createCardContext({
    base: config.imageBase || '/admin/api/stashdb',
    // 图片走 img，带不了 X-Admin-Token 头，只能把 token 挂成 api_key 查询串
    apiKey: token(),
    siteUrl: config.base || 'https://stashdb.org',
    // 演员头像/名字链到本地详情页（docs/90 §13.4）
    performerPath: '/stashdb/performer/',
    // 工作室名链到本地工作室页（docs/90 §14）
    studioPath: '/stashdb/studio/',
    // 场景标题/封面链到本地场景详情页（docs/90 §19.3）
    scenePath: '/stashdb/scene/',
    localUrl: config.playerUrl || '',
    resolveMap: state.resolveMap,
    searchLinks: config.search || {},
    // 只要功能在就渲染入口（未登录时弹窗会引导登录）；用 loggedIn 会在退出后彻底消失
  })
})

// ---------------------------------------------------------------- 浏览体验增强（docs/90 §35）

const sceneById = computed(() => {
  const map = new Map()
  for (const scene of list.value) {
    if (scene && scene.id) map.set(scene.id, scene)
  }
  return map
})

// ---- 生效条件 chip（除标签/关系外，演员/工作室/条件/日期/年龄/本地库都露出来） ----

const GENDER_FIELD_LABEL = Object.fromEntries(GENDER_RULE_FIELDS.map((item) => [item.value, item.label]))
const GENDER_OP_LABEL = Object.fromEntries(GENDER_RULE_OPS.map((item) => [item.value, item.label]))

function dropChip(fn) {
  fn()
  loadDraft()      // 面板里的草稿跟着已应用状态走，不留「幽灵条件」
}

const activeChips = computed(() => {
  const out = []
  const view = state.view
  for (const p of state.scope.performers || []) {
    if (!p || !p.id) continue
    out.push({
      key: `pf-${p.id}`, kind: '演员', name: p.name || p.id.slice(0, 8), title: p.id,
      remove: () => dropChip(() => removeScopeId('performers', p.id)),
    })
  }
  for (const s of state.scope.studios || []) {
    if (!s || !s.id) continue
    out.push({
      key: `st-${s.id}`, kind: '工作室', name: s.name || s.id.slice(0, 8), title: s.id,
      remove: () => dropChip(() => removeScopeId('studios', s.id)),
    })
  }
  ;(view.genderRules || []).forEach((rule, index) => {
    const label = `${GENDER_FIELD_LABEL[rule.gender] || rule.gender}${GENDER_OP_LABEL[rule.op] || rule.op}${rule.value}`
    out.push({
      key: `gr-${index}`, kind: '演员条件', name: label, title: `演员条件：${label}（点 ✕ 删除这一条）`,
      remove: () => dropChip(() => removeGenderRule(index)),
    })
  })
  if (view.breast && view.breast !== 'none') {
    out.push({
      key: 'breast', kind: '胸型', name: view.breast === 'natural' ? '天然' : '假体',
      remove: () => dropChip(() => setBreast('none')),
    })
  }
  if (view.femaleAgeMin || view.femaleAgeMax) {
    const from = view.femaleAgeMin || '不限'
    const to = view.femaleAgeMax || '不限'
    out.push({
      key: 'age', kind: '女演员年龄', name: `${from}–${to} 岁`,
      remove: () => dropChip(() => setAgeRange(0, 0)),
    })
  }
  if (view.hideYoungFemaleAge) {
    out.push({
      key: 'hideyoung', kind: '隐藏', name: `最年轻 ≤${view.hideYoungFemaleAge} 岁`,
      remove: () => dropChip(() => setHideYoungFemaleAge(0)),
    })
  }
  if (view.noAgeFemale && view.noAgeFemale !== 'none') {
    out.push({
      key: 'noage', kind: '无年龄', name: view.noAgeFemale === 'hide' ? '隐藏' : '只看',
      remove: () => dropChip(() => setNoAgeFemale('none')),
    })
  }
  if (view.releaseFrom || view.releaseTo) {
    const from = view.releaseFrom ? formatDateValue(view.releaseFrom) : '不限'
    const to = view.releaseTo ? formatDateValue(view.releaseTo) : '不限'
    out.push({
      key: 'release', kind: '发行日期', name: `${from} – ${to}`,
      remove: () => dropChip(() => setReleaseRange(0, 0)),
    })
  }
  if (view.localFilter && view.localFilter !== 'none') {
    out.push({
      key: 'local', kind: '本地库', name: view.localFilter === 'hide' ? '隐藏已在库' : '只看已在库',
      remove: () => dropChip(() => setLocalFilter('none')),
    })
  }
  return out
})

const hasActiveBar = computed(() => (
  state.scope.tags.length > 0 || !!String(state.scope.tagGroup || '').trim()
  || state.tagModifier !== 'ALL' || activeChips.value.length > 0
))

// ---- 图片 URL（悬停预览 / 大图用） ----

function imgSrcFor(imageId, maxheight) {
  if (!imageId) return ''
  const ctx = cardCtx.value
  const key = ctx.apiKey ? `&api_key=${encodeURIComponent(ctx.apiKey)}` : ''
  return `${ctx.base}/img/${encodeURIComponent(imageId)}?maxheight=${maxheight}${key}`
}

// ---- 悬停预览（延迟 300ms，只对精确指针设备） ----

const hoverScene = computed(() => sceneById.value.get(hover.value.sceneId) || null)
const hoverLocal = computed(() => !!(hover.value.sceneId && state.resolveMap[hover.value.sceneId]))
const hoverImage = computed(() => {
  const scene = hoverScene.value
  const id = scene && scene.images && scene.images[0] && scene.images[0].id
  return id ? imgSrcFor(id, 900) : ''
})
const hoverPerformers = computed(() => {
  const scene = hoverScene.value
  const rows = ((scene && scene.performers) || []).map((item) => item && (item.performer || item)).filter(Boolean)
  rows.sort((a, b) => {
    const fa = a.gender === 'FEMALE' || a.gender === 'TRANSGENDER_FEMALE' ? 0 : 1
    const fb = b.gender === 'FEMALE' || b.gender === 'TRANSGENDER_FEMALE' ? 0 : 1
    return fa - fb
  })
  return rows.map((p) => p.name).filter(Boolean)
})
const hoverMetaParts = computed(() => {
  const scene = hoverScene.value
  if (!scene) return []
  return [
    scene.studio && scene.studio.name,
    fmtDate(scene.date),
    formatDuration(scene.duration),
    scene.code,
  ].filter(Boolean)
})

function hideHover() {
  window.clearTimeout(hoverTimer)
  if (hover.value.visible) hover.value = { visible: false, left: 0, top: 0, sceneId: '' }
}

function showHover(col, id) {
  if (!col.isConnected) return
  const scene = sceneById.value.get(id)
  if (!scene) return
  const rect = col.getBoundingClientRect()
  const width = 340
  let left = rect.right + 12
  if (left + width > window.innerWidth - 8) left = rect.left - width - 12
  if (left < 8) left = 8
  const est = 380
  let top = rect.top
  if (top + est > window.innerHeight - 8) top = Math.max(8, window.innerHeight - est - 8)
  hover.value = { visible: true, left: Math.round(left), top: Math.round(top), sceneId: id }
}

function onGridMouseOver(event) {
  if (!window.matchMedia || !window.matchMedia('(hover: hover) and (pointer: fine)').matches) return
  const col = event.target && event.target.closest && event.target.closest('.col-3')
  if (!col || !gridEl.value || !gridEl.value.contains(col)) return
  const id = col.dataset.sceneId || ''
  if (hover.value.visible && hover.value.sceneId === id) return
  window.clearTimeout(hoverTimer)
  hoverTimer = window.setTimeout(() => showHover(col, id), 300)
}

function onGridMouseOut(event) {
  const from = event.target && event.target.closest && event.target.closest('.col-3')
  if (!from) return
  const to = event.relatedTarget && event.relatedTarget.closest && event.relatedTarget.closest('.col-3')
  if (to === from) return
  hideHover()
}

// ---- 大图浮层（点封面不跳页） ----

function markSeenCard(id) {
  if (!id) return
  if (!markSeen([id])) return
  const el = gridEl.value && gridEl.value.querySelector(`.col-3[data-scene-id="${id}"]`)
  if (el) el.classList.add('is-seen')
}

function openLightboxFromCard(col) {
  const id = col.dataset.sceneId || ''
  const scene = sceneById.value.get(id)
  const imageId = scene && scene.images && scene.images[0] && scene.images[0].id
  if (!imageId) return
  hideHover()
  lightbox.value = {
    sceneId: id,
    title: scene.title || '无标题',
    src: imgSrcFor(imageId, 1400),
    large: imgSrcFor(imageId, 2000),
  }
  markSeenCard(id)
}

function closeLightbox() {
  lightbox.value = null
}

function openLightboxDetail() {
  const id = lightbox.value && lightbox.value.sceneId
  closeLightbox()
  if (id) goScene(id)
}

/** 跳去场景详情页（先存现场与滚动位置）。 */
function goScene(id) {
  if (!id) return
  hideHover()
  leaving = true
  saveSnapshot(true)
  markSeenCard(id)
  router.push(`/stashdb/scene/${id}`)
}

// ---- 点击拦截（封面→大图；其它站内链接前存现场） ----

function onPageClickCapture(event) {
  const target = event.target
  const link = target && target.closest && target.closest('a[href]')
  if (!link) return
  const href = link.getAttribute('href') || ''
  if (!href.startsWith('#/stashdb/')) return
  if (link.classList.contains('sdb-card-media-link')
    && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
    const col = link.closest('.col-3')
    if (col && col.dataset.sceneId && event.button === 0) {
      event.preventDefault()
      openLightboxFromCard(col)
      return
    }
  }
  if (href.startsWith('#/stashdb/scene/')) {
    const id = href.slice('#/stashdb/scene/'.length).split(/[/?#]/)[0]
    markSeenCard(id)
  }
  leaving = true
  hideHover()
  saveSnapshot(true)
}

// ---- 键盘操作（列表页） ----

function isTypingTarget(target) {
  if (!target) return false
  const tag = String(target.tagName || '').toUpperCase()
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!target.isContentEditable
}

function syncKbClass() {
  const el = gridEl.value
  if (!el) return
  Array.from(el.children).forEach((node, index) => {
    node.classList.toggle('is-kb-active', index === kbIndex.value)
  })
}

function moveKb(delta) {
  const el = gridEl.value
  if (!el) return
  const visible = Array.from(el.children)
    .map((node, index) => ({ node, index }))
    .filter(({ node }) => node.getClientRects().length > 0)
  if (!visible.length) return
  const cur = visible.findIndex(({ index }) => index === kbIndex.value)
  let next = cur < 0 ? (delta > 0 ? 0 : visible.length - 1) : cur + delta
  next = Math.max(0, Math.min(visible.length - 1, next))
  kbIndex.value = visible[next].index
  syncKbClass()
  hideHover()
  visible[next].node.scrollIntoView({ block: 'nearest' })
}

function kbColumn() {
  const el = gridEl.value
  if (!el || kbIndex.value < 0) return null
  return el.children[kbIndex.value] || null
}

function openKbCard() {
  const col = kbColumn()
  if (!col) return
  const id = col.dataset.sceneId || ''
  if (id) goScene(id)
}

function playKbCard() {
  const col = kbColumn()
  if (!col) return
  const id = col.dataset.sceneId || ''
  const hit = id && state.resolveMap ? state.resolveMap[id] : null
  const base = (state.config && state.config.playerUrl) || ''
  const url = hit && (hit.url || (base && hit.localId ? `${String(base).replace(/\/+$/, '')}/scenes/${hit.localId}` : ''))
  if (url) window.open(url, '_blank', 'noopener,noreferrer')
  else state.notice = '这个场景本地库里没有（或没配置播放地址）'
}

function closeHistorySoon() {
  window.setTimeout(() => { historyOpen.value = false }, 150)
}

function onKeydown(event) {
  if (route.name !== 'stashdb') return
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return
  const key = event.key
  if (key === 'Escape') {
    if (lightbox.value) { closeLightbox(); event.preventDefault(); return }
    if (helpOpen.value) { helpOpen.value = false; event.preventDefault(); return }
    if (state.panelOpen) { setPanelOpen(false); event.preventDefault(); return }
    if (historyOpen.value) { historyOpen.value = false; return }
    if (document.activeElement === searchInput.value) searchInput.value.blur()
    return
  }
  if (isTypingTarget(event.target)) return
  if (state.panelOpen || lightbox.value) return
  if (helpOpen.value) {
    if (key === '?' || key === 'o' || key === 'Enter') { event.preventDefault(); helpOpen.value = false }
    return
  }
  if (key !== '/' && key !== '?' && event.target && event.target.closest
    && event.target.closest('a, button, [role="button"]')) {
    // 焦点在按钮/链接上：Enter / 空格交回原生点击，别抢成「打开选中卡片」
    return
  }
  if (key === '/') {
    event.preventDefault()
    historyOpen.value = false
    if (searchInput.value) { searchInput.value.focus(); searchInput.value.select() }
    return
  }
  if (key === '?') { event.preventDefault(); hideHover(); helpOpen.value = true; return }
  if (key === 'j' || key === 'ArrowDown') { event.preventDefault(); moveKb(1); return }
  if (key === 'k' || key === 'ArrowUp') { event.preventDefault(); moveKb(-1); return }
  if (key === 'o' || key === 'Enter') {
    if (kbIndex.value >= 0) { event.preventDefault(); openKbCard() }
    return
  }
  if (key === 'p') {
    if (kbIndex.value >= 0) { event.preventDefault(); playKbCard() }
  }
}

const localCount = computed(() => Object.keys(state.resolveMap || {}).length)

const statusText = computed(() => {
  if (!state.result) return ''
  const parts = [`共 ${filteredTotal.value} 条`, `已加载 ${list.value.length}`]
  if (narrowed.value) parts.push(`候选 ${Number(state.result.fetched || 0)} · 筛选后 ${filteredTotal.value}`)
  if (state.config && state.config.localMatch) parts.push(`其中在库 ${localCount.value}`)
  const stamp = Number(state.result.syncedAt) ? new Date(Number(state.result.syncedAt) * 1000) : null
  if (stamp && !Number.isNaN(stamp.getTime())) {
    const pad = (n) => String(n).padStart(2, '0')
    parts.push(`同步 ${pad(stamp.getMonth() + 1)}-${pad(stamp.getDate())} ${pad(stamp.getHours())}:${pad(stamp.getMinutes())}`)
  }
  return parts.join(' · ')
})

/** 分区头上的短统计（完整的「同步时间」等放 title，不占版面）。 */
const statusShort = computed(() => {
  if (!state.result) return ''
  // 发现流里 filteredTotal 只是「这一段窗口」，写成「共 N」会让人以为全站只有 N 条
  let parts
  if (pagerMode.value) {
    parts = [`第 ${state.page} / ${pageTotalLabel.value} 页`, `本页 ${list.value.length} 部`]
    if (!Number(state.result.truncated)) parts.push(`共 ${filteredTotal.value}`)
  } else {
    parts = feedActive.value
      ? [`已加载 ${list.value.length} / ${filteredTotal.value}`]
      : [`共 ${filteredTotal.value}`, `已加载 ${list.value.length}`]
  }
  if (state.config && state.config.localMatch) parts.push(`在库 ${localCount.value}`)
  return parts.join(' · ')
})

const authPill = computed(() => {
  if (!state.config) return { cls: '', text: '读取中…' }
  if (state.auth && state.auth.loggedIn) return { cls: 'ok', text: 'API Key 已连接' }
  return { cls: 'warn', text: state.config.enabled ? 'Key 未验证' : '未配置' }
})

const errorInfo = computed(() => {
  const err = state.error
  if (!err) return null
  switch (err.code) {
    case 'not_configured':
      return { cls: 'warn', text: '还没有可用的 StashDB 连接：展开连接卡填站点与 API Key，点「保存并验证」。' }
    case 'not_authorized':
      return { cls: 'warn', text: 'API Key 无效或已重置：展开连接卡重新粘贴一把，再点「保存并验证」。' }
    case 'unauthorized':
      return { cls: 'bad', text: '管理 Token 无效（401）：在概览页填一次与 ACCESS_TOKEN 相同的值。' }
    case 'bad_request':
      return { cls: 'bad', text: `请求参数被拒绝：${err.detail || '未知原因'}` }
    case 'upstream_failed':
      return { cls: 'bad', text: `StashDB 上游失败：${err.detail || '网络或代理不可用，稍后点「刷新」重试'}` }
    default:
      return { cls: 'bad', text: `加载失败：${err.detail || err.code}` }
  }
})

// ---------------------------------------------------------------- 启动

onMounted(async () => {
  loadPersisted()
  // 深链优先：地址栏带条件时以它为准，没有的键沿用本地偏好
  applyQuery(route.query)
  textInput.value = state.scope.text
  pushed = toQueryString()
  router.push(pushed ? `/stashdb?${pushed}` : '/stashdb', { force: true })

  await loadConfig()
  await loadQuickTags()
  // Key 有效时首屏不再挂连接卡（视觉上少一大块），需要改 Key 再点页头的「连接」
  connectOpen.value = !(state.auth && state.auth.loggedIn)
  booted.value = true
  await nextTick()
  // 从详情页返回且条件没变：直接恢复已加载列表与滚动位置，不重抓、不回顶部
  if (!restoreSession()) {
    await load(state.pageMode === 'pager' ? { page: state.page } : { reset: true })
  }

  // 滚到底自动续页（MP 的 VInfiniteScroll 同义）；不支持时下面还有「加载更多」按钮兜底
  if ('IntersectionObserver' in window && sentinel.value) {
    observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) loadMore()
    }, { rootMargin: '1200px 0px' })
    observer.observe(sentinel.value)
  }
  window.addEventListener('keydown', onKeydown)
  window.addEventListener('scroll', scheduleSnapshotSave, { passive: true })
})

onBeforeUnmount(() => {
  window.clearTimeout(loadTimer)
  window.clearTimeout(hoverTimer)
  if (observer) observer.disconnect()
  observer = null
  window.removeEventListener('keydown', onKeydown)
  window.removeEventListener('scroll', scheduleSnapshotSave)
  if (scrollRaf) {
    window.cancelAnimationFrame(scrollRaf)
    scrollRaf = 0
  }
  hideHover()
})
</script>

<template>
  <div class="sdb-page" @click.capture="onPageClickCapture">
    <header class="page-head">
      <div>
        <h1>StashDB 浏览</h1>
        <p class="muted">按关键词、标签、演员或工作室浏览，本地已有的场景会标出来。</p>
      </div>
      <div class="page-actions">
        <span class="pill" :class="authPill.cls">{{ authPill.text }}</span>
        <button type="button" class="btn" @click="connectOpen = !connectOpen">
          {{ connectOpen ? '收起连接' : '连接设置' }}
        </button>
      </div>
    </header>

    <div v-if="bootError" class="banner bad">{{ bootError }}</div>


    <template v-if="booted">
      <StashdbConnect v-if="connectOpen" />

      <!-- 快捷标签 = 段式页签（与管理界面其它页的 .tabs 同款） -->
      <nav class="tabs sdb-quick-tabs" aria-label="快捷标签">
        <template v-if="quickTabs.length">
          <button
            type="button"
            class="tab"
            :class="{ active: !state.quickKey }"
            @click="setQuickKey('')"
          >全部</button>
          <button
            v-for="tag in quickTabs"
            :key="tag.key"
            type="button"
            class="tab"
            :class="{ active: state.quickKey === tag.key }"
            :title="tag.name || tag.key"
            @click="toggleQuick(tag.key)"
          >{{ quickLabel(tag) }}</button>
        </template>
        <button type="button" class="tab sdb-corpus-open" title="语料与抓取" @click="goCorpus">
          <AppIcon name="database" :size="14" />语料
        </button>
      </nav>

      <StashdbToolbar>
        <template #search>
          <span class="sdb-search-icon" aria-hidden="true">
            <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5">
              <circle cx="7" cy="7" r="4.6" />
              <path d="M10.4 10.4 14 14" stroke-linecap="round" />
            </svg>
          </span>
          <input
            ref="searchInput"
            v-model="textInput"
            type="text"
            class="sdb-text"
            placeholder="搜索标题 / 场景关键词"
            aria-label="搜索文本"
            spellcheck="false"
            autocomplete="off"
            @keydown="onSearchKey"
            @focus="historyOpen = state.searchHistory.length > 0"
            @input="historyOpen = state.searchHistory.length > 0"
            @blur="closeHistorySoon"
          >
          <button
            v-if="textInput"
            type="button"
            class="sdb-search-x"
            title="清除关键词"
            aria-label="清除关键词"
            @click="clearText"
          >✕</button>
          <!-- 最近搜索（输入框聚焦时下拉）：点一下直接应用 -->
          <div v-if="historyOpen && historyList.length" class="sdb-history" role="listbox" aria-label="最近搜索">
            <button
              v-for="item in historyList"
              :key="item"
              type="button"
              class="sdb-history-item"
              @mousedown.prevent="applyHistoryTerm(item)"
            >
              <span class="sdb-history-term">{{ item }}</span>
            </button>
            <div class="sdb-history-foot">
              <small class="muted">最近搜索</small>
              <button type="button" class="sdb-history-clear" @mousedown.prevent="clearHistory">清空记录</button>
            </div>
          </div>
        </template>

        <template #advanced>
          <div class="sdb-field sdb-field-wide">
            <label class="sdb-field-label">标签</label>
            <StashdbTagPicker />
          </div>

          <div class="sdb-field sdb-field-wide">
            <label class="sdb-field-label">演员</label>
            <StashdbEntityPicker
              v-model:selected="draft.performers"
              type="performer"
              placeholder="搜索演员名字，或粘贴 ID / 链接"
            />
          </div>

          <div class="sdb-field sdb-field-wide">
            <label class="sdb-field-label">工作室</label>
            <StashdbEntityPicker
              v-model:selected="draft.studios"
              type="studio"
              placeholder="搜索工作室名字，或粘贴 ID / 链接"
            />
          </div>
        </template>
      </StashdbToolbar>

      <!-- 生效条件：面板收起时也能看见已选标签（点 ✕ 直接摘掉） -->
      <!-- 标签关系也必须露出来：它写在面板里、收起后完全看不见，一旦停在「任一 / 排除」，
           条件看着还在、结果却像没筛（2026-12 反馈：进页面内容未筛选，刷新一次才对）。 -->
      <div v-if="hasActiveBar" class="sdb-activebar">
        <small class="sdb-flabel">已选</small>
        <span
          v-if="state.scope.tagGroup"
          class="sdb-chip"
          :title="activeGroupMeta ? `标签组：${activeGroupLabel}（${activeGroupMeta}）` : `标签组：${activeGroupLabel}`"
        >
          <span class="sdb-chip-k">标签组</span>
          <span class="sdb-chip-name">{{ activeGroupLabel }}{{ activeGroupMeta ? `（${activeGroupMeta}）` : '' }}</span>
          <button type="button" class="sdb-chip-x" aria-label="移除标签组条件" @click="clearTagGroup()">✕</button>
        </span>
        <span
          v-for="tag in state.scope.tags"
          :key="'t-' + tag.id"
          class="sdb-chip"
          :title="tag.id"
        >
          <span class="sdb-chip-k">标签</span>
          <span class="sdb-chip-name">{{ tag.name || tag.id.slice(0, 8) }}</span>
          <button type="button" class="sdb-chip-x" aria-label="移除标签条件" @click="removeTag(tag.id)">✕</button>
        </span>
        <span
          v-if="state.tagModifier !== 'ALL'"
          class="sdb-chip"
          :title="relationLive
            ? (state.tagModifier === 'OR'
              ? '这几个标签取并集（任一命中就算）——结果会比交集明显变多；点 ✕ 回到「全部」'
              : '结果里排除这些标签；点 ✕ 回到「全部」')
            : '关系现在不生效：只有两个及以上标签、且没选语料页签时「任一」才算；点 ✕ 清掉它'"
        >
          <span class="sdb-chip-k">关系</span>
          <span class="sdb-chip-name">{{ state.tagModifier === 'OR' ? '任一' : '排除' }}{{ relationLive ? '' : '（未生效）' }}</span>
          <button type="button" class="sdb-chip-x" aria-label="标签关系回到全部" @click="setTagModifier('ALL')">✕</button>
        </span>
        <span
          v-for="chip in activeChips"
          :key="chip.key"
          class="sdb-chip"
          :title="chip.title || chip.kind"
        >
          <span class="sdb-chip-k">{{ chip.kind }}</span>
          <span class="sdb-chip-name">{{ chip.name }}</span>
          <button type="button" class="sdb-chip-x" :aria-label="`移除${chip.kind}条件`" @click="chip.remove()">✕</button>
        </span>
      </div>

      <!-- 发现流：没有任何条件时首屏给「热门 / 最新添加」（与 stashdb.org 首页两条轨同口径） -->
      <div v-if="feedActive && !dateFilterActive" class="sdb-feedbar">
        <strong class="sdb-feedbar-label" title="未加筛选条件时首页取 StashDB 的哪一段；上面的排序只在这段里重排">发现</strong>
        <div class="tabs" role="group" aria-label="发现流来源">
          <button
            v-for="item in FEED_CHOICES"
            :key="item.key"
            type="button"
            class="tab"
            :class="{ active: state.feedSort === item.key }"
            @click="setFeedSort(item.key)"
          >{{ item.label }}</button>
        </div>
        <small class="muted sdb-feedbar-note">未加筛选条件时自动展示，最多前 {{ FEED_MAX }} 部</small>
      </div>

      <section class="sdb-results">
        <div class="workspace-toolbar">
          <div>
            <strong>场景</strong>
            <span v-if="state.result" class="muted num">{{ statusShort }}</span>
            <span v-else-if="state.loading" class="muted">正在读取窗口…</span>
            <span v-if="state.notice" class="sdb-note-warn">{{ state.notice }}</span>
          </div>
          <div class="actions">
            <button
              v-if="hasConditions || state.quickKey"
              type="button"
              class="btn quiet"
              @click="clearAll"
            >清空条件</button>
            <button
              v-if="state.result"
              type="button"
              class="btn icon-only"
              :disabled="state.loading"
              title="重新抓这段窗口"
              aria-label="刷新"
              @click="requestReload(true)"
            >↻</button>
            <button
              type="button"
              class="btn quiet sdb-keys-btn"
              title="键盘快捷键 (?)"
              aria-label="键盘快捷键"
              @click="helpOpen = true"
            >?</button>
          </div>
        </div>

        <div v-if="errorInfo" class="banner" :class="errorInfo.cls">
          <span>{{ errorInfo.text }}</span>
          <button type="button" class="btn quiet sdb-retry" @click="requestReload(false)">重试</button>
        </div>

        <div v-else-if="state.loading && !list.length" class="sdb-loading">
          <span class="sdb-spin" aria-hidden="true"></span>
          <span>正在抓取场景窗口，首次会慢一些…</span>
        </div>

        <div v-else-if="state.result && !list.length" class="empty-state">
          <template v-if="pagerMode && state.page > 1">
            <h2>这一页没有内容</h2>
            <p>已经到这段结果集的末尾了，回上一页继续看。</p>
            <button type="button" class="btn" @click="gotoPage(state.page - 1)">← 回上一页</button>
          </template>
          <template v-else>
            <h2>{{ feedActive ? '这一栏暂时没有场景' : '没有符合条件的场景' }}</h2>
            <p>{{ feedActive ? '换「最新添加 / 热门」再看，或加个关键词。' : '换个关键词，或放宽筛选条件。' }}</p>
            <button v-if="hasConditions" type="button" class="btn" @click="clearAll">清空条件</button>
          </template>
        </div>

        <div
          class="sdb-root"
          :class="{ 'hide-seen': state.hideSeen }"
          :data-density="state.density"
          @mouseover="onGridMouseOver"
          @mouseout="onGridMouseOut"
        >
          <div ref="gridEl" class="row"></div>
        </div>

        <!-- 续页哨兵 / 翻页条（加载方式在筛选面板「窗口与缓存」里切换） -->
        <div ref="sentinel" class="sdb-more">
          <nav v-if="pagerMode" class="sdb-pager" aria-label="翻页">
            <button
              type="button"
              class="btn sdb-pager-step"
              :disabled="state.loading || state.page <= 1"
              aria-label="上一页"
              @click="gotoPage(state.page - 1)"
            >‹</button>
            <template v-for="(item, index) in pageButtons" :key="`pg-${index}-${item.n || 'gap'}`">
              <span v-if="item.type === 'gap'" class="sdb-pager-gap" aria-hidden="true">…</span>
              <button
                v-else
                type="button"
                class="btn sdb-pager-num num"
                :class="{ on: item.n === state.page }"
                :aria-current="item.n === state.page ? 'page' : undefined"
                :aria-label="`第 ${item.n} 页`"
                :disabled="state.loading"
                @click="gotoPage(item.n)"
              >{{ item.n }}</button>
            </template>
            <button
              type="button"
              class="btn sdb-pager-step"
              :disabled="state.loading || !pagerHasNext"
              aria-label="下一页"
              @click="gotoPage(state.page + 1)"
            >›</button>

            <label class="sdb-pager-jump">
              <span>跳至</span>
              <input
                v-model="jumpPage"
                type="number"
                min="1"
                :max="pageTotal"
                inputmode="numeric"
                aria-label="跳转到指定页"
                @keydown.enter.prevent="gotoPageFromJump"
                @blur="gotoPageFromJump"
              >
              <span>页</span>
            </label>

            <select
              class="sdb-pager-perpage"
              :value="String(state.perPage)"
              aria-label="每页条数"
              @change="changePerPage"
            >
              <option v-for="size in PER_PAGE_CHOICES" :key="`pp-${size}`" :value="String(size)">
                每页 {{ size }}
              </option>
            </select>

            <span class="sdb-pager-info num">第 {{ state.page }} / {{ pageTotalLabel }} 页</span>
          </nav>
          <span v-else-if="loadingMore" class="sdb-more-text"><span class="sdb-spin" aria-hidden="true"></span> 正在加载更多…</span>
          <button v-else-if="hasMore" type="button" class="btn" @click="loadMore">加载更多</button>
          <span v-else-if="list.length && feedActive" class="sdb-more-text">
            发现流只取前 {{ FEED_MAX }} 部 · 已显示 {{ list.length }} 部，加个条件继续
          </span>
          <span v-else-if="list.length" class="sdb-more-text">已经到底了 · 共 {{ list.length }} 部</span>
        </div>
      </section>
    </template>

    <div v-else class="sdb-loading">读取连接配置…</div>

    <!-- 悬停预览：延迟 300ms 出大封面 + 标题/工作室/日期/时长/演员 -->
    <div
      v-if="hover.visible && hoverScene"
      class="sdb-hover"
      :style="{ left: hover.left + 'px', top: hover.top + 'px' }"
      aria-hidden="true"
    >
      <div class="sdb-hover-media">
        <img v-if="hoverImage" :src="hoverImage" alt="" loading="lazy">
      </div>
      <div class="sdb-hover-body">
        <strong class="sdb-hover-title">{{ hoverScene.title || '无标题' }}</strong>
        <small v-if="hoverMetaParts.length" class="sdb-hover-meta">{{ hoverMetaParts.join(' · ') }}</small>
        <small v-if="hoverPerformers.length" class="sdb-hover-perfs">{{ hoverPerformers.join('、') }}</small>
        <small v-if="hoverLocal" class="sdb-hover-local">本地库已有</small>
      </div>
    </div>

    <!-- 大图浮层：点封面不跳页（点标题仍进详情） -->
    <div
      v-if="lightbox"
      class="sdb-lb"
      role="dialog"
      aria-modal="true"
      aria-label="场景封面大图"
      @click.self="closeLightbox"
    >
      <div class="sdb-lb-inner">
        <button type="button" class="sdb-lb-close" aria-label="关闭大图" @click="closeLightbox">✕</button>
        <img class="sdb-lb-img" :src="lightbox.src" :alt="lightbox.title" @click.stop>
        <div class="sdb-lb-bar">
          <strong class="sdb-lb-title">{{ lightbox.title }}</strong>
          <div class="sdb-lb-actions">
            <a class="btn" :href="lightbox.large" target="_blank" rel="noopener noreferrer">原图</a>
            <button type="button" class="btn primary" @click="openLightboxDetail">查看详情</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 快捷键说明（? 打开；Esc 关闭） -->
    <div v-if="helpOpen" class="sdb-keysheet" role="dialog" aria-label="键盘快捷键" @click.self="helpOpen = false">
      <div class="card sdb-keysheet-card">
        <div class="sdb-keysheet-head">
          <strong>键盘快捷键</strong>
          <button type="button" class="btn quiet icon-only" aria-label="关闭快捷键说明" @click="helpOpen = false">✕</button>
        </div>
        <ul class="sdb-keysheet-list">
          <li><kbd>/</kbd><span>聚焦搜索框</span></li>
          <li><span><kbd>j</kbd> / <kbd>↓</kbd></span><span>下一张卡片</span></li>
          <li><span><kbd>k</kbd> / <kbd>↑</kbd></span><span>上一张卡片</span></li>
          <li><span><kbd>o</kbd> / <kbd>Enter</kbd></span><span>打开选中卡片详情</span></li>
          <li><kbd>p</kbd><span>播放选中卡片（本地库已有时）</span></li>
          <li><kbd>Esc</kbd><span>关闭面板 / 大图 / 快捷键说明</span></li>
          <li><kbd>?</kbd><span>打开 / 关闭本说明</span></li>
        </ul>
        <small class="muted sdb-keysheet-note">
          点封面看大图 · 点标题进详情 · 悬停卡片看大图预览；从详情返回会保留列表进度与滚动位置，详情页 ←/→ 可在当前列表里翻上一部 / 下一部。
        </small>
      </div>
    </div>
  </div>
</template>

<style>
/* 页面级样式：只写本页独有的部分（搜索图标定位、生效条件胶囊、发现流、slot 出来的字段骨架、续页）。
   页头 / 页签 / 按钮 / 卡片 / 空态一律用管理界面的通用件
   （.page-head / .tabs+.tab / .btn / .card+.card-body / .empty-state / .pill），
   这样和概览、Emby 网关、设置页是同一套视觉，手机端的断点行为也自动一致。 */
.sdb-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* 页内的 .tabs 不再留 18px 底边距（间距由 .sdb-page 的 gap 统一给） */
.sdb-page .tabs { margin-bottom: 0; }

/* .page-head 自带 margin-bottom 24px；这里容器是 flex gap 16，会叠成 40px（其它页面是 24）。
   压到 8px（16+8=24）与全站一致；手机断点 gap 14 + 全局 18 → 这里给 4（14+4=18）。 */
.sdb-page > .page-head { margin-bottom: 8px; }

/* 页级页签（快捷标签 / 发现流）桌面换行，窄屏由全局 .tabs 的横滚兜底 */
.sdb-page .sdb-quick-tabs,
.sdb-page .sdb-feedbar .tabs {
  width: auto;
  max-width: 100%;
  flex-wrap: wrap;
}

/* 「⚙ 语料」永远在最右（没有语料时也要能点开抽屉去新建） */
.sdb-page .sdb-quick-tabs .sdb-corpus-open {
  margin-left: auto;
  border-style: dashed;
  color: var(--fg-muted);
}

/* 搜索：与 .list-search / .settings-search 同款的「图标内嵌输入框」 */
.sdb-page .sdb-text {
  padding-left: 32px;
  padding-right: 30px;
}

.sdb-page .sdb-search-icon {
  position: absolute;
  left: 10px;
  top: 50%;
  margin-top: -7px;
  display: flex;
  color: var(--fg-muted);
  pointer-events: none;
}

.sdb-page .sdb-search-x {
  position: absolute;
  right: 8px;
  top: 50%;
  width: 22px;
  height: 22px;
  margin-top: -11px;
  display: inline-grid;
  place-items: center;
  padding: 0;
  border: 0;
  border-radius: 50%;
  color: var(--fg-muted);
  background: var(--surface-3);
  font-size: 10px;
  line-height: 1;
}

.sdb-page .sdb-search-x:hover {
  color: var(--bad);
  background: var(--bad-soft);
}

/* 生效条件（已选标签）：面板收起时也能看见。chip 本体用 filters.css 的 .sdb-chip，
   这里只保证这一行与网格左对齐（不再自带内边距）。 */
.sdb-page .sdb-activebar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

/* 发现流 */
.sdb-page .sdb-feedbar {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.sdb-page .sdb-feedbar-label { font-size: 12px; font-weight: 570; }

.sdb-page .sdb-feedbar-note { font-size: 12px; }

/* 筛选面板里由本页提供的内容块：slot 内容带页面的 scope id，Toolbar 的 <style scoped> 够不到，
   所以这套字段骨架必须在页面里也来一份（Toolbar 自己那几块仍用它的 scoped 规则）。 */
.sdb-page .sdb-field {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.sdb-page .sdb-field-wide { grid-column: 1 / -1; }

.sdb-page .sdb-field-label {
  color: var(--fg);
  font-size: 12px;
  font-weight: 570;
}

.sdb-page .sdb-field-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

/* 结果区 */
.sdb-page .sdb-results {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}

.sdb-page .sdb-note-warn {
  margin-left: 8px;
  color: var(--warn);
}

.sdb-page .sdb-retry { margin-left: auto; }

.sdb-page .sdb-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 9px;
  padding: 48px 16px;
  color: var(--fg-muted);
  font-size: 13px;
}

.sdb-page .sdb-spin {
  width: 12px;
  height: 12px;
  flex: none;
  border-radius: 50%;
  border: 2px solid var(--border-strong);
  border-top-color: var(--primary);
  animation: sdb-spin .8s linear infinite;
}

@keyframes sdb-spin { to { transform: rotate(360deg); } }

.sdb-page .sdb-more {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 52px;
  padding: 8px 0 4px;
}

/* 翻页条：与「加载更多」同一位置；窄屏自动换成两行 */
.sdb-page .sdb-pager {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-wrap: wrap;
  gap: 6px;
  width: 100%;
}

/* 页码按钮：与 Go 反代一致（1 … cur-1 cur cur+1 … last）+ 跳页 + 每页 */
.sdb-page .sdb-pager-num,
.sdb-page .sdb-pager-step {
  min-width: 34px;
  min-height: 34px;
  padding: 4px 8px;
  justify-content: center;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.sdb-page .sdb-pager-step { font-size: 15px; line-height: 1; }
.sdb-page .sdb-pager-num.on {
  color: var(--primary-fg);
  border-color: var(--primary);
  background: var(--primary);
  font-weight: 600;
}
.sdb-page .sdb-pager-num.on:hover:not(:disabled) { background: var(--primary-hover); border-color: var(--primary-hover); }
.sdb-page .sdb-pager-gap { padding: 0 2px; color: var(--fg-faint); font-size: 12px; }
.sdb-page .sdb-pager-jump {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--fg-muted);
  font-size: 12px;
  white-space: nowrap;
}
.sdb-page .sdb-pager-jump input {
  width: 64px;
  min-height: 32px;
  padding: 3px 6px;
  text-align: center;
  font-variant-numeric: tabular-nums;
}
.sdb-page .sdb-pager-perpage {
  width: auto;
  min-height: 32px;
  padding: 3px 8px;
  font-size: 12px;
}

.sdb-page .sdb-pager-info {
  color: var(--fg-muted);
  font-size: 12px;
  white-space: nowrap;
}

.sdb-page .sdb-more-text {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--fg-faint);
  font-size: 12px;
}

@media (max-width: 1023px) {
  .sdb-page .sdb-field { grid-column: 1 / -1; }
}

@media (max-width: 640px) {
  .sdb-page { gap: 14px; }
  .sdb-page > .page-head { margin-bottom: 4px; }
  .sdb-page .sdb-search-x { width: 30px; height: 30px; margin-top: -15px; font-size: 12px; }

  /* 窄屏：发现流与「排序」同款（说明在上、分段在下），两处排布逻辑才一致 */
  .sdb-page .sdb-feedbar {
    align-items: flex-start;
    flex-direction: column;
    gap: 8px;
  }

  .sdb-page .sdb-feedbar-note { flex: 1 1 100%; }

  /* 分区头只有一颗图标按钮时别拉满整行（全局 .workspace-toolbar 会把 actions 里的按钮撑开） */
  .sdb-page .sdb-results .workspace-toolbar .actions { width: auto; flex: none; }
  .sdb-page .sdb-results .workspace-toolbar .actions .btn { flex: none; }

  /* 翻页条：页码 44px 触控、整条可横向滚动（页数多时不要挤成两行） */
  .sdb-page .sdb-pager {
    flex-wrap: nowrap;
    justify-content: flex-start;
    overflow-x: auto;
    padding-bottom: 4px;
    scrollbar-width: thin;
    scrollbar-color: var(--border-strong) transparent;
  }
  .sdb-page .sdb-pager-num,
  .sdb-page .sdb-pager-step { min-width: 44px; min-height: 44px; flex: none; }
  .sdb-page .sdb-pager-jump { flex: none; }
  .sdb-page .sdb-pager-jump input { min-height: 44px; font-size: 16px; }
  .sdb-page .sdb-pager-perpage { min-height: 44px; font-size: 16px; flex: none; }
  .sdb-page .sdb-pager-info { flex: none; }
}

/* ---- 浏览体验增强（docs/90 §35） ---- */

/* 最近搜索下拉（搜索框聚焦时） */
.sdb-page .sdb-history {
  position: absolute;
  left: 0;
  right: 0;
  top: calc(100% + 4px);
  z-index: 30;
  display: flex;
  flex-direction: column;
  padding: 4px;
  max-height: 280px;
  overflow-y: auto;
  border: 1px solid var(--border-strong);
  border-radius: 10px;
  background: var(--surface);
  box-shadow: var(--shadow-float);
}

.sdb-page .sdb-history-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--fg);
  font-size: 12px;
  text-align: left;
}

.sdb-page .sdb-history-item:hover { background: var(--surface-2); }

.sdb-page .sdb-history-term {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sdb-page .sdb-history-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 2px;
  padding: 4px 8px 2px;
  border-top: 1px solid var(--border);
}

.sdb-page .sdb-history-clear {
  padding: 2px 6px;
  border: 0;
  background: transparent;
  color: var(--fg-muted);
  font-size: 11px;
}

.sdb-page .sdb-history-clear:hover { color: var(--bad); }

/* 悬停预览（固定定位，不参与布局） */
.sdb-page .sdb-hover {
  position: fixed;
  z-index: 45;
  width: 340px;
  overflow: hidden;
  border: 1px solid var(--border-strong);
  border-radius: 12px;
  background: var(--surface);
  box-shadow: var(--shadow-float);
  pointer-events: none;
}

.sdb-page .sdb-hover-media {
  aspect-ratio: 16 / 9;
  background: var(--surface-3);
}

.sdb-page .sdb-hover-media img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.sdb-page .sdb-hover-body {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px 11px;
}

.sdb-page .sdb-hover-title {
  display: -webkit-box;
  overflow: hidden;
  color: var(--fg);
  font-size: 13px;
  line-height: 1.35;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.sdb-page .sdb-hover-meta { color: var(--fg-muted); font-size: 11px; }

.sdb-page .sdb-hover-perfs {
  overflow: hidden;
  color: var(--fg);
  font-size: 11.5px;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.sdb-page .sdb-hover-local {
  align-self: flex-start;
  padding: 1px 7px;
  border-radius: 6px;
  background: var(--ok-soft);
  color: var(--ok);
  font-size: 10.5px;
}

@media (hover: none), (max-width: 767px) {
  .sdb-page .sdb-hover { display: none; }
}

/* 大图浮层 */
.sdb-page .sdb-lb {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: rgba(6, 8, 12, .78);
}

.sdb-page .sdb-lb-inner {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-width: min(1100px, 96vw);
  max-height: 94vh;
}

.sdb-page .sdb-lb-img {
  display: block;
  max-width: 100%;
  max-height: calc(94vh - 66px);
  margin: 0 auto;
  border-radius: 12px;
  background: #0b0d12;
  box-shadow: 0 12px 40px rgba(0, 0, 0, .5);
  object-fit: contain;
}

.sdb-page .sdb-lb-close {
  position: absolute;
  top: -8px;
  right: -8px;
  z-index: 2;
  width: 34px;
  height: 34px;
  border: 1px solid var(--border-strong);
  border-radius: 8px;
  background: var(--surface);
  color: var(--fg);
}

.sdb-page .sdb-lb-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--surface);
}

.sdb-page .sdb-lb-title {
  flex: 1 1 200px;
  min-width: 0;
  overflow: hidden;
  color: var(--fg);
  font-size: 13px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sdb-page .sdb-lb-actions { display: flex; gap: 8px; flex-wrap: wrap; }

/* 快捷键说明 */
.sdb-page .sdb-keysheet {
  position: fixed;
  inset: 0;
  z-index: 65;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background: rgba(6, 8, 12, .55);
}

.sdb-page .sdb-keysheet-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  width: min(420px, 94vw);
  max-height: 90vh;
  overflow-y: auto;
  padding: 16px;
}

.sdb-page .sdb-keysheet-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.sdb-page .sdb-keysheet-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: 12px;
}

.sdb-page .sdb-keysheet-list li {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  color: var(--fg);
}

.sdb-page .sdb-keysheet-list li > span:last-child {
  color: var(--fg-muted);
  text-align: right;
}

.sdb-page .sdb-keysheet-list kbd {
  display: inline-block;
  min-width: 20px;
  padding: 1px 6px;
  border: 1px solid var(--border-strong);
  border-bottom-width: 2px;
  border-radius: 5px;
  background: var(--surface-2);
  color: var(--fg);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  text-align: center;
}

.sdb-page .sdb-keysheet-note { line-height: 1.55; }

.sdb-page .sdb-keys-btn { min-width: 34px; justify-content: center; font-weight: 600; }
</style>
