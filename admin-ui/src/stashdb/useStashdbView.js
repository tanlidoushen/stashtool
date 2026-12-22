// ================ StashDB 浏览：视图状态 / 请求体 / 深链（docs/90 §8.4） ================
// 纯数据 + 逻辑：不 import 任何 .vue、不碰 DOM（localStorage 一律先判存在），
// 因此 node 可以直接 import 本文件做单元自检（见 docstring 末尾的契约说明）。
//
// 窗口语义（docs/90 §6.1，很容易搞混，这里定死）：
//   from/count 是「一次抓多少条」的窗口，page/perPage 只是窗口内的切片。
//   默认 from=0、count=prefetch.count(1000)、all=true：结果集 ≤5 万时整集抓回本地切页。
//   所以「换排序 / 换筛选」只改 view，「翻页」只改 page —— 请求体的窗口段不动。
//   关掉「全量窗口」只是 all=false（不再按 total 自适应放大），窗口起点仍是 0。
import { reactive } from 'vue'
import { deletePreset, findPreset, presetsOf, savePreset } from './presetStore'

// ---------------------------------------------------------------- 持久化键
// 沿用旧代理（stashdb-proxy/web/sorter.js）的 sewf_* 键名：换实现不换键，
// 老用户之前调好的排序/筛选/每页条数刷新后还在。
export const STORAGE_KEYS = Object.freeze({
  sortMethod: 'sewf_sort_method',
  sortDirection: 'sewf_sort_direction',
  genderRules: 'sewf_gender_rules',    // 演员条件（JSON 数组；空数组 = 不限制）
  compositions: 'sewf_compositions',   // 上一版的「场景构成」白名单：只用于一次性迁移成条件
  hideNoFemale: 'sewf_hide_no_female', // 旧键：只用于一次性迁移到 compositions
  hideNoMale: 'sewf_hide_no_male',
  breast: 'sewf_breast_filter',
  femaleAgeMin: 'sewf_female_age_min',
  femaleAgeMax: 'sewf_max_female_age',
  hideYoungFemaleAge: 'sewf_hide_young_female_age',
  noAgeFemale: 'sewf_no_age_female',
  releaseFrom: 'sewf_release_from',
  releaseTo: 'sewf_release_to',
  localFilter: 'sewf_local_filter',
  perPage: 'sewf_per_page',
  prefetchEnabled: 'sewf_prefetch_enabled',
  prefetchCount: 'sewf_prefetch_count',
  tagFilter: 'sewf_tag_filter',
  // 标签关系（ALL / OR / EXCLUDE）。必须落盘：它一直在内存里生闷气，
  // 不落盘就是「换个入口进来悄悄变成 全部」——用户看到条件还在、结果却像没筛。
  tagModifier: 'sewf_tag_modifier',
  tagGroup: 'sewf_tag_group',          // 筛选的「标签组」条件（语料组 key）
  quickTags: 'sewf_quick_tags',
  feedSort: 'sewf_feed_sort',
  pageMode: 'sewf_page_mode',
  density: 'sewf_card_density',        // 卡片密度：compact | standard | large
  hideSeen: 'sewf_hide_seen',          // 隐藏已看（点开过的场景）
  seenIds: 'sewf_seen_ids',            // 已看场景 id（最近在前，最多 3000 条）
  searchHistory: 'sewf_search_history', // 最近搜索关键词（最多 12 条）
  // 筛选预设统一在 filterPresets.js（键 sewf_filter_presets；旧 sewf_saved_filters 自动迁移）
})

// 卡片密度：紧凑（手机两列）/ 标准 / 大图
export const CARD_DENSITIES = Object.freeze(['compact', 'standard', 'large'])
export const CARD_DENSITY_LABELS = Object.freeze({ compact: '紧凑', standard: '标准', large: '大图' })
const SEEN_MAX = 3000
const SEARCH_HISTORY_MAX = 12

// ---------------------------------------------------------------- 取值域
// 演员条件：字段 + 比较符 + 数值，多条 AND（形状照 Stash 的场景筛选条件）。
// 字段/比较符的取值必须与后端 window.py 的 GENDER_RULE_KEYS / GENDER_RULE_OPS 对齐。
export const MAX_GENDER_RULES = 6

export const GENDER_RULE_FIELDS = Object.freeze([
  { value: 'female_all', label: '女演员', hint: '性别为女或跨性别女的人数' },
  { value: 'male_all', label: '男演员', hint: '性别为男或跨性别男的人数' },
  { value: 'female', label: '仅女性', hint: '只数性别正好是 FEMALE 的（不含跨性别女）' },
  { value: 'male', label: '仅男性', hint: '只数性别正好是 MALE 的（不含跨性别男）' },
  { value: 'trans_female', label: '跨性别女', hint: '只数 TRANSGENDER_FEMALE' },
  { value: 'trans_male', label: '跨性别男', hint: '只数 TRANSGENDER_MALE' },
  { value: 'other_gender', label: '其它性别', hint: '非二元 / 间性 / 上游标了性别但不是上面这些' },
  { value: 'unknown', label: '未知（无记录）', hint: '上游压根没录性别的人数' },
  { value: 'any', label: '演员总数', hint: '演员条目总数（含没录性别的）' },
])

export const GENDER_RULE_OPS = Object.freeze([
  { value: 'gte', label: '至少' },
  { value: 'eq', label: '正好' },
  { value: 'lte', label: '至多' },
])

// 预设：常见诉求一键铺好条件（仍然是普通条件，铺完可以继续改）
export const GENDER_PRESETS = Object.freeze([
  {
    key: 'no_gay', label: '排除男同',
    hint: '女演员（含跨性别女）至少 1 位',
    rules: [{ gender: 'female_all', op: 'gte', value: 1 }],
  },
  {
    key: 'straight', label: '只看男女都有',
    hint: '女演员≥1 且 男演员≥1',
    rules: [{ gender: 'female_all', op: 'gte', value: 1 }, { gender: 'male_all', op: 'gte', value: 1 }],
  },
  {
    key: 'no_lesbian', label: '排除女同',
    hint: '男演员（含跨性别男）至少 1 位',
    rules: [{ gender: 'male_all', op: 'gte', value: 1 }],
  },
])
export const SORT_METHODS = Object.freeze(['default', 'age', 'submissions', 'date', 'popularity'])
export const SORT_LABELS = Object.freeze({
  default: '默认', age: '女演员年龄', submissions: '提交数', date: '发行日期', popularity: '人气',
})
export const TAG_MODIFIERS = Object.freeze(['ALL', 'OR', 'EXCLUDE'])
// 旧深链/旧前端把「任一」写成 ANY；统一成 OR（后端也兼容这个别名，见 queries.TAG_MODIFIER_ALIASES）。
const TAG_MODIFIER_ALIASES = Object.freeze({ ANY: 'OR' })

export function normalizeTagModifier(value) {
  const upper = String(value || '').toUpperCase()
  const fixed = TAG_MODIFIER_ALIASES[upper] || upper
  return TAG_MODIFIERS.includes(fixed) ? fixed : 'ALL'
}
// 列表加载方式：scroll = 瀑布流（滚到底续页，MP 的 VInfiniteScroll 同义）、pager = 翻页。
export const PAGE_MODES = Object.freeze(['scroll', 'pager'])
export const PAGE_MODE_LABELS = Object.freeze({ scroll: '无限滚动', pager: '翻页' })

// 「发现流」上游排序：与 stashdb.org 首页两条轨一致（线上 schema 实测可用）。
// TRENDING = 热门场景；CREATED_AT = 最新添加。空条件时才用，加条件后仍走 UPDATED_AT（老行为）。
export const FEED_SORTS = Object.freeze(['TRENDING', 'CREATED_AT'])
export const FEED_LABELS = Object.freeze({ TRENDING: '热门', CREATED_AT: '最新添加' })
export const PER_PAGE_CHOICES = Object.freeze([20, 40, 60, 120, 250, 500, 1000])
export const PER_PAGE_MAX = 1000
export const MAX_WINDOW = 50000
const BATCH = 250            // 与后端 window.py 的 BATCH 对齐：from 必须落在 250 的整数倍
const DEFAULT_PER_PAGE = 40
const DEFAULT_PREFETCH = 1000

// ---------------------------------------------------------------- 小工具

function storage() {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null
  } catch {
    return null   // 隐私模式 / node 环境
  }
}

function readRaw(key) {
  const store = storage()
  try { return store ? store.getItem(key) : null } catch { return null }
}

function writeRaw(key, value) {
  const store = storage()
  try { if (store) store.setItem(key, String(value)) } catch { /* 配额满/隐私模式：忽略 */ }
}

function removeRaw(key) {
  const store = storage()
  try { if (store) store.removeItem(key) } catch { /* 同上 */ }
}

function clampInt(value, min, max, fallback) {
  const num = Number.parseInt(value, 10)
  if (!Number.isFinite(num)) return fallback
  if (num < min) return min
  if (num > max) return max
  return num
}

function oneOf(value, allowed, fallback) {
  return allowed.includes(value) ? value : fallback
}

function asBool(value, fallback = false) {
  if (value === true || value === 1) return true
  if (value === false || value === 0) return false
  const text = String(value ?? '').trim().toLowerCase()
  if (['1', 'true', 'yes', 'on'].includes(text)) return true
  if (['0', 'false', 'no', 'off', ''].includes(text)) return false
  return fallback
}

function uniqIds(list) {
  const out = []
  const seen = new Set()
  for (const item of list || []) {
    const id = String((item && item.id) || item || '').trim()
    if (!id || seen.has(id)) continue
    seen.add(id)
    out.push(id)
  }
  return out
}

// ---------------------------------------------------------------- 日期区间
// 旧规则：起始端不足补段首、结束端补段末 —— "2019" → 2019-01-01 / 2019-12-31，
// "2019-06" → 2019-06-01 / 2019-06-30。非法输入只标红，不改 view（后端不背这个锅）。

/** 输入串 → {ok, value}；value 是 YYYYMMDD 整数（0 = 不限）。 */
export function parseDateInput(raw, edge = 'start') {
  const text = String(raw ?? '').trim()
  if (!text) return { ok: true, value: 0 }
  const match = /^(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?$/.exec(text)
  if (!match) return { ok: false, value: 0 }
  const year = Number(match[1])
  if (year < 1000 || year > 2999) return { ok: false, value: 0 }
  const month = match[2] ? Number(match[2]) : (edge === 'start' ? 1 : 12)
  if (month < 1 || month > 12) return { ok: false, value: 0 }
  const lastDay = new Date(Date.UTC(year, month, 0)).getUTCDate()
  const day = match[3] ? Number(match[3]) : (edge === 'start' ? 1 : lastDay)
  if (day < 1 || day > lastDay) return { ok: false, value: 0 }
  return { ok: true, value: year * 10000 + month * 100 + day }
}

/** YYYYMMDD 整数 → 输入框显示串；0 显示空。 */
export function formatDateValue(value) {
  const num = Number(value) || 0
  if (num <= 0) return ''
  const year = Math.floor(num / 10000)
  const month = Math.floor((num % 10000) / 100)
  const day = num % 100
  const pad = (n) => String(n).padStart(2, '0')
  return `${year}-${pad(month)}-${pad(day)}`
}

// ---------------------------------------------------------------- 状态

function emptyScope() {
  return { text: '', tags: [], performers: [], studios: [], tagGroup: '' }
}

function emptyView() {
  return {
    method: 'default',
    direction: 'desc',
    genderRules: [],
    breast: 'none',
    hideYoungFemaleAge: 0,
    femaleAgeMin: 0,
    femaleAgeMax: 0,
    noAgeFemale: 'none',
    releaseFrom: 0,
    releaseTo: 0,
    localFilter: 'none',
  }
}

export const state = reactive({
  // 作用域（结构化 scope）：tags/performers/studios 都是 [{id,name}]，进请求体时只取 id
  scope: emptyScope(),
  tagModifier: 'ALL',

  // 视图：字段名与后端 normalize_view 完全一致
  view: emptyView(),

  // 日期区间输入框的原始文本（非法输入只标红，不写进 view）
  release: { fromInput: '', toInput: '' },
  releaseErrors: { from: false, to: false },

  // 分页 / 窗口
  page: 1,
  perPage: DEFAULT_PER_PAGE,
  prefetch: { enabled: true, count: DEFAULT_PREFETCH },
  // 列表加载方式：scroll（滚到底续页）/ pager（上一页/下一页）；本地偏好，按设备记
  pageMode: 'scroll',

  // 设备级浏览偏好（不进请求、不写地址栏）
  density: 'standard',      // 卡片密度（docs/90 §35）
  hideSeen: false,          // 隐藏已看场景
  seenIds: [],              // 已看场景 id（最近在前）
  searchHistory: [],        // 最近搜索关键词

  // 快捷标签（后端 /quick-tags 未配置时为空；选中后作为 localKey 下发）
  quickKey: '',
  quickTags: [],
  tagGroups: [],            // 筛选面板可选的标签组（全部配置组，含未启用；来自 /quick-tags）

  // 发现流：没有任何条件时首页展示哪一段（热门 / 最新添加）
  feedSort: 'TRENDING',

  // 筛选面板开合：页面的空态按钮与工具栏共享（不是持久化偏好）
  panelOpen: false,

  // 连接态（由页面写，连接卡读取）
  config: null,
  auth: null,
  authVersion: 0,        // 连接卡登录/保存后自增，页面据此重读 config/auth

  // 结果
  result: null,
  resolveMap: {},
  loading: false,
  error: null,           // {code, detail}；code 见 §6.2 错误表 + 'network'
  notice: '',
  refreshToken: 0,       // 工具栏「刷新/清缓存」自增，页面据此带 refresh 重查
  forceRefresh: false,
})

/** 清空筛选/排序等视图字段（不动作用域与连接态）。 */
export function resetView() {
  Object.assign(state.view, emptyView())
  state.release.fromInput = ''
  state.release.toInput = ''
  state.releaseErrors.from = false
  state.releaseErrors.to = false
  state.page = 1
  persist()
  loadDraft()
}

// ---------------------------------------------------------------- 持久化

const GENDER_VALUES = GENDER_RULE_FIELDS.map((item) => item.value)
const OP_VALUES = GENDER_RULE_OPS.map((item) => item.value)

/** 一条条件归一：字段/比较符白名单，数值 0~50。 */
function normalizeRule(rule) {
  if (!rule || typeof rule !== 'object') return null
  const gender = oneOf(String(rule.gender || ''), GENDER_VALUES, '')
  const op = oneOf(String(rule.op || ''), OP_VALUES, 'gte')
  if (!gender) return null
  return { gender, op, value: clampInt(rule.value, 0, 50, 1) }
}

function normalizeRules(list) {
  const out = []
  for (const item of Array.isArray(list) ? list : []) {
    const rule = normalizeRule(item)
    if (rule && out.length < MAX_GENDER_RULES) out.push(rule)
  }
  return out
}

/**
 * 读演员条件：新键优先；没写过时按上一版的存储换算一次，再按旧布尔开关换算
 * （换完删掉旧键，否则用户清空条件后重进会被再次迁移回去）。
 */
function readGenderRules() {
  const raw = readRaw(STORAGE_KEYS.genderRules)
  if (raw !== null) {
    let parsed = []
    try { parsed = JSON.parse(raw) } catch { parsed = [] }
    return normalizeRules(parsed)
  }

  // 上一版：场景构成白名单（选了哪几类）。排除掉哪类 → 加对应「至少 1 位」条件。
  const legacyComps = readRaw(STORAGE_KEYS.compositions)
  if (legacyComps !== null) {
    let picked = []
    try { picked = JSON.parse(legacyComps) } catch { picked = [] }
    const all = ['both', 'female_only', 'male_only', 'other']
    const keep = Array.isArray(picked) && picked.length ? picked.map(String) : all
    const migrated = []
    if (keep.includes('both') && !keep.includes('female_only')) migrated.push({ gender: 'female_all', op: 'gte', value: 1 })
    if (keep.includes('both') && !keep.includes('male_only')) migrated.push({ gender: 'male_all', op: 'gte', value: 1 })
    if (!keep.includes('both')) {
      if (!keep.includes('female_only')) migrated.push({ gender: 'female_all', op: 'lte', value: 0 })
      if (!keep.includes('male_only')) migrated.push({ gender: 'male_all', op: 'lte', value: 0 })
    }
    removeRaw(STORAGE_KEYS.compositions)
    return normalizeRules(migrated)
  }

  // 更早：两个布尔开关
  const hideFemale = asBool(readRaw(STORAGE_KEYS.hideNoFemale), false)
  const hideMale = asBool(readRaw(STORAGE_KEYS.hideNoMale), false)
  const migrated = []
  if (hideFemale) migrated.push({ gender: 'female_all', op: 'gte', value: 1 })
  if (hideMale) migrated.push({ gender: 'male_all', op: 'gte', value: 1 })
  removeRaw(STORAGE_KEYS.hideNoFemale)
  removeRaw(STORAGE_KEYS.hideNoMale)
  return normalizeRules(migrated)
}

// ---------------------------------------------------------------- 设备级浏览偏好（docs/90 §35）

let seenSet = new Set()

function parseStringList(raw, max) {
  if (!raw) return []
  try {
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    const out = []
    const seen = new Set()
    for (const item of parsed) {
      const text = String(item ?? '').trim()
      if (!text || seen.has(text)) continue
      seen.add(text)
      out.push(text)
      if (out.length >= max) break
    }
    return out
  } catch {
    return []
  }
}

function cloneViewFields(view) {
  const v = view || {}
  return {
    method: oneOf(v.method, SORT_METHODS, 'default'),
    direction: v.direction === 'asc' ? 'asc' : 'desc',
    genderRules: normalizeRules(v.genderRules),
    breast: oneOf(v.breast, ['none', 'natural', 'fake'], 'none'),
    hideYoungFemaleAge: clampInt(v.hideYoungFemaleAge, 0, 120, 0),
    femaleAgeMin: clampInt(v.femaleAgeMin, 0, 120, 0),
    femaleAgeMax: clampInt(v.femaleAgeMax, 0, 120, 0),
    noAgeFemale: oneOf(v.noAgeFemale, ['none', 'hide', 'only'], 'none'),
    releaseFrom: clampInt(v.releaseFrom, 0, 99991231, 0),
    releaseTo: clampInt(v.releaseTo, 0, 99991231, 0),
    localFilter: oneOf(v.localFilter, ['none', 'hide', 'only'], 'none'),
  }
}

function cloneScopeFields(scope) {
  const s = scope || {}
  const tags = (Array.isArray(s.tags) ? s.tags : [])
    .filter((t) => t && (t.id || t.name))
    .map((t) => ({ id: String(t.id || ''), name: String(t.name || '') }))
  const performers = (Array.isArray(s.performers) ? s.performers : [])
    .map((p) => ({ id: String((p && p.id) || p || ''), name: String((p && p.name) || '') }))
    .filter((p) => p.id)
  const studios = (Array.isArray(s.studios) ? s.studios : [])
    .map((p) => ({ id: String((p && p.id) || p || ''), name: String((p && p.name) || '') }))
    .filter((p) => p.id)
  return {
    text: String(s.text || '').trim(),
    tags,
    performers,
    studios,
    tagGroup: String(s.tagGroup || '').trim(),
  }
}

/** 浏览页整套条件（预设存取 / 当前生效比对用）：字段归一、键顺序固定，方便直接比对。 */
function normalizeCombo(data) {
  const d = data || {}
  const feed = String(d.feedSort || '').toUpperCase()
  return {
    scope: cloneScopeFields(d.scope),
    tagModifier: normalizeTagModifier(d.tagModifier),
    view: cloneViewFields(d.view),
    quickKey: String(d.quickKey || ''),
    feedSort: FEED_SORTS.includes(feed) ? feed : 'TRENDING',
  }
}

/** 当前已生效条件完全等于某个浏览预设时返回它的名字（用来给预设 chip 打高亮）。 */
export function activeFilterComboName() {
  const current = JSON.stringify(normalizeCombo({
    scope: state.scope,
    tagModifier: state.tagModifier,
    view: state.view,
    quickKey: state.quickKey,
    feedSort: state.feedSort,
  }))
  const hit = presetsOf('browse').find((item) => JSON.stringify(normalizeCombo(item.data)) === current)
  return hit ? hit.name : ''
}

/** 卡片密度（紧凑 / 标准 / 大图）：设备偏好，立即生效。 */
export function setDensity(value) {
  state.density = oneOf(String(value || ''), CARD_DENSITIES, 'standard')
  persist()
}

/** 隐藏已看：切到 true 时由页面把命中卡片 display:none，不改请求。 */
export function setHideSeen(value) {
  state.hideSeen = value === undefined ? !state.hideSeen : !!value
  persist()
}

export function hasSeen(id) {
  return seenSet.has(String(id || ''))
}

/** 记「已看」：最近在前、去重、最多 SEEN_MAX 条。 */
export function markSeen(ids) {
  const list = (Array.isArray(ids) ? ids : [ids]).map((id) => String(id || '').trim()).filter(Boolean)
  if (!list.length) return false
  let changed = false
  const next = state.seenIds.slice()
  for (const id of list) {
    if (seenSet.has(id)) continue
    seenSet.add(id)
    next.unshift(id)
    changed = true
  }
  if (!changed) return false
  if (next.length > SEEN_MAX) {
    for (const id of next.splice(SEEN_MAX)) seenSet.delete(id)
  }
  state.seenIds = next
  writeRaw(STORAGE_KEYS.seenIds, JSON.stringify(next))
  return true
}

export function clearSeen() {
  state.seenIds = []
  seenSet = new Set()
  removeRaw(STORAGE_KEYS.seenIds)
}

export function pushSearchHistory(term) {
  const text = String(term ?? '').trim()
  if (!text) return
  const next = [text].concat(state.searchHistory.filter((one) => one !== text))
    .slice(0, SEARCH_HISTORY_MAX)
  state.searchHistory = next
  writeRaw(STORAGE_KEYS.searchHistory, JSON.stringify(next))
}

export function clearSearchHistory() {
  state.searchHistory = []
  removeRaw(STORAGE_KEYS.searchHistory)
}

/** 保存当前「已应用」条件为浏览预设（不含草稿里的未应用改动）。同名覆盖。 */
export function saveFilterCombo(rawName) {
  const combo = normalizeCombo({
    scope: state.scope,
    tagModifier: state.tagModifier,
    view: state.view,
    quickKey: state.quickKey,
    feedSort: state.feedSort,
  })
  return savePreset('browse', rawName, combo)
}

/** 套用浏览预设：写进已应用状态（页面 watch 会重取 + 写地址栏），草稿同步回已应用值。 */
export function applyFilterCombo(rawName) {
  const name = String(rawName ?? '').trim()
  const preset = findPreset('browse', name)
  if (!preset) return false
  const combo = normalizeCombo(preset.data)
  const scope = combo.scope
  state.scope.text = scope.text
  state.scope.tags = scope.tags
  state.scope.performers = scope.performers
  state.scope.studios = scope.studios
  state.scope.tagGroup = String(scope.tagGroup || '').trim()
  if (state.scope.tagGroup) state.scope.tags = []
  state.tagModifier = combo.tagModifier
  Object.assign(state.view, emptyView(), combo.view)
  state.release.fromInput = formatDateValue(state.view.releaseFrom)
  state.release.toInput = formatDateValue(state.view.releaseTo)
  state.releaseErrors.from = false
  state.releaseErrors.to = false
  state.quickKey = combo.quickKey
  state.feedSort = combo.feedSort
  state.page = 1
  loadDraft()
  persist()
  return true
}

export function deleteFilterCombo(rawName) {
  return deletePreset('browse', rawName)
}

export function loadPersisted() {
  const method = oneOf(readRaw(STORAGE_KEYS.sortMethod), SORT_METHODS, 'default')
  const direction = oneOf(readRaw(STORAGE_KEYS.sortDirection), ['desc', 'asc'], 'desc')
  const breast = oneOf(readRaw(STORAGE_KEYS.breast), ['none', 'natural', 'fake'], 'none')
  const noAge = oneOf(readRaw(STORAGE_KEYS.noAgeFemale), ['none', 'hide', 'only'], 'none')
  const local = oneOf(readRaw(STORAGE_KEYS.localFilter), ['none', 'hide', 'only'], 'none')

  state.view.method = method
  state.view.direction = direction
  state.view.breast = breast
  state.view.noAgeFemale = noAge
  state.view.localFilter = local
  state.view.genderRules = readGenderRules()
  state.view.femaleAgeMin = clampInt(readRaw(STORAGE_KEYS.femaleAgeMin), 0, 120, 0)
  state.view.femaleAgeMax = clampInt(readRaw(STORAGE_KEYS.femaleAgeMax), 0, 120, 0)
  state.view.hideYoungFemaleAge = clampInt(readRaw(STORAGE_KEYS.hideYoungFemaleAge), 0, 120, 0)

  // 日期：存的是 YYYYMMDD 整数（旧代理存的就是数值），读回来同步输入框
  const from = clampInt(readRaw(STORAGE_KEYS.releaseFrom), 0, 99991231, 0)
  const to = clampInt(readRaw(STORAGE_KEYS.releaseTo), 0, 99991231, 0)
  state.view.releaseFrom = from
  state.view.releaseTo = to
  state.release.fromInput = formatDateValue(from)
  state.release.toInput = formatDateValue(to)

  state.perPage = clampInt(readRaw(STORAGE_KEYS.perPage), 1, PER_PAGE_MAX, DEFAULT_PER_PAGE)
  state.prefetch.enabled = asBool(readRaw(STORAGE_KEYS.prefetchEnabled), true)
  state.prefetch.count = clampInt(readRaw(STORAGE_KEYS.prefetchCount), BATCH, MAX_WINDOW, DEFAULT_PREFETCH)
  state.quickKey = String(readRaw(STORAGE_KEYS.quickTags) || '')
  state.scope.tagGroup = String(readRaw(STORAGE_KEYS.tagGroup) || '').trim()
  state.tagModifier = normalizeTagModifier(readRaw(STORAGE_KEYS.tagModifier))
  const feed = String(readRaw(STORAGE_KEYS.feedSort) || '').toUpperCase()
  state.feedSort = FEED_SORTS.includes(feed) ? feed : 'TRENDING'
  state.pageMode = oneOf(readRaw(STORAGE_KEYS.pageMode), PAGE_MODES, 'scroll')
  state.density = oneOf(readRaw(STORAGE_KEYS.density), CARD_DENSITIES, 'standard')
  state.hideSeen = asBool(readRaw(STORAGE_KEYS.hideSeen), false)
  state.seenIds = parseStringList(readRaw(STORAGE_KEYS.seenIds), SEEN_MAX)
  seenSet = new Set(state.seenIds)
  state.searchHistory = parseStringList(readRaw(STORAGE_KEYS.searchHistory), SEARCH_HISTORY_MAX)

  // 标签条件：新格式是 [{id,name}] 的 JSON；老格式是逗号分隔的名字，按「只有名字」恢复
  const rawTags = readRaw(STORAGE_KEYS.tagFilter)
  state.scope.tags = []
  if (rawTags) {
    try {
      const parsed = JSON.parse(rawTags)
      if (Array.isArray(parsed)) {
        state.scope.tags = parsed
          .filter((t) => t && (t.id || t.name))
          .map((t) => ({ id: String(t.id || ''), name: String(t.name || '') }))
      }
    } catch {
      state.scope.tags = String(rawTags)
        .split(',')
        .map((name) => name.trim())
        .filter(Boolean)
        .map((name) => ({ id: '', name }))
    }
  }
  // 标签组与单个标签互斥：组条件存在时丢弃残留的单个标签
  if (state.scope.tagGroup) state.scope.tags = []
  return state
}

export function persist() {
  writeRaw(STORAGE_KEYS.sortMethod, state.view.method)
  writeRaw(STORAGE_KEYS.sortDirection, state.view.direction)
  writeRaw(STORAGE_KEYS.genderRules, JSON.stringify(state.view.genderRules || []))
  writeRaw(STORAGE_KEYS.breast, state.view.breast)
  writeRaw(STORAGE_KEYS.femaleAgeMin, state.view.femaleAgeMin)
  writeRaw(STORAGE_KEYS.femaleAgeMax, state.view.femaleAgeMax)
  writeRaw(STORAGE_KEYS.hideYoungFemaleAge, state.view.hideYoungFemaleAge)
  writeRaw(STORAGE_KEYS.noAgeFemale, state.view.noAgeFemale)
  writeRaw(STORAGE_KEYS.releaseFrom, state.view.releaseFrom)
  writeRaw(STORAGE_KEYS.releaseTo, state.view.releaseTo)
  writeRaw(STORAGE_KEYS.localFilter, state.view.localFilter)
  writeRaw(STORAGE_KEYS.perPage, state.perPage)
  writeRaw(STORAGE_KEYS.prefetchEnabled, state.prefetch.enabled ? '1' : '0')
  writeRaw(STORAGE_KEYS.prefetchCount, state.prefetch.count)
  writeRaw(STORAGE_KEYS.tagFilter, JSON.stringify(state.scope.tags))
  writeRaw(STORAGE_KEYS.tagModifier, state.tagModifier)
  writeRaw(STORAGE_KEYS.tagGroup, state.scope.tagGroup || '')
  writeRaw(STORAGE_KEYS.quickTags, state.quickKey)
  writeRaw(STORAGE_KEYS.feedSort, state.feedSort)
  writeRaw(STORAGE_KEYS.pageMode, state.pageMode)
  writeRaw(STORAGE_KEYS.density, state.density)
  writeRaw(STORAGE_KEYS.hideSeen, state.hideSeen ? '1' : '0')
}

// ---------------------------------------------------------------- 作用域
/** 整体替换作用域（深链恢复 / 「清空条件」用）。 */
export function applyScope(scope = {}) {
  state.scope.text = String(scope.text ?? '')
  state.scope.tags = (scope.tags || []).map((t) => ({
    id: String((t && t.id) || ''), name: String((t && t.name) || ''),
  }))
  state.scope.performers = (scope.performers || []).map((p) => ({
    id: String((p && p.id) || p || ''), name: String((p && p.name) || ''),
  })).filter((p) => p.id)
  state.scope.studios = (scope.studios || []).map((s) => ({
    id: String((s && s.id) || s || ''), name: String((s && s.name) || ''),
  })).filter((s) => s.id)
  state.scope.tagGroup = String(scope.tagGroup || '').trim()
  if (state.scope.tagGroup) state.scope.tags = []
  state.tagModifier = normalizeTagModifier(scope.tagModifier || state.tagModifier)
  state.page = 1
  persist()
}

export function setText(text) {
  state.scope.text = String(text ?? '')
  state.page = 1
}

export function setFeedSort(value) {
  const next = String(value || '').toUpperCase()
  state.feedSort = FEED_SORTS.includes(next) ? next : 'TRENDING'
  state.page = 1
  persist()
}

export function setPanelOpen(open) {
  state.panelOpen = !!open
}

export function setTagModifier(modifier) {
  state.tagModifier = normalizeTagModifier(modifier)
  state.page = 1
  persist()
}

export function addTag(tag) {
  const id = String((tag && tag.id) || '')
  const name = String((tag && tag.name) || '')
  if (!id) return false
  if (state.scope.tags.some((t) => t.id === id)) return false
  state.scope.tags.push({ id, name })
  state.page = 1
  persist()
  return true
}

export function removeTag(id) {
  state.scope.tags = state.scope.tags.filter((t) => t.id !== String(id))
  state.page = 1
  persist()
}

export function addScopeId(kind, id, name = '') {
  const list = kind === 'performers' ? state.scope.performers : state.scope.studios
  const value = String(id || '').trim()
  if (!value) return false
  if (list.some((item) => item.id === value)) return false
  list.push({ id: value, name: String(name || '') })
  state.page = 1
  return true
}

export function removeScopeId(kind, id) {
  if (kind === 'performers') {
    state.scope.performers = state.scope.performers.filter((item) => item.id !== String(id))
  } else {
    state.scope.studios = state.scope.studios.filter((item) => item.id !== String(id))
  }
  state.page = 1
}

// ---------------------------------------------------------------- 视图 setters

export function setSort(method) {
  const next = oneOf(method, SORT_METHODS, 'default')
  state.view.method = next
  // 换排序时给这一项的自然方向（年龄最年轻在前、提交数最多在前），之后用户可以手动切
  if (next === 'age') state.view.direction = 'asc'
  else if (next === 'submissions') state.view.direction = 'desc'
  state.page = 1          // 换排序后回到第一页：窗口内容没变，页码却可能越界
  persist()
}

export function setDirection(direction) {
  state.view.direction = direction === 'asc' ? 'asc' : 'desc'
  state.page = 1
  persist()
}

/** 整组设演员条件（归一后写入；空数组 = 不限制）。 */
export function setGenderRules(list) {
  state.view.genderRules = normalizeRules(list)
  state.page = 1
  persist()
}

/** 追加一条（默认「女演员 至少 1 位」，也就是排除男同）。 */
export function addGenderRule(rule) {
  if (state.view.genderRules.length >= MAX_GENDER_RULES) return
  setGenderRules(state.view.genderRules.concat([normalizeRule(rule) || { gender: 'female_all', op: 'gte', value: 1 }]))
}

/** 改第 index 条（局部 patch，字段/比较符/数值都走这里）。 */
export function updateGenderRule(index, patch) {
  const list = state.view.genderRules.slice()
  if (index < 0 || index >= list.length) return
  list[index] = Object.assign({}, list[index], normalizeRule(Object.assign({}, list[index], patch)) || {})
  setGenderRules(list)
}

export function removeGenderRule(index) {
  const list = state.view.genderRules.slice()
  if (index < 0 || index >= list.length) return
  list.splice(index, 1)
  setGenderRules(list)
}

export function clearGenderRules() {
  setGenderRules([])
}

/** 套用预设（覆盖现有条件，之后还能继续改）。 */
export function applyGenderPreset(preset) {
  const rules = preset && Array.isArray(preset.rules) ? preset.rules : []
  setGenderRules(rules)
}

export function setBreast(kind) {
  state.view.breast = oneOf(kind, ['none', 'natural', 'fake'], 'none')
  state.page = 1
  persist()
}

export function setAgeRange(min, max) {
  state.view.femaleAgeMin = clampInt(min, 0, 120, 0)
  state.view.femaleAgeMax = clampInt(max, 0, 120, 0)
  // 起大于止时把止拉到起，避免「筛了个空集」还以为是没数据
  if (state.view.femaleAgeMax > 0 && state.view.femaleAgeMin > state.view.femaleAgeMax) {
    state.view.femaleAgeMax = state.view.femaleAgeMin
  }
  state.page = 1
  persist()
}

export function setHideYoungFemaleAge(age) {
  state.view.hideYoungFemaleAge = clampInt(age, 0, 120, 0)
  state.page = 1
  persist()
}

export function setNoAgeFemale(mode) {
  state.view.noAgeFemale = oneOf(mode, ['none', 'hide', 'only'], 'none')
  state.page = 1
  persist()
}

/**
 * 日期区间输入。`edge` = 'from' | 'to'；非法输入只把 releaseErrors 对应位置 true，
 * view 保持原值（旧代理同口径：宁可显示红框，也不要悄悄改成别的日期）。
 */
export function setReleaseInput(edge, raw) {
  const isFrom = edge !== 'to'
  const parsed = parseDateInput(raw, isFrom ? 'start' : 'end')
  if (isFrom) state.release.fromInput = String(raw ?? '')
  else state.release.toInput = String(raw ?? '')
  if (!parsed.ok) {
    if (isFrom) state.releaseErrors.from = true
    else state.releaseErrors.to = true
    return false
  }
  if (isFrom) state.releaseErrors.from = false
  else state.releaseErrors.to = false
  if (isFrom) state.view.releaseFrom = parsed.value
  else state.view.releaseTo = parsed.value
  state.page = 1
  persist()
  return true
}

/** 直接设区间（整数 YYYYMMDD 或输入串均可）。 */
export function setReleaseRange(from, to) {
  if (typeof from === 'string' || typeof to === 'string') {
    setReleaseInput('from', from)
    setReleaseInput('to', to)
    return
  }
  state.view.releaseFrom = clampInt(from, 0, 99991231, 0)
  state.view.releaseTo = clampInt(to, 0, 99991231, 0)
  state.release.fromInput = formatDateValue(state.view.releaseFrom)
  state.release.toInput = formatDateValue(state.view.releaseTo)
  state.releaseErrors.from = false
  state.releaseErrors.to = false
  state.page = 1
  persist()
}

export function setLocalFilter(mode) {
  state.view.localFilter = oneOf(mode, ['none', 'hide', 'only'], 'none')
  state.page = 1
  persist()
}

export function setPerPage(value) {
  state.perPage = clampInt(value, 1, PER_PAGE_MAX, DEFAULT_PER_PAGE)
  state.page = 1         // 每页变多以后旧页码可能越界，统一回第一页
  persist()
}

export function setPage(page) {
  const num = clampInt(page, 1, 100000, 1)
  if (num === state.page) return
  state.page = num
}

/** 切换列表加载方式（无限滚动 / 翻页）；换页后回第一页并从头上重取。 */
export function setPageMode(mode) {
  const next = oneOf(mode, PAGE_MODES, 'scroll')
  if (next === state.pageMode) return
  state.pageMode = next
  state.page = 1
  persist()
}

export function togglePrefetch(value) {
  // 只影响「窗口是否按 total 自适应放大」；窗口起点与切片方式不变，页码也不用重置
  state.prefetch.enabled = value === undefined ? !state.prefetch.enabled : !!value
  persist()
}

export function setPrefetchCount(count) {
  state.prefetch.count = clampInt(count, BATCH, MAX_WINDOW, DEFAULT_PREFETCH)
  persist()
}

export function setQuickKey(key) {
  state.quickKey = String(key || '')
  state.page = 1
  persist()
}

/** 页面把 /quick-tags 的结果灌进来（后端未实现时保持空数组）。 */
export function setQuickTags(list) {
  state.quickTags = Array.isArray(list) ? list : []
}

/** 筛选可用的标签组（全部配置组；未启用/一次的也算，条件本身不依赖语料就绪）。 */
export function setTagGroups(list) {
  state.tagGroups = Array.isArray(list) ? list : []
}

/** 当前筛选选中的标签组配置（找不到返回 null）。 */
export function activeFilterGroup() {
  const key = String((state.scope && state.scope.tagGroup) || '').trim()
  if (!key) return null
  return (state.tagGroups || []).find((g) => g && g.key === key) || null
}

/** 清空筛选的标签组条件。 */
export function clearTagGroup() {
  state.scope.tagGroup = ''
  state.page = 1
  loadDraft()
  persist()
}

/** 工具栏的「刷新窗口 / 清缓存」：自增令牌，页面 watch 后带 refresh 重查。 */
export function requestReload(refresh = false) {
  state.forceRefresh = !!refresh
  state.refreshToken += 1
}

// ---------------------------------------------------------------- 草稿（筛选面板）
// 筛选面板改的是一份草稿，点「应用筛选」才写进 state.view / state.scope。
// 原因（2026-12 反馈）：逐项即时生效时，点一下筛选就重抓一遍窗口（1000 条要十几秒），
// 想连着调几个条件就得等几轮；而且日期框一失焦就被改写/生效，用户「还没填完」就被提交了。

export const draft = reactive(emptyDraft())

function emptyDraft() {
  return {
    genderRules: [],
    breast: 'none',
    localFilter: 'none',
    femaleAgeMin: 0,
    femaleAgeMax: 0,
    hideYoungFemaleAge: 0,
    noAgeFemale: 'none',
    releaseFromText: '',
    releaseToText: '',
    tags: [],
    tagModifier: 'ALL',
    tagGroup: '',
    performers: [],
    studios: [],
  }
}

/** 已应用状态 → 草稿（进页面、撤销更改、清空条件后调用）。 */
export function loadDraft() {
  const view = state.view
  Object.assign(draft, emptyDraft(), {
    genderRules: (view.genderRules || []).map((rule) => ({ ...rule })),
    breast: view.breast,
    localFilter: view.localFilter,
    femaleAgeMin: view.femaleAgeMin,
    femaleAgeMax: view.femaleAgeMax,
    hideYoungFemaleAge: view.hideYoungFemaleAge,
    noAgeFemale: view.noAgeFemale,
    // 草稿里保留「按用户输入回显」的日期原文：应用后不把它改写成 2019-01-01，
    // 否则下次想改年份得先把整串日期删掉（「年份被固定住」的直接观感来源）
    releaseFromText: state.release.fromInput,
    releaseToText: state.release.toInput,
    tags: state.scope.tags.map((tag) => ({ ...tag })),
    tagModifier: state.tagModifier,
    tagGroup: String(state.scope.tagGroup || ''),
    performers: state.scope.performers.map((item) => ({ ...item })),
    studios: state.scope.studios.map((item) => ({ ...item })),
  })
}

/** 草稿里的日期两端 → {from, to}（parseDateInput 结果，value 是 YYYYMMDD 整数）。 */
export function parseDraftRange() {
  const from = parseDateInput(draft.releaseFromText, 'start')
  const to = parseDateInput(draft.releaseToText, 'end')
  return { from, to, ok: from.ok && to.ok }
}

/** 草稿里阻止应用的问题（非法日期 / 起止颠倒）；空串 = 可以应用。 */
export function draftProblem() {
  const { from, to, ok } = parseDraftRange()
  if (!ok) return '日期按 YYYY[-MM[-DD]] 填（可只填年份）；非法输入不生效'
  if (from.value > 0 && to.value > 0 && from.value > to.value) {
    return '起始日期晚于结束日期，换个区间再应用'
  }
  return ''
}

/** 草稿与已应用状态的差异（用于「待应用 N 项」与按钮态）。 */
export function draftChanges() {
  const list = []
  const view = state.view
  const rulesNow = JSON.stringify(normalizeRules(view.genderRules))
  const rulesDraft = JSON.stringify(normalizeRules(draft.genderRules))
  if (rulesNow !== rulesDraft) list.push('演员条件')
  if (draft.breast !== view.breast) list.push('胸型')
  if (draft.localFilter !== view.localFilter) list.push('本地库')
  if (clampInt(draft.femaleAgeMin, 0, 120, 0) !== view.femaleAgeMin
    || clampInt(draft.femaleAgeMax, 0, 120, 0) !== view.femaleAgeMax) list.push('年龄区间')
  if (clampInt(draft.hideYoungFemaleAge, 0, 120, 0) !== view.hideYoungFemaleAge) list.push('隐藏年龄')
  if (draft.noAgeFemale !== view.noAgeFemale) list.push('无年龄数据')
  const { from, to } = parseDraftRange()
  if (from.value !== view.releaseFrom || to.value !== view.releaseTo) list.push('发行日期')
  if (draft.tags.map((tag) => tag.id).join(',') !== state.scope.tags.map((tag) => tag.id).join(',')) list.push('标签')
  if (draft.tagModifier !== state.tagModifier) list.push('标签关系')
  if (String(draft.tagGroup || '') !== String(state.scope.tagGroup || '')) list.push('标签组')
  if (draft.performers.map((item) => item.id).join(',') !== state.scope.performers.map((item) => item.id).join(',')) list.push('演员')
  if (draft.studios.map((item) => item.id).join(',') !== state.scope.studios.map((item) => item.id).join(',')) list.push('工作室')
  return list
}

export function draftDirty() {
  return draftChanges().length > 0
}

/**
 * 草稿 → 已应用状态。返回 `{ok, message}`；有非法输入时整份草稿都不应用
 * （不能「应用一半」，否则用户看到的条件跟输入框对不上）。
 */
export function applyDraft() {
  const message = draftProblem()
  if (message) return { ok: false, message }

  const { from, to } = parseDraftRange()
  const min = clampInt(draft.femaleAgeMin, 0, 120, 0)
  let max = clampInt(draft.femaleAgeMax, 0, 120, 0)
  if (max > 0 && min > max) max = min     // 起大于止时把止拉到起（与 setAgeRange 同口径）

  state.view.genderRules = normalizeRules(draft.genderRules)
  state.view.breast = oneOf(draft.breast, ['none', 'natural', 'fake'], 'none')
  state.view.localFilter = oneOf(draft.localFilter, ['none', 'hide', 'only'], 'none')
  state.view.femaleAgeMin = min
  state.view.femaleAgeMax = max
  state.view.hideYoungFemaleAge = clampInt(draft.hideYoungFemaleAge, 0, 120, 0)
  state.view.noAgeFemale = oneOf(draft.noAgeFemale, ['none', 'hide', 'only'], 'none')
  state.view.releaseFrom = from.value
  state.view.releaseTo = to.value
  // 数字框回写夹紧后的值：输入 150 被夹到 120 时，面板里的显示也要跟着是 120
  draft.femaleAgeMin = min
  draft.femaleAgeMax = max
  draft.hideYoungFemaleAge = state.view.hideYoungFemaleAge

  const groupKey = String(draft.tagGroup || '').trim()
  state.scope.tagGroup = groupKey
  // 标签组与单个标签互斥：选了组就不带单个标签，关系也回到「全部」
  state.scope.tags = groupKey ? [] : draft.tags.map((tag) => ({ id: String(tag.id), name: String(tag.name || '') }))
  if (groupKey) {
    draft.tags = []
    draft.tagModifier = 'ALL'
  }
  state.scope.performers = draft.performers.map((item) => ({ id: String(item.id), name: String(item.name || '') }))
  state.scope.studios = draft.studios.map((item) => ({ id: String(item.id), name: String(item.name || '') }))
  state.tagModifier = normalizeTagModifier(draft.tagModifier)
  // 日期条件与「人气」互斥：窗口要按 DATE 从区间尾往回抓，上游 POPULARITY 排序会打乱区间覆盖
  if ((from.value > 0 || to.value > 0) && state.view.method === 'popularity') {
    state.view.method = 'date'
  }

  state.release.fromInput = String(draft.releaseFromText ?? '')
  state.release.toInput = String(draft.releaseToText ?? '')
  state.releaseErrors.from = false
  state.releaseErrors.to = false
  state.page = 1
  persist()
  return { ok: true }
}

/** 撤销更改：草稿回到已应用状态。 */
export function discardDraft() {
  loadDraft()
}

// -- 草稿内的控件操作（都不写 state，只有 applyDraft 才生效）

export function draftSetGenderRules(list) {
  draft.genderRules = normalizeRules(list)
}

export function draftAddGenderRule() {
  if (draft.genderRules.length >= MAX_GENDER_RULES) return
  draftSetGenderRules(draft.genderRules.concat([{ gender: 'female_all', op: 'gte', value: 1 }]))
}

export function draftUpdateGenderRule(index, patch) {
  const list = draft.genderRules.slice()
  if (index < 0 || index >= list.length) return
  list[index] = Object.assign({}, list[index], normalizeRule(Object.assign({}, list[index], patch)) || {})
  draftSetGenderRules(list)
}

export function draftRemoveGenderRule(index) {
  const list = draft.genderRules.slice()
  if (index < 0 || index >= list.length) return
  list.splice(index, 1)
  draftSetGenderRules(list)
}

export function draftClearGenderRules() {
  draftSetGenderRules([])
}

export function draftApplyGenderPreset(preset) {
  draftSetGenderRules(preset && Array.isArray(preset.rules) ? preset.rules : [])
}

export function draftAddTag(tag) {
  const id = String((tag && tag.id) || '')
  if (!id) return false
  if (draft.tags.some((item) => item.id === id)) return false
  draft.tagGroup = ''            // 选单个标签 → 自动换下标签组条件（互斥）
  draft.tags.push({ id, name: String((tag && tag.name) || '') })
  return true
}

/** 草稿里点标签组：单选，点已选中的再点取消；选组会清空单个标签（互斥）。 */
export function draftToggleTagGroup(key) {
  const value = String(key || '').trim()
  if (!value) return
  if (String(draft.tagGroup || '') === value) {
    draft.tagGroup = ''
    return
  }
  draft.tagGroup = value
  draft.tags = []
  draft.tagModifier = 'ALL'
}

export function draftRemoveTag(id) {
  draft.tags = draft.tags.filter((tag) => tag.id !== String(id))
}

export function bumpAuth() {
  state.authVersion += 1
}

// ---------------------------------------------------------------- 请求体
/**
 * 当前选中的快捷标签页签（语料页签）；没选 / 语料列表还没加载回来时给 null。
 * 语料本身 = 「该标签的全部场景」，所以它的 tagId 不能重复当成额外标签下发。
 */
export function activeQuickTag() {
  const key = String(state.quickKey || '').trim()
  if (!key) return null
  const list = state.quickTags || []
  return list.find((tag) => tag && tag.key === key) || null
}

/** 快捷标签组的 tag id 数组（兼容旧单标签字段 `tagId`）。 */
export function quickTagIds(tag) {
  if (!tag) return []
  if (Array.isArray(tag.tagIds) && tag.tagIds.length) return tag.tagIds.map((id) => String(id || '')).filter(Boolean)
  return tag.tagId ? [String(tag.tagId)] : []
}

/** 标签组匹配方式：OR（任一出现）/ AND（全部出现）。 */
export function quickTagMatch(tag) {
  return String((tag && tag.tagMatch) || 'OR').toUpperCase() === 'AND' ? 'AND' : 'OR'
}

/**
 * 标签组语料 + 额外条件在上游窗口无法表达的组合（返回提示文案，空串 = 可走）。
 * 上游 `queryScenes.tags` 只有一段 MultiIDCriterionInput，无法表达
 * 「(A OR B) AND 其它条件」；本地语料（localOk）能处理时不受此限制。
 */
export function quickComboIssue(options = {}) {
  const quickTag = activeQuickTag()
  const quickKey = String(state.quickKey || '').trim()
  const groupKey = String(state.scope.tagGroup || '').trim()
  const text = String(state.scope.text || '').trim()
  const performers = uniqIds(state.scope.performers)
  const studios = uniqIds(state.scope.studios)
  const localOk = !options.upstream && !!quickKey && !text && !performers.length && !studios.length
  if (!quickKey || !quickTag) return ''   // 没有语料页签：标签组展开成 tags+modifier 走上游可表达
  // 语料页签 + 另一个筛选标签组：本地语料能同时算，但回落上游时两段标签条件组合不了
  if (groupKey && groupKey !== quickKey && !localOk) {
    const qLabel = quickTag.label || quickTag.name || quickTag.key
    return `语料页签「${qLabel}」与筛选标签组叠加关键词/演员/工作室（或语料未就绪回落上游）时无法组合查询：去掉其中一项或切回「全部」页签`
  }
  const ids = quickTagIds(quickTag)
  if (ids.length <= 1) return ''        // 单标签语料沿用旧逻辑（上游可带自身标签 + 其它条件）
  if (localOk) return ''
  const scopeTags = uniqIds(state.scope.tags)
  const extra = scopeTags.filter((id) => !ids.includes(id))
  if (!extra.length) return ''          // 上游用组条件本身就能表达
  if (quickTagMatch(quickTag) === 'AND' && normalizeTagModifier(state.tagModifier) !== 'EXCLUDE') {
    return ''                           // (A AND B) AND 额外标签 → 一段 INCLUDES_ALL 可表达
  }
  const label = quickTag.label || quickTag.name || quickTag.key
  return `标签组「${label}」（${quickTagMatch(quickTag) === 'AND' ? '全部' : '任一'}匹配）叠加额外标签与关键词/演员/工作室时上游无法组合查询：去掉额外标签，或切回「全部」页签再查`
}

/**
 * 生成 POST /window 的请求体（docs/90 §6.1，字段名与后端 1:1）。
 * 注意：换排序/筛选只影响 view，翻页只影响 page —— 窗口段（from/count/all）保持稳定。
 *
 * 快捷标签页签（`localKey`）走本地语料，而语料只回答得了「标签 ∩ / − 额外标签」这一种问题
 * （索引里只有标签 id，没有关键词/演员/工作室/收藏）。所以这里要按 Go `QuickTags.expressible`
 * 的口径先判一次能不能用本地面板，不能就回落上游窗口——回落时**把语料标签并进 scope.tags**，
 * 否则「示例标签A ∩ 某关键词」这种条件会退化成「只有某关键词」。
 */
export function buildWindowBody(options = {}) {
  const view = state.view
  const page = clampInt(state.page, 1, 100000, 1)
  const perPage = clampInt(state.perPage, 1, PER_PAGE_MAX, DEFAULT_PER_PAGE)
  // 窗口永远从 0 起：page 是窗口内切片，翻页不换窗口（换窗口会把已抓的数据白扔）。
  // 无限滚动时调用方给固定 count（同一个缓存 key 一直切片），否则每翻一页都换 key、重爬一遍。
  const explicit = Number(options.count)
  const baseCount = clampInt(state.prefetch.count, BATCH, MAX_WINDOW, DEFAULT_PREFETCH)
  const count = Number.isFinite(explicit) && explicit > 0
    ? clampInt(explicit, BATCH, MAX_WINDOW, baseCount)
    : Math.min(MAX_WINDOW, Math.max(baseCount, page * perPage))
  const all = options.all === undefined ? state.prefetch.enabled !== false : !!options.all

  const scopeTags = uniqIds(state.scope.tags)
  const performers = uniqIds(state.scope.performers)
  const studios = uniqIds(state.scope.studios)
  const text = String(state.scope.text || '').trim()
  const tagModifier = normalizeTagModifier(state.tagModifier)

  // 快捷标签（单标签或标签组）：
  //  · 单标签语料 = 「带这个标签的全部场景」→ 该标签不再重复当额外标签；
  //  · 标签组语料 → 组员标签照常算额外标签交集（OR 组里并非每场都带齐）。
  const quickTag = activeQuickTag()
  const quickTagIdList = quickTagIds(quickTag)
  const quickTagMatchValue = quickTagMatch(quickTag)
  const singleQuickId = quickTagIdList.length === 1 ? quickTagIdList[0] : ''
  const quickKey = String(state.quickKey || '').trim()
  const extraTags = scopeTags.filter((id) => !singleQuickId || id !== singleQuickId)

  // 标签关系归一（这张表决定了「条件看着在、结果却像没筛」的那几个坑）：
  //  · 没有标签：OR / EXCLUDE 等于什么都没加 —— 实测出现过 tags=[] + OR 把 16 万条整个倒出来；
  //  · 只有一个标签：「任一」与「全部」等价，跟着归一；
  //  · 选了语料页签：语料是硬条件（全集），并集 = 整个站，本地语料面板也只支持 ∩ / − → 归一；
  //    排除（EXCLUDE）仍然有意义，保留。
  const relation = tagModifier === 'EXCLUDE'
    ? (scopeTags.length ? 'EXCLUDE' : 'ALL')
    : (tagModifier === 'OR' && !quickKey && scopeTags.length >= 2 ? 'OR' : 'ALL')

  // 关键词/演员/工作室/收藏不在语料索引里 → 回落上游窗口；
  // `options.upstream` = 调用方明确要求走上游（语料索引还在加载时的降级重查）
  const localOk = !options.upstream && !!quickKey && !text && !performers.length && !studios.length
  // 回落上游时把语料条件（单标签，或标签组按 OR/AND 匹配）并进 scope.tags，
  // 否则页签那层「只在示例标签A里」就丢了。
  let bodyTags = scopeTags
  let bodyModifier = relation
  if (!localOk && quickKey && quickTagIdList.length) {
    if (!extraTags.length) {
      // 没有额外标签：上游直接按标签组条件查（AND → ALL，OR → OR）
      bodyTags = quickTagIdList.slice()
      bodyModifier = quickTagMatchValue === 'AND' ? 'ALL' : 'OR'
    } else if (quickTagMatchValue === 'AND' && relation !== 'EXCLUDE') {
      // (A AND B) AND 额外标签 → 一段 INCLUDES_ALL 全并起来等价
      bodyTags = uniqIds(quickTagIdList.concat(extraTags))
      bodyModifier = 'ALL'
    } else if (quickTagIdList.length === 1 && !scopeTags.includes(quickTagIdList[0])) {
      bodyTags = [quickTagIdList[0]].concat(scopeTags)
      bodyModifier = relation
    } else if (quickTagIdList.length === 1) {
      bodyTags = scopeTags
      bodyModifier = relation
    } else {
      // 标签组 + 额外标签的不可表达组合：前端会用 quickComboIssue() 拦住并提示；
      // 这里只给一个保守的组条件兜底，避免发出「丢了组条件」的查询。
      bodyTags = quickTagIdList.slice()
      bodyModifier = quickTagMatchValue === 'AND' ? 'ALL' : 'OR'
    }
  }

  return {
    // 筛选的标签组条件（语料组 key）：后端展开成 tagIds + OR/AND 条件（本地/上游同口径）
    tagGroup: String(state.scope.tagGroup || '').trim(),
    scope: {
      text,
      tags: bodyTags,
      tag_modifier: bodyTags.length ? bodyModifier : 'ALL',
      performers,
      studios,
      favorites: null,
    },
    view: {
      method: oneOf(view.method, SORT_METHODS, 'default'),
      direction: view.direction === 'asc' ? 'asc' : 'desc',
      genderRules: normalizeRules(view.genderRules),
      breast: oneOf(view.breast, ['none', 'natural', 'fake'], 'none'),
      hideYoungFemaleAge: clampInt(view.hideYoungFemaleAge, 0, 120, 0),
      femaleAgeMin: clampInt(view.femaleAgeMin, 0, 120, 0),
      femaleAgeMax: clampInt(view.femaleAgeMax, 0, 120, 0),
      noAgeFemale: oneOf(view.noAgeFemale, ['none', 'hide', 'only'], 'none'),
      releaseFrom: clampInt(view.releaseFrom, 0, 99991231, 0),
      releaseTo: clampInt(view.releaseTo, 0, 99991231, 0),
      localFilter: oneOf(view.localFilter, ['none', 'hide', 'only'], 'none'),
    },
    from: 0,
    count,
    all,
    // 上游排序：空串 = 后端回落 UPDATED_AT（加了条件时的老行为）
    sort: String(options.sort || ''),
    refresh: options.refresh === undefined ? !!state.forceRefresh : !!options.refresh,
    page,
    perPage,
    localKey: localOk ? quickKey : '',
    extraTags: localOk ? extraTags : [],
    tagModifier: localOk ? relation : '',
  }
}

// ---------------------------------------------------------------- 在库
/** /resolve-scenes 结果 → { [stashdb 场景 id]: {url, localId} }（只留命中的）。 */
export function buildResolveMap(response) {
  const map = {}
  for (const item of (response && response.results) || []) {
    if (!item || !item.found || !item.id) continue
    map[item.id] = { url: item.url || '', localId: item.localId || '' }
  }
  return map
}

export function pageIds(scenes) {
  return uniqIds(scenes)
}

// ---------------------------------------------------------------- 深链
/** 当前状态 → URL 查询对象（只放非默认值，地址栏才干净）。 */
export function toQuery() {
  const query = {}
  const text = String(state.scope.text || '').trim()
  if (text) query.q = text
  if (state.scope.tagGroup) query.group = state.scope.tagGroup
  const tags = uniqIds(state.scope.tags)
  if (tags.length) query.tags = tags.join(',')
  if (state.tagModifier !== 'ALL') query.tagmod = state.tagModifier
  const performers = uniqIds(state.scope.performers)
  if (performers.length) query.performers = performers.join(',')
  const studios = uniqIds(state.scope.studios)
  if (studios.length) query.studios = studios.join(',')
  // 页码只在翻页模式有意义：滚动模式的 page 是「下一段从哪抓」，写进地址栏会被
  // 下一次加载当成「恢复到第 N 页」，分享出去的链接也指到一段奇怪的位置。
  if (state.pageMode === 'pager' && state.page > 1) query.page = String(state.page)
  if (state.perPage !== DEFAULT_PER_PAGE) query.perPage = String(state.perPage)
  if (state.view.method !== 'default') query.sort = state.view.method
  if (state.view.direction !== 'desc') query.dir = state.view.direction
  // 筛选条件也进地址栏（docs/90 §35）：分享/刷新能完整复原，而不只是本机 localStorage
  const view = state.view
  if (view.breast && view.breast !== 'none') query.breast = view.breast
  if (view.femaleAgeMin) query.ageMin = String(view.femaleAgeMin)
  if (view.femaleAgeMax) query.ageMax = String(view.femaleAgeMax)
  if (view.hideYoungFemaleAge) query.hideYoung = String(view.hideYoungFemaleAge)
  if (view.noAgeFemale && view.noAgeFemale !== 'none') query.noAge = view.noAgeFemale
  if (view.releaseFrom) query.relFrom = String(view.releaseFrom)
  if (view.releaseTo) query.relTo = String(view.releaseTo)
  if (view.localFilter && view.localFilter !== 'none') query.local = view.localFilter
  if (view.genderRules && view.genderRules.length) query.gender = JSON.stringify(view.genderRules)
  if (state.quickKey) query.quick = state.quickKey
  if (state.feedSort && state.feedSort !== 'TRENDING') query.feed = state.feedSort
  return query
}

export function toQueryString() {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(toQuery())) params.set(key, value)
  return params.toString()
}

function splitIds(raw) {
  return String(raw || '')
    .split(',')
    .map((id) => id.trim())
    .filter(Boolean)
}

/** URL 查询对象 → 状态（刷新/分享复原）。返回是否真的改了东西。 */
export function applyQuery(query) {
  const q = query || {}
  const before = toQueryString()
  if ('q' in q) state.scope.text = String(q.q || '')
  if ('tags' in q) {
    const ids = splitIds(q.tags)
    state.scope.tags = ids.map((id) => {
      const known = state.scope.tags.find((t) => t.id === id)
      return { id, name: known ? known.name : '' }
    })
  }
  if ('group' in q) {
    state.scope.tagGroup = String(q.group || '').trim()
    if (state.scope.tagGroup) state.scope.tags = []   // 标签组与单个标签互斥
  }
  if ('tagmod' in q) state.tagModifier = normalizeTagModifier(q.tagmod)
  if ('performers' in q) {
    state.scope.performers = splitIds(q.performers).map((id) => {
      const known = state.scope.performers.find((p) => p.id === id)
      return { id, name: known ? known.name : '' }
    })
  }
  if ('studios' in q) {
    state.scope.studios = splitIds(q.studios).map((id) => {
      const known = state.scope.studios.find((s) => s.id === id)
      return { id, name: known ? known.name : '' }
    })
  }
  if ('page' in q) state.page = clampInt(q.page, 1, 100000, 1)
  if ('perPage' in q) state.perPage = clampInt(q.perPage, 1, PER_PAGE_MAX, DEFAULT_PER_PAGE)
  if ('sort' in q) state.view.method = oneOf(q.sort, SORT_METHODS, 'default')
  if ('dir' in q) state.view.direction = q.dir === 'asc' ? 'asc' : 'desc'
  // 视图条件深链（docs/90 §35）
  if ('breast' in q) state.view.breast = oneOf(q.breast, ['none', 'natural', 'fake'], 'none')
  if ('ageMin' in q) state.view.femaleAgeMin = clampInt(q.ageMin, 0, 120, 0)
  if ('ageMax' in q) state.view.femaleAgeMax = clampInt(q.ageMax, 0, 120, 0)
  if ('hideYoung' in q) state.view.hideYoungFemaleAge = clampInt(q.hideYoung, 0, 120, 0)
  if ('noAge' in q) state.view.noAgeFemale = oneOf(q.noAge, ['none', 'hide', 'only'], 'none')
  if ('relFrom' in q) state.view.releaseFrom = clampInt(q.relFrom, 0, 99991231, 0)
  if ('relTo' in q) state.view.releaseTo = clampInt(q.relTo, 0, 99991231, 0)
  if ('relFrom' in q || 'relTo' in q) {
    state.release.fromInput = formatDateValue(state.view.releaseFrom)
    state.release.toInput = formatDateValue(state.view.releaseTo)
    state.releaseErrors.from = false
    state.releaseErrors.to = false
  }
  if ('local' in q) state.view.localFilter = oneOf(q.local, ['none', 'hide', 'only'], 'none')
  if ('gender' in q) {
    try {
      state.view.genderRules = normalizeRules(JSON.parse(String(q.gender || '[]')))
    } catch {
      state.view.genderRules = []
    }
  }
  if ('quick' in q) state.quickKey = String(q.quick || '')
  if ('feed' in q) {
    const feed = String(q.feed || '').toUpperCase()
    state.feedSort = FEED_SORTS.includes(feed) ? feed : 'TRENDING'
  }
  if ((state.view.releaseFrom > 0 || state.view.releaseTo > 0) && state.view.method === 'popularity') {
    state.view.method = 'date'     // 深链里日期 + 人气同时出现时按日期（与面板同口径）
  }
  loadDraft()
  return toQueryString() !== before
}
