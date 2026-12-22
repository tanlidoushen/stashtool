// 筛选预设的纯存储/逻辑（零依赖，可 node 直接 import）：一个 localStorage 键
// `sewf_filter_presets` → [{kind, name, data}]；旧版浏览页「常用条件组合」键启动时
// 一次性迁移成 kind=browse 后删除。响应式外壳在 presetStore.js（vue reactive）。
//   browse = StashDB 浏览页整套已生效条件（scope + tagModifier + view + quickKey + feedSort）
//   detail = 演员 / 工作室详情页的场景筛选卡（q / 标签 / 工作室·网络 / 发行日期 / 本地库）
//   tpdb   = 演员页 TPDB 页签的筛选卡（字段值来自 TPDB，不跟 StashDB 条件混用）

const STORAGE_KEY = 'sewf_filter_presets'
const LEGACY_BROWSE_KEY = 'sewf_saved_filters'
export const PRESET_KINDS = Object.freeze(['browse', 'detail', 'tpdb'])
export const PRESET_MAX = 20
const NAME_MAX = 40

function readRaw(key) {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage.getItem(key)
  } catch {
    return null
  }
}

function writeRaw(key, value) {
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(key, value)
  } catch {
    /* 隐私模式 / 配额满：只留内存态，不炸页面 */
  }
}

function removeRaw(key) {
  try {
    if (typeof localStorage !== 'undefined') localStorage.removeItem(key)
  } catch {
    /* ignore */
  }
}

function normalizeItem(item) {
  if (!item || typeof item !== 'object' || Array.isArray(item)) return null
  const kind = PRESET_KINDS.includes(item.kind) ? item.kind : ''
  const name = String(item.name || '').trim()
  const data = item.data && typeof item.data === 'object' && !Array.isArray(item.data) ? item.data : null
  if (!kind || !name || !data) return null
  return { kind, name, data }
}

function itemKey(kind, name) {
  return `${kind}\u0000${name}`
}

export function persistPresetList(list) {
  writeRaw(STORAGE_KEY, JSON.stringify(list || []))
}

/** 从 localStorage 读预设清单（含旧键一次性迁移）。 */
export function loadPresetList() {
  const out = []
  const seen = new Set()
  const raw = readRaw(STORAGE_KEY)
  if (raw) {
    try {
      const parsed = JSON.parse(raw)
      if (Array.isArray(parsed)) {
        for (const item of parsed) {
          const one = normalizeItem(item)
          if (!one) continue
          const key = itemKey(one.kind, one.name)
          if (seen.has(key)) continue
          seen.add(key)
          out.push(one)
        }
      }
    } catch {
      /* 脏数据当空 */
    }
  }
  // 旧键迁移：只迁一次，迁完删旧键（不删的话清空预设后重进会被旧值迁回来）
  const legacy = readRaw(LEGACY_BROWSE_KEY)
  if (legacy) {
    try {
      const parsed = JSON.parse(legacy)
      if (Array.isArray(parsed)) {
        for (const item of parsed) {
          if (!item || typeof item !== 'object') continue
          const name = String(item.name || '').trim()
          if (!name) continue
          const key = itemKey('browse', name)
          if (seen.has(key)) continue
          seen.add(key)
          out.push({
            kind: 'browse',
            name,
            data: {
              scope: item.scope || {},
              tagModifier: item.tagModifier,
              view: item.view || {},
              quickKey: item.quickKey,
              feedSort: item.feedSort,
            },
          })
        }
      }
    } catch {
      /* ignore */
    }
    removeRaw(LEGACY_BROWSE_KEY)
    persistPresetList(out)
  }
  return out
}

/** 某个用途下的预设（最近保存的在前）。 */
export function presetsOfList(list, kind) {
  return (list || []).filter((item) => item.kind === kind)
}

export function findPresetInList(list, kind, rawName) {
  const name = String(rawName ?? '').trim()
  return (list || []).find((item) => item.kind === kind && item.name === name) || null
}

/** 保存预设（纯函数返回新清单）：同名覆盖、最近保存的排最前；每个 kind 最多 PRESET_MAX 条。 */
export function savePresetInList(list, kind, rawName, data) {
  if (!PRESET_KINDS.includes(kind)) return { ok: false, message: '预设类型非法', list }
  const name = String(rawName ?? '').trim()
  if (!name) return { ok: false, message: '先给这个预设起个名字', list }
  if (name.length > NAME_MAX) return { ok: false, message: `名字最长 ${NAME_MAX} 个字`, list }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    return { ok: false, message: '没有可保存的条件', list }
  }
  const next = [{ kind, name, data }, ...(list || []).filter((item) => !(item.kind === kind && item.name === name))]
  // 每个用途各自限量，只裁该 kind 的尾巴
  const kept = []
  let count = 0
  for (const item of next) {
    if (item.kind === kind) {
      if (count >= PRESET_MAX) continue
      count += 1
    }
    kept.push(item)
  }
  return { ok: true, list: kept }
}

export function deletePresetFromList(list, kind, rawName) {
  const name = String(rawName ?? '').trim()
  const next = (list || []).filter((item) => !(item.kind === kind && item.name === name))
  return { removed: next.length !== (list || []).length, list: next }
}
