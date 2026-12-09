// 自定义媒体库「筛选条件」的字段目录与条件树编解码 —— 纯数据、零 import。
//
// 字段、比较符、控件类型逐条对照 Stash 自己的筛选面板
// （stash 源码 ui/v2.5/src/models/list-filter/scenes.ts 等 criterionOptions），
// 目的是让自定义库的筛选能力与「已保存筛选器（Saved Filters）」同级：
// 标签/演员/工作室/合集、评分、日期、时长、分辨率、码率、缺失标记、路径、AND/OR/NOT 组合等。
//
// 后端只认 Stash 的 object_filter 形状（见 stashtool/library_filters.py），
// 这里声明的是「怎么编辑它」，不参与查询。
//
// 条件树：`filterToTree()` 把 object_filter 解析成可递归编辑的树
// （组 = 全部满足/任一满足/都不满足，叶子 = 单条条件），`treeToFilter()`
// 再原样序列化回去。**认不出的结构一律落成 raw 节点原样保留**，
// 所以已保存筛选器里再冷门的字段也不会因为编辑别的行而被丢掉。

export const LIBRARY_MODES = [
  { value: 'scenes', label: '场景', icon: 'film', unit: '部影片' },
  { value: 'performers', label: '演员', icon: 'users', unit: '位演员' },
  { value: 'studios', label: '工作室', icon: 'building', unit: '个工作室' },
  { value: 'movies', label: '合集', icon: 'layers', unit: '个合集' },
]

export function modeMeta(mode) {
  return LIBRARY_MODES.find(item => item.value === mode) || LIBRARY_MODES[0]
}
export function modeLabel(mode) {
  return modeMeta(mode).label
}

// 组的三种关系（与 Stash 的 AND / OR / NOT 对应）
export const GROUP_OPS = [
  { value: 'AND', label: '全部满足', hint: '下面每一条都要成立' },
  { value: 'OR', label: '任一满足', hint: '下面有一条成立就够了' },
  { value: 'NOT', label: '都不满足', hint: '下面的条件一条都不能成立' },
]
export function groupOpLabel(op) {
  return (GROUP_OPS.find(item => item.value === op) || GROUP_OPS[0]).label
}

// 比较符（中文标签）——与 Stash 的 CriterionModifier 一一对应
export const MODIFIER_LABELS = {
  EQUALS: '等于',
  NOT_EQUALS: '不等于',
  GREATER_THAN: '大于',
  LESS_THAN: '小于',
  BETWEEN: '介于',
  NOT_BETWEEN: '不在区间',
  INCLUDES: '包含任一',
  INCLUDES_ALL: '同时包含',
  EXCLUDES: '排除',
  MATCHES_REGEX: '匹配正则',
  NOT_MATCHES_REGEX: '不匹配正则',
  IS_NULL: '为空',
  NOT_NULL: '不为空',
}

// 摘要用的短写法（卡片上一行说清楚「标签 包含 3D」）
const MODIFIER_SHORT = {
  EQUALS: '=', NOT_EQUALS: '≠', GREATER_THAN: '>', LESS_THAN: '<',
  BETWEEN: '介于', NOT_BETWEEN: '不在区间', INCLUDES: '包含',
  INCLUDES_ALL: '同时包含', EXCLUDES: '排除', MATCHES_REGEX: '匹配',
  NOT_MATCHES_REGEX: '不匹配', IS_NULL: '为空', NOT_NULL: '不为空',
}

const TEXT_MODS = ['INCLUDES', 'EXCLUDES', 'EQUALS', 'NOT_EQUALS', 'MATCHES_REGEX',
  'NOT_MATCHES_REGEX', 'IS_NULL', 'NOT_NULL']
const NUMBER_MODS = ['EQUALS', 'NOT_EQUALS', 'GREATER_THAN', 'LESS_THAN', 'BETWEEN', 'NOT_BETWEEN']
const ENTITY_MODS = ['INCLUDES', 'INCLUDES_ALL', 'EXCLUDES']
const BOOL_MODS = ['EQUALS']
const ENUM_MODS = ['EQUALS', 'NOT_EQUALS']

// 控件类型 → 可选比较符
export const MODIFIERS_BY_TYPE = {
  text: TEXT_MODS,
  number: NUMBER_MODS,
  duration: NUMBER_MODS,
  date: NUMBER_MODS,
  datetime: NUMBER_MODS,
  entity: ENTITY_MODS,
  bool: BOOL_MODS,
  enum: ENUM_MODS,
  plain: BOOL_MODS,
}

// 「缺失」可选的字段（Stash 的 is_missing 枚举）→ 中文名
export const MISSING_VALUES = {
  scenes: [
    ['title', '标题'], ['code', '番号'], ['details', '简介'], ['director', '导演'],
    ['url', '链接'], ['date', '日期'], ['rating', '评分'], ['cover', '封面'],
    ['galleries', '图库'], ['studio', '工作室'], ['group', '合集'],
    ['performers', '演员'], ['tags', '标签'], ['stash_id', 'stash_id'],
  ],
  performers: [
    ['url', '链接'], ['ethnicity', '族裔'], ['country', '国家/地区'], ['hair_color', '发色'],
    ['eye_color', '眼色'], ['height', '身高'], ['weight', '体重'], ['measurements', '三围'],
    ['fake_tits', '胸部'], ['penis_length', '阴茎长度'], ['circumcised', '包皮'],
    ['career_start', '从业开始'], ['career_end', '从业结束'], ['tattoos', '纹身'],
    ['piercings', '穿孔'], ['aliases', '别名'], ['gender', '性别'], ['birthdate', '生日'],
    ['death_date', '逝世日期'], ['disambiguation', '同名区分'], ['tags', '标签'],
    ['image', '头像'], ['details', '简介'], ['rating', '评分'], ['stash_id', 'stash_id'],
  ],
  studios: [
    ['image', '封面'], ['stash_id', 'stash_id'], ['details', '简介'], ['url', '链接'],
    ['aliases', '别名'], ['tags', '标签'], ['rating', '评分'],
  ],
  movies: [
    ['aliases', '别名'], ['description', '简介'], ['director', '导演'], ['date', '日期'],
    ['url', '链接'], ['rating', '评分'], ['studio', '工作室'], ['performers', '演员'],
    ['tags', '标签'], ['front_image', '封面'], ['back_image', '封底'], ['scenes', '影片'],
  ],
}

export const RESOLUTIONS = ['144p', '240p', '360p', '480p', '540p', '720p', '1080p', '1440p',
  '4k', '5k', '6k', '7k', '8k', 'huge']
export const ORIENTATIONS = ['Landscape', 'Portrait', 'Square']
export const GENDERS = ['Female', 'Male', 'Transgender Female', 'Transgender Male',
  'Intersex', 'Non-Binary']

const t = (key, label, group, extra = {}) => ({ key, label, group, type: 'text', ...extra })
const n = (key, label, group, extra = {}) => ({ key, label, group, type: 'number', ...extra })
const d = (key, label, group) => ({ key, label, group, type: 'duration', hint: '秒' })
const dt = (key, label, group) => ({ key, label, group, type: 'date', hint: 'YYYY-MM-DD' })
const ts = (key, label, group) => ({ key, label, group, type: 'datetime', hint: 'YYYY-MM-DD HH:MM' })
const b = (key, label, group) => ({ key, label, group, type: 'bool' })
const e = (key, label, entity, group = '常用') => ({ key, label, group, type: 'entity', entity })
const en = (key, label, options, group, extra = {}) => ({ key, label, group, type: 'enum', options, ...extra })
const miss = (group = '常用') => ({ key: 'is_missing', label: '缺失字段', group, type: 'plain' })

const RESOLUTION_OPTIONS = RESOLUTIONS.map(value => ({ value, label: value === 'huge' ? '超高' : value }))
const MISSING_OPTIONS = field => (MISSING_VALUES[field] || []).map(([value, label]) => ({ value, label }))

// ---------------------------------------------------------------- 场景
const SCENE_FIELDS = [
  e('tags', '标签', 'tag'),
  e('performers', '演员', 'performer'),
  e('studios', '工作室', 'studio'),
  e('groups', '合集', 'movie'),
  dt('date', '发行日期', '常用'),
  n('rating100', '评分', '常用', { hint: '0-100' }),
  miss(),

  t('title', '标题', '文字'),
  t('code', '番号', '文字'),
  t('path', '文件路径', '文字'),
  t('details', '简介', '文字'),
  t('director', '导演', '文字'),
  t('url', '链接', '文字'),

  e('performer_tags', '演员标签', 'tag', '演出'),
  b('performer_favorite', '含收藏演员', '演出'),
  n('performer_count', '演员数量', '演出'),
  n('tag_count', '标签数量', '演出'),

  en('resolution', '分辨率', RESOLUTION_OPTIONS, '技术'),
  en('orientation', '画面方向', ORIENTATIONS.map(value => ({ value, label: value })), '技术'),
  n('width', '宽度', '技术', { hint: '像素' }),
  n('height', '高度', '技术', { hint: '像素' }),
  n('framerate', '帧率', '技术'),
  n('bitrate', '码率', '技术', { hint: 'bit/s' }),
  t('video_codec', '视频编码', '技术'),
  t('audio_codec', '音频编码', '技术'),
  d('duration', '时长', '技术'),
  n('file_count', '文件数量', '技术'),

  b('organized', '已整理', '状态'),
  b('interactive', '交互视频', '状态'),
  { key: 'has_markers', label: '章节标记', group: '状态', type: 'plain',
    options: [{ value: 'true', label: '有章节标记' }, { value: 'false', label: '没有章节标记' }] },
  n('play_count', '播放次数', '状态'),
  ts('last_played_at', '上次播放', '状态'),
  d('resume_time', '续播位置', '状态'),
  d('play_duration', '累计播放时长', '状态'),
  n('o_counter', '高潮次数', '状态'),

  dt('production_date', '制作日期', '时间'),
  ts('created_at', '入库时间', '时间'),
  ts('updated_at', '更新时间', '时间'),
]

// ---------------------------------------------------------------- 演员
const PERFORMER_FIELDS = [
  t('name', '姓名', '常用'),
  en('gender', '性别', GENDERS.map(value => ({ value, label: value })), '常用', { multi: true }),
  e('tags', '标签', 'tag'),
  dt('birthdate', '生日', '常用'),
  n('rating100', '评分', '常用', { hint: '0-100' }),
  b('filter_favorites', '只看收藏', '常用'),
  miss(),

  t('aliases', '别名', '资料'),
  t('disambiguation', '同名区分', '资料'),
  t('details', '简介', '资料'),
  t('country', '国家/地区', '资料'),
  t('ethnicity', '族裔', '资料'),
  dt('death_date', '逝世日期', '资料'),
  t('url', '链接', '资料'),

  t('hair_color', '发色', '外形'),
  t('eye_color', '眼色', '外形'),
  n('height_cm', '身高', '外形', { hint: 'cm' }),
  n('weight', '体重', '外形', { hint: 'kg' }),
  t('measurements', '三围', '外形'),
  t('fake_tits', '胸部', '外形'),
  t('tattoos', '纹身', '外形'),
  t('piercings', '穿孔', '外形'),

  e('studios', '工作室', 'studio', '作品'),
  e('groups', '合集', 'movie', '作品'),
  n('scene_count', '作品数量', '作品'),
  n('image_count', '图片数量', '作品'),
  n('gallery_count', '图库数量', '作品'),
  n('tag_count', '标签数量', '作品'),
  n('age', '年龄', '作品'),
  n('birth_year', '出生年份', '作品'),
  t('career_length', '从业时长', '作品'),
  dt('career_start', '从业开始', '作品'),
  dt('career_end', '从业结束', '作品'),

  n('play_count', '播放次数', '状态'),
  n('o_counter', '高潮次数', '状态'),
  ts('created_at', '入库时间', '状态'),
  ts('updated_at', '更新时间', '状态'),
]

// ---------------------------------------------------------------- 工作室
const STUDIO_FIELDS = [
  t('name', '名称', '常用'),
  e('tags', '标签', 'tag'),
  b('favorite', '收藏', '常用'),
  n('rating100', '评分', '常用', { hint: '0-100' }),
  n('scene_count', '作品数量', '常用'),
  miss(),

  t('aliases', '别名', '资料'),
  t('details', '简介', '资料'),
  e('parents', '上级工作室', 'studio', '资料'),
  t('url', '链接', '资料'),

  n('image_count', '图片数量', '状态'),
  n('gallery_count', '图库数量', '状态'),
  n('group_count', '合集数量', '状态'),
  n('tag_count', '标签数量', '状态'),
  n('child_count', '子工作室数量', '状态'),
  b('organized', '已整理', '状态'),
  ts('created_at', '入库时间', '状态'),
  ts('updated_at', '更新时间', '状态'),
]

// ---------------------------------------------------------------- 合集
const MOVIE_FIELDS = [
  t('name', '名称', '常用'),
  e('tags', '标签', 'tag'),
  e('performers', '演员', 'performer'),
  dt('date', '发行日期', '常用'),
  n('rating100', '评分', '常用', { hint: '0-100' }),
  miss(),

  t('director', '导演', '资料'),
  t('synopsis', '简介', '资料'),
  d('duration', '时长', '资料'),
  e('studios', '工作室', 'studio', '资料'),
  t('url', '链接', '资料'),

  n('scene_count', '影片数量', '状态'),
  n('tag_count', '标签数量', '状态'),
  ts('created_at', '入库时间', '状态'),
  ts('updated_at', '更新时间', '状态'),
]

// is_missing 的候选项按 mode 补上（default 用场景那份）
for (const [mode, list] of Object.entries({
  scenes: SCENE_FIELDS, performers: PERFORMER_FIELDS,
  studios: STUDIO_FIELDS, movies: MOVIE_FIELDS,
})) {
  const field = list.find(item => item.key === 'is_missing')
  if (field) field.options = MISSING_OPTIONS(mode)
}

export const FIELDS_BY_MODE = {
  scenes: SCENE_FIELDS,
  performers: PERFORMER_FIELDS,
  studios: STUDIO_FIELDS,
  movies: MOVIE_FIELDS,
}

const GROUP_ORDER = ['常用', '文字', '资料', '演出', '作品', '外形', '技术', '状态', '时间']

// 字段下拉的 optgroup 结构：常用在最前
export function fieldGroupsFor(mode) {
  const fields = FIELDS_BY_MODE[mode] || FIELDS_BY_MODE.scenes
  const out = []
  for (const label of GROUP_ORDER) {
    const list = fields.filter(item => (item.group || '其它') === label)
    if (list.length) out.push({ label, fields: list })
  }
  const rest = fields.filter(item => !GROUP_ORDER.includes(item.group || '其它'))
  if (rest.length) out.push({ label: '其它', fields: rest })
  return out
}

// 默认排序（Stash 的 sort 字段，按实体分开）
export const SORT_OPTIONS = {
  scenes: [
    ['date', '发行日期'], ['created_at', '入库时间'], ['updated_at', '更新时间'],
    ['title', '标题'], ['rating', '评分'], ['play_count', '播放次数'],
    ['duration', '时长'], ['filesize', '文件大小'], ['bitrate', '码率'],
    ['resolution', '分辨率'], ['last_played_at', '上次播放'], ['random', '随机'],
  ],
  performers: [
    ['name', '姓名'], ['scenes_count', '作品数量'], ['rating', '评分'],
    ['birthdate', '生日'], ['play_count', '播放次数'], ['created_at', '入库时间'],
    ['updated_at', '更新时间'], ['random', '随机'],
  ],
  studios: [
    ['name', '名称'], ['scenes_count', '作品数量'], ['rating', '评分'],
    ['created_at', '入库时间'], ['updated_at', '更新时间'], ['random', '随机'],
  ],
  movies: [
    ['name', '名称'], ['date', '发行日期'], ['scenes_count', '影片数量'],
    ['rating', '评分'], ['created_at', '入库时间'], ['random', '随机'],
  ],
}

export function fieldSpec(mode, key) {
  const fields = FIELDS_BY_MODE[mode] || FIELDS_BY_MODE.scenes
  return fields.find(item => item.key === key) || null
}

// 选项统一成 [{value,label}]
export function optionList(spec) {
  return (spec && spec.options ? spec.options : []).map(option =>
    (typeof option === 'object' ? option : { value: option, label: option }))
}

export function modifiersFor(type) {
  return MODIFIERS_BY_TYPE[type] || MODIFIERS_BY_TYPE.text
}

// ---------------------------------------------------------------- 树 ↔ object_filter

let seq = 0
export function nodeKey() {
  seq += 1
  return `n${seq}`
}

function toItem(raw) {
  if (raw && typeof raw === 'object') {
    return { id: raw.id === undefined || raw.id === null ? '' : String(raw.id),
      label: String(raw.label || raw.name || raw.id || '') }
  }
  return { id: String(raw), label: String(raw) }
}

function valueToNode(key, value, mode) {
  const spec = fieldSpec(mode, key)
  // 字段目录里没有的键（含 Stash 新增字段、子过滤器）一律原样保留
  if (!spec) return { _k: nodeKey(), kind: 'raw', key, value }
  if (Array.isArray(value)) {
    if (spec.type === 'entity') {
      return { _k: nodeKey(), kind: 'criterion', key, modifier: 'INCLUDES',
        items: value.map(toItem), depth: 0, excluded: [] }
    }
    if (spec.type === 'enum' && spec.multi) {
      return { _k: nodeKey(), kind: 'criterion', key, modifier: 'EQUALS',
        values: value.map(String) }
    }
    return { _k: nodeKey(), kind: 'raw', key, value }
  }
  if (value && typeof value === 'object') {
    if (!('modifier' in value)) return { _k: nodeKey(), kind: 'raw', key, value }
    const modifier = String(value.modifier || 'EQUALS').toUpperCase()
    const raw = value.value
    if (spec.type === 'entity') {
      const source = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
      const items = Array.isArray(raw) ? raw
        : (Array.isArray(source.items) ? source.items : [])
      return {
        _k: nodeKey(), kind: 'criterion', key, modifier,
        items: items.map(toItem),
        depth: Number(source.depth) || 0,
        excluded: (Array.isArray(source.excluded) ? source.excluded : []).map(toItem),
      }
    }
    if (spec.type === 'enum' && spec.multi) {
      const list = Array.isArray(raw) ? raw : (raw === undefined || raw === null ? [] : [raw])
      return { _k: nodeKey(), kind: 'criterion', key, modifier, values: list.map(String) }
    }
    return { _k: nodeKey(), kind: 'criterion', key, modifier, value: raw, value2: value.value2 }
  }
  if (spec.type === 'entity') return { _k: nodeKey(), kind: 'raw', key, value }
  return { _k: nodeKey(), kind: 'criterion', key, modifier: 'EQUALS', value }
}

function objectToChildren(filter, mode) {
  const children = []
  if (!filter || typeof filter !== 'object' || Array.isArray(filter)) return children
  for (const [key, value] of Object.entries(filter)) {
    if (key === 'AND' || key === 'OR' || key === 'NOT') {
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        children.push({ _k: nodeKey(), kind: 'group', op: key,
          children: objectToChildren(value, mode) })
      } else {
        // AND/OR/NOT 是列表（Stash 面板不会生成，手写 JSON 可能有）：原样保留
        children.push({ _k: nodeKey(), kind: 'raw', key, value })
      }
      continue
    }
    children.push(valueToNode(key, value, mode))
  }
  return children
}

// filter（Stash object_filter 形状）→ 条件树
export function filterToTree(filter, mode) {
  return { _k: nodeKey(), kind: 'group', op: 'AND', children: objectToChildren(filter, mode) }
}

function nodeValue(node, mode) {
  const spec = fieldSpec(mode, node.key)
  const type = spec ? spec.type : 'text'
  const modifier = node.modifier || 'EQUALS'
  if (type === 'entity') {
    const items = (node.items || []).filter(item => item && (item.id || item.label))
    if (!items.length) return undefined
    return {
      modifier,
      value: {
        items: items.map(item => (item.id ? { id: String(item.id), label: item.label || String(item.id) }
          : { label: item.label })),
        depth: Number(node.depth) || 0,
        excluded: (node.excluded || []).filter(item => item && (item.id || item.label))
          .map(item => (item.id ? { id: String(item.id), label: item.label || String(item.id) }
            : { label: item.label })),
      },
    }
  }
  if (type === 'enum' && spec && spec.multi) {
    const values = (node.values || []).filter(Boolean)
    if (!values.length) return undefined
    return { modifier, value: values }
  }
  if (type === 'bool') {
    const flag = node.value === true || node.value === 'true'
    return modifier === 'EQUALS' ? flag : { modifier, value: flag }
  }
  if (modifier === 'IS_NULL' || modifier === 'NOT_NULL') return { modifier, value: '' }
  if (type === 'number' || type === 'duration') {
    const first = Number(node.value)
    if (!Number.isFinite(first)) return undefined
    const out = { modifier, value: first }
    if (modifier === 'BETWEEN' || modifier === 'NOT_BETWEEN') {
      const second = Number(node.value2)
      if (Number.isFinite(second)) out.value2 = second
    }
    return out
  }
  if (node.value === '' || node.value === null || node.value === undefined) return undefined
  const out = { modifier, value: String(node.value) }
  if ((modifier === 'BETWEEN' || modifier === 'NOT_BETWEEN') && node.value2) {
    out.value2 = String(node.value2)
  }
  return out
}

function childrenToObject(children, mode) {
  const out = {}
  for (const node of children || []) {
    if (node.kind === 'raw') {
      out[node.key] = node.value
      continue
    }
    if (node.kind === 'group') {
      const sub = childrenToObject(node.children, mode)
      if (Object.keys(sub).length) out[node.op] = sub
      continue
    }
    const value = nodeValue(node, mode)
    if (value !== undefined) out[node.key] = value
  }
  return out
}

// 条件树 → filter（Stash object_filter 形状）
export function treeToFilter(group, mode) {
  if (!group) return {}
  const body = childrenToObject(group.children, mode)
  if (!group.op || group.op === 'AND') return body
  return Object.keys(body).length ? { [group.op]: body } : {}
}

// ---------------------------------------------------------------- 摘要

function valueText(node, spec, mode) {
  const type = spec ? spec.type : 'text'
  if (type === 'entity') {
    const labels = (node.items || []).map(item => item.label).filter(Boolean)
    if (!labels.length) return ''
    return labels.slice(0, 3).join('、') + (labels.length > 3 ? ` 等 ${labels.length} 项` : '')
  }
  if (type === 'enum' && spec && spec.multi) {
    const values = node.values || []
    return values.slice(0, 3).join('、') + (values.length > 3 ? ` 等 ${values.length} 项` : '')
  }
  if (type === 'bool') return node.value === false || node.value === 'false' ? '否' : '是'
  if (mode && type === 'plain' && node.key === 'is_missing') {
    const option = optionList(spec).find(item => item.value === String(node.value))
    return option ? option.label : String(node.value || '')
  }
  if ((node.modifier === 'BETWEEN' || node.modifier === 'NOT_BETWEEN') && node.value2 !== undefined) {
    return `${node.value || ''} ~ ${node.value2 || ''}`
  }
  if (node.value === undefined || node.value === null) return ''
  return String(node.value)
}

// 条件树 → 卡片上的中文短句数组（子组会带括号表达）
export function summariseTree(group, mode, limit = 5) {
  const out = []
  const walk = nodes => {
    for (const node of nodes || []) {
      if (out.length >= limit) return
      if (node.kind === 'raw') {
        out.push(`原始条件 ${node.key}`)
        continue
      }
      if (node.kind === 'group') {
        const inner = summariseTree(node, mode, Math.max(1, limit - out.length))
        out.push(`${groupOpLabel(node.op)}（${inner.join('；') || '空'}）`)
        continue
      }
      const spec = fieldSpec(mode, node.key)
      const name = spec ? spec.label : node.key
      const verb = MODIFIER_SHORT[node.modifier] || node.modifier || ''
      const text = valueText(node, spec, mode)
      out.push([name, verb, text].filter(Boolean).join(' '))
    }
  }
  walk(group.children)
  return out
}
