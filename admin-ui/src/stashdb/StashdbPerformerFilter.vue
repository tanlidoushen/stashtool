<script setup>
// 详情页的「场景筛选」（docs/90 §22/§24/§25，2026-12 版面重做）：
//
// 版面口径与浏览页的筛选条一致，只是换了容器：浏览页那条吸在页头下面、面板是浮层；
// 详情页这一块是内容区里的**一张卡片**，从上到下三行：
//   ① 工具条：排序页签（点一下立即生效）+ 右侧「筛选 / 清空条件」
//   ② 已选条件：chip 行（点 ✕ 立即去掉并重查）
//   ③ 面板：标签 / 工作室 / 发行日期 三块字段 + 底部应用条
// 排序与已选条件在卡片里常驻，列表状态行（共 N 部）交给页面自己的列表头，
// 这样「条件属于筛选卡、条数属于列表」不会像以前那样三行工具条挤在一起又谁都不像谁。
//
// 工作室详情页（§25）用同一个组件，传 :show-studios="false" 去掉「工作室」那块——
// 页面本身已经限定了工作室，再筛一遍没意义。
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
import AppIcon from '../components/AppIcon.vue'
import { formatDateValue, parseDateInput, setTagGroups, state } from './useStashdbView'
import { deletePreset, findPreset, presetsOf, savePreset } from './presetStore'
import { matchPresetName, sanitizeFilterData } from './filterContract'
import StashdbEntityPicker from './StashdbEntityPicker.vue'
import StashdbTagPicker from './StashdbTagPicker.vue'
import './filters.css'

const props = defineProps({
  studios: { type: Array, default: () => [] },     // 该演员出演过的工作室 [{id,name,parentId,parentName,sceneCount}]
  showStudios: { type: Boolean, default: true },   // 工作室详情页传 false：不要「工作室 / 网络」这块
  // —— 下面几项是给「TPDB 场景」页签复用本组件用的（默认值 = 原来的 StashDB 行为，一个字都不变）——
  sortChoices: { type: Array, default: null },     // 排序轨道选项 [{value,label}]，默认 StashDB 那四个
  studioLabel: { type: String, default: '工作室' }, // TPDB 里这一块是「站点」
  studioPlaceholder: { type: String, default: '搜索工作室名字（只列本演员出演过的）' },
  showParent: { type: Boolean, default: true },    // TPDB 没有「网络」概念：传 false 去掉这个模式
  showSearch: { type: Boolean, default: false },   // 面板里加「搜索」关键词（TPDB 本地过滤标题/演员/站点/标签）
  searchPlaceholder: { type: String, default: '标题 / 演员 / 站点 / 标签，包含匹配' },
  allSortsLocal: { type: Boolean, default: false }, // TPDB 的排序全在本地算：提示语不再只看 age/submissions
  tagCandidates: { type: Array, default: null },   // 标签候选（本地模式）；null = 走原来的远端标签搜索
  // 本地库筛选（在库：全部 / 隐藏已在库 / 只看已在库）——只有演员详情页有这一项：
  // 它的「在库」判定靠本地索引 + 上游窗口条件，工作室页那套还没接（别给个点了没用的开关）。
  showLocal: { type: Boolean, default: false },
  localEnabled: { type: Boolean, default: false }, // 设置里「本地库比对」关着时把下拉禁用
  presetKind: { type: String, default: 'detail' }, // 筛选预设分组：detail（StashDB 详情页共用） / tpdb（TPDB 页签单独一组）
  modelValue: { type: Object, default: () => ({}) },
})
const emit = defineEmits(['apply'])

// 与浏览页「排序」同一组选项：默认 / 女演员年龄 / 提交数 / 发行日期。
// 四项都由**同一份全量数据**在本地算出等价序（后端 `_page_from_full`），所以切排序不再每次回源。
// 「人气」已移除：上游 `SceneSortEnum.POPULARITY` 是服务端内部算的，`Scene` 不暴露热度数值，
// 拿不到原始字段就排不出等价序。
const SORT_CHOICES = [
  { value: 'default', label: '默认' },
  { value: 'age', label: '女演员年龄' },
  { value: 'submissions', label: '提交数' },
  { value: 'date', label: '发行日期' },
]

const open = ref(false)
const draft = reactive(emptyDraft())

// 可筛选「标签组」=（StashDB 数据源；TPDB 页签的 tagCandidates 本地标签不走语料组）
const groupsEnabled = computed(() => !Array.isArray(props.tagCandidates))

// 详情页不一定走过「⚙ 语料」抽屉：在这里按需拉一次标签组配置（列表只存配置，不依赖语料就绪）
onMounted(async () => {
  if (!groupsEnabled.value || (state.tagGroups && state.tagGroups.length)) return
  try {
    const data = await api.stashdbQuickTags()
    const all = (data && Array.isArray(data.tags) ? data.tags : [])
      .filter((tag) => tag && tag.key && Array.isArray(tag.tagIds) && tag.tagIds.length)
    setTagGroups(all)
  } catch { /* 标签组只是可选筛选增强，拿不到就当没有 */ }
})

/** 排序轨道：默认用 StashDB 那四个；TPDB 传自己的（默认/发行日期/时长/标题）。 */
const sorts = computed(() => (
  Array.isArray(props.sortChoices) && props.sortChoices.length ? props.sortChoices : SORT_CHOICES
))

function emptyDraft() {
  return {
    q: '',
    tags: [],
    tagModifier: 'ALL',
    tagGroup: '',          // 筛选标签组（语料组 key）；与单个标签互斥
    studioMode: 'none',      // none | studios | parent
    studios: [],
    parent: null,
    fromText: '',
    toText: '',
    localFilter: 'none',     // none | hide | only（本地库）
  }
}

function appliedList(value) {
  return Array.isArray(value) ? value : []
}

/** 已应用的筛选 → 草稿（进页面 / 撤销更改 / 面板外删条件后都要对齐）。 */
function loadDraft() {
  const value = props.modelValue || {}
  draft.q = String(value.q || '')
  draft.tagGroup = groupsEnabled.value ? String(value.tagGroup || '') : ''
  draft.tags = draft.tagGroup
    ? []
    : appliedList(value.tags).map((tag) => ({ id: tag.id, name: tag.name || tag.id }))
  draft.tagModifier = draft.tagGroup ? 'ALL'
    : (value.tagModifier === 'OR' || value.tagModifier === 'EXCLUDE' ? value.tagModifier : 'ALL')
  draft.studios = appliedList(value.studios).map((item) => ({
    id: item.id, name: item.name || item.id, count: item.count || 0, parentName: item.parentName || '',
  }))
  draft.parent = value.parent && value.parent.id ? { ...value.parent } : null
  draft.studioMode = draft.parent ? 'parent' : (draft.studios.length ? 'studios' : 'none')
  draft.fromText = value.from ? formatDateValue(value.from) : ''
  draft.toText = value.to ? formatDateValue(value.to) : ''
  draft.localFilter = ['hide', 'only'].includes(value.localFilter) ? value.localFilter : 'none'
}

loadDraft()
watch(() => props.modelValue, loadDraft, { deep: true })

// ---------------------------------------------------------------- 网络（父工作室）

const networks = computed(() => {
  const groups = new Map()
  for (const studio of props.studios) {
    if (!studio || !studio.id || !studio.parentId) continue
    const key = String(studio.parentId)
    if (!groups.has(key)) {
      groups.set(key, { id: key, name: studio.parentName || key, count: 0, studios: 0 })
    }
    const group = groups.get(key)
    group.count += Number(studio.sceneCount) || 0
    group.studios += 1
  }
  return [...groups.values()].sort((a, b) => b.count - a.count || a.name.localeCompare(b.name))
})

const hasParents = computed(() => networks.value.length > 0)

function setMode(mode) {
  if (mode === 'parent' && !hasParents.value) return
  draft.studioMode = mode
  if (mode === 'none') {
    draft.studios = []
    draft.parent = null
  } else if (mode === 'studios') {
    draft.parent = null
  } else if (mode === 'parent') {
    draft.studios = []
  }
}

function pickNetwork(net) {
  draft.parent = draft.parent && draft.parent.id === net.id ? null : { ...net }
}

// ---------------------------------------------------------------- 日期草稿

const range = computed(() => ({
  from: parseDateInput(draft.fromText, 'start'),
  to: parseDateInput(draft.toText, 'end'),
}))

const bothDates = computed(() => range.value.from.ok && range.value.to.ok
  && range.value.from.value > 0 && range.value.to.value > 0)

const rangePreview = computed(() => {
  const { from, to } = range.value
  if (!from.ok || !to.ok) return '输入不合法'
  if (!from.value && !to.value) return '不限'
  const left = from.value ? formatDateValue(from.value) : '不限'
  const right = to.value ? formatDateValue(to.value) : '不限'
  return `${left} – ${right}`
})

// 排序是「立即生效」的独立轨道，读的是已应用值（不参与草稿的脏检查）
const appliedSort = computed(() => (props.modelValue && props.modelValue.sort) || 'date')
const appliedDir = computed(() => (
  String((props.modelValue && props.modelValue.dir) || 'DESC').toUpperCase() === 'ASC' ? 'ASC' : 'DESC'
))
// 方向就是用户点出来的那个（年龄/提交数也能切，不再按排序字段锁死）
const effectiveDir = computed(() => appliedDir.value)
// 本地排序要先把结果拉全量：大演员首屏十几秒，之后走全量缓存（内存 1h / 落盘 24h）
const localWork = computed(() => (
  props.allSortsLocal || appliedSort.value === 'age' || appliedSort.value === 'submissions'
))

const problem = computed(() => {
  const { from, to } = range.value
  if (!from.ok || !to.ok) return '日期按 年 / 年-月 / 年-月-日 填，非法输入不生效'
  if (from.value > 0 && to.value > 0 && from.value > to.value) {
    return '起始日期晚于结束日期，换个区间再应用'
  }
  return ''
})

// 📅 日历按钮：隐藏的原生 date 输入只在用户手势里 showPicker() 才弹得出来
const pickFrom = ref(null)
const pickTo = ref(null)

function openPicker(which) {
  const el = which === 'from' ? pickFrom.value : pickTo.value
  if (!el) return
  const cur = which === 'from' ? draft.fromText : draft.toText
  el.value = /^\d{4}-\d{2}-\d{2}$/.test(String(cur ?? '').trim()) ? cur : ''
  try {
    el.showPicker()
  } catch {
    el.focus()
  }
}

function onPicked(which, event) {
  const value = event.target.value
  if (!value) return
  if (which === 'from') draft.fromText = value
  else draft.toText = value
}

function clearDraftDates() {
  draft.fromText = ''
  draft.toText = ''
}

// ---------------------------------------------------------------- 草稿 ↔ 已应用

function draftState() {
  const { from, to } = range.value
  return {
    q: draft.q.trim(),
    tags: draft.tagGroup ? '' : draft.tags.map((tag) => String(tag.id)).sort().join(','),
    tagModifier: draft.tagGroup ? 'ALL' : draft.tagModifier,
    tagGroup: String(draft.tagGroup || ''),
    studios: draft.studios.map((item) => String(item.id)).sort().join(','),
    parent: draft.studioMode === 'parent' && draft.parent ? String(draft.parent.id) : '',
    from: from.ok ? from.value : -1,
    to: to.ok ? to.value : -1,
    local: props.showLocal ? draft.localFilter : 'none',
  }
}

const applied = computed(() => {
  const value = props.modelValue || {}
  return {
    q: String(value.q || '').trim(),
    tags: appliedList(value.tags).map((tag) => String(tag.id)).sort().join(','),
    tagModifier: value.tagModifier === 'OR' || value.tagModifier === 'EXCLUDE' ? value.tagModifier : 'ALL',
    tagGroup: String(value.tagGroup || ''),
    studios: appliedList(value.studios).map((item) => String(item.id)).sort().join(','),
    parent: value.parent && value.parent.id ? String(value.parent.id) : '',
    sort: value.sort || 'date',
    dir: String(value.dir || 'DESC').toUpperCase() === 'ASC' ? 'ASC' : 'DESC',
    from: Number(value.from) || 0,
    to: Number(value.to) || 0,
    local: ['hide', 'only'].includes(value.localFilter) ? value.localFilter : 'none',
  }
})

const changes = computed(() => {
  const now = draftState()
  const was = applied.value
  const list = []
  if (now.q !== was.q) list.push('搜索')
  if (now.tags !== was.tags) list.push('标签')
  if (now.tagModifier !== was.tagModifier) list.push('标签关系')
  if (now.tagGroup !== was.tagGroup) list.push('标签组')
  if (now.studios !== was.studios) list.push(props.studioLabel)
  if (now.parent !== was.parent) list.push('网络')
  if (now.from !== was.from || now.to !== was.to) list.push('发行日期')
  if (now.local !== was.local) list.push('本地库')
  return list
})

const dirty = computed(() => changes.value.length > 0)

const activeCount = computed(() => {
  const value = applied.value
  let count = 0
  if (value.q) count += 1
  if (value.tags || value.tagGroup) count += 1
  if (value.studios) count += 1
  if (value.parent) count += 1
  if (value.from || value.to) count += 1
  if (value.local !== 'none') count += 1
  return count
})

function buildNext() {
  const { from, to } = range.value
  const groupKey = groupsEnabled.value ? String(draft.tagGroup || '').trim() : ''
  return {
    q: draft.q.trim(),
    tags: groupKey ? [] : draft.tags.map((tag) => ({ id: String(tag.id), name: tag.name || String(tag.id) })),
    tagModifier: groupKey ? 'ALL' : draft.tagModifier,
    tagGroup: groupKey,
    studios: draft.studioMode === 'studios'
      ? draft.studios.map((item) => ({
        id: String(item.id), name: item.name || String(item.id),
        count: Number(item.count) || 0, parentName: item.parentName || '',
      }))
      : [],
    parent: draft.studioMode === 'parent' && draft.parent
      ? { id: String(draft.parent.id), name: draft.parent.name || String(draft.parent.id), count: Number(draft.parent.count) || 0 }
      : null,
    // 排序不在草稿里，改日期不动排序（四项排序都能带日期区间，本地过滤即可）
    sort: appliedSort.value,
    dir: appliedDir.value,
    from: from.ok ? from.value : 0,
    to: to.ok ? to.value : 0,
    localFilter: props.showLocal ? draft.localFilter : 'none',
  }
}

async function applyNow() {
  if (problem.value || !dirty.value) return
  emit('apply', buildNext())
  open.value = false
  await nextTick()
  loadDraft()
}

function discard() {
  loadDraft()
}

// ---------------------------------------------------------------- 已选条件

const summary = computed(() => {
  const value = props.modelValue || {}
  const chips = []
  if (String(value.q || '').trim()) {
    chips.push({ key: 'q', kind: '搜索', text: String(value.q).trim(), remove: { type: 'q' } })
  }
  if (groupsEnabled.value && value.tagGroup) {
    const meta = (state.tagGroups || []).find((g) => g && g.key === value.tagGroup)
    const label = meta ? (meta.label || meta.name || meta.key) : String(value.tagGroup)
    const count = meta && Array.isArray(meta.tagIds) ? meta.tagIds.length : 0
    const mode = meta && String(meta.tagMatch || 'OR').toUpperCase() === 'AND' ? '全部' : '任一'
    chips.push({
      key: 'group',
      kind: '标签组',
      text: count ? `${label}（${count} 个 · ${mode}）` : label,
      remove: { type: 'tagGroup' },
    })
  }
  if (!value.tagGroup) for (const tag of appliedList(value.tags)) {
    chips.push({ key: 'tag-' + tag.id, kind: '标签', text: tag.name || String(tag.id).slice(0, 8), remove: { type: 'tag', id: tag.id } })
  }
  if (!value.tagGroup && (value.tagModifier === 'OR' || value.tagModifier === 'EXCLUDE')) {
    chips.push({
      key: 'mod', kind: '组合', text: value.tagModifier === 'OR' ? '任一' : '排除',
      remove: { type: 'modifier' },
    })
  }
  for (const studio of appliedList(value.studios)) {
    chips.push({ key: 'st-' + studio.id, kind: props.studioLabel, text: studio.name || String(studio.id).slice(0, 8), remove: { type: 'studio', id: studio.id } })
  }
  if (value.parent && value.parent.id) {
    chips.push({ key: 'net', kind: '网络', text: value.parent.name || String(value.parent.id).slice(0, 8), remove: { type: 'parent' } })
  }
  if (value.from || value.to) {
    const left = value.from ? formatDateValue(value.from) : '不限'
    const right = value.to ? formatDateValue(value.to) : '不限'
    chips.push({ key: 'date', kind: '日期', text: `${left} – ${right}`, remove: { type: 'date' } })
  }
  if (props.showLocal && ['hide', 'only'].includes(value.localFilter)) {
    chips.push({
      key: 'local',
      kind: '本地库',
      text: value.localFilter === 'hide' ? '隐藏已在库的' : '只看已在库的',
      remove: { type: 'local' },
    })
  }
  return chips
})

/** 当前已应用条件的完整快照（排序/外点 ✕ 都基于它改一项再 emit）。 */
function appliedSnapshot(overrides = {}) {
  const value = props.modelValue || {}
  return {
    q: String(value.q || '').trim(),
    tags: appliedList(value.tags).map((tag) => ({ ...tag })),
    tagModifier: value.tagModifier || 'ALL',
    tagGroup: groupsEnabled.value ? String(value.tagGroup || '') : '',
    studios: appliedList(value.studios).map((item) => ({ ...item })),
    parent: value.parent ? { ...value.parent } : null,
    sort: value.sort || 'date',
    dir: String(value.dir || 'DESC').toUpperCase() === 'ASC' ? 'ASC' : 'DESC',
    from: Number(value.from) || 0,
    to: Number(value.to) || 0,
    localFilter: ['hide', 'only'].includes(value.localFilter) ? value.localFilter : 'none',
    ...overrides,
  }
}

/** 已选框里点 ✕ = 立刻去掉这一条并重查（与浏览页「已选标签」同口径）。 */
function removeApplied(remove) {
  const next = appliedSnapshot()
  if (remove.type === 'q') next.q = ''
  else if (remove.type === 'tagGroup') next.tagGroup = ''
  else if (remove.type === 'tag') next.tags = next.tags.filter((tag) => String(tag.id) !== String(remove.id))
  else if (remove.type === 'modifier') next.tagModifier = 'ALL'
  else if (remove.type === 'studio') next.studios = next.studios.filter((item) => String(item.id) !== String(remove.id))
  else if (remove.type === 'parent') next.parent = null
  else if (remove.type === 'local') next.localFilter = 'none'
  else if (remove.type === 'date') {
    next.from = 0
    next.to = 0
  }
  emit('apply', next)
}

function clearApplied() {
  if (!summary.value.length) return
  emit('apply', appliedSnapshot({
    q: '', tags: [], tagModifier: 'ALL', tagGroup: '', studios: [], parent: null, from: 0, to: 0, localFilter: 'none',
  }))
}

// ---------------------------------------------------------------- 筛选预设（本机保存，一键套用）

const presets = computed(() => presetsOf(props.presetKind))
const presetName = ref('')
const presetNameInput = ref(null)
const presetPick = ref('')
const presetNotice = ref('')
let presetTimer = null

// 空态「保存当前条件」：展开面板并把焦点送到预设名称输入框（与浏览页工具栏同款）
function openPresetSave() {
  open.value = true
  nextTick(() => {
    const el = presetNameInput.value
    if (!el) return
    el.scrollIntoView({ block: 'nearest' })
    el.focus()
  })
}

function flashPresetNotice(text) {
  presetNotice.value = text
  if (presetTimer) window.clearTimeout(presetTimer)
  presetTimer = window.setTimeout(() => { presetNotice.value = '' }, 3000)
}

onBeforeUnmount(() => {
  if (presetTimer) window.clearTimeout(presetTimer)
})

/** 预设只存筛选条件（不含排序/方向）；裁剪/互斥/日期归零口径在 filterContract.sanitizeFilterData。 */
function sanitizePresetData(raw) {
  return sanitizeFilterData(raw, {
    showStudios: props.showStudios,
    showParent: props.showParent,
    showLocal: props.showLocal,
    groupsEnabled: groupsEnabled.value,
  })
}

/** 当前已生效条件的快照（与预设同一形状；排序不在预设里）。 */
function filterSnapshot() {
  return sanitizePresetData(appliedSnapshot())
}

const activePreset = computed(() => matchPresetName(presets.value, filterSnapshot(), {
  showStudios: props.showStudios,
  showParent: props.showParent,
  showLocal: props.showLocal,
  groupsEnabled: groupsEnabled.value,
}))

/** 一键套用预设：立即生效（emit apply → 页面重查；modelValue 变化后 watch 会把草稿对齐回已应用值）。 */
function applyPreset(rawName) {
  const name = String(rawName ?? '').trim()
  const preset = findPreset(props.presetKind, name)
  if (!preset) return false
  presetPick.value = name
  emit('apply', appliedSnapshot(sanitizePresetData(preset.data)))
  open.value = false
  flashPresetNotice(`已套用预设「${name}」`)
  return true
}

function savePresetNow() {
  const result = savePreset(props.presetKind, presetName.value, filterSnapshot())
  if (!result.ok) {
    flashPresetNotice(result.message || '保存失败')
    return
  }
  const name = String(presetName.value || '').trim()
  presetPick.value = name
  presetName.value = ''
  flashPresetNotice(`已保存预设「${name}」`)
}

function removePresetNow() {
  const name = String(presetPick.value || '').trim()
  if (!name) return
  if (deletePreset(props.presetKind, name)) {
    presetPick.value = ''
    flashPresetNotice(`已删除预设「${name}」`)
  }
}

/** 排序轨道：点了立即生效（不攒草稿，与浏览页同口径）。 */
function setSort(method) {
  if (!method || method === appliedSort.value) return
  // 换排序时给这一项的自然方向（年龄最年轻在前、提交数最多在前），之后可以手动切
  const NATURAL_DIR = { age: 'ASC', submissions: 'DESC', title: 'ASC', date: 'DESC', duration: 'DESC' }
  const natural = NATURAL_DIR[method] || appliedDir.value
  emit('apply', appliedSnapshot({ sort: method, dir: natural }))
}

function toggleDirection() {
  emit('apply', appliedSnapshot({ dir: appliedDir.value === 'DESC' ? 'ASC' : 'DESC' }))
}
</script>

<template>
  <section class="card sdb-fcard sdb-pfilter" aria-label="场景筛选">
    <!-- ① 工具条：排序（立即生效）+ 筛选开关 -->
    <div class="sdb-fbar">
      <span class="sdb-flabel">排序</span>
      <div class="tabs sdb-sorttabs" role="group" aria-label="排序">
        <button
          v-for="item in sorts"
          :key="item.value"
          type="button"
          class="tab"
          :class="{ active: appliedSort === item.value }"
          @click="setSort(item.value)"
        >{{ item.label }}</button>
        <button
          type="button"
          class="tab sdb-dir"
          aria-label="排序方向"
          :title="effectiveDir === 'DESC' ? '当前降序，点击切为升序' : '当前升序，点击切为降序'"
          @click="toggleDirection"
        >{{ effectiveDir === 'DESC' ? '↓' : '↑' }}</button>
      </div>

      <small v-if="localWork" class="sdb-fnote">首次切换要拉全量（一次就好，之后秒开）</small>

      <div class="sdb-fend">
        <button
          type="button"
          class="btn sdb-fbtn"
          :class="{ 'is-on': open || activeCount > 0, 'is-dirty': dirty }"
          :aria-expanded="open"
          :title="dirty ? '有未应用的改动（面板底部点「应用筛选」）' : '展开筛选条件'"
          @click="open = !open"
        >
          <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
            <path d="M2 3.4h12L9.2 8.6v4.2l-2.4 1.2V8.6L2 3.4Z" stroke-linejoin="round" />
          </svg>
          <span>{{ open ? '收起筛选' : '筛选' }}</span>
          <span v-if="!open && activeCount" class="pill">{{ activeCount }}</span>
          <span v-if="dirty" class="sdb-dirty-dot" aria-hidden="true"></span>
        </button>
        <button v-if="summary.length" type="button" class="btn quiet" @click="clearApplied">清空条件</button>
      </div>
    </div>

    <!-- ①.5 筛选预设：常驻一行（空态也给入口），点一下立即套用并重查 -->
    <div class="sdb-fchips sdb-presetrow" role="group" aria-label="筛选预设">
      <span class="sdb-flabel">预设</span>
      <template v-if="presets.length">
        <button
          v-for="preset in presets"
          :key="preset.name"
          type="button"
          class="sdb-chip"
          :class="{ 'is-on': preset.name === activePreset }"
          :aria-pressed="preset.name === activePreset"
          :title="preset.name === activePreset ? `当前生效条件就是预设「${preset.name}」` : `一键套用预设「${preset.name}」`"
          @click="applyPreset(preset.name)"
        >{{ preset.name }}</button>
      </template>
      <template v-else>
        <span class="sdb-fmuted">还没有保存的筛选预设</span>
        <button
          type="button"
          class="btn quiet sdb-preset-add"
          title="把当前已生效的筛选条件存成预设（同名覆盖）；保存后这里会出现一键按钮"
          @click="openPresetSave"
        ><AppIcon name="plus" :size="14" />保存当前条件</button>
      </template>
      <small v-if="presetNotice" class="sdb-fmuted">{{ presetNotice }}</small>
    </div>

    <!-- ② 已选条件：面板收起时也看得见，点 ✕ 立即摘掉并重查 -->
    <div v-if="summary.length || dirty" class="sdb-fchips">
      <span class="sdb-flabel">已选</span>
      <span
        v-for="chip in summary"
        :key="chip.key"
        class="sdb-chip"
        :title="`${chip.kind}：${chip.text}`"
      >
        <span class="sdb-chip-k">{{ chip.kind }}</span>
        <span class="sdb-chip-name">{{ chip.text }}</span>
        <button type="button" class="sdb-chip-x" :aria-label="`移除${chip.kind}条件`" @click="removeApplied(chip.remove)">✕</button>
      </span>
      <span v-if="!summary.length && dirty" class="sdb-fmuted">草稿里还有未应用的条件</span>
    </div>

    <!-- ③ 面板：三块字段 + 底部应用条（与设置页同一套 .form-grid / .field / .form-foot） -->
    <div v-if="open" class="sdb-fpanel">
      <div class="form-grid">
        <div v-if="showSearch" class="field wide">
          <label>搜索</label>
          <input
            v-model="draft.q"
            type="search"
            class="sdb-qsearch"
            :placeholder="searchPlaceholder"
            aria-label="搜索关键词"
            spellcheck="false"
            @keydown.enter.prevent="applyNow"
          >
          <small class="muted">这一段由本页本地过滤（标题 / 演员名 / 站点名 / 标签名，包含匹配）；回车直接应用</small>
        </div>

        <div class="field wide">
          <label>标签</label>
          <StashdbTagPicker
            v-model:tags="draft.tags"
            v-model:modifier="draft.tagModifier"
            v-model:tag-group="draft.tagGroup"
            :candidates="tagCandidates"
            :placeholder="tagCandidates ? '搜索标签（候选来自该演员的场景）' : '搜索标签（中/英/别名）'"
          />
        </div>

        <div v-if="showStudios" class="field">
          <label>{{ studioLabel }}</label>
          <div class="tabs sdb-modes" role="group" aria-label="工作室筛选方式">
            <button
              type="button"
              class="tab"
              :class="{ active: draft.studioMode === 'none' }"
              @click="setMode('none')"
            >不限</button>
            <button
              type="button"
              class="tab"
              :class="{ active: draft.studioMode === 'studios' }"
              @click="setMode('studios')"
            >具体{{ studioLabel }}</button>
            <button
              v-if="showParent"
              type="button"
              class="tab"
              :class="{ active: draft.studioMode === 'parent' }"
              :disabled="!hasParents"
              :title="hasParents ? '按发行网络（父工作室）筛，包含它旗下的所有站点' : '该演员的工作室没有上级网络'"
              @click="setMode('parent')"
            >整个网络</button>
          </div>

          <StashdbEntityPicker
            v-if="draft.studioMode === 'studios'"
            v-model:selected="draft.studios"
            type="studio"
            :local="studios"
            :placeholder="studioPlaceholder"
          />

          <div v-else-if="draft.studioMode === 'parent'" class="sdb-nets">
            <button
              v-for="net in networks"
              :key="net.id"
              type="button"
              class="sdb-chip is-plain"
              :class="{ 'is-on': draft.parent && draft.parent.id === net.id }"
              :aria-pressed="!!(draft.parent && draft.parent.id === net.id)"
              :title="`${net.name}：${net.studios} 家站点，共 ${net.count} 部`"
              @click="pickNetwork(net)"
            >
              <span class="sdb-chip-name">{{ net.name }}</span>
              <span class="sdb-chip-n">{{ net.count }} 部 · {{ net.studios }} 家</span>
            </button>
          </div>
          <small v-else class="muted">
            不限{{ studioLabel }} = 该演员的全部场景；选「具体{{ studioLabel }}」可多选<span v-if="showParent">，「整个网络」按上级站筛</span>。
          </small>
        </div>

        <div v-if="showLocal" class="field">
          <label>本地库</label>
          <select v-model="draft.localFilter" :disabled="!localEnabled" aria-label="本地库筛选">
            <option value="none">全部（不过滤）</option>
            <option value="hide">隐藏已在库的</option>
            <option value="only">只看已在库的</option>
          </select>
          <small v-if="!localEnabled" class="muted">未开启本地库比对（设置 → StashDB 浏览）</small>
          <small v-else class="muted">按本地索引判断该演员的每部场景在不在库</small>
        </div>

        <div class="field" :class="{ wide: !showStudios }">
          <label>发行日期</label>
          <div class="sdb-daterow">
            <span class="sdb-datefield">
              <span class="sdb-datetag">起</span>
              <input
                v-model="draft.fromText"
                type="text"
                class="sdb-date"
                :class="{ 'is-bad': !range.from.ok }"
                placeholder="年-月-日"
                title="起始日期：可填 年 / 年-月 / 年-月-日（只填年 = 该年 1 月 1 日），也可点日历选到具体某天；留空 = 不限"
                aria-label="发行日期起"
                spellcheck="false"
              >
              <button type="button" class="sdb-cal" title="从日历选择起始日期" aria-label="从日历选择起始日期" @click="openPicker('from')">
                <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
                  <rect x="2.2" y="3.6" width="11.6" height="10.2" rx="1.8" />
                  <path d="M2.2 6.8h11.6M5.6 2.2v2.6M10.4 2.2v2.6" stroke-linecap="round" />
                </svg>
              </button>
              <input ref="pickFrom" type="date" class="sdb-datepicker" aria-hidden="true" tabindex="-1" @change="onPicked('from', $event)">
            </span>
            <span class="sdb-dash">–</span>
            <span class="sdb-datefield">
              <span class="sdb-datetag">止</span>
              <input
                v-model="draft.toText"
                type="text"
                class="sdb-date"
                :class="{ 'is-bad': !range.to.ok }"
                placeholder="年-月-日"
                title="结束日期：可填 年 / 年-月 / 年-月-日（只填年 = 该年 12 月 31 日），也可点日历选到具体某天；留空 = 不限"
                aria-label="发行日期止"
                spellcheck="false"
              >
              <button type="button" class="sdb-cal" title="从日历选择结束日期" aria-label="从日历选择结束日期" @click="openPicker('to')">
                <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
                  <rect x="2.2" y="3.6" width="11.6" height="10.2" rx="1.8" />
                  <path d="M2.2 6.8h11.6M5.6 2.2v2.6M10.4 2.2v2.6" stroke-linecap="round" />
                </svg>
              </button>
              <input ref="pickTo" type="date" class="sdb-datepicker" aria-hidden="true" tabindex="-1" @change="onPicked('to', $event)">
            </span>
            <button
              v-if="draft.fromText || draft.toText"
              type="button"
              class="btn quiet sdb-cleardate"
              title="清空日期输入"
              @click="clearDraftDates"
            >清空</button>
          </div>
          <small v-if="problem" class="error">{{ problem }}</small>
          <small v-else class="muted">当前输入 = {{ rangePreview }} · 可填 年 / 年-月 / 年-月-日</small>
          <small v-if="bothDates" class="muted">起止都填：按整份结果过滤，首屏会慢几秒（之后走缓存）</small>
        </div>
      </div>

      <div class="field wide sdb-preset-manage">
        <label>筛选预设</label>
        <div class="sdb-preset-row">
          <select v-model="presetPick" class="sdb-preset-select" aria-label="已保存的筛选预设" :disabled="!presets.length">
            <option value="">{{ presets.length ? '选择已保存的预设…' : '还没有保存的预设' }}</option>
            <option v-for="preset in presets" :key="preset.name" :value="preset.name">{{ preset.name }}</option>
          </select>
          <button type="button" class="btn" :disabled="!presetPick" title="套用这个预设（会立即重新抓取）" @click="applyPreset(presetPick)">应用</button>
          <button type="button" class="btn quiet" :disabled="!presetPick" title="删除这个预设" @click="removePresetNow">删除</button>
          <span class="sdb-preset-sep" aria-hidden="true"></span>
          <input
            ref="presetNameInput"
            v-model="presetName"
            type="text"
            class="sdb-preset-name"
            placeholder="给当前已生效条件起个名字"
            aria-label="筛选预设名称"
            maxlength="40"
            spellcheck="false"
            @keydown.enter.prevent="savePresetNow"
          >
          <button type="button" class="btn" :disabled="!presetName.trim()" title="把当前已生效的筛选条件存成预设（同名覆盖；筛选卡顶部会出现一键预设按钮）" @click="savePresetNow">保存当前</button>
          <small v-if="presetNotice" class="muted">{{ presetNotice }}</small>
        </div>
        <small class="muted">预设只存筛选条件（不含排序），存在本机；点筛选卡上方的预设按钮即可一键套用</small>
      </div>

      <div class="form-foot sdb-ffoot">
        <small v-if="problem" class="error">{{ problem }}</small>
        <small v-else-if="dirty" class="dirty-hint">待应用：{{ changes.join('、') }}</small>
        <small v-else class="muted">条件与当前结果一致；改完点「应用筛选」才生效</small>
        <div class="actions">
          <button type="button" class="btn quiet" :disabled="!dirty" @click="discard">撤销更改</button>
          <button
            type="button"
            class="btn primary"
            :disabled="!dirty || !!problem"
            title="把这些条件一次性生效并重新抓取"
            @click="applyNow"
          >应用筛选</button>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
/* 只留本组件自己的排版：容器间距、比重、日期输入。chip / 工具条 / 面板骨架在 filters.css。 */
.sdb-pfilter {
  gap: 0;
  margin-bottom: 12px;
}

/* 排序轨道与浏览页吸顶条里那排同款；这一条不需要 .tabs 的底距 */
.sdb-sorttabs {
  flex: 0 1 auto;
  width: max-content;
  max-width: 100%;
}

/* 方向键：页签组末尾的窄格，等宽数字 */
.sdb-dir {
  min-width: 36px;
  margin-left: 2px;
  justify-content: center;
  color: var(--fg);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.sdb-modes {
  flex: none;
  width: max-content;
  max-width: 100%;
}

/* 面板里的「搜索」关键词（TPDB 用；本页本地过滤） */
.sdb-qsearch {
  width: 100%;
}

/* 筛选预设管理行（面板底部）：选择 / 应用 / 删除 / 起名保存，与浏览页「筛选预设」同一套交互 */
.sdb-preset-manage {
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
}

.sdb-preset-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.sdb-preset-select {
  width: auto;
  min-width: 104px;
  flex: none;
}

.sdb-preset-name {
  flex: 1 1 220px;
  width: 220px;
  min-width: 0;
}

.sdb-preset-sep {
  flex: none;
  width: 1px;
  height: 20px;
  background: var(--border);
}

@media (max-width: 640px) {
  .sdb-preset-name {
    flex: 1 1 100%;
    width: 100%;
    min-height: 44px;
    font-size: 16px;
  }
}

.sdb-nets {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.sdb-daterow {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.sdb-dash {
  color: var(--fg-faint);
  font-size: 12px;
}

/* 「起 / 止」小标签：两个空框长得一样，光靠占位符分不出哪端是开始 */
.sdb-datetag {
  flex: none;
  color: var(--fg-muted);
  font-size: 11px;
}

/* 文本框 + 日历按钮：外层做定位锚点，隐藏的原生 date 输入盖在上面当 showPicker() 的落点 */
.sdb-datefield {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
}

.sdb-date {
  width: 104px;
  flex: none;
  text-align: center;
}

/* 占位符是「示例」不是「值」：比全局 placeholder 再淡一档 */
.sdb-date::placeholder { color: var(--fg-faint); }

.sdb-date.is-bad { border-color: var(--bad); }

.sdb-cal {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 37px;
  padding: 0;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface);
  color: var(--fg);
  line-height: 1;
  cursor: pointer;
}

.sdb-cal:hover { border-color: var(--primary); background: var(--surface-2); color: var(--primary); }

.sdb-datepicker {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  min-height: 0;
  padding: 0;
  border: 0;
  opacity: 0;
  pointer-events: none;
  appearance: none;
}

.sdb-cleardate {
  flex: none;
  min-height: 32px;
  padding: 2px 10px;
  font-size: 12px;
}

/* 应用条里的「待应用」用警示色（全局只有 .savebar 里有这层色） */
.sdb-ffoot .dirty-hint { color: var(--warn); }

@media (max-width: 640px) {
  /* 手机：起 / 止 各占一行（390px 放不下「起 – 止」同一行，会留一个孤立的破折号） */
  .sdb-datefield { flex: 1 1 100%; }
  .sdb-dash { display: none; }

  /* 16px 防 iOS 聚焦缩放；最小 104px 刚好容下 2024-12-31 */
  .sdb-date {
    flex: 1 1 auto;
    width: auto;
    min-width: 104px;
    min-height: 44px;
    font-size: 16px;
  }

  .sdb-cal { width: 44px; height: 44px; }
  .sdb-modes { flex-wrap: nowrap; overflow-x: auto; width: 100%; }
  .sdb-cleardate { min-height: 40px; margin-left: auto; }
}
</style>
