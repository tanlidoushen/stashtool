<script setup>
// 自定义媒体库编辑器（与 Stash「已保存筛选器」同口径）。
//
// 交互设计（2026-12 重做）：
//   · 列表 = 一条库一张折叠卡：图标 + 名称 + 库类型 + 条件摘要 + 命中数；
//   · 点开卡片就地展开编辑器（不做抽屉/弹窗），一次只展开一条；
//   · 筛选条件用「条件组」可视化编辑：全部满足 / 任一满足 / 都不满足，
//     组可以嵌套，不需要手写 JSON；认不出的条件（Stash 新增字段等）
//     作为「原始条件」原样保留、可删除但不可误改；
//   · 「从 Stash 导入」在选择面板里逐条带命中数与中文摘要，可全选。
//
// 状态纪律（踩过的坑）：本地 ref + watch(modelValue) 同步 + commit(),
// 不要写成 computed(get→emit 整表)；条件行对象不能跨 commit 复用，
// 每次改动都从树里取当前节点再改。
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import AppIcon from './AppIcon.vue'
import { api } from '../api.js'
import {
  GROUP_OPS, LIBRARY_MODES, MODIFIER_LABELS, SORT_OPTIONS,
  fieldGroupsFor, fieldSpec, filterToTree, groupOpLabel, modeLabel, modeMeta,
  modifiersFor, nodeKey, optionList, summariseTree, treeToFilter,
} from '../library-filter-fields.js'

const props = defineProps({ modelValue: { type: Array, default: () => [] } })
const emit = defineEmits(['update:modelValue', 'refresh'])

const libs = ref([])
const trees = reactive({})        // 库 id -> 条件树（只在展开/编辑时构建）
const probes = reactive({})       // 库 id -> { state, count, samples, error, stale }
const searches = reactive({})     // 条件节点 key -> { text, items, open, loading, active }
const openId = ref('')
const removed = ref('')           // 二次确认删除的库 id

// ---------------------------------------------------------------- 与父表单同步
function normaliseLib(lib) {
  return {
    id: String(lib.id || ''),
    name: String(lib.name || ''),
    mode: lib.mode || 'scenes',
    filter: lib.filter && typeof lib.filter === 'object' ? lib.filter : {},
    find: lib.find && typeof lib.find === 'object' ? lib.find : {},
    source: lib.source ? String(lib.source) : '',
  }
}
function sameList(a, b) {
  return JSON.stringify((a || []).map(normaliseLib)) === JSON.stringify((b || []).map(normaliseLib))
}
watch(() => props.modelValue, value => {
  const next = Array.isArray(value) ? value.map(normaliseLib) : []
  if (sameList(next, libs.value)) return
  libs.value = next
  // 服务器状态变了（导入/撤销/重新载入）：丢弃本地条件树与试算结果
  for (const key of Object.keys(trees)) delete trees[key]
  for (const key of Object.keys(probes)) delete probes[key]
  if (openId.value && !next.some(lib => lib.id === openId.value)) openId.value = ''
}, { immediate: true })

function push(patchFilter) {
  const next = libs.value.map(item => (item.id === patchFilter.id ? { ...item, filter: patchFilter.filter } : item))
  libs.value = next
  emit('update:modelValue', next)
  const probe = probes[patchFilter.id]
  if (probe && probe.state !== 'loading') probe.stale = true
}
function updateLib(lib, patch) {
  libs.value = libs.value.map(item => (item.id === lib.id ? { ...item, ...patch } : item))
  emit('update:modelValue', libs.value)
}
function syncTree(lib) {
  push({ id: lib.id, filter: treeToFilter(treeOf(lib), lib.mode) })
}

// ---------------------------------------------------------------- 条件树
function treeOf(lib) {
  if (!trees[lib.id]) trees[lib.id] = filterToTree(lib.filter, lib.mode)
  return trees[lib.id]
}
const openLib = computed(() => libs.value.find(lib => lib.id === openId.value) || null)
const openTree = computed(() => (openLib.value ? treeOf(openLib.value) : null))

// 树 → 扁平行（带缩进层级与父节点引用），模板里平铺渲染
function flatten(group, depth = 0, out = []) {
  for (const node of group.children || []) {
    if (node.kind === 'group') {
      out.push({ type: 'group', node, parent: group, depth })
      flatten(node, depth + 1, out)
    } else {
      out.push({ type: 'node', node, parent: group, depth })
    }
  }
  return out
}
const openRows = computed(() => (openTree.value ? flatten(openTree.value) : []))
const openFieldGroups = computed(() => fieldGroupsFor(openLib.value ? openLib.value.mode : 'scenes'))
const openEmpty = computed(() => (openTree.value ? Object.keys(treeToFilter(openTree.value, openLib.value?.mode)).length === 0 : true))

function usedKeys(group) {
  return new Set((group.children || []).filter(node => node.kind === 'criterion').map(node => node.key))
}
function pickFreeSpec(mode, used) {
  const flat = fieldGroupsFor(mode).flatMap(group => group.fields)
  return flat.find(spec => !used.has(spec.key)) || null
}
function defaultValue(spec) {
  if (spec.type === 'bool') return true
  if (spec.type === 'enum' || spec.type === 'plain') {
    const first = optionList(spec)[0]
    return first ? first.value : ''
  }
  return ''
}
function newCriterion(spec) {
  return {
    _k: nodeKey(), kind: 'criterion', key: spec.key,
    modifier: modifiersFor(spec.type)[0], value: defaultValue(spec),
    value2: undefined, items: [], values: [], depth: 0, excluded: [],
  }
}
function addCriterion(group) {
  const lib = openLib.value
  if (!lib || !group) return
  const spec = pickFreeSpec(lib.mode, usedKeys(group))
  if (!spec) return
  group.children.push(newCriterion(spec))
  syncTree(lib)
}
function availableOps(group) {
  const used = new Set((group.children || []).filter(node => node.kind === 'group').map(node => node.op))
  return GROUP_OPS.filter(op => !used.has(op.value))
}
// 加分组时优先给「任一满足」：嵌套的 AND 组没有意义（外层本来就全是 AND）
function preferredOp(group) {
  const open = availableOps(group).map(op => op.value)
  return ['OR', 'NOT', 'AND'].find(op => open.includes(op)) || ''
}
function addGroup(group, op = 'OR') {
  const lib = openLib.value
  if (!lib || !group) return
  const node = { _k: nodeKey(), kind: 'group', op, children: [] }
  const spec = pickFreeSpec(lib.mode, usedKeys(group))
  if (spec) node.children.push(newCriterion(spec))
  group.children.push(node)
  syncTree(lib)
}
function removeNode(node, parent) {
  const lib = openLib.value
  if (!lib || !parent) return
  const at = parent.children.indexOf(node)
  if (at >= 0) parent.children.splice(at, 1)
  syncTree(lib)
}
function setOp(group, op) {
  const lib = openLib.value
  if (!lib) return
  group.op = op
  syncTree(lib)
}
function changeField(node, key) {
  const lib = openLib.value
  const spec = fieldSpec(lib.mode, key)
  if (!spec) return
  const fresh = newCriterion(spec)
  Object.assign(node, {
    key, modifier: fresh.modifier, value: fresh.value, value2: undefined,
    items: [], values: [], depth: 0, excluded: [],
  })
  syncTree(lib)
}
function setModifier(node, modifier) {
  const lib = openLib.value
  node.modifier = modifier
  syncTree(lib)
}
function setValue(node, value) {
  const lib = openLib.value
  node.value = value
  syncTree(lib)
}
function setValue2(node, value) {
  const lib = openLib.value
  node.value2 = value
  syncTree(lib)
}
function toggleMulti(node, value) {
  const lib = openLib.value
  const list = Array.isArray(node.values) ? node.values.slice() : []
  const at = list.indexOf(value)
  if (at >= 0) list.splice(at, 1)
  else list.push(value)
  node.values = list
  syncTree(lib)
}
function isMultiOn(node, value) {
  return Array.isArray(node.values) && node.values.includes(value)
}

// ---------------------------------------------------------------- 实体联想
function stateOf(node) {
  return searches[node._k] || null
}
// 注意：searches 是 reactive({})，**必须**从 searches 里取回代理再改。
// 写成 `const state = searches[k] || (searches[k] = {...})` 时，首次创建拿到的是裸对象，
// 异步回调改裸对象不会触发渲染 —— 表现是「搜出 20 项但下拉里显示 0 项」，直到别的更新顺带重渲染。
function ensureSearch(node) {
  if (!searches[node._k]) {
    searches[node._k] = { text: '', items: [], open: false, loading: false, active: 0 }
  }
  return searches[node._k]
}
function searchEntity(node, text) {
  const lib = openLib.value
  const spec = lib ? fieldSpec(lib.mode, node.key) : null
  const state = ensureSearch(node)
  state.text = text
  state.open = true
  state.active = 0
  clearTimeout(state.timer)
  if (!spec || !spec.entity) { state.items = []; return }
  state.timer = setTimeout(async () => {
    state.loading = true
    try {
      const res = await api.lookup(spec.entity, text, 20)
      state.items = rankItems(res.items || [], text)
    } catch {
      state.items = []
    } finally {
      state.loading = false
    }
  }, 220)
}
function addEntity(node, item) {
  const lib = openLib.value
  const label = String((item && (item.name || item.label)) || '').trim()
  const id = item && item.id ? String(item.id) : ''
  if (!label) return
  const list = Array.isArray(node.items) ? node.items : (node.items = [])
  if (!list.some(entry => entry.label === label && String(entry.id || '') === id)) {
    list.push({ id, label })
  }
  const state = searches[node._k]
  if (state) { state.text = ''; state.items = []; state.open = false; state.active = 0 }
  syncTree(lib)
}
// Stash 的 q 是模糊匹配（别名/简介都算），结果里会混进字面不含搜索词的条目：
// 按「完全相同 > 前缀 > 包含 > 其它」重排，同档内保持后端给的作品数排序。
function rankItems(items, query) {
  const q = String(query || '').trim().toLowerCase()
  if (!q) return items
  const score = item => {
    const name = String(item.name || '').toLowerCase()
    if (name === q) return 0
    if (name.startsWith(q)) return 1
    if (name.includes(q)) return 2
    return 3
  }
  return items.map((item, i) => ({ item, i }))
    .sort((a, b) => score(a.item) - score(b.item) || a.i - b.i)
    .map(entry => entry.item)
}

// 已选判断：老库里的条目只有名字没有 id，这时按名字比，别把已选项漏掉
function isPicked(node, item) {
  const label = String((item && (item.name || item.label)) || '').trim()
  const id = item && item.id ? String(item.id) : ''
  return (node.items || []).some(entry => entry.label === label && (!id || !entry.id || String(entry.id) === id))
}
function pickEntity(node, item) {
  if (isPicked(node, item)) removeEntity(node, item)
  else addEntity(node, item)
}
// 把搜索词在名称里标出来，用户才知道这条为什么会被匹配到
function highlight(name, query) {
  const text = String(name || '')
  const needle = String(query || '').trim()
  if (!needle) return [{ text, hit: false }]
  const at = text.toLowerCase().indexOf(needle.toLowerCase())
  if (at < 0) return [{ text, hit: false }]
  return [
    { text: text.slice(0, at), hit: false },
    { text: text.slice(at, at + needle.length), hit: true },
    { text: text.slice(at + needle.length), hit: false },
  ].filter(part => part.text)
}
function removeEntity(node, item) {
  const lib = openLib.value
  const label = String((item && (item.name || item.label)) || '').trim()
  const id = item && item.id ? String(item.id) : ''
  // 下拉里的候选是 lookup 的独立对象，不能只按引用比：同 label（且 id 不冲突）也算同一条
  const list = (node.items || []).slice()
  const at = list.findIndex(entry => entry === item
    || (entry.label === label && (!id || !entry.id || String(entry.id) === id)))
  if (at >= 0) list.splice(at, 1)
  node.items = list
  syncTree(lib)
}
function entityKeydown(event, node) {
  const state = stateOf(node)
  if (!state) return
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    state.open = true
    state.active = Math.min((state.items || []).length - 1, state.active + 1)
    return
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault()
    state.active = Math.max(0, state.active - 1)
    return
  }
  if (event.key === 'Escape') { state.open = false; return }
  if (event.key === 'Enter') {
    event.preventDefault()
    const picked = (state.items || [])[state.active]
    addEntity(node, picked || { label: state.text })
  }
}

// 关闭联想下拉：不走 @blur（点滚动条/拖滚动条会误关），改成「点在下拉和输入框之外」才关
function closeAllDrops(event) {
  const target = event && event.target
  if (target && target.closest && target.closest('.clib-search')) return
  for (const key of Object.keys(searches)) searches[key].open = false
}
onMounted(() => document.addEventListener('pointerdown', closeAllDrops, true))
onBeforeUnmount(() => document.removeEventListener('pointerdown', closeAllDrops, true))
function dateType(value) {
  return !value || /^\d{4}-\d{2}-\d{2}$/.test(String(value)) ? 'date' : 'text'
}

// ---------------------------------------------------------------- 基本字段
function setMode(lib, mode) {
  delete trees[lib.id]
  updateLib(lib, { mode })
  const probe = probes[lib.id]
  if (probe) delete probes[lib.id]
}
function setFind(lib, key, value) {
  const find = { ...(lib.find || {}) }
  if (value === '' || value === undefined) delete find[key]
  else find[key] = value
  updateLib(lib, { find })
}
const sortOptions = computed(() => SORT_OPTIONS[(openLib.value || {}).mode] || SORT_OPTIONS.scenes)

// ---------------------------------------------------------------- 试算
function unitOf(lib) {
  return modeMeta(lib.mode).unit
}
function formatCount(value) {
  return typeof value === 'number' ? value.toLocaleString('zh-CN') : value
}
async function runProbe(lib) {
  if (!lib) return
  probes[lib.id] = { state: 'loading' }
  try {
    const res = await api.previewLibraryFilter({ mode: lib.mode, filter: lib.filter || {} })
    probes[lib.id] = res.error
      ? { state: 'bad', error: res.error }
      : { state: 'ok', count: res.count, samples: res.samples || [] }
  } catch (err) {
    probes[lib.id] = { state: 'bad', error: err.message || '试算失败' }
  }
}

// ---------------------------------------------------------------- 展开/增删
function ensureTree(lib) {
  treeOf(lib)
}
function toggle(lib) {
  if (openId.value === lib.id) { openId.value = ''; return }
  openId.value = lib.id
  ensureTree(lib)
  removed.value = ''
  if (!probes[lib.id]) runProbe(lib)
}
function add() {
  let n = 1
  while (libs.value.some(row => row.id === `clib-${n}`)) n += 1
  const lib = { id: `clib-${n}`, name: '', mode: 'scenes', filter: {}, find: {}, source: '' }
  libs.value = [...libs.value, lib]
  emit('update:modelValue', libs.value)
  trees[lib.id] = filterToTree({}, 'scenes')
  openId.value = lib.id
  removed.value = ''
}
function askRemove(lib) {
  removed.value = lib.id
}
function doRemove(lib) {
  const next = libs.value.filter(row => row.id !== lib.id)
  libs.value = next
  emit('update:modelValue', next)
  delete trees[lib.id]
  delete probes[lib.id]
  if (openId.value === lib.id) openId.value = ''
  removed.value = ''
}
function summaryOf(lib) {
  return summariseTree(filterToTree(lib.filter, lib.mode), lib.mode, 3)
}

// ---------------------------------------------------------------- 导入已保存筛选器
const importOpen = ref(false)
const importLoading = ref(false)
const importError = ref('')
const importNotice = ref(null)
const importing = ref(false)
const savedFilters = ref([])
const picked = ref([])

const importable = computed(() => savedFilters.value.filter(item => item.supported))
const selectableIds = computed(() =>
  importable.value.filter(item => !(item.imported || []).length).map(item => String(item.id)))
const allPicked = computed(() =>
  selectableIds.value.length > 0 && picked.value.length === selectableIds.value.length)

async function openImport() {
  importOpen.value = true
  importNotice.value = null
  importError.value = ''
  if (savedFilters.value.length) return
  await loadSavedFilters()
}
async function loadSavedFilters() {
  importLoading.value = true
  importError.value = ''
  try {
    const res = await api.savedFilters(true)
    savedFilters.value = res.items || []
    picked.value = selectableIds.value.slice()
  } catch (err) {
    importError.value = err.message || '读取已保存筛选器失败'
  } finally {
    importLoading.value = false
  }
}
function importSummary(item) {
  if (item.supported && item.filter && Object.keys(item.filter).length) {
    return summariseTree(filterToTree(item.filter, item.library_mode), item.library_mode, 4).join('；')
  }
  return (item.summary || []).join('；')
}
function togglePick(id) {
  const key = String(id)
  picked.value = picked.value.includes(key)
    ? picked.value.filter(item => item !== key)
    : [...picked.value, key]
}
function toggleAll() {
  picked.value = allPicked.value ? [] : selectableIds.value.slice()
}
async function runImport() {
  if (!picked.value.length) return
  importing.value = true
  importNotice.value = null
  importError.value = ''
  try {
    const res = await api.importSavedFilters({ ids: picked.value })
    const list = (res.libraries || []).map(normaliseLib)
    libs.value = list
    emit('update:modelValue', list)
    // 导入会立即写盘：让设置页重读这一项，避免「撤销」把刚导入的库删掉
    emit('refresh')
    for (const key of Object.keys(trees)) delete trees[key]
    for (const key of Object.keys(probes)) delete probes[key]
    importNotice.value = { created: res.created || [], skipped: res.skipped || [] }
    picked.value = []
    savedFilters.value = []
    await loadSavedFilters()
  } catch (err) {
    importError.value = err.message || '导入失败'
  } finally {
    importing.value = false
  }
}

const emptyNames = computed(() => libs.value.filter(lib => !String(lib.name || '').trim()))
const emptyFilters = computed(() => libs.value.filter(lib => !Object.keys(lib.filter || {}).length))
</script>

<template>
  <div class="clib">
    <div class="clib-bar">
      <div class="clib-bar-copy">
        <strong>{{ libs.length }} 个自定义媒体库</strong>
        <small class="muted">排在上面的库会先出现在客户端的媒体库列表里；筛选条件由 Stash 在服务端执行。</small>
      </div>
      <div class="actions">
        <button type="button" class="btn ghost" @click="openImport">
          <AppIcon name="download" :size="14" />从 Stash 导入
        </button>
        <button type="button" class="btn primary" @click="add">
          <AppIcon name="plus" :size="14" />新建媒体库
        </button>
      </div>
    </div>

    <!-- 导入面板 -->
    <section v-if="importOpen" class="clib-import">
      <header class="clib-import-head">
        <div>
          <strong>Stash 已保存筛选器</strong>
          <small class="muted">
            已选 {{ picked.length }} / 可选 {{ selectableIds.length }} · 勾选后一次性导入为媒体库，命中数是实时试算的结果。
          </small>
        </div>
        <div class="actions">
          <button type="button" class="btn ghost" :disabled="importLoading" @click="loadSavedFilters">
            <AppIcon name="refresh" :size="14" />刷新
          </button>
          <button type="button" class="btn ghost" :disabled="!selectableIds.length" @click="toggleAll">
            {{ allPicked ? '全不选' : '全选' }}
          </button>
          <button type="button" class="btn primary" :disabled="importing || !picked.length" @click="runImport">
            {{ importing ? '正在导入…' : `导入所选（${picked.length}）` }}
          </button>
          <button type="button" class="btn ghost" @click="importOpen = false">关闭</button>
        </div>
      </header>
      <p v-if="importLoading" class="clib-note muted">正在读取 Stash 已保存筛选器并试算命中数…</p>
      <p v-else-if="importError" class="clib-note bad">{{ importError }}</p>
      <p v-else-if="!savedFilters.length" class="clib-note muted">Stash 里还没有已保存筛选器。先在 Stash 的筛选面板保存一条再回来。</p>
      <ul v-else class="clib-import-list">
        <li v-for="item in savedFilters" :key="item.id"
            :class="['clib-import-item',
                     { locked: !item.supported || (item.imported || []).length,
                       picked: picked.includes(String(item.id)) }]">
          <label class="clib-import-row">
            <input v-if="item.supported && !(item.imported || []).length" type="checkbox"
                   :checked="picked.includes(String(item.id))" @change="togglePick(item.id)" />
            <span v-else class="clib-import-mark">
              <AppIcon :name="item.supported ? 'check' : 'alert-circle'" :size="14" />
            </span>
            <span class="clib-import-icon"><AppIcon :name="modeMeta(item.library_mode || 'scenes').icon" :size="15" /></span>
            <span class="clib-import-main">
              <span class="clib-import-name">{{ item.name || `筛选器 ${item.id}` }}</span>
              <span class="clib-import-meta">
                <span class="tag">{{ item.supported ? modeLabel(item.library_mode) : '不支持' }}</span>
                <span v-if="item.count !== null && item.count !== undefined" class="clib-import-count">命中 {{ formatCount(item.count) }}</span>
                <span v-if="item.sort_only" class="tag soft">仅排序</span>
                <span v-if="(item.imported || []).length" class="clib-import-flag">
                  已导入为「{{ item.imported.map(x => x.name).join('」「') }}」
                </span>
                <span v-else-if="!item.supported" class="clib-import-flag bad">{{ item.reason }}</span>
              </span>
              <small v-if="importSummary(item)" class="clib-import-summary">{{ importSummary(item) }}</small>
            </span>
          </label>
        </li>
      </ul>
      <div v-if="importNotice" class="clib-import-notice">
        <p v-if="importNotice.created.length">
          <strong>已创建 {{ importNotice.created.length }} 个媒体库：</strong>
          {{ importNotice.created.map(x => `${x.name}（${modeLabel(x.mode)}${x.count !== null && x.count !== undefined ? '，命中 ' + formatCount(x.count) : ''}）`).join('、') }}
        </p>
        <p v-if="importNotice.skipped.length" class="bad">
          <strong>跳过 {{ importNotice.skipped.length }} 条：</strong>
          {{ importNotice.skipped.map(x => `${x.name}（${x.reason}）`).join('、') }}
        </p>
        <p class="muted">导入会立即写入服务器配置并加入媒体库顺序；表单里其它未保存的修改仍按「保存」提交。</p>
      </div>
    </section>

    <!-- 媒体库列表 -->
    <div v-if="libs.length" class="clib-list">
      <article v-for="lib in libs" :key="lib.id" :class="['clib-card', { open: openId === lib.id }]">
        <div class="clib-summary" role="button" tabindex="0"
             @click="toggle(lib)" @keydown.enter.prevent="toggle(lib)" @keydown.space.prevent="toggle(lib)">
          <span class="clib-icon" :class="`mode-${lib.mode}`">
            <AppIcon :name="modeMeta(lib.mode).icon" :size="16" />
          </span>
          <span class="clib-main">
            <span class="clib-name">
              <strong :class="{ faint: !String(lib.name || '').trim() }">{{ lib.name || '未命名媒体库' }}</strong>
              <span class="tag">{{ modeLabel(lib.mode) }}</span>
              <span v-if="lib.source" class="tag soft">来自筛选器</span>
            </span>
            <span class="clib-chips">
              <span v-if="!summaryOf(lib).length" class="clib-chip muted">整库 · 无筛选条件</span>
              <span v-for="(chip, i) in summaryOf(lib)" :key="i" class="clib-chip">{{ chip }}</span>
            </span>
          </span>
          <span v-if="openId !== lib.id && probes[lib.id] && probes[lib.id].state === 'ok'" class="clib-hit">
            命中 {{ formatCount(probes[lib.id].count) }}
          </span>
          <span class="clib-chev"><AppIcon :name="openId === lib.id ? 'chevron-down' : 'chevron-right'" :size="15" /></span>
        </div>

        <div v-if="openId === lib.id" class="clib-body">
          <div class="clib-fields">
            <label class="clib-field clib-field-name">
              <span>媒体库名称</span>
              <input :value="lib.name" type="text" placeholder="例如：VR 视频"
                     @input="updateLib(lib, { name: $event.target.value })" />
            </label>
            <div class="clib-field clib-field-mode">
              <span>库类型</span>
              <div class="clib-seg">
                <button v-for="mode in LIBRARY_MODES" :key="mode.value" type="button" class="clib-seg-btn"
                        :class="{ on: lib.mode === mode.value }" :title="mode.unit"
                        @click="setMode(lib, mode.value)">
                  <AppIcon :name="mode.icon" :size="14" />{{ mode.label }}
                </button>
              </div>
            </div>
            <label class="clib-field">
              <span>默认排序</span>
              <select :value="(lib.find || {}).sort || ''" @change="setFind(lib, 'sort', $event.target.value)">
                <option value="">跟随客户端</option>
                <option v-for="opt in sortOptions" :key="opt[0]" :value="opt[0]">{{ opt[1] }}</option>
              </select>
            </label>
            <div class="clib-field clib-field-dir">
              <span>方向</span>
              <div class="clib-seg">
                <button type="button" class="clib-seg-btn" :class="{ on: ((lib.find || {}).direction || 'DESC') === 'DESC' }"
                        @click="setFind(lib, 'direction', 'DESC')">降序</button>
                <button type="button" class="clib-seg-btn" :class="{ on: (lib.find || {}).direction === 'ASC' }"
                        @click="setFind(lib, 'direction', 'ASC')">升序</button>
              </div>
            </div>
          </div>

          <div class="clib-filter">
            <div class="clib-filter-head">
              <div class="clib-filter-copy">
                <strong>筛选条件</strong>
                <small class="muted">
                  根级条件之间是「{{ groupOpLabel(openTree.op) }}」关系；条件组内的关系由各组自己的按钮决定。
                </small>
              </div>
              <div class="clib-seg">
                <button v-for="op in GROUP_OPS" :key="op.value" type="button" class="clib-seg-btn"
                        :class="{ on: openTree.op === op.value }" :title="op.hint"
                        @click="setOp(openTree, op.value)">{{ op.label }}</button>
              </div>
            </div>

            <p v-if="openEmpty" class="clib-empty-line">
              <AppIcon name="info" :size="14" />
              没有条件 = 整个库（只用来给它一个不同的默认排序）。加一条条件就会变成筛选库。
            </p>

            <div class="clib-rows">
              <template v-for="row in openRows" :key="row.node._k">
                <!-- 嵌套条件组 -->
                <div v-if="row.type === 'group'" class="clib-row clib-row-group"
                     :class="{ nested: row.depth > 0 }" :style="{ '--depth': row.depth }">
                  <span class="clib-group-label">
                    <AppIcon name="layers" :size="13" />条件组 · {{ row.node.children.length }} 项
                  </span>
                  <div class="clib-seg">
                    <button v-for="op in GROUP_OPS" :key="op.value" type="button" class="clib-seg-btn"
                            :class="{ on: row.node.op === op.value }" :title="op.hint"
                            @click="setOp(row.node, op.value)">{{ op.label }}</button>
                  </div>
                  <span class="clib-row-tail">
                    <button type="button" class="btn ghost clib-mini" title="在这个组里再加一条条件"
                            @click="addCriterion(row.node)">
                      <AppIcon name="plus" :size="12" />条件
                    </button>
                    <button v-if="preferredOp(row.node)" type="button" class="btn ghost clib-mini"
                            @click="addGroup(row.node, preferredOp(row.node))">
                      <AppIcon name="plus" :size="12" />子分组
                    </button>
                    <button type="button" class="btn ghost clib-mini danger" title="删除这个条件组（含组内条件）"
                            @click="removeNode(row.node, row.parent)">
                      删除条件组
                    </button>
                  </span>
                </div>

                <!-- 认不出的条件：原样保留 -->
                <div v-else-if="row.node.kind === 'raw'" class="clib-row clib-row-raw"
                     :class="{ nested: row.depth > 0 }" :style="{ '--depth': row.depth }">
                  <span class="clib-group-label warn"><AppIcon name="alert-circle" :size="13" />原始条件</span>
                  <code class="clib-raw-key">{{ row.node.key }}</code>
                  <span class="clib-raw-note muted">这条条件来自导入的筛选器，界面上不能可视化编辑，会原样保留。</span>
                  <span class="clib-row-tail">
                    <button type="button" class="btn ghost clib-mini danger" @click="removeNode(row.node, row.parent)">
                      <AppIcon name="x" :size="12" />删除
                    </button>
                  </span>
                </div>

                <!-- 单条条件 -->
                <div v-else class="clib-row clib-cond" :class="{ nested: row.depth > 0 }" :style="{ '--depth': row.depth }">
                  <select class="clib-cond-field" :value="row.node.key"
                          @change="changeField(row.node, $event.target.value)">
                    <optgroup v-for="group in openFieldGroups" :key="group.label" :label="group.label">
                      <option v-for="spec in group.fields" :key="spec.key" :value="spec.key"
                              :disabled="spec.key !== row.node.key && usedKeys(row.parent).has(spec.key)">
                        {{ spec.label }}
                      </option>
                    </optgroup>
                  </select>
                  <select class="clib-cond-mod" :value="row.node.modifier"
                          @change="setModifier(row.node, $event.target.value)">
                    <option v-for="mod in modifiersFor((fieldSpec(lib.mode, row.node.key) || {}).type)"
                            :key="mod" :value="mod">{{ MODIFIER_LABELS[mod] || mod }}</option>
                  </select>

                  <template v-if="(fieldSpec(lib.mode, row.node.key) || {}).type === 'entity'">
                    <span class="clib-value clib-entity">
                      <span v-for="item in row.node.items || []" :key="(item.id || '') + ':' + item.label" class="clib-chip solid">
                        {{ item.label }}
                        <button type="button" :aria-label="`移除 ${item.label}`" @click="removeEntity(row.node, item)">×</button>
                      </span>
                      <span class="clib-search">
                        <AppIcon name="search" :size="13" />
                        <input :value="(stateOf(row.node) || {}).text || ''" type="text"
                               :placeholder="`搜索${(fieldSpec(lib.mode, row.node.key) || {}).label || '选项'}，回车按名字添加`"
                               @focus="searchEntity(row.node, (stateOf(row.node) || {}).text || '')"
                               @input="searchEntity(row.node, $event.target.value)"
                               @keydown="entityKeydown($event, row.node)" />
                        <span v-if="stateOf(row.node) && stateOf(row.node).open" class="clib-drop">
                          <span class="clib-drop-head">
                            <template v-if="stateOf(row.node).loading">正在搜索…</template>
                            <template v-else>
                              <template v-if="stateOf(row.node).text">匹配「<b>{{ stateOf(row.node).text }}</b>」</template>
                              <template v-else>全部</template>
                              <span class="clib-drop-n">· {{ (stateOf(row.node).items || []).length }} 项</span>
                            </template>
                          </span>
                          <span class="clib-drop-list">
                            <button v-for="(item, i) in stateOf(row.node).items" :key="item.id" type="button"
                                    :class="{ active: i === stateOf(row.node).active,
                                              picked: isPicked(row.node, item),
                                              empty: item.count === 0 }"
                                    @mousedown.prevent="pickEntity(row.node, item)">
                              <span class="clib-drop-mark">
                                <AppIcon v-if="isPicked(row.node, item)" name="check" :size="13" :stroke-width="2.4" />
                              </span>
                              <span class="clib-drop-name">
                                <template v-for="(part, pi) in highlight(item.name, stateOf(row.node).text)" :key="pi">
                                  <mark v-if="part.hit">{{ part.text }}</mark><template v-else>{{ part.text }}</template>
                                </template>
                              </span>
                              <span v-if="item.count !== undefined" class="clib-drop-count" title="库内作品数">{{ formatCount(item.count) }}</span>
                            </button>
                            <template v-if="!stateOf(row.node).loading && !(stateOf(row.node).items || []).length">
                              <span class="clib-drop-empty">没有匹配项</span>
                              <button v-if="stateOf(row.node).text" type="button" class="clib-drop-add"
                                      @mousedown.prevent="addEntity(row.node, { label: stateOf(row.node).text })">
                                <AppIcon name="plus" :size="13" />按名字添加「{{ stateOf(row.node).text }}」
                              </button>
                            </template>
                          </span>
                          <span class="clib-drop-foot">
                            <span class="clib-kbd">↑↓ 选择 · Enter 添加/取消 · Esc 关闭</span>
                            <span class="clib-touch">点一项添加 · 再点一次取消 · 点空白处关闭</span>
                          </span>
                        </span>
                      </span>
                    </span>
                  </template>

                  <template v-else-if="(fieldSpec(lib.mode, row.node.key) || {}).type === 'enum' && (fieldSpec(lib.mode, row.node.key) || {}).multi">
                    <span class="clib-value clib-entity">
                      <button v-for="opt in optionList(fieldSpec(lib.mode, row.node.key))" :key="opt.value" type="button"
                              class="clib-chip" :class="{ solid: isMultiOn(row.node, opt.value) }"
                              @click="toggleMulti(row.node, opt.value)">{{ opt.label }}</button>
                    </span>
                  </template>

                  <template v-else-if="(fieldSpec(lib.mode, row.node.key) || {}).type === 'plain'">
                    <select class="clib-value" :value="String(row.node.value ?? '')" @change="setValue(row.node, $event.target.value)">
                      <option value="">（选择）</option>
                      <option v-for="opt in optionList(fieldSpec(lib.mode, row.node.key))" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
                    </select>
                  </template>

                  <template v-else-if="(fieldSpec(lib.mode, row.node.key) || {}).type === 'enum'">
                    <select class="clib-value" :value="row.node.value || ''" @change="setValue(row.node, $event.target.value)">
                      <option value="">（选择）</option>
                      <option v-for="opt in optionList(fieldSpec(lib.mode, row.node.key))" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
                    </select>
                  </template>

                  <template v-else-if="(fieldSpec(lib.mode, row.node.key) || {}).type === 'bool'">
                    <select class="clib-value" :value="row.node.value === false || row.node.value === 'false' ? 'false' : 'true'"
                            @change="setValue(row.node, $event.target.value === 'true')">
                      <option value="true">是</option>
                      <option value="false">否</option>
                    </select>
                  </template>

                  <template v-else-if="row.node.modifier === 'IS_NULL' || row.node.modifier === 'NOT_NULL'">
                    <span class="clib-value clib-value-none muted">无需填值</span>
                  </template>

                  <template v-else-if="(fieldSpec(lib.mode, row.node.key) || {}).type === 'number' || (fieldSpec(lib.mode, row.node.key) || {}).type === 'duration'">
                    <input class="clib-value" :value="row.node.value" type="number" step="any"
                           :placeholder="(fieldSpec(lib.mode, row.node.key) || {}).hint || '数值'"
                           @input="setValue(row.node, $event.target.value)" />
                    <template v-if="row.node.modifier === 'BETWEEN' || row.node.modifier === 'NOT_BETWEEN'">
                      <span class="clib-tilde">~</span>
                      <input class="clib-value" :value="row.node.value2" type="number" step="any" placeholder="上限"
                             @input="setValue2(row.node, $event.target.value)" />
                    </template>
                  </template>

                  <template v-else-if="(fieldSpec(lib.mode, row.node.key) || {}).type === 'date'">
                    <input class="clib-value" :value="row.node.value" :type="dateType(row.node.value)"
                           @input="setValue(row.node, $event.target.value)" />
                    <template v-if="row.node.modifier === 'BETWEEN' || row.node.modifier === 'NOT_BETWEEN'">
                      <span class="clib-tilde">~</span>
                      <input class="clib-value" :value="row.node.value2" :type="dateType(row.node.value2)"
                             @input="setValue2(row.node, $event.target.value)" />
                    </template>
                  </template>

                  <template v-else>
                    <input class="clib-value" :value="row.node.value" type="text"
                           :placeholder="(fieldSpec(lib.mode, row.node.key) || {}).hint || '值'"
                           @input="setValue(row.node, $event.target.value)" />
                    <template v-if="row.node.modifier === 'BETWEEN' || row.node.modifier === 'NOT_BETWEEN'">
                      <span class="clib-tilde">~</span>
                      <input class="clib-value" :value="row.node.value2" type="text" placeholder="上限"
                             @input="setValue2(row.node, $event.target.value)" />
                    </template>
                  </template>

                  <span class="clib-row-tail">
                    <button type="button" class="clib-del" title="删除这条筛选条件"
                            @click="removeNode(row.node, row.parent)">
                      <AppIcon name="trash" :size="12" />删除条件
                    </button>
                  </span>
                </div>
              </template>
            </div>

            <div class="clib-filter-foot">
              <button type="button" class="btn ghost" @click="addCriterion(openTree)">
                <AppIcon name="plus" :size="13" />添加条件
              </button>
              <button v-if="preferredOp(openTree)" type="button" class="btn ghost"
                      title="条件组可以再嵌套一层「任一满足 / 都不满足」"
                      @click="addGroup(openTree, preferredOp(openTree))">
                <AppIcon name="layers" :size="13" />添加条件组
              </button>
              <span class="clib-foot-spacer" />
              <span v-if="probes[lib.id] && probes[lib.id].state === 'loading'" class="clib-probe muted">正在试算…</span>
              <span v-else-if="probes[lib.id] && probes[lib.id].state === 'ok'" class="clib-probe ok">
                <AppIcon name="check-circle" :size="14" />命中 {{ formatCount(probes[lib.id].count) }} {{ unitOf(lib) }}
              </span>
              <span v-else-if="probes[lib.id] && probes[lib.id].state === 'bad'" class="clib-probe bad">
                <AppIcon name="alert-circle" :size="14" />Stash 不接受这组条件：{{ probes[lib.id].error }}
              </span>
              <button type="button" class="btn ghost" :disabled="(probes[lib.id] || {}).state === 'loading'"
                      @click="runProbe(lib)">
                <AppIcon name="refresh" :size="13" />{{ (probes[lib.id] || {}).state === 'ok' ? '重新试算' : '试算命中' }}
              </button>
            </div>
            <p v-if="probes[lib.id] && probes[lib.id].stale" class="clib-stale muted">条件已修改，点「重新试算」看最新命中数。</p>
            <p v-if="probes[lib.id] && (probes[lib.id].samples || []).length" class="clib-samples muted">
              例如：{{ probes[lib.id].samples.slice(0, 3).join(' · ') }}
            </p>
          </div>

          <footer class="clib-card-foot">
            <small class="muted">
              <template v-if="lib.source">来自 Stash 已保存筛选器 #{{ lib.source }}，可继续在这里微调。</template>
              <template v-else>改动随设置页的「保存」一起提交。</template>
            </small>
            <span class="clib-foot-actions">
              <template v-if="removed === lib.id">
                <span class="clib-confirm">删除后客户端会立即少一个媒体库</span>
                <button type="button" class="btn danger" @click="doRemove(lib)">确认删除</button>
                <button type="button" class="btn ghost" @click="removed = ''">取消</button>
              </template>
              <button v-else type="button" class="btn ghost danger" @click="askRemove(lib)">
                <AppIcon name="trash" :size="14" />删除这个媒体库
              </button>
            </span>
          </footer>
        </div>
      </article>
    </div>

    <div v-else class="clib-placeholder">
      <span class="clib-placeholder-icon"><AppIcon name="filter" :size="20" /></span>
      <div>
        <strong>还没有自定义媒体库</strong>
        <small class="muted">按标签、演员、评分、分辨率、路径…圈出一个库；也可以直接导入 Stash 里已保存的筛选器。</small>
      </div>
    </div>

    <p v-if="emptyNames.length" class="clib-warn">
      <AppIcon name="alert-circle" :size="14" />有 {{ emptyNames.length }} 个媒体库还没填名称，保存时会校验。
    </p>
    <p v-else-if="emptyFilters.length" class="clib-note muted">
      有 {{ emptyFilters.length }} 个库没有筛选条件（等于整个库，只用于不同的默认排序）。
    </p>
  </div>
</template>
