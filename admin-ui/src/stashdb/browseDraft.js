// 浏览页筛选草稿的纯逻辑（零依赖，不 import vue、不碰 state）：
// 已应用状态 → 草稿、草稿日期解析、阻止应用的问题、待应用差异列表、应用计划。
// useStashdbView.js 只负责 reactive 外壳与写 state / persist（docs/90 §8.4）。
import {
  BREAST_VALUES, LOCAL_FILTER_VALUES, NO_AGE_VALUES,
  SORT_METHODS, clampInt, normalizeRules, normalizeTagModifier, oneOf, parseDateInput,
} from './browseModel.js'

/** 空草稿（字段与已应用 view / scope 对应，日期保留用户输入原文）。 */
export function emptyDraft() {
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

/**
 * 已应用状态 → 草稿（进页面、撤销更改、清空条件后调用）。
 * state 形状：{ view, scope, tagModifier, release: { fromInput, toInput } }
 */
export function draftFromState(state) {
  const view = (state && state.view) || {}
  const scope = (state && state.scope) || {}
  const release = (state && state.release) || {}
  return Object.assign(emptyDraft(), {
    genderRules: (view.genderRules || []).map((rule) => ({ ...rule })),
    breast: view.breast,
    localFilter: view.localFilter,
    femaleAgeMin: view.femaleAgeMin,
    femaleAgeMax: view.femaleAgeMax,
    hideYoungFemaleAge: view.hideYoungFemaleAge,
    noAgeFemale: view.noAgeFemale,
    // 草稿里保留「按用户输入回显」的日期原文：应用后不把它改写成 2019-01-01，
    // 否则下次想改年份得先把整串日期删掉（「年份被固定住」的直接观感来源）
    releaseFromText: release.fromInput,
    releaseToText: release.toInput,
    tags: (scope.tags || []).map((tag) => ({ ...tag })),
    tagModifier: state ? state.tagModifier : 'ALL',
    tagGroup: String(scope.tagGroup || ''),
    performers: (scope.performers || []).map((item) => ({ ...item })),
    studios: (scope.studios || []).map((item) => ({ ...item })),
  })
}

/** 草稿里的日期两端 → {from, to}（parseDateInput 结果，value 是 YYYYMMDD 整数）。 */
export function parseDraftRange(draft) {
  const d = draft || {}
  const from = parseDateInput(d.releaseFromText, 'start')
  const to = parseDateInput(d.releaseToText, 'end')
  return { from, to, ok: from.ok && to.ok }
}

/** 草稿里阻止应用的问题（非法日期 / 起止颠倒）；空串 = 可以应用。 */
export function draftProblem(draft) {
  const { from, to, ok } = parseDraftRange(draft)
  if (!ok) return '日期按 YYYY[-MM[-DD]] 填（可只填年份）；非法输入不生效'
  if (from.value > 0 && to.value > 0 && from.value > to.value) {
    return '起始日期晚于结束日期，换个区间再应用'
  }
  return ''
}

/**
 * 草稿与已应用状态的差异（用于「待应用 N 项」与按钮态）。
 * applied 形状：{ view, scope, tagModifier }
 */
export function draftChanges(draft, applied) {
  const d = draft || {}
  const view = (applied && applied.view) || {}
  const scope = (applied && applied.scope) || {}
  const list = []
  const rulesNow = JSON.stringify(normalizeRules(view.genderRules))
  const rulesDraft = JSON.stringify(normalizeRules(d.genderRules))
  if (rulesNow !== rulesDraft) list.push('演员条件')
  if (d.breast !== view.breast) list.push('胸型')
  if (d.localFilter !== view.localFilter) list.push('本地库')
  if (clampInt(d.femaleAgeMin, 0, 120, 0) !== view.femaleAgeMin
    || clampInt(d.femaleAgeMax, 0, 120, 0) !== view.femaleAgeMax) list.push('年龄区间')
  if (clampInt(d.hideYoungFemaleAge, 0, 120, 0) !== view.hideYoungFemaleAge) list.push('隐藏年龄')
  if (d.noAgeFemale !== view.noAgeFemale) list.push('无年龄数据')
  const { from, to } = parseDraftRange(d)
  if (from.value !== view.releaseFrom || to.value !== view.releaseTo) list.push('发行日期')
  if ((d.tags || []).map((tag) => tag.id).join(',') !== (scope.tags || []).map((tag) => tag.id).join(',')) list.push('标签')
  if (d.tagModifier !== applied.tagModifier) list.push('标签关系')
  if (String(d.tagGroup || '') !== String(scope.tagGroup || '')) list.push('标签组')
  if ((d.performers || []).map((item) => item.id).join(',') !== (scope.performers || []).map((item) => item.id).join(',')) list.push('演员')
  if ((d.studios || []).map((item) => item.id).join(',') !== (scope.studios || []).map((item) => item.id).join(',')) list.push('工作室')
  return list
}

/**
 * 草稿 → 已应用状态的写入计划（不产生副作用；有非法输入时整份不应用，
 * 不能「应用一半」，否则用户看到的条件跟输入框对不上）。
 * 返回 { ok:false, message } 或 { ok:true, viewPatch, scopePatch, tagModifier, draftFix, release }。
 * `options.method` = 当前排序方式（日期条件下若为 popularity 会被改成 date）。
 */
export function planDraftApply(draft, options = {}) {
  const message = draftProblem(draft)
  if (message) return { ok: false, message }
  const d = draft || {}

  const { from, to } = parseDraftRange(d)
  const min = clampInt(d.femaleAgeMin, 0, 120, 0)
  let max = clampInt(d.femaleAgeMax, 0, 120, 0)
  if (max > 0 && min > max) max = min     // 起大于止时把止拉到起（与 setAgeRange 同口径）
  const hideYoung = clampInt(d.hideYoungFemaleAge, 0, 120, 0)
  const method = oneOf(options.method, SORT_METHODS, 'default')

  const viewPatch = {
    genderRules: normalizeRules(d.genderRules),
    breast: oneOf(d.breast, BREAST_VALUES, 'none'),
    localFilter: oneOf(d.localFilter, LOCAL_FILTER_VALUES, 'none'),
    femaleAgeMin: min,
    femaleAgeMax: max,
    hideYoungFemaleAge: hideYoung,
    noAgeFemale: oneOf(d.noAgeFemale, NO_AGE_VALUES, 'none'),
    releaseFrom: from.value,
    releaseTo: to.value,
    // 日期条件与「人气」互斥：窗口要按 DATE 从区间尾往回抓，上游 POPULARITY 排序会打乱区间覆盖
    method: ((from.value > 0 || to.value > 0) && method === 'popularity') ? 'date' : method,
  }

  const groupKey = String(d.tagGroup || '').trim()
  const scopePatch = {
    tagGroup: groupKey,
    // 标签组与单个标签互斥：选了组就不带单个标签，关系也回到「全部」
    tags: groupKey ? [] : (d.tags || []).map((tag) => ({ id: String(tag.id), name: String(tag.name || '') })),
    performers: (d.performers || []).map((item) => ({ id: String(item.id), name: String(item.name || '') })),
    studios: (d.studios || []).map((item) => ({ id: String(item.id), name: String(item.name || '') })),
  }
  const tagModifier = normalizeTagModifier(groupKey ? 'ALL' : d.tagModifier)

  // 数字框回写夹紧后的值：输入 150 被夹到 120 时，面板里的显示也要跟着是 120
  const draftFix = { femaleAgeMin: min, femaleAgeMax: max, hideYoungFemaleAge: hideYoung }
  if (groupKey) {
    draftFix.tags = []
    draftFix.tagModifier = 'ALL'
  }

  return {
    ok: true,
    viewPatch,
    scopePatch,
    tagModifier,
    draftFix,
    release: {
      fromInput: String(d.releaseFromText ?? ''),
      toInput: String(d.releaseToText ?? ''),
    },
  }
}
