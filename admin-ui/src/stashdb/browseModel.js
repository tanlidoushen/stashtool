// StashDB 浏览的纯数据模型：持久化键、取值域/标签文案、日期输入解析与归一。
// 零依赖（不 import vue、不碰 DOM/localStorage），可 node 直接 import 单测；
// useStashdbView.js 负责 reactive 状态与副作用，并把这里的公开名重导出保持旧导入路径。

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
export const SEEN_MAX = 3000
export const SEARCH_HISTORY_MAX = 12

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
export const BATCH = 250            // 与后端 window.py 的 BATCH 对齐：from 必须落在 250 的整数倍
export const DEFAULT_PER_PAGE = 40
export const DEFAULT_PREFETCH = 1000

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

// ---------------------------------------------------------------- 值归一（纯工具）
// 从 useStashdbView.js 抽出：clampInt/oneOf/asBool 与条件/作用域/预设的归一，
// 供状态壳、草稿（browseDraft.js）与请求体（browseRequest.js）共用。

export const BREAST_VALUES = Object.freeze(['none', 'natural', 'fake'])
export const LOCAL_FILTER_VALUES = Object.freeze(['none', 'hide', 'only'])
export const NO_AGE_VALUES = Object.freeze(['none', 'hide', 'only'])

export function clampInt(value, min, max, fallback) {
  const num = Number.parseInt(value, 10)
  if (!Number.isFinite(num)) return fallback
  if (num < min) return min
  if (num > max) return max
  return num
}

export function oneOf(value, allowed, fallback) {
  return allowed.includes(value) ? value : fallback
}

export function asBool(value, fallback = false) {
  if (value === true || value === 1) return true
  if (value === false || value === 0) return false
  const text = String(value ?? '').trim().toLowerCase()
  if (['1', 'true', 'yes', 'on'].includes(text)) return true
  if (['0', 'false', 'no', 'off', ''].includes(text)) return false
  return fallback
}

const GENDER_VALUES = GENDER_RULE_FIELDS.map((item) => item.value)
const OP_VALUES = GENDER_RULE_OPS.map((item) => item.value)

/** 一条条件归一：字段/比较符白名单，数值 0~50。 */
export function normalizeRule(rule) {
  if (!rule || typeof rule !== 'object') return null
  const gender = oneOf(String(rule.gender || ''), GENDER_VALUES, '')
  const op = oneOf(String(rule.op || ''), OP_VALUES, 'gte')
  if (!gender) return null
  return { gender, op, value: clampInt(rule.value, 0, 50, 1) }
}

export function normalizeRules(list) {
  const out = []
  for (const item of Array.isArray(list) ? list : []) {
    const rule = normalizeRule(item)
    if (rule && out.length < MAX_GENDER_RULES) out.push(rule)
  }
  return out
}

export function cloneViewFields(view) {
  const v = view || {}
  return {
    method: oneOf(v.method, SORT_METHODS, 'default'),
    direction: v.direction === 'asc' ? 'asc' : 'desc',
    genderRules: normalizeRules(v.genderRules),
    breast: oneOf(v.breast, BREAST_VALUES, 'none'),
    hideYoungFemaleAge: clampInt(v.hideYoungFemaleAge, 0, 120, 0),
    femaleAgeMin: clampInt(v.femaleAgeMin, 0, 120, 0),
    femaleAgeMax: clampInt(v.femaleAgeMax, 0, 120, 0),
    noAgeFemale: oneOf(v.noAgeFemale, NO_AGE_VALUES, 'none'),
    releaseFrom: clampInt(v.releaseFrom, 0, 99991231, 0),
    releaseTo: clampInt(v.releaseTo, 0, 99991231, 0),
    localFilter: oneOf(v.localFilter, LOCAL_FILTER_VALUES, 'none'),
  }
}

export function cloneScopeFields(scope) {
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
export function normalizeCombo(data) {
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
