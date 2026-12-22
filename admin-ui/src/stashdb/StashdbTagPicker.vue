<script setup>
// 标签选择器：搜索下拉（本地中文/别名优先，云端兜底看配置）+ 已选 chips +
// 收藏标签 + modifier 三态（全部包含 / 任一 / 排除）。
// 两种用法：
// - 不给 props（浏览页）：直接读写 useStashdbView 的草稿单例（页面只读 store 的约定）；
// - 给 `tags` / `modifier`（演员详情页的页内筛选）：走 v-model，不碰浏览页的草稿。
//
// 收藏的读写规则（2026-12 重做）：不再「只能回搜索框里点星」——
// - 已选 chip 上有 ☆/★：选中的标签一点就收藏 / 取消收藏；
// - 收藏行每颗 chip 上带 ✕：直接取消收藏，不用再去搜一遍同名标签；
// - 收藏行常驻（空时给一行说明），否则没人知道这里还能收藏。
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from '../api'
import {
  draft, draftAddTag, draftRemoveTag, draftToggleTagGroup, state, TAG_MODIFIERS,
} from './useStashdbView'

const props = defineProps({
  tags: { type: Array, default: null },
  modifier: { type: String, default: '' },
  // 本地候选（TPDB 演员页这类「标签只来自该数据源、没有远端搜索」的场景）：
  // 给了数组就只在候选里本地过滤，不再打 `tag-search`，也不显示收藏行。
  candidates: { type: Array, default: null },
  placeholder: { type: String, default: '搜索标签（中/英/别名）' },
  // 筛选的「标签组」条件（受控模式，详情页筛选卡用；浏览页读写草稿 draft.tagGroup）
  tagGroup: { type: String, default: '' },
})
const emit = defineEmits(['update:tags', 'update:modifier', 'update:tagGroup'])

const MODIFIER_LABELS = { ALL: '全部包含', OR: '任一', EXCLUDE: '排除' }

// 筛选面板可用的标签组（来自「⚙ 语料」配置；本地候选模式 TPDB 不显示）
const groups = computed(() => (
  localMode.value ? [] : (state.tagGroups || [])
))
const groupKey = computed(() => (
  localMode.value ? '' : (controlled.value ? String(props.tagGroup || '') : String(draft.tagGroup || ''))
))

function groupMeta(g) {
  const n = Array.isArray(g && g.tagIds) ? g.tagIds.length : 0
  const mode = String((g && g.tagMatch) || 'OR').toUpperCase() === 'AND' ? '全部' : '任一'
  return `${n} 个 · ${mode}`
}

function groupTitle(g) {
  const label = (g && (g.label || g.name || g.key)) || ''
  return `${groupKey.value === g.key ? '点击移出' : '点击按标签组筛选'}：${label}（${groupMeta(g)}）`
}

function pickGroup(g) {
  if (!g || !g.key) return
  if (controlled.value) {
    const next = groupKey.value === g.key ? '' : g.key
    emit('update:tagGroup', next)
    if (next) emit('update:tags', [])   // 与单个标签互斥
    return
  }
  draftToggleTagGroup(g.key)
}

// 受控（演员详情页）时用 props，否则回到浏览页的草稿
const controlled = computed(() => Array.isArray(props.tags))
// 本地候选模式（TPDB）：候选由调用方给（含条数），搜索只在本地过滤
const localMode = computed(() => Array.isArray(props.candidates))
const picked = computed(() => (controlled.value ? props.tags : draft.tags))
const currentModifier = computed(() => (
  controlled.value ? (props.modifier || 'ALL') : draft.tagModifier
))

function addPicked(tag) {
  if (!tag || !tag.id) return
  if (picked.value.some((t) => t.id === tag.id)) return
  const next = [...picked.value, { id: tag.id, name: tag.name || tag.id }]
  if (controlled.value) {
    if (groupKey.value) emit('update:tagGroup', '')   // 选单个标签 → 移出标签组
    emit('update:tags', next)
  } else {
    draftAddTag(next[next.length - 1])
  }
}

function removePicked(id) {
  if (controlled.value) emit('update:tags', picked.value.filter((t) => t.id !== id))
  else draftRemoveTag(id)
}

function setModifier(value) {
  if (controlled.value) emit('update:modifier', value)
  else draft.tagModifier = value
}

const query = ref('')
const results = ref([])
const enabled = ref(true)
const open = ref(false)
const loading = ref(false)
const active = ref(0)
const favs = ref([])
const favBusyId = ref('')
let timer = 0
let seq = 0

const mods = TAG_MODIFIERS.map((value) => ({ value, label: MODIFIER_LABELS[value] }))

/** 结果条目的显示名：中文名优先，其次英文/原名（旧代理的展示口径）。 */
function tagLabel(tag) {
  if (!tag) return ''
  return tag.zh || tag.en || tag.orig || tag.name || ''
}

function tagSubLabel(tag) {
  const parts = []
  if (tag.zh && tag.en) parts.push(tag.en)
  if (tag.aliases && tag.aliases.length) parts.push(`别名 ${tag.aliases.slice(0, 3).join(' / ')}`)
  if (tag.mapped === false) parts.push('未映射到 Stash')
  return parts.join(' · ')
}

function chipLabel(tag) {
  const found = results.value.find((r) => r.id === tag.id)
  if (tag.name) return tag.name
  if (found) return tagLabel(found)
  return String(tag.id || '').slice(0, 8)
}

/** 本地候选过滤：空关键词给「按条数倒序的前 30 个」，有关键词按名字/别名包含匹配。 */
function searchLocal() {
  const q = query.value.trim().toLowerCase()
  const all = (props.candidates || []).filter((tag) => tag && tag.id)
  const matched = q
    ? all.filter((tag) => {
      const names = [tag.name, tag.zh, tag.en, ...(tag.aliases || [])].filter(Boolean)
      return names.some((name) => String(name).toLowerCase().includes(q))
    })
    : all
  results.value = matched.slice(0, 30)
  active.value = 0
  open.value = true
}

async function search() {
  if (localMode.value) {
    searchLocal()
    return
  }
  const q = query.value.trim()
  if (!q) {
    results.value = []
    return
  }
  const mine = ++seq
  loading.value = true
  try {
    const data = await api.stashdbSearchTags(q, 30)
    if (mine !== seq) return          // 只认最后一次输入的结果，避免回填乱序
    enabled.value = data && data.enabled !== false
    results.value = (data && data.results) || []
    active.value = 0
    open.value = true
  } catch {
    if (mine !== seq) return
    results.value = []
    enabled.value = false
  } finally {
    if (mine === seq) loading.value = false
  }
}

function onInput() {
  open.value = true
  window.clearTimeout(timer)
  timer = window.setTimeout(search, 220)
}

function pick(tag) {
  addPicked({ id: tag.id, name: tagLabel(tag) })
  query.value = ''
  results.value = []
  open.value = false
}

function chooseFirst() {
  if (open.value && results.value.length) pick(results.value[active.value] || results.value[0])
  else search()
}

function move(step) {
  if (!results.value.length) return
  open.value = true
  const size = results.value.length
  active.value = (active.value + step + size) % size
}

function closeSoon() {
  window.setTimeout(() => { open.value = false }, 120)
}

function isPicked(id) {
  return picked.value.some((t) => t.id === id)
}

function hasFav(id) {
  return favs.value.some((f) => f.id === id)
}

async function loadFavs() {
  try {
    const data = await api.stashdbFavTags()
    favs.value = (data && data.tags) || []
  } catch {
    favs.value = []
  }
}

async function setFav(id, name, favorite) {
  if (!id || favBusyId.value) return
  favBusyId.value = id
  try {
    const data = favorite
      ? await api.stashdbAddFavTag(id, name || '')
      : await api.stashdbRemoveFavTag(id)
    favs.value = (data && data.tags) || favs.value
  } catch {
    /* 收藏只是便利功能，失败不打断筛选 */
  } finally {
    favBusyId.value = ''
  }
}

function toggleFav(tag) {
  if (!tag || !tag.id) return
  const id = tag.id
  const name = tagLabel(tag) || id
  setFav(id, name, !hasFav(id))
}

/** 收藏行点 ✕：只取消收藏，不动已选条件 */
function unfav(fav) {
  setFav(fav.id, fav.name, false)
}

function pickFav(fav) {
  if (isPicked(fav.id)) {
    removePicked(fav.id)
    return
  }
  addPicked({ id: fav.id, name: fav.name })
}

const selectedCount = computed(() => picked.value.length)

onMounted(() => {
  if (localMode.value) searchLocal()
  else loadFavs()
})
onBeforeUnmount(() => window.clearTimeout(timer))
</script>

<template>
  <div class="sdb-tagpicker">
    <div class="sdb-tag-search">
      <input
        v-model="query"
        type="search"
        class="sdb-tag-input"
        :placeholder="placeholder"
        autocomplete="off"
        spellcheck="false"
        @input="onInput"
        @focus="open = localMode ? true : results.length > 0"
        @blur="closeSoon"
        @keydown.enter.prevent="chooseFirst"
        @keydown.down.prevent="move(1)"
        @keydown.up.prevent="move(-1)"
        @keydown.esc="open = false"
      >
      <span v-if="loading" class="sdb-tag-hint">搜索中…</span>
      <ul v-if="open && results.length" class="sdb-tag-menu">
        <li
          v-for="(tag, index) in results"
          :key="tag.id"
          :class="['sdb-tag-option', { 'is-active': index === active }]"
          @mousedown.prevent="pick(tag)"
          @mouseenter="active = index"
        >
          <span class="sdb-tag-name">{{ tagLabel(tag) }}</span>
          <small v-if="tagSubLabel(tag)" class="sdb-tag-sub">{{ tagSubLabel(tag) }}</small>
          <span v-if="tag.sceneCount" class="sdb-tag-count">{{ tag.sceneCount }}</span>
          <button
            v-if="!localMode"
            class="sdb-tag-star"
            type="button"
            :class="{ 'is-fav': hasFav(tag.id) }"
            :aria-pressed="hasFav(tag.id)"
            :title="hasFav(tag.id) ? '取消收藏标签' : '收藏标签'"
            :disabled="favBusyId === tag.id"
            @mousedown.prevent.stop
            @click.stop="toggleFav(tag)"
          >{{ hasFav(tag.id) ? '★' : '☆' }}</button>
        </li>
      </ul>
      <div v-else-if="open && (localMode || query.trim()) && !loading" class="sdb-tag-empty">
        {{ localMode ? '没有匹配的标签（候选来自该演员的场景）' : (enabled ? '没有匹配的标签' : '本地标签库没有启用（需先在设置里填 Stash 连接）') }}
      </div>
    </div>

    <!-- 标签组（筛选）：复用「⚙ 语料」里配置的标签组；单选，与单个标签互斥 -->
    <div v-if="groups.length" class="sdb-tag-grouprow" role="group" aria-label="筛选标签组">
      <span class="sdb-flabel">标签组</span>
      <span
        v-for="g in groups"
        :key="'g-' + g.key"
        class="sdb-chip sdb-chip-split"
        :class="{ 'is-on': groupKey === g.key }"
      >
        <button
          type="button"
          class="sdb-chip-main"
          :title="groupTitle(g)"
          @click="pickGroup(g)"
        >
          <span class="sdb-chip-name">{{ g.label || g.name || g.key }}</span>
          <span class="sdb-group-meta">{{ groupMeta(g) }}</span>
        </button>
        <button
          v-if="groupKey === g.key"
          type="button"
          class="sdb-chip-x"
          title="移出标签组条件"
          @click="pickGroup(g)"
        >✕</button>
      </span>
    </div>
    <p v-if="groupKey" class="sdb-group-hint">
      标签组与单个标签二选一：再点别的标签组会替换；选单个标签会自动移出标签组。
    </p>

    <!-- 已选条件：★ 收藏（一点即存）/ ✕ 移出筛选 -->
    <div v-if="selectedCount" class="sdb-tag-picked">
      <span class="sdb-flabel">已选 {{ selectedCount }}</span>
      <span
        v-for="tag in picked"
        :key="tag.id"
        class="sdb-chip sdb-chip-split"
        :title="tag.id"
      >
        <button
          v-if="!localMode"
          type="button"
          class="sdb-chip-fav"
          :class="{ 'is-fav': hasFav(tag.id) }"
          :aria-pressed="hasFav(tag.id)"
          :title="hasFav(tag.id) ? '取消收藏这个标签' : '收藏这个标签'"
          :disabled="favBusyId === tag.id"
          @click="toggleFav({ id: tag.id, name: chipLabel(tag) })"
        >{{ hasFav(tag.id) ? '★' : '☆' }}</button>
        <span class="sdb-chip-name">{{ chipLabel(tag) }}</span>
        <button type="button" class="sdb-chip-x" title="移出筛选" @click="removePicked(tag.id)">✕</button>
      </span>
    </div>

    <!-- 收藏标签：点 chip 加入/移出筛选，点 ✕ 直接取消收藏（本地候选模式没有收藏概念） -->
    <div v-if="!localMode" class="sdb-tag-favrow">
      <span class="sdb-flabel">收藏标签</span>
      <span
        v-for="fav in favs"
        :key="fav.id"
        class="sdb-chip sdb-chip-split"
        :class="{ 'is-on': isPicked(fav.id) }"
      >
        <button
          type="button"
          class="sdb-chip-main"
          :title="isPicked(fav.id) ? '点击移出筛选' : '点击加入筛选'"
          @click="pickFav(fav)"
        >
          <span class="sdb-chip-star" aria-hidden="true">★</span>
          <span class="sdb-chip-name">{{ fav.name || fav.id }}</span>
        </button>
        <button
          type="button"
          class="sdb-chip-x"
          title="取消收藏"
          :disabled="favBusyId === fav.id"
          @click="unfav(fav)"
        >✕</button>
      </span>
      <span v-if="!favs.length" class="sdb-fmuted">
        还没有收藏标签：搜索结果里点 ☆，或在已选标签上点 ☆
      </span>
    </div>

    <div v-if="selectedCount" class="sdb-tag-mod">
      <span class="sdb-flabel">标签组合</span>
      <div class="tabs" role="group" aria-label="标签组合方式">
        <button
          v-for="mod in mods"
          :key="mod.value"
          type="button"
          class="tab"
          :class="{ active: currentModifier === mod.value }"
          :aria-pressed="currentModifier === mod.value"
          @click="setModifier(mod.value)"
        >{{ mod.label }}</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.sdb-tagpicker { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.sdb-tag-search { position: relative; min-width: 0; }
.sdb-tag-input { width: 100%; }
.sdb-tag-hint {
  position: absolute; right: 10px; top: 9px;
  color: var(--fg-faint); font-size: 11px; pointer-events: none;
}
.sdb-tag-menu {
  position: absolute; z-index: 30; left: 0; right: 0; top: calc(100% + 4px);
  max-height: 320px; overflow-y: auto; margin: 0; padding: 4px; list-style: none;
  border: 1px solid var(--border); border-radius: 10px;
  background: var(--surface); box-shadow: var(--shadow-float);
}
.sdb-tag-option {
  display: grid; grid-template-columns: minmax(0, 1fr) auto auto; align-items: center;
  gap: 8px; padding: 7px 8px; border-radius: 7px; cursor: pointer;
}
.sdb-tag-option.is-active { background: var(--primary-soft); }
/* 显式落格：别名跨列时用 grid-column: 1 / -2 会把计数和星挤到第二行，
   星星按钮再被撑成整行宽（字形居中漂在行中间，点哪儿都是收藏）。 */
.sdb-tag-name {
  grid-column: 1; grid-row: 1;
  overflow: hidden; color: var(--fg); font-size: 12px; font-weight: 550;
  text-overflow: ellipsis; white-space: nowrap;
}
.sdb-tag-sub {
  grid-column: 1; grid-row: 2;
  overflow: hidden; color: var(--fg-muted); font-size: 10px;
  text-overflow: ellipsis; white-space: nowrap;
}
.sdb-tag-count {
  grid-column: 2; grid-row: 1;
  color: var(--fg-faint); font-size: 10px; font-variant-numeric: tabular-nums;
}
.sdb-tag-star {
  grid-column: 3; grid-row: 1; justify-self: end;
  width: 26px; height: 26px; min-width: 26px; min-height: 26px; padding: 0;
  border: 1px solid transparent; border-radius: 6px;
  color: var(--fg-faint); background: transparent; font-size: 13px; line-height: 1;
}
.sdb-tag-star.is-fav { color: var(--warn); }
.sdb-tag-star:hover { border-color: var(--border); background: var(--surface-2); }
.sdb-tag-empty {
  position: absolute; z-index: 30; left: 0; right: 0; top: calc(100% + 4px);
  padding: 10px; border: 1px solid var(--border); border-radius: 10px;
  color: var(--fg-muted); background: var(--surface); font-size: 12px;
  box-shadow: var(--shadow-float);
}
.sdb-tag-picked, .sdb-tag-favrow, .sdb-tag-mod, .sdb-tag-grouprow {
  display: flex; flex-wrap: wrap; align-items: center; gap: 6px; min-width: 0;
}
/* 空收藏时的说明：跟 chip 同一行基线，不撑高 */
.sdb-tag-favrow .sdb-fmuted { line-height: 1.5; }
/* 标签组 chip 里的「N 个 · 任一」小字：不要压掉主名 */
.sdb-group-meta { margin-left: 5px; font-size: 10.5px; font-weight: 400; opacity: .78; }
.sdb-group-hint { margin: 0; color: var(--fg-faint); font-size: 11px; line-height: 1.5; }

@media (max-width: 640px) {
  .sdb-tag-input { font-size: 16px; }

  /* 触控目标 34px 就够：44px 会把矩形 chip 撑成大气泡（手机上最突兀的就是它） */
  .sdb-tag-star { width: 34px; height: 34px; min-width: 34px; min-height: 34px; }
}
</style>
