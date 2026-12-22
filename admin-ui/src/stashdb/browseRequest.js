// 浏览页请求体组装的纯逻辑（零依赖，可 node 直接 import 单测）：
// 快捷标签（语料页签）组合判定 + POST /window 请求体（docs/90 §6.1，字段名与后端 1:1）。
// 输入是状态快照（不 import vue），useStashdbView.js 负责把 reactive 状态拍成快照。
import {
  BATCH, BREAST_VALUES, DEFAULT_PER_PAGE, DEFAULT_PREFETCH, LOCAL_FILTER_VALUES,
  MAX_WINDOW, NO_AGE_VALUES, PER_PAGE_MAX, SORT_METHODS,
  clampInt, normalizeRules, normalizeTagModifier, oneOf,
} from './browseModel.js'
import { uniqueIds } from './browseQuery.js'

/**
 * 当前选中的快捷标签页签（语料页签）；没选 / 语料列表还没加载回来时给 null。
 * 语料本身 = 「该标签的全部场景」，所以它的 tagId 不能重复当成额外标签下发。
 */
export function findQuickTag(quickKey, quickTags) {
  const key = String(quickKey || '').trim()
  if (!key) return null
  return (quickTags || []).find((tag) => tag && tag.key === key) || null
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
 * 输入 input = { quickKey, quickTags, scope, tagModifier }。
 * 上游 `queryScenes.tags` 只有一段 MultiIDCriterionInput，无法表达
 * 「(A OR B) AND 其它条件」；本地语料（localOk）能处理时不受此限制。
 */
export function quickComboIssue(input, options = {}) {
  const src = input || {}
  const scope = src.scope || {}
  const quickTag = findQuickTag(src.quickKey, src.quickTags)
  const quickKey = String(src.quickKey || '').trim()
  const groupKey = String(scope.tagGroup || '').trim()
  const text = String(scope.text || '').trim()
  const performers = uniqueIds(scope.performers)
  const studios = uniqueIds(scope.studios)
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
  const scopeTags = uniqueIds(scope.tags)
  const extra = scopeTags.filter((id) => !ids.includes(id))
  if (!extra.length) return ''          // 上游用组条件本身就能表达
  if (quickTagMatch(quickTag) === 'AND' && normalizeTagModifier(src.tagModifier) !== 'EXCLUDE') {
    return ''                           // (A AND B) AND 额外标签 → 一段 INCLUDES_ALL 可表达
  }
  const label = quickTag.label || quickTag.name || quickTag.key
  return `标签组「${label}」（${quickTagMatch(quickTag) === 'AND' ? '全部' : '任一'}匹配）叠加额外标签与关键词/演员/工作室时上游无法组合查询：去掉额外标签，或切回「全部」页签再查`
}

/**
 * 生成 POST /window 的请求体。
 * 输入 input = { view, page, perPage, prefetch, scope, tagModifier, quickKey, quickTags, forceRefresh }。
 * 注意：换排序/筛选只影响 view，翻页只影响 page —— 窗口段（from/count/all）保持稳定。
 *
 * 快捷标签页签（`localKey`）走本地语料，而语料只回答得了「标签 ∩ / − 额外标签」这一种问题
 * （索引里只有标签 id，没有关键词/演员/工作室/收藏）。所以这里要按 Go `QuickTags.expressible`
 * 的口径先判一次能不能用本地面板，不能就回落上游窗口——回落时**把语料标签并进 scope.tags**，
 * 否则「示例标签A ∩ 某关键词」这种条件会退化成「只有某关键词」。
 */
export function buildWindowBody(input, options = {}) {
  const src = input || {}
  const view = src.view || {}
  const scope = src.scope || {}
  const prefetch = src.prefetch || {}
  const page = clampInt(src.page, 1, 100000, 1)
  const perPage = clampInt(src.perPage, 1, PER_PAGE_MAX, DEFAULT_PER_PAGE)
  // 窗口永远从 0 起：page 是窗口内切片，翻页不换窗口（换窗口会把已抓的数据白扔）。
  // 无限滚动时调用方给固定 count（同一个缓存 key 一直切片），否则每翻一页都换 key、重爬一遍。
  const explicit = Number(options.count)
  const baseCount = clampInt(prefetch.count, BATCH, MAX_WINDOW, DEFAULT_PREFETCH)
  const count = Number.isFinite(explicit) && explicit > 0
    ? clampInt(explicit, BATCH, MAX_WINDOW, baseCount)
    : Math.min(MAX_WINDOW, Math.max(baseCount, page * perPage))
  const all = options.all === undefined ? prefetch.enabled !== false : !!options.all

  const scopeTags = uniqueIds(scope.tags)
  const performers = uniqueIds(scope.performers)
  const studios = uniqueIds(scope.studios)
  const text = String(scope.text || '').trim()
  const tagModifier = normalizeTagModifier(src.tagModifier)

  // 快捷标签（单标签或标签组）：
  //  · 单标签语料 = 「带这个标签的全部场景」→ 该标签不再重复当额外标签；
  //  · 标签组语料 → 组员标签照常算额外标签交集（OR 组里并非每场都带齐）。
  const quickTag = findQuickTag(src.quickKey, src.quickTags)
  const quickTagIdList = quickTagIds(quickTag)
  const quickTagMatchValue = quickTagMatch(quickTag)
  const singleQuickId = quickTagIdList.length === 1 ? quickTagIdList[0] : ''
  const quickKey = String(src.quickKey || '').trim()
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
      bodyTags = uniqueIds(quickTagIdList.concat(extraTags))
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
    tagGroup: String(scope.tagGroup || '').trim(),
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
      breast: oneOf(view.breast, BREAST_VALUES, 'none'),
      hideYoungFemaleAge: clampInt(view.hideYoungFemaleAge, 0, 120, 0),
      femaleAgeMin: clampInt(view.femaleAgeMin, 0, 120, 0),
      femaleAgeMax: clampInt(view.femaleAgeMax, 0, 120, 0),
      noAgeFemale: oneOf(view.noAgeFemale, NO_AGE_VALUES, 'none'),
      releaseFrom: clampInt(view.releaseFrom, 0, 99991231, 0),
      releaseTo: clampInt(view.releaseTo, 0, 99991231, 0),
      localFilter: oneOf(view.localFilter, LOCAL_FILTER_VALUES, 'none'),
    },
    from: 0,
    count,
    all,
    // 上游排序：空串 = 后端回落 UPDATED_AT（加了条件时的老行为）
    sort: String(options.sort || ''),
    refresh: options.refresh === undefined ? !!src.forceRefresh : !!options.refresh,
    page,
    perPage,
    localKey: localOk ? quickKey : '',
    extraTags: localOk ? extraTags : [],
    tagModifier: localOk ? relation : '',
  }
}
