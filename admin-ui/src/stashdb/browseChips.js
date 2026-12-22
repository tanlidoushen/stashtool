// 浏览页「生效条件」chip 的纯描述（零依赖，可 node 直接 import 单测）。
// 从 StashDB.vue 抽出的 activeChips computed：只产出 chip 描述 + 移除动作描述（action），
// 不绑 store / 不建闭包；页面把 action 映射到 useStashdbView 的 setter。
import { GENDER_RULE_FIELDS, GENDER_RULE_OPS, formatDateValue } from './browseModel.js'

const FIELD_LABELS = Object.fromEntries(GENDER_RULE_FIELDS.map((item) => [item.value, item.label]))
const OP_LABELS = Object.fromEntries(GENDER_RULE_OPS.map((item) => [item.value, item.label]))

export function genderRuleLabel(rule) {
  const r = rule || {}
  return `${FIELD_LABELS[r.gender] || r.gender}${OP_LABELS[r.op] || r.op}${r.value}`
}

function shortId(id) {
  return String(id || '').slice(0, 8)
}

/**
 * 生效条件 chip 列表（标签/标签关系/标签组由页面模板单独渲染，不在这里）。
 * 输入 { scope, view }；每条：{ key, kind, name, title?, action }。
 * action.type ∈ remove-scope | remove-rule | set-breast | clear-age | clear-hideyoung
 *            | clear-noage | clear-release | clear-local
 */
export function buildActiveChips(input) {
  const src = input || {}
  const scope = src.scope || {}
  const view = src.view || {}
  const out = []

  for (const p of scope.performers || []) {
    if (!p || !p.id) continue
    out.push({
      key: `pf-${p.id}`, kind: '演员', name: p.name || shortId(p.id), title: p.id,
      action: { type: 'remove-scope', scope: 'performers', id: p.id },
    })
  }
  for (const s of scope.studios || []) {
    if (!s || !s.id) continue
    out.push({
      key: `st-${s.id}`, kind: '工作室', name: s.name || shortId(s.id), title: s.id,
      action: { type: 'remove-scope', scope: 'studios', id: s.id },
    })
  }
  ;(view.genderRules || []).forEach((rule, index) => {
    const label = genderRuleLabel(rule)
    out.push({
      key: `gr-${index}`, kind: '演员条件', name: label,
      title: `演员条件：${label}（点 ✕ 删除这一条）`,
      action: { type: 'remove-rule', index },
    })
  })
  if (view.breast && view.breast !== 'none') {
    out.push({
      key: 'breast', kind: '胸型', name: view.breast === 'natural' ? '天然' : '假体',
      action: { type: 'set-breast', value: 'none' },
    })
  }
  if (view.femaleAgeMin || view.femaleAgeMax) {
    const from = view.femaleAgeMin || '不限'
    const to = view.femaleAgeMax || '不限'
    out.push({
      key: 'age', kind: '女演员年龄', name: `${from}–${to} 岁`,
      action: { type: 'clear-age' },
    })
  }
  if (view.hideYoungFemaleAge) {
    out.push({
      key: 'hideyoung', kind: '隐藏', name: `最年轻 ≤${view.hideYoungFemaleAge} 岁`,
      action: { type: 'clear-hideyoung' },
    })
  }
  if (view.noAgeFemale && view.noAgeFemale !== 'none') {
    out.push({
      key: 'noage', kind: '无年龄', name: view.noAgeFemale === 'hide' ? '隐藏' : '只看',
      action: { type: 'clear-noage' },
    })
  }
  if (view.releaseFrom || view.releaseTo) {
    const from = view.releaseFrom ? formatDateValue(view.releaseFrom) : '不限'
    const to = view.releaseTo ? formatDateValue(view.releaseTo) : '不限'
    out.push({
      key: 'release', kind: '发行日期', name: `${from} – ${to}`,
      action: { type: 'clear-release' },
    })
  }
  if (view.localFilter && view.localFilter !== 'none') {
    out.push({
      key: 'local', kind: '本地库',
      name: view.localFilter === 'hide' ? '隐藏已在库' : '只看已在库',
      action: { type: 'clear-local' },
    })
  }
  return out
}
