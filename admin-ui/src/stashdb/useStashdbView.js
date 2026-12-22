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
import { buildBrowseQuery, buildResolveMap, pageIds, splitIds } from './browseQuery'
import { deletePreset, findPreset, presetsOf, savePreset } from './presetStore'
import { draftChanges as draftChangesOf, draftFromState, draftProblem as draftProblemOf, emptyDraft, parseDraftRange as parseDraftRangeOf, planDraftApply } from './browseDraft'
import { buildWindowBody as buildWindowBodyFrom, findQuickTag, quickComboIssue as quickComboIssueOf, quickTagIds, quickTagMatch } from './browseRequest'
import {
  STORAGE_KEYS, CARD_DENSITIES, CARD_DENSITY_LABELS, SEEN_MAX, SEARCH_HISTORY_MAX,
  MAX_GENDER_RULES, GENDER_RULE_FIELDS, GENDER_RULE_OPS, GENDER_PRESETS,
  SORT_METHODS, SORT_LABELS, TAG_MODIFIERS, normalizeTagModifier,
  PAGE_MODES, PAGE_MODE_LABELS, FEED_SORTS, FEED_LABELS,
  PER_PAGE_CHOICES, PER_PAGE_MAX, MAX_WINDOW, BATCH, DEFAULT_PER_PAGE, DEFAULT_PREFETCH,
  parseDateInput, formatDateValue,
  asBool, clampInt, oneOf, normalizeRule, normalizeRules, normalizeCombo,
} from './browseModel'
export { quickTagIds, quickTagMatch }
export {
  STORAGE_KEYS, CARD_DENSITIES, CARD_DENSITY_LABELS, MAX_GENDER_RULES,
  GENDER_RULE_FIELDS, GENDER_RULE_OPS, GENDER_PRESETS, SORT_METHODS, SORT_LABELS,
  TAG_MODIFIERS, normalizeTagModifier, PAGE_MODES, PAGE_MODE_LABELS,
  FEED_SORTS, FEED_LABELS, PER_PAGE_CHOICES, PER_PAGE_MAX, MAX_WINDOW,
  parseDateInput, formatDateValue,
} from './browseModel'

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

/** 已应用状态 → 草稿（进页面、撤销更改、清空条件后调用）。 */
export function loadDraft() {
  Object.assign(draft, draftFromState({
    view: state.view,
    scope: state.scope,
    tagModifier: state.tagModifier,
    release: state.release,
  }))
}

/** 草稿里的日期两端 → {from, to}（parseDateInput 结果，value 是 YYYYMMDD 整数）。 */
export function parseDraftRange() {
  return parseDraftRangeOf(draft)
}

/** 草稿里阻止应用的问题（非法日期 / 起止颠倒）；空串 = 可以应用。 */
export function draftProblem() {
  return draftProblemOf(draft)
}

/** 草稿与已应用状态的差异（用于「待应用 N 项」与按钮态）。 */
export function draftChanges() {
  return draftChangesOf(draft, {
    view: state.view,
    scope: state.scope,
    tagModifier: state.tagModifier,
  })
}

export function draftDirty() {
  return draftChanges().length > 0
}

/**
 * 草稿 → 已应用状态。返回 `{ok, message}`；有非法输入时整份草稿都不应用
 * （不能「应用一半」，否则用户看到的条件跟输入框对不上）。
 */
export function applyDraft() {
  const plan = planDraftApply(draft, { method: state.view.method })
  if (!plan.ok) return { ok: false, message: plan.message }

  Object.assign(state.view, plan.viewPatch)
  Object.assign(state.scope, plan.scopePatch)
  state.tagModifier = plan.tagModifier
  Object.assign(draft, plan.draftFix)
  state.release.fromInput = plan.release.fromInput
  state.release.toInput = plan.release.toInput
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
/** 状态快照（纯模块 browseRequest 的输入；不传 reactive 代理本身之外的东西）。 */
function requestSnapshot() {
  return {
    view: state.view,
    page: state.page,
    perPage: state.perPage,
    prefetch: state.prefetch,
    scope: state.scope,
    tagModifier: state.tagModifier,
    quickKey: state.quickKey,
    quickTags: state.quickTags,
    forceRefresh: state.forceRefresh,
  }
}

/** 当前选中的快捷标签页签（语料页签）；没选 / 语料列表还没加载回来时给 null。 */
export function activeQuickTag() {
  return findQuickTag(state.quickKey, state.quickTags)
}

/** 标签组语料 + 额外条件在上游窗口无法表达的组合（返回提示文案，空串 = 可走）。 */
export function quickComboIssue(options = {}) {
  return quickComboIssueOf(requestSnapshot(), options)
}

/** 生成 POST /window 的请求体（docs/90 §6.1，字段名与后端 1:1）。 */
export function buildWindowBody(options = {}) {
  return buildWindowBodyFrom(requestSnapshot(), options)
}

// ---------------------------------------------------------------- 在库
export { buildResolveMap, pageIds }

// ---------------------------------------------------------------- 深链
/** 当前状态 → URL 查询对象（只放非默认值，地址栏才干净）。 */
export function toQuery() {
  return buildBrowseQuery(state)
}

export function toQueryString() {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(toQuery())) params.set(key, value)
  return params.toString()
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
