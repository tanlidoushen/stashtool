<script setup>
// 演员 / 工作室选择器（docs/90 §20）：输入名字 → 下拉结果 → 点一下加入筛选；再点一下移出。
// 两种数据来源：
// - `local` 给了就用本地候选（演员详情页：只列该演员出演过的 N 家工作室，带作品数）；
// - 没给就走 `/admin/api/stashdb/entity-search` 打上游（浏览页的演员 / 工作室条件）。
// 输入框同时接受 UUID / 详情页链接：后端看到 UUID 就按 id 精确反查，芯片里是真实名字。
import { computed, onBeforeUnmount, ref } from 'vue'
import { api } from '../api'

const props = defineProps({
  type: { type: String, default: 'performer' },        // performer | studio
  selected: { type: Array, default: () => [] },        // [{ id, name, count, parentName }]
  local: { type: Array, default: null },               // 本地候选（给了就不打上游）
  placeholder: { type: String, default: '' },
})

const emit = defineEmits(['update:selected'])

const query = ref('')
const open = ref(false)
const loading = ref(false)
const results = ref([])
const active = ref(0)
let timer = 0
let seq = 0

const localMode = computed(() => Array.isArray(props.local))
const typeLabel = computed(() => (props.type === 'studio' ? '工作室' : '演员'))
const pool = computed(() => (props.local || []).filter((item) => item && item.id))
const selectedIds = computed(() => new Set(props.selected.map((item) => String(item.id))))

function matches(item, needle) {
  const name = String(item.name || '').toLowerCase()
  const parent = String(item.parentName || '').toLowerCase()
  const aliases = Array.isArray(item.aliases) ? item.aliases.join(' ').toLowerCase() : ''
  return name.includes(needle) || parent.includes(needle) || aliases.includes(needle)
}

function countOf(item) {
  const value = item.sceneCount ?? item.count ?? 0
  return Number(value) || 0
}

/** 本地候选：空查询按作品数排前列，有查询就按名字/父级/别名过滤。 */
const localRows = computed(() => {
  if (!localMode.value) return []
  const needle = query.value.trim().toLowerCase()
  let rows = pool.value
  if (needle) rows = rows.filter((item) => matches(item, needle))
  else rows = [...rows].sort((a, b) => countOf(b) - countOf(a)
    || String(a.name || '').localeCompare(String(b.name || '')))
  return rows.slice(0, needle ? 40 : 24)
})

const localMatches = computed(() => {
  if (!localMode.value) return 0
  const needle = query.value.trim().toLowerCase()
  if (!needle) return pool.value.length
  return pool.value.filter((item) => matches(item, needle)).length
})

const rows = computed(() => (localMode.value ? localRows.value : results.value))

function isSelected(id) {
  return selectedIds.value.has(String(id))
}

async function search() {
  if (localMode.value) return
  const term = query.value.trim()
  if (!term) {
    results.value = []
    return
  }
  const mine = ++seq
  loading.value = true
  try {
    const data = await api.stashdbEntitySearch(props.type, term, 12)
    if (mine !== seq) return
    results.value = (data && data.results) || []
    active.value = 0
    open.value = true
  } catch {
    if (mine !== seq) return
    results.value = []
  } finally {
    if (mine === seq) loading.value = false
  }
}

function onInput() {
  open.value = true
  if (localMode.value) return
  window.clearTimeout(timer)
  timer = window.setTimeout(search, 260)
}

function onFocus() {
  open.value = true
  if (!localMode.value && !results.value.length && query.value.trim()) search()
}

function closeSoon() {
  window.setTimeout(() => { open.value = false }, 120)
}

function toggle(item) {
  if (!item || !item.id) return
  const id = String(item.id)
  const exists = isSelected(id)
  const next = exists
    ? props.selected.filter((row) => String(row.id) !== id)
    : [...props.selected, {
      id,
      name: item.name || id,
      count: countOf(item),
      parentName: item.parentName || '',
    }]
  emit('update:selected', next)
  if (!exists) {
    query.value = ''
    results.value = []
    open.value = false
  }
}

function remove(id) {
  emit('update:selected', props.selected.filter((item) => String(item.id) !== String(id)))
}

function chooseFirst() {
  if (open.value && rows.value.length) toggle(rows.value[active.value] || rows.value[0])
  else search()
}

function move(step) {
  if (!rows.value.length) return
  open.value = true
  const size = rows.value.length
  active.value = (active.value + step + size) % size
}

onBeforeUnmount(() => window.clearTimeout(timer))
</script>

<template>
  <div class="sdb-ep">
    <div class="sdb-ep-search">
      <input
        v-model="query"
        type="search"
        class="sdb-ep-input"
        :placeholder="placeholder || (local ? `搜索${typeLabel}（本页候选）` : `搜索${typeLabel}名字，或粘贴 ID / 链接`)"
        :aria-label="`搜索${typeLabel}`"
        autocomplete="off"
        spellcheck="false"
        @input="onInput"
        @focus="onFocus"
        @blur="closeSoon"
        @keydown.enter.prevent="chooseFirst"
        @keydown.down.prevent="move(1)"
        @keydown.up.prevent="move(-1)"
        @keydown.esc="open = false"
      >
      <span v-if="loading" class="sdb-ep-loading">搜索中…</span>

      <ul v-if="open && rows.length" class="sdb-ep-menu">
        <li
          v-for="(item, index) in rows"
          :key="item.id"
          class="sdb-ep-option"
          :class="{ 'is-active': index === active, 'is-picked': isSelected(item.id) }"
          @mousedown.prevent="toggle(item)"
          @mouseenter="active = index"
        >
          <span class="sdb-ep-name">
            {{ item.name || item.id }}
            <span v-if="item.parentName" class="sdb-ep-parent">· {{ item.parentName }}</span>
          </span>
          <span v-if="item.genderIcon" class="sdb-ep-gender" aria-hidden="true">{{ item.genderIcon }}</span>
          <span v-if="countOf(item)" class="sdb-ep-count">{{ countOf(item) }} 部</span>
          <span v-if="isSelected(item.id)" class="sdb-ep-check" aria-hidden="true">✓</span>
        </li>
      </ul>

      <div v-else-if="open && query.trim() && !loading" class="sdb-ep-empty">
        {{ localMode ? `本页候选里没有匹配的${typeLabel}` : `没有匹配的${typeLabel}（也可以直接粘 ID / 详情页链接）` }}
      </div>
    </div>

    <p v-if="localMode" class="sdb-ep-hint">
      <template v-if="query.trim()">匹配 {{ localMatches }} 家（点一下加入筛选）</template>
      <template v-else>共 {{ pool.length }} 家，按作品数先列前 24 家；输入名字可继续筛选</template>
    </p>

    <div v-if="selected.length" class="sdb-ep-picked">
      <span class="sdb-ep-picked-label">已选 {{ selected.length }}</span>
      <span
        v-for="item in selected"
        :key="item.id"
        class="sdb-ep-chip"
        :title="item.parentName ? `${item.name} · ${item.parentName}` : item.id"
      >
        {{ item.name }}
        <em v-if="item.count" class="sdb-ep-chip-n">{{ item.count }}</em>
        <button type="button" class="sdb-ep-x" title="移除" @click="remove(item.id)">✕</button>
      </span>
    </div>
  </div>
</template>

<style scoped>
.sdb-ep { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.sdb-ep-search { position: relative; min-width: 0; }
.sdb-ep-input { width: 100%; }
.sdb-ep-loading {
  position: absolute; right: 10px; top: 9px;
  color: var(--fg-faint); font-size: 11px; pointer-events: none;
}
.sdb-ep-menu {
  position: absolute; z-index: 30; left: 0; right: 0; top: calc(100% + 4px);
  max-height: 320px; overflow-y: auto; margin: 0; padding: 4px; list-style: none;
  border: 1px solid var(--border); border-radius: 10px;
  background: var(--surface); box-shadow: var(--shadow-float);
}
.sdb-ep-option {
  display: grid; grid-template-columns: minmax(0, 1fr) auto auto auto;
  align-items: center; gap: 8px; padding: 7px 8px; border-radius: 7px; cursor: pointer;
}
.sdb-ep-option.is-active { background: var(--primary-soft); }
.sdb-ep-option.is-picked .sdb-ep-name { color: var(--primary); }
.sdb-ep-name {
  overflow: hidden; color: var(--fg); font-size: 12px; font-weight: 550;
  text-overflow: ellipsis; white-space: nowrap;
}
.sdb-ep-parent { color: var(--fg-muted); font-weight: 400; font-size: 11px; }
.sdb-ep-gender { color: var(--fg-muted); font-size: 11px; }
.sdb-ep-count { color: var(--fg-faint); font-size: 10px; font-variant-numeric: tabular-nums; }
.sdb-ep-check { color: var(--primary); font-size: 12px; }
.sdb-ep-empty {
  position: absolute; z-index: 30; left: 0; right: 0; top: calc(100% + 4px);
  padding: 10px; border: 1px solid var(--border); border-radius: 10px;
  color: var(--fg-muted); background: var(--surface); font-size: 12px;
  box-shadow: var(--shadow-float);
}
.sdb-ep-hint { margin: 0; color: var(--fg-faint); font-size: 11px; }
.sdb-ep-picked { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; min-width: 0; }
.sdb-ep-picked-label { flex: none; color: var(--fg-muted); font-size: 11px; }
.sdb-ep-chip {
  display: inline-flex; align-items: center; gap: 4px; max-width: 260px;
  padding: 3px 4px 3px 9px; border: 1px solid var(--border); border-radius: 8px;
  color: var(--fg); background: var(--surface-2); font-size: 12px;
}
.sdb-ep-chip-n {
  color: var(--fg-faint); font-size: 10px; font-style: normal; font-variant-numeric: tabular-nums;
}
.sdb-ep-x {
  min-width: 22px; min-height: 22px; padding: 0; border: 0; border-radius: 6px;
  color: var(--fg-muted); background: transparent; font-size: 10px; line-height: 1;
}
.sdb-ep-x:hover { color: var(--bad); background: var(--bad-soft); }

@media (max-width: 640px) {
  .sdb-ep-input { font-size: 16px; min-height: 44px; }
  .sdb-ep-option { min-height: 42px; }
  .sdb-ep-x { min-width: 34px; min-height: 34px; }
}
</style>
