// 浏览页纯函数：状态 → 地址栏 query、id 列表拆分/去重、在库解析映射。
// 从 stashdb/useStashdbView.js 抽出（零依赖，可 node 直接 import 单测）。
// 状态本身仍是 useStashdbView 的 reactive 单例；这里只处理纯数据。

const DEFAULT_PER_PAGE = 40

export function uniqueIds(list) {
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

export function splitIds(raw) {
  return String(raw || '')
    .split(',')
    .map((id) => id.trim())
    .filter(Boolean)
}

/** 当前状态 → URL 查询对象（只放非默认值，地址栏才干净）。 */
export function buildBrowseQuery(state) {
  const s = state || {}
  const scope = s.scope || {}
  const view = s.view || {}
  const query = {}
  const text = String(scope.text || '').trim()
  if (text) query.q = text
  if (scope.tagGroup) query.group = scope.tagGroup
  const tags = uniqueIds(scope.tags)
  if (tags.length) query.tags = tags.join(',')
  if (s.tagModifier !== 'ALL') query.tagmod = s.tagModifier
  const performers = uniqueIds(scope.performers)
  if (performers.length) query.performers = performers.join(',')
  const studios = uniqueIds(scope.studios)
  if (studios.length) query.studios = studios.join(',')
  // 页码只在翻页模式有意义：滚动模式的 page 是「下一段从哪抓」，写进地址栏会被
  // 下一次加载当成「恢复到第 N 页」，分享出去的链接也指到一段奇怪的位置。
  if (s.pageMode === 'pager' && s.page > 1) query.page = String(s.page)
  if (s.perPage !== DEFAULT_PER_PAGE) query.perPage = String(s.perPage)
  if (view.method !== 'default') query.sort = view.method
  if (view.direction !== 'desc') query.dir = view.direction
  // 筛选条件也进地址栏（docs/90 §35）：分享/刷新能完整复原，而不只是本机 localStorage
  if (view.breast && view.breast !== 'none') query.breast = view.breast
  if (view.femaleAgeMin) query.ageMin = String(view.femaleAgeMin)
  if (view.femaleAgeMax) query.ageMax = String(view.femaleAgeMax)
  if (view.hideYoungFemaleAge) query.hideYoung = String(view.hideYoungFemaleAge)
  if (view.noAgeFemale && view.noAgeFemale !== 'none') query.noAge = view.noAgeFemale
  if (view.releaseFrom) query.relFrom = String(view.releaseFrom)
  if (view.releaseTo) query.relTo = String(view.releaseTo)
  if (view.localFilter && view.localFilter !== 'none') query.local = view.localFilter
  if (view.genderRules && view.genderRules.length) query.gender = JSON.stringify(view.genderRules)
  if (s.quickKey) query.quick = s.quickKey
  if (s.feedSort && s.feedSort !== 'TRENDING') query.feed = s.feedSort
  return query
}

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
  return uniqueIds(scenes)
}
