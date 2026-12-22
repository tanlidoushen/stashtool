// 筛选条件契约（详情页/TPDB 筛选卡与预设共用；零依赖，可 node 直接单测）。
// 此前 StashdbPerformerFilter 里的 sanitizePresetData / activePreset 比对各自实现；
// 这里收口「清空非法值、页面字段裁剪、标签组与单标签互斥、日期区间归零、预设等价比对」。

export const TAG_MODIFIERS = Object.freeze(['ALL', 'OR', 'EXCLUDE'])
export const LOCAL_FILTERS = Object.freeze(['none', 'hide', 'only'])

export function asList(value) {
  return Array.isArray(value) ? value : []
}

export function normalizeTagModifier(value) {
  return value === 'OR' || value === 'EXCLUDE' ? value : 'ALL'
}

export function normalizeLocalFilter(value, enabled = true) {
  return enabled && (value === 'hide' || value === 'only') ? value : 'none'
}

/** 日期区间：非法数字归 0；from/to 都有且 from > to 时整段归零（不报错）。 */
export function normalizeDateRange(fromRaw, toRaw) {
  const from = Number(fromRaw) || 0
  const to = Number(toRaw) || 0
  if (from && to && from > to) return { from: 0, to: 0 }
  return { from, to }
}

/**
 * 规范化/裁剪筛选预设数据（保存与套用共用）。
 * options：{showStudios, showParent, showLocal, groupsEnabled}
 * - 页面没有的字段直接丢弃；
 * - 标签组与单个标签互斥：带 tagGroup 时丢弃零散 tags 并重置 tagModifier=ALL；
 * - 日期 from>to 归零；标签/工作室条目去掉空 id。
 */
export function sanitizeFilterData(raw, options = {}) {
  const {
    showStudios = true,
    showParent = true,
    showLocal = true,
    groupsEnabled = true,
  } = options
  const data = raw || {}
  const tagModifier = normalizeTagModifier(data.tagModifier)
  let parent = null
  if (showStudios && showParent && data.parent && data.parent.id) {
    parent = {
      id: String(data.parent.id),
      name: String(data.parent.name || data.parent.id),
      count: Number(data.parent.count) || 0,
    }
  }
  const studios = showStudios && !parent
    ? asList(data.studios)
      .map((item) => ({
        id: String((item && item.id) || ''),
        name: String((item && item.name) || ''),
        count: Number(item && item.count) || 0,
        parentName: String((item && item.parentName) || ''),
      }))
      .filter((item) => item.id)
    : []
  const { from, to } = normalizeDateRange(data.from, data.to)
  const tagGroup = groupsEnabled ? String(data.tagGroup || '').trim() : ''
  const presetTags = asList(data.tags)
    .map((tag) => ({ id: String((tag && tag.id) || ''), name: String((tag && tag.name) || '') }))
    .filter((tag) => tag.id)
  const localFilter = normalizeLocalFilter(data.localFilter, showLocal)
  const q = String(data.q || '').trim()
  if (tagGroup) {
    // 标签组与单个标签互斥：带组条件时丢弃零散标签
    return { q, tags: [], tagModifier: 'ALL', tagGroup, studios, parent, from, to, localFilter }
  }
  return { q, tags: presetTags, tagModifier, tagGroup: '', studios, parent, from, to, localFilter }
}

/** 两个已规范化条件是否等价（sanitize 后键序固定，可直接 JSON 比对）。 */
export function sameFilterData(a, b) {
  return JSON.stringify(a) === JSON.stringify(b)
}

/** 当前条件命中的预设名（没有命中返回空串）。 */
export function matchPresetName(presets, currentData, options = {}) {
  const current = JSON.stringify(currentData)
  const hit = asList(presets).find(
    (item) => JSON.stringify(sanitizeFilterData(item.data, options)) === current,
  )
  return hit ? hit.name : ''
}
