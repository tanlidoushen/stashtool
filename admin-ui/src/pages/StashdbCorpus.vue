<script setup>
// StashDB 语料与抓取页（docs/91）：语料组列表 / 新建与编辑（标签组 + 周期 + 开关）/ 进度 / 全局定时。
// 数据全来自服务端（离开页面抓取照样跑）；打开时轮询，抓取中 4 秒一次。
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
import { push } from '../router'
import AppIcon from '../components/AppIcon.vue'

const status = ref(null)        // GET /quick-tags 原样
const loading = ref(false)
const error = ref('')
const notice = ref('')

// 标签展示信息：stashdb tag id → {id, zh, en, sceneCount}
const tagInfo = ref({})

// 删除确认：{ [key]: 'ask' }
const deleting = reactive({})

// 全局设置（定时开关 / 默认周期 / 磁盘上限）
const gform = reactive({
  schedule: true,
  syncPreset: '',
  syncCustom: '',
  reconcilePreset: '',
  reconcileCustom: '',
  diskMB: 5120,
})
const gsaved = ref('')
const gSaving = ref(false)
const globalError = ref('')

// 编辑器（新建 / 编辑共用）
const editorOpen = ref(false)
const editor = reactive({
  mode: 'create',
  key: '',
  label: '',
  tagIds: [],
  tagMatch: 'OR',
  schedule: true,
  enabled: true,
  syncPreset: '',
  syncCustom: '',
  reconcilePreset: '',
  reconcileCustom: '',
  maxItems: 300000,
})
const original = ref({})
const editorError = ref('')
const saving = ref(false)

// 标签搜索
const query = ref('')
const results = ref([])
const searching = ref(false)
const searchInput = ref(null)
const activeResult = ref(0)   // 键盘上下键高亮的结果下标（与 StashdbTagPicker 同款）
let searchTimer = null

const SYNC_PRESETS = [
  { value: '', label: '不自动（仅手动）' },
  { value: '0 * * * *', label: '每 1 小时' },
  { value: '0 */2 * * *', label: '每 2 小时' },
  { value: '0 */4 * * *', label: '每 4 小时' },
  { value: '0 */6 * * *', label: '每 6 小时' },
  { value: '0 */8 * * *', label: '每 8 小时' },
  { value: '0 */12 * * *', label: '每 12 小时' },
  { value: '0 3 * * *', label: '每天 03:00' },
]
const RECONCILE_PRESETS = [
  { value: '', label: '不自动（仅手动）' },
  { value: '0 3 * * *', label: '每天 03:00' },
  { value: '0 3 */3 * *', label: '每 3 天 03:00' },
  { value: '0 3 */7 * *', label: '每 7 天 03:00' },
  { value: '0 3 */10 * *', label: '每 10 天 03:00' },
  { value: '0 3 * * 0', label: '每周日 03:00' },
]

const tags = computed(() => (status.value && status.value.tags) || [])
const disk = computed(() => (status.value && status.value.disk) || { bytes: 0, limitBytes: 0 })
const anySyncing = computed(() => tags.value.some((t) => t.syncing))
const readyCount = computed(() => tags.value.filter((t) => t.ready).length)
const diskPct = computed(() => {
  const d = disk.value
  if (!d.limitBytes || d.limitBytes <= 0) return 0
  return Math.min(100, Math.round((Number(d.bytes) || 0) / d.limitBytes * 100))
})

// ---------------------------------------------------------------- 工具

function tagsOf(t) {
  if (!t) return []
  if (Array.isArray(t.tagIds) && t.tagIds.length) return t.tagIds
  return t.tagId ? [t.tagId] : []
}

function matchOf(t) {
  return String((t && t.tagMatch) || 'OR').toUpperCase() === 'AND' ? 'AND' : 'OR'
}

function fmtBytes(bytes) {
  const n = Number(bytes) || 0
  if (n <= 0) return '0 B'
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(0)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function fmtTime(ts) {
  const n = Number(ts) || 0
  if (!n) return '—'
  const d = new Date(n * 1000)
  const now = new Date()
  const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
  if (d.toDateString() === now.toDateString()) return hm
  const md = `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
  return `${md} ${hm}`
}

function fmtCount(n) {
  return Number(n || 0).toLocaleString('en-US')
}

function tagLabel(id) {
  const info = tagInfo.value[id]
  if (info && (info.zh || info.en)) return info.zh || info.en
  return String(id || '').slice(0, 8)
}

function tagSub(id) {
  const info = tagInfo.value[id]
  if (info && info.zh && info.en && info.en !== info.zh) return info.en
  return ''
}

function visibleTagIds(t) {
  return tagsOf(t).slice(0, 8)
}

function hiddenTagCount(t) {
  return Math.max(0, tagsOf(t).length - 8)
}

function rowState(t) {
  if (t.syncing) return { cls: 'warn', text: '抓取中' }
  if (t.error) return { cls: 'bad', text: t.over_limit ? '已清理' : '失败' }
  if (!t.enabled) return { cls: 'soft', text: '已停用' }
  if (!t.ready) return { cls: 'soft', text: '未就绪' }
  if (!t.schedule) return { cls: 'soft', text: '一次性' }
  if (gform.schedule === false) return { cls: 'soft', text: '定时已关' }
  return { cls: 'ok', text: '就绪' }
}

function progressText(t) {
  const p = t.progress || {}
  if (!t.syncing || !p.phase) return ''
  if (p.phase === 'inc') return `扫描第 ${p.pages || 0} 页 · 已追写 ${p.changed || 0} 条`
  const fetched = Number(p.fetched) || 0
  const total = Number(p.total) || 0
  const pct = total ? Math.min(100, Math.round(fetched / total * 100)) : 0
  const rate = Number(p.rate) || 0
  const left = rate > 0 && total > fetched ? Math.ceil((total - fetched) / rate) : 0
  return `已抓 ${fmtCount(fetched)} / ${fmtCount(total)}（${pct}%）` +
    (rate ? ` · ${rate} 条/秒` : '') + (left ? ` · 约 ${left} 秒` : '')
}

// ---------------------------------------------------------------- 周期选项

function resolveCron(preset, custom) {
  return preset === 'custom' ? String(custom || '').trim() : preset
}

function cronError(preset, custom, label) {
  if (preset !== 'custom') return ''
  const text = String(custom || '').trim()
  if (!text) return `${label}：请填 cron 表达式，或把选项改回「不自动」`
  if (text.split(/\s+/).length !== 5) return `${label}：cron 需要 5 个字段（分 时 日 月 周）`
  return ''
}

function cronLabel(cron, presets) {
  const text = String(cron || '').trim()
  if (!text) return '不自动'
  const hit = presets.find((p) => p.value === text)
  return hit ? hit.label : text
}

function setCron(target, prefix, cron, presets) {
  const text = String(cron || '').trim()
  const known = presets.some((p) => p.value === text)
  target[prefix + 'Preset'] = known ? text : 'custom'
  target[prefix + 'Custom'] = known ? '' : text
}

// ---------------------------------------------------------------- 读取 / 轮询

let timer = null
let infoInflight = false

function rememberTagInfo(rows) {
  if (!rows || !rows.length) return
  const next = { ...tagInfo.value }
  let changed = false
  rows.forEach((row) => {
    if (!row || !row.id) return
    const prev = next[row.id] || {}
    const merged = {
      id: row.id,
      zh: row.zh || prev.zh || '',
      en: row.en || prev.en || '',
      sceneCount: Number(row.sceneCount) || Number(prev.sceneCount) || 0,
    }
    if (merged.zh !== prev.zh || merged.en !== prev.en || merged.sceneCount !== prev.sceneCount) {
      next[row.id] = merged
      changed = true
    }
  })
  if (changed) tagInfo.value = next
}

async function ensureTagInfo(ids) {
  const missing = Array.from(new Set((ids || []).filter((id) => id && !tagInfo.value[id])))
  if (!missing.length || infoInflight) return
  infoInflight = true
  try {
    const next = { ...tagInfo.value }
    // 分批请求：大标签组（实测 146 个）一次塞进查询串会顶到 URL 长度上限
    for (let start = 0; start < missing.length; start += 80) {
      const chunk = missing.slice(start, start + 80)
      const data = await api.stashdbTagsByIds(chunk)
      const rows = (data && data.results) || []
      rows.forEach((row) => {
        if (row && row.id) next[row.id] = row
      })
    }
    // 未返回的也占位，避免每次轮询重复请求
    missing.forEach((id) => {
      if (!next[id]) next[id] = { id, zh: '', en: '', sceneCount: 0 }
    })
    tagInfo.value = next
  } catch {
    // 名字回显是增强信息，失败不影响列表与编辑
  } finally {
    infoInflight = false
  }
}

function globalKey() {
  return JSON.stringify({
    schedule: !!gform.schedule,
    syncCron: resolveCron(gform.syncPreset, gform.syncCustom),
    reconcileCron: resolveCron(gform.reconcilePreset, gform.reconcileCustom),
    diskMB: Number(gform.diskMB) || 0,
  })
}

const gDirty = computed(() => gsaved.value !== '' && globalKey() !== gsaved.value)

function applyGlobal(data) {
  const d = (data && data.defaults) || {}
  gform.schedule = data ? data.schedule !== false : true
  setCron(gform, 'sync', d.syncCron || '', SYNC_PRESETS)
  setCron(gform, 'reconcile', d.reconcileCron || '', RECONCILE_PRESETS)
  const limit = data && data.disk ? Number(data.disk.limitBytes) || 0 : 0
  gform.diskMB = Math.round(limit / (1024 * 1024))
  gsaved.value = globalKey()
}

async function load(quiet = false) {
  if (!quiet) loading.value = true
  try {
    const data = await api.stashdbQuickTags()
    status.value = data
    if (data && (gsaved.value === '' || !gDirty.value)) applyGlobal(data)
    const ids = []
    ;(data && data.tags ? data.tags : []).forEach((t) => {
      tagsOf(t).forEach((id) => ids.push(id))
    })
    ensureTagInfo(ids)
    error.value = ''
  } catch (e) {
    error.value = e.message || String(e)
  } finally {
    loading.value = false
  }
}

function startTimer() {
  stopTimer()
  timer = setInterval(() => load(true), anySyncing.value ? 4000 : 15000)
}

function stopTimer() {
  if (timer) clearInterval(timer)
  timer = null
}

onMounted(async () => {
  await load()
  startTimer()
  window.addEventListener('keydown', onGlobalKeydown)
})

onBeforeUnmount(() => {
  stopTimer()
  if (searchTimer) clearTimeout(searchTimer)
  window.removeEventListener('keydown', onGlobalKeydown)
  document.body.style.overflow = ''
})

watch(anySyncing, () => { startTimer() })

watch(editorOpen, (open) => {
  document.body.style.overflow = open ? 'hidden' : ''
})

function onGlobalKeydown(event) {
  if (event.key === 'Escape' && editorOpen.value) {
    event.preventDefault()
    closeEditor()
  }
}

// ---------------------------------------------------------------- 全局设置

async function saveGlobal() {
  globalError.value = ''
  notice.value = ''
  const err = cronError(gform.syncPreset, gform.syncCustom, '默认增量周期') ||
    cronError(gform.reconcilePreset, gform.reconcileCustom, '默认对账周期')
  if (err) { globalError.value = err; return }
  const diskMB = gform.diskMB === '' || gform.diskMB === null ? NaN : Number(gform.diskMB)
  if (!Number.isFinite(diskMB) || diskMB < 0) {
    globalError.value = '磁盘上限必须是不小于 0 的整数（0 = 不限制）'
    return
  }
  gSaving.value = true
  try {
    await api.stashdbQuickSettings({
      schedule: !!gform.schedule,
      syncCron: resolveCron(gform.syncPreset, gform.syncCustom),
      reconcileCron: resolveCron(gform.reconcilePreset, gform.reconcileCustom),
      diskMB: Math.round(diskMB),
    })
    gsaved.value = globalKey()
    notice.value = '全局设置已保存'
    await load(true)
  } catch (e) {
    globalError.value = e.message || String(e)
  } finally {
    gSaving.value = false
  }
}

// ---------------------------------------------------------------- 行操作

const busyKey = ref('')

async function act(fn, okText = '') {
  error.value = ''
  notice.value = ''
  try {
    await fn()
    if (okText) notice.value = okText
    await load(true)
  } catch (e) {
    error.value = e.message || String(e)
  }
}

async function runSync(t, full) {
  busyKey.value = t.key
  try {
    await act(() => api.stashdbQuickSync(t.key, full), full ? '已开始全量重抓' : '已开始增量')
  } finally {
    busyKey.value = ''
  }
}

async function cancelRun(t) {
  busyKey.value = t.key
  try {
    await act(() => api.stashdbQuickCancel(t.key), '已取消（保留上一份语料）')
  } finally {
    busyKey.value = ''
  }
}

async function removeTag(t, purge) {
  busyKey.value = t.key
  try {
    await act(() => api.stashdbQuickDelete(t.key, purge),
      purge ? '已删除语料与文件' : '已移出定时（语料保留）')
    deleting[t.key] = ''
  } finally {
    busyKey.value = ''
  }
}

// ---------------------------------------------------------------- 编辑器

function openCreate() {
  const d = (status.value && status.value.defaults) || {}
  editor.mode = 'create'
  editor.key = ''
  editor.label = ''
  editor.tagIds = []
  editor.tagMatch = 'OR'
  editor.schedule = true
  editor.enabled = true
  setCron(editor, 'sync', d.syncCron || '0 */8 * * *', SYNC_PRESETS)
  setCron(editor, 'reconcile', d.reconcileCron || '0 3 * * *', RECONCILE_PRESETS)
  editor.maxItems = Number(d.maxItems) || 300000
  original.value = {}
  editorError.value = ''
  query.value = ''
  results.value = []
  editorOpen.value = true
  nextTick(() => { if (searchInput.value) searchInput.value.focus() })
}

function openEdit(t) {
  editor.mode = 'edit'
  editor.key = t.key
  editor.label = t.label || t.name || ''
  editor.tagIds = tagsOf(t).slice()
  editor.tagMatch = matchOf(t)
  editor.schedule = t.schedule !== false
  editor.enabled = t.enabled !== false
  setCron(editor, 'sync', t.syncCron || '', SYNC_PRESETS)
  setCron(editor, 'reconcile', t.reconcileCron || '', RECONCILE_PRESETS)
  editor.maxItems = Number(t.maxItems) || 300000
  original.value = {
    tagIds: editor.tagIds.slice().sort().join(','),
    tagMatch: editor.tagMatch,
  }
  editorError.value = ''
  query.value = ''
  results.value = []
  editorOpen.value = true
  ensureTagInfo(editor.tagIds)
  nextTick(() => { if (searchInput.value) searchInput.value.focus() })
}

function closeEditor() {
  if (saving.value) return
  editorOpen.value = false
  editorError.value = ''
}

const tagsChanged = computed(() => {
  if (editor.mode !== 'edit' || !original.value.tagIds) return false
  return original.value.tagIds !== editor.tagIds.slice().sort().join(',') ||
    original.value.tagMatch !== editor.tagMatch
})

const autoName = computed(() => {
  const list = editor.tagIds
  if (!list.length) return ''
  if (list.length === 1) return tagLabel(list[0])
  return `${tagLabel(list[0])} 等${list.length}个`
})

function normaliseResult(item) {
  return {
    id: item.id || '',
    localId: item.localId || '',
    zh: item.zh || item.name || item.orig || item.en || '',
    en: item.orig || item.en || (item.name && item.name !== item.zh ? item.name : ''),
    sceneCount: Number(item.sceneCount) || 0,
  }
}

watch(query, (value) => {
  if (searchTimer) clearTimeout(searchTimer)
  activeResult.value = 0
  const term = String(value || '').trim()
  if (!term) { results.value = []; searching.value = false; return }
  searchTimer = setTimeout(async () => {
    searching.value = true
    try {
      const data = await api.stashdbSearchTags(term, 12)
      const rows = ((data && data.results) || []).map(normaliseResult)
      results.value = rows
      activeResult.value = 0
      rememberTagInfo(rows.filter((row) => row.id))
    } catch (e) {
      editorError.value = e.message || String(e)
      results.value = []
    } finally {
      searching.value = false
    }
  }, 260)
})

/** 上下键在「有 StashDB 映射」的结果间移动（无映射的禁用行直接跳过）。 */
function moveResult(step) {
  const rows = results.value
  if (!rows.length) return
  let i = activeResult.value
  for (let n = 0; n < rows.length; n += 1) {
    i = (i + step + rows.length) % rows.length
    if (rows[i] && rows[i].id) {
      activeResult.value = i
      nextTick(() => {
        const el = document.querySelector('.corpus-results .corpus-res.is-active')
        if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' })
      })
      return
    }
  }
}

/** 回车：加入/移除当前高亮的结果（没有高亮就取第一条可用的）。 */
function chooseActiveResult() {
  const rows = results.value
  if (!rows.length) return
  const hit = rows[activeResult.value] && rows[activeResult.value].id
    ? rows[activeResult.value]
    : rows.find((row) => row && row.id)
  if (hit) toggleDraftTag(hit)
}

/** 搜索框里的 Esc：有输入先清空（关掉结果），空输入才关对话框（别让 Esc 一步把整个弹窗关掉）。 */
function onSearchEsc() {
  if (query.value) { query.value = ''; return }
  closeEditor()
}

function hasDraftTag(tagId) {
  return !!tagId && editor.tagIds.includes(tagId)
}

function toggleDraftTag(row) {
  if (!row || !row.id) return
  if (hasDraftTag(row.id)) {
    removeDraftTag(row.id)
    return
  }
  editor.tagIds = editor.tagIds.concat([row.id])
  rememberTagInfo([row])
}

function removeDraftTag(tagId) {
  editor.tagIds = editor.tagIds.filter((id) => id !== tagId)
}

function groupsUsing(tagId) {
  return tags.value.filter((t) => tagsOf(t).includes(tagId))
}

function usageLabel(row) {
  if (hasDraftTag(row.id)) return '已选'
  const used = groupsUsing(row.id)
  return used.length ? `已在「${used[0].label || used[0].name}」` : '加入组'
}

function usageClass(row) {
  if (hasDraftTag(row.id)) return 'ok'
  return 'soft'
}

async function saveEditor() {
  editorError.value = ''
  if (!editor.tagIds.length) {
    editorError.value = '先搜标签并至少选一个加入标签组'
    return
  }
  const label = String(editor.label || '').trim() || autoName.value
  if (!label) { editorError.value = '请填写组名'; return }
  const syncCron = resolveCron(editor.syncPreset, editor.syncCustom)
  const reconcileCron = resolveCron(editor.reconcilePreset, editor.reconcileCustom)
  const err = cronError(editor.syncPreset, editor.syncCustom, '增量周期') ||
    cronError(editor.reconcilePreset, editor.reconcileCustom, '全量对账周期')
  if (err) { editorError.value = err; return }
  const maxItems = Number(editor.maxItems) || 0
  if (maxItems < 1000) { editorError.value = '条数上限至少 1000'; return }

  saving.value = true
  try {
    if (editor.mode === 'create') {
      await api.stashdbQuickAdd({
        tagIds: editor.tagIds,
        tagMatch: editor.tagMatch,
        name: label,
        label,
        schedule: editor.schedule,
        syncCron,
        reconcileCron,
        maxItems,
      })
      notice.value = editor.schedule
        ? '已创建并开始全量抓取（按定时周期自动更新）'
        : '已创建，正在全量抓取（一次性，不进定时）'
    } else {
      await api.stashdbQuickPatch(editor.key, {
        label,
        tagIds: editor.tagIds,
        tagMatch: editor.tagMatch,
        schedule: editor.schedule,
        enabled: editor.enabled,
        syncCron,
        reconcileCron,
        maxItems,
      })
      notice.value = tagsChanged.value
        ? '已保存；标签组改了，旧语料作废并将按新条件重抓'
        : '已保存修改'
    }
    saving.value = false
    editorOpen.value = false
    await load(true)
  } catch (e) {
    editorError.value = e.message || String(e)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <section class="sdb-corpus-page">
    <header class="page-head">
      <div>
        <h1>语料与抓取</h1>
        <p class="muted">
          把标签组（单个或多个标签，任一 / 全部匹配）的场景抓到本地；之后筛选 / 排序 / 分页都在服务端整份语料上做。
        </p>
      </div>
      <div class="page-actions">
        <button type="button" class="btn quiet" @click="push('/stashdb')">
          <AppIcon name="arrow-right" :size="15" class="corpus-back-icon" />返回 StashDB 浏览
        </button>
        <button type="button" class="btn primary" @click="openCreate">
          <AppIcon name="plus" :size="15" />新建语料组
        </button>
      </div>
    </header>

    <p v-if="error" class="banner bad"><AppIcon name="alert-circle" :size="16" />{{ error }}</p>
    <p v-if="notice" class="banner ok"><AppIcon name="check-circle" :size="16" />{{ notice }}</p>

    <!-- 全局：定时开关 + 默认周期 + 磁盘上限 -->
    <section class="card">
      <div class="card-head">
        <div>
          <h2>全局定时与磁盘</h2>
          <p class="muted">定时总开关、新语料的默认周期与语料磁盘上限（单条语料可在编辑器里单独覆盖周期）。</p>
        </div>
        <span class="pill" :class="gDirty ? 'warn' : 'soft'">{{ gDirty ? '有未保存修改' : '已保存' }}</span>
      </div>
      <div class="card-body">
        <p v-if="globalError" class="banner bad"><AppIcon name="alert-circle" :size="16" />{{ globalError }}</p>
        <div class="form-grid corpus-global-grid">
          <div class="field">
            <label>定时抓取总开关</label>
            <label class="switch-row">
              <span class="switch">
                <input v-model="gform.schedule" type="checkbox">
                <span class="switch-track"></span>
              </span>
              <span>{{ gform.schedule ? '已开启' : '已关闭' }}</span>
            </label>
            <small>关掉后只保留现有语料，不再自动增量 / 对账（手动同步仍可用）。</small>
          </div>

          <div class="field">
            <label>默认增量周期</label>
            <div class="corpus-cron">
              <select v-model="gform.syncPreset" aria-label="默认增量周期">
                <option v-for="opt in SYNC_PRESETS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
                <option value="custom">自定义 cron…</option>
              </select>
              <input
                v-if="gform.syncPreset === 'custom'"
                v-model="gform.syncCustom"
                type="text"
                placeholder="0 */8 * * *"
                autocomplete="off"
                spellcheck="false"
                aria-label="默认增量 cron 表达式"
              >
            </div>
            <small>标准 5 字段：分 时 日 月 周；调度器按 5 分钟 tick 取整。</small>
          </div>

          <div class="field">
            <label>默认全量对账周期</label>
            <div class="corpus-cron">
              <select v-model="gform.reconcilePreset" aria-label="默认全量对账周期">
                <option v-for="opt in RECONCILE_PRESETS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
                <option value="custom">自定义 cron…</option>
              </select>
              <input
                v-if="gform.reconcilePreset === 'custom'"
                v-model="gform.reconcileCustom"
                type="text"
                placeholder="0 3 * * *"
                autocomplete="off"
                spellcheck="false"
                aria-label="默认全量对账 cron 表达式"
              >
            </div>
            <small>全量对账会重抓整份语料（大语料要几分钟到十几分钟）。</small>
          </div>

          <div class="field">
            <label>语料磁盘上限（MB）</label>
            <input v-model.number="gform.diskMB" type="number" min="0" step="512" aria-label="语料磁盘上限 MB">
            <small>超上限时按「最久没同步」整份淘汰；0 = 不限制。</small>
          </div>

          <div class="field wide">
            <label>磁盘占用</label>
            <div class="corpus-disk">
              <div class="corpus-disk-bar"><i :style="{ width: diskPct + '%' }"></i></div>
              <span class="muted num">
                {{ fmtBytes(disk.bytes) }} / {{ disk.limitBytes > 0 ? fmtBytes(disk.limitBytes) : '不限' }}
                <template v-if="disk.limitBytes > 0">（{{ diskPct }}%）</template>
              </span>
            </div>
          </div>
        </div>

        <div class="corpus-global-foot">
          <small class="muted">当前默认周期：增量 {{ cronLabel(resolveCron(gform.syncPreset, gform.syncCustom), SYNC_PRESETS) }} · 对账 {{ cronLabel(resolveCron(gform.reconcilePreset, gform.reconcileCustom), RECONCILE_PRESETS) }}</small>
          <button type="button" class="btn" :disabled="gSaving || !gDirty" @click="saveGlobal">
            <AppIcon name="save" :size="15" />{{ gSaving ? '保存中…' : '保存全局设置' }}
          </button>
        </div>
      </div>
    </section>

    <!-- 语料组列表 -->
    <div class="workspace-toolbar">
      <div>
        <strong>语料组</strong>
        <span class="muted num">{{ tags.length }} 份 · {{ readyCount }} 就绪</span>
      </div>
      <div class="actions">
        <button type="button" class="btn quiet" :disabled="loading" @click="load()">
          <AppIcon name="refresh" :size="15" />刷新
        </button>
      </div>
    </div>

    <div v-if="!tags.length && !loading" class="card">
      <div class="empty-state">
        <AppIcon name="database" :size="28" />
        <h2>还没有语料组</h2>
        <p>点「新建语料组」搜标签组成标签组，立刻全量抓一份；之后可按周期自动增量与对账。</p>
        <button type="button" class="btn primary" @click="openCreate">
          <AppIcon name="plus" :size="15" />新建语料组
        </button>
      </div>
    </div>

    <div v-else class="corpus-list">
      <article
        v-for="t in tags"
        :key="t.key"
        class="card corpus-card"
        :class="{ 'is-syncing': t.syncing, 'is-error': !!t.error, 'is-off': !t.enabled }"
      >
        <div class="card-body">
          <div class="corpus-card-head">
            <div class="corpus-title-wrap">
              <h3 class="corpus-title">
                {{ t.label || t.name }}
                <span v-if="t.name && t.name !== t.label" class="corpus-title-sub">{{ t.name }}</span>
              </h3>
              <div class="corpus-card-meta">
                <span class="corpus-meta-item">
                  <AppIcon name="database" :size="13" />
                  {{ t.ready ? fmtCount(t.total) + ' 条' : '尚无语料' }}
                  <template v-if="t.capped"> · 已达上限</template>
                </span>
                <span class="corpus-meta-item"><AppIcon name="clock" :size="13" />增量 {{ cronLabel(t.syncCron, SYNC_PRESETS) }}</span>
                <span class="corpus-meta-item"><AppIcon name="refresh" :size="13" />对账 {{ cronLabel(t.reconcileCron, RECONCILE_PRESETS) }}</span>
              </div>
            </div>
            <span class="pill" :class="rowState(t).cls">{{ rowState(t).text }}</span>
          </div>

          <div class="corpus-tag-row">
            <span class="pill soft corpus-match-pill">
              匹配：{{ matchOf(t) === 'AND' ? '全部（AND）' : '任一（OR）' }}
            </span>
            <span class="corpus-tag" v-for="id in visibleTagIds(t)" :key="id" :title="tagSub(id) || tagLabel(id)">
              {{ tagLabel(id) }}
            </span>
            <span v-if="hiddenTagCount(t)" class="corpus-tag is-more">+{{ hiddenTagCount(t) }}</span>
            <span v-if="!t.schedule" class="pill soft">一次性 · 不进定时</span>
            <span v-if="!t.enabled" class="pill soft">已停用</span>
          </div>

          <dl class="corpus-times">
            <div>
              <dt>上次增量</dt>
              <dd>{{ t.syncedAt ? fmtTime(t.syncedAt) : '—' }}</dd>
            </div>
            <div>
              <dt>下次增量</dt>
              <dd>{{ t.nextSyncAt ? fmtTime(t.nextSyncAt) : '不自动抓' }}</dd>
            </div>
            <div>
              <dt>下次对账</dt>
              <dd>{{ t.nextReconcileAt ? fmtTime(t.nextReconcileAt) : '不自动抓' }}</dd>
            </div>
          </dl>

          <div v-if="t.syncing" class="corpus-progress">
            <div class="corpus-bar">
              <i :style="{ width: (t.progress && t.progress.total ? Math.min(100, t.progress.fetched / t.progress.total * 100) : 8) + '%' }"></i>
            </div>
            <div class="corpus-progress-row">
              <span class="muted">{{ progressText(t) }}</span>
              <button type="button" class="btn quiet" :disabled="busyKey === t.key" @click="cancelRun(t)">取消抓取</button>
            </div>
          </div>

          <p v-if="t.error" class="banner bad corpus-card-error">
            <AppIcon name="alert-circle" :size="16" />{{ t.error }}
          </p>

          <div class="corpus-ops">
            <button type="button" class="btn primary" :disabled="t.syncing || busyKey === t.key" @click="runSync(t, false)">
              立即增量
            </button>
            <button type="button" class="btn" :disabled="t.syncing || busyKey === t.key" @click="runSync(t, true)">
              全量重抓
            </button>
            <button type="button" class="btn" @click="openEdit(t)">
              <AppIcon name="settings" :size="14" />编辑
            </button>
            <span class="corpus-ops-spacer"></span>
            <template v-if="deleting[t.key] !== 'ask'">
              <button type="button" class="btn danger" @click="deleting[t.key] = 'ask'">
                <AppIcon name="trash" :size="14" />删除
              </button>
            </template>
            <div v-else class="corpus-delete-confirm">
              <span class="muted">删除后：</span>
              <button type="button" class="btn danger" :disabled="busyKey === t.key" @click="removeTag(t, true)">删语料文件</button>
              <button type="button" class="btn" :disabled="busyKey === t.key" @click="removeTag(t, false)">仅移出定时</button>
              <button type="button" class="btn quiet" @click="deleting[t.key] = ''">取消</button>
            </div>
          </div>
        </div>
      </article>
    </div>

    <!-- 新建 / 编辑对话框 -->
    <div v-if="editorOpen" class="corpus-mask" @click.self="closeEditor">
      <section class="card corpus-dialog" role="dialog" aria-modal="true"
               :aria-label="editor.mode === 'create' ? '新建语料组' : '编辑语料组'">
        <header class="card-head">
          <div>
            <h2>{{ editor.mode === 'create' ? '新建语料组' : '编辑语料组' }}</h2>
            <p class="muted">
              {{ editor.mode === 'create'
                ? '选标签组成标签组（可多选），起个名字，选好周期后保存即开始全量抓取。'
                : '可以改组名、增删标签、切匹配方式与周期；标签组改动会让旧语料作废并按新条件重抓。' }}
            </p>
          </div>
          <button type="button" class="btn icon-only" title="关闭" aria-label="关闭" @click="closeEditor">
            <AppIcon name="x" :size="16" />
          </button>
        </header>

        <div class="card-body corpus-dialog-body">
          <p v-if="editorError" class="banner bad"><AppIcon name="alert-circle" :size="16" />{{ editorError }}</p>
          <p v-if="tagsChanged" class="banner warn">
            <AppIcon name="alert-circle" :size="16" />标签组或匹配方式已修改：保存后旧语料作废，会按新条件自动重抓。
          </p>

          <div class="form-grid">
            <div class="field wide">
              <label>组名（显示为浏览页的语料页签）</label>
              <input
                v-model="editor.label"
                type="text"
                maxlength="40"
                :placeholder="autoName || '给这个标签组起个名字'"
                autocomplete="off"
              >
              <small>留空时用标签名自动生成：{{ autoName || '（先选标签）' }}。</small>
            </div>

            <div class="field wide">
              <label>标签组（搜中文 / 英文 / 别名；点结果加入或移除）</label>
              <div class="corpus-search">
                <span class="corpus-search-icon" aria-hidden="true">
                  <AppIcon name="search" :size="14" />
                </span>
                <input
                  ref="searchInput"
                  v-model="query"
                  type="search"
                  placeholder="例如：示例标签A、Anal、舔肛…"
                  autocomplete="off"
                  aria-label="搜索标签"
                  @keydown.down.prevent="moveResult(1)"
                  @keydown.up.prevent="moveResult(-1)"
                  @keydown.enter.prevent="chooseActiveResult"
                  @keydown.esc.prevent.stop="onSearchEsc"
                >
              </div>

              <div v-if="query.trim()" class="corpus-results" role="listbox" aria-label="标签搜索结果">
                <p v-if="searching" class="muted corpus-search-state">搜索中…</p>
                <p v-else-if="!results.length" class="muted corpus-search-state">没有匹配的标签（试试中文名或英文别名）</p>
                <button
                  v-for="(row, index) in results"
                  :key="row.id || row.localId"
                  type="button"
                  role="option"
                  :aria-selected="hasDraftTag(row.id)"
                  class="corpus-res"
                  :class="{ 'is-selected': hasDraftTag(row.id), 'is-disabled': !row.id, 'is-active': index === activeResult }"
                  :disabled="!row.id"
                  :title="row.id ? (hasDraftTag(row.id) ? '点一下移除' : '点一下加入标签组') : '这个本地标签没有 StashDB 映射，抓不了语料'"
                  @mouseenter="activeResult = index"
                  @click="toggleDraftTag(row)"
                >
                  <span class="corpus-res-main">
                    <span class="corpus-res-name">{{ row.zh || row.en || row.id.slice(0, 8) }}</span>
                    <span v-if="row.en && row.zh" class="corpus-res-en">{{ row.en }}</span>
                  </span>
                  <span class="corpus-res-side">
                    <span v-if="row.sceneCount" class="muted num">{{ fmtCount(row.sceneCount) }} 部</span>
                    <span class="pill" :class="row.id ? usageClass(row) : 'soft'">
                      {{ row.id ? usageLabel(row) : '无映射' }}
                    </span>
                  </span>
                </button>
              </div>

              <div v-if="editor.tagIds.length" class="corpus-picked">
                <div class="corpus-picked-head">
                  <span>已选 <b>{{ editor.tagIds.length }}</b> 个标签</span>
                  <small class="muted">点标签可移除</small>
                </div>
                <div class="corpus-picked-list">
                  <button
                    v-for="id in editor.tagIds"
                    :key="id"
                    type="button"
                    class="corpus-chip"
                    :title="'移除 ' + tagLabel(id)"
                    @click="removeDraftTag(id)"
                  >
                    <span>{{ tagLabel(id) }}</span>
                    <AppIcon name="x" :size="12" />
                  </button>
                </div>
              </div>
              <small v-else>还没选标签：搜到后点一行加入标签组（可多选）。</small>
            </div>

            <div class="field">
              <label>匹配方式（组内标签怎么算命中）</label>
              <div class="tabs corpus-match" role="tablist" aria-label="标签组匹配方式">
                <button
                  type="button"
                  class="tab"
                  :class="{ active: editor.tagMatch === 'OR' }"
                  title="场景带组里任意一个标签就算命中"
                  @click="editor.tagMatch = 'OR'"
                >任一（OR）</button>
                <button
                  type="button"
                  class="tab"
                  :class="{ active: editor.tagMatch === 'AND' }"
                  title="场景必须同时带齐组里所有标签才算命中"
                  @click="editor.tagMatch = 'AND'"
                >全部（AND）</button>
              </div>
              <small>任一（OR）= 带任意一个标签就抓；全部（AND）= 必须同时带齐组里所有标签。</small>
            </div>

            <div class="field">
              <label>抓取计划</label>
              <div class="corpus-switches">
                <label class="switch-row">
                  <span class="switch">
                    <input v-model="editor.schedule" type="checkbox">
                    <span class="switch-track"></span>
                  </span>
                  <span>参与定时抓取</span>
                </label>
                <label v-if="editor.mode === 'edit'" class="switch-row">
                  <span class="switch">
                    <input v-model="editor.enabled" type="checkbox">
                    <span class="switch-track"></span>
                  </span>
                  <span>启用（停用后不出现在浏览页页签）</span>
                </label>
              </div>
              <small>关掉定时 = 一次性语料：抓完保留可浏览，不再自动更新（之后可再打开）。</small>
            </div>

            <div class="field">
              <label>增量周期</label>
              <div class="corpus-cron">
                <select v-model="editor.syncPreset" aria-label="增量周期">
                  <option v-for="opt in SYNC_PRESETS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
                  <option value="custom">自定义 cron…</option>
                </select>
                <input
                  v-if="editor.syncPreset === 'custom'"
                  v-model="editor.syncCustom"
                  type="text"
                  placeholder="0 */8 * * *"
                  autocomplete="off"
                  spellcheck="false"
                  aria-label="增量 cron 表达式"
                >
              </div>
              <small>只追新增/改动的场景（扫到连续无变化就停）。</small>
            </div>

            <div class="field">
              <label>全量对账周期</label>
              <div class="corpus-cron">
                <select v-model="editor.reconcilePreset" aria-label="全量对账周期">
                  <option v-for="opt in RECONCILE_PRESETS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
                  <option value="custom">自定义 cron…</option>
                </select>
                <input
                  v-if="editor.reconcilePreset === 'custom'"
                  v-model="editor.reconcileCustom"
                  type="text"
                  placeholder="0 3 * * *"
                  autocomplete="off"
                  spellcheck="false"
                  aria-label="全量对账 cron 表达式"
                >
              </div>
              <small>重抓整份语料（纠删改）；标准 5 字段 cron：分 时 日 月 周。</small>
            </div>

            <div class="field">
              <label>条数上限</label>
              <input v-model.number="editor.maxItems" type="number" min="1000" step="1000" aria-label="条数上限">
              <small>防呆上限，默认 300000；至少 1000。</small>
            </div>
          </div>
        </div>

        <footer class="corpus-dialog-foot">
          <button type="button" class="btn quiet" :disabled="saving" @click="closeEditor">取消</button>
          <button type="button" class="btn primary" :disabled="saving" @click="saveEditor">
            <AppIcon name="save" :size="15" />
            {{ saving ? '保存中…' : (editor.mode === 'create'
              ? (editor.schedule ? '创建并开始抓取' : '创建并只抓这一次')
              : '保存修改') }}
          </button>
        </footer>
      </section>
    </div>
  </section>
</template>

<style scoped>
.sdb-corpus-page { display: flex; flex-direction: column; gap: 16px; }
/* 与 StashDB 浏览页同口径：容器 flex gap 16 + page-head 自带 24 会叠成 40px，压到 8（16+8=24） */
.sdb-corpus-page > .page-head { margin-bottom: 8px; }
.sdb-corpus-page .card + .card { margin-top: 0; }
.corpus-back-icon { transform: rotate(180deg); }

/* 全局设置卡 */
.corpus-global-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px 22px; }
.corpus-global-grid .field.wide { grid-column: span 2; }
.corpus-cron { display: flex; flex-direction: column; gap: 6px; }
.corpus-disk { display: flex; flex-direction: column; gap: 6px; }
.corpus-disk-bar { height: 7px; border-radius: 999px; background: var(--surface-3); overflow: hidden; }
.corpus-disk-bar > i { display: block; height: 100%; background: var(--primary); transition: width .3s ease; }
.corpus-global-foot { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 16px; padding-top: 14px; border-top: 1px solid var(--border); }
.corpus-global-foot small { line-height: 1.5; }

/* 列表 */
.corpus-list { display: flex; flex-direction: column; gap: 12px; }
.corpus-card.is-syncing { border-color: var(--primary); }
.corpus-card.is-error { border-color: var(--bad); }
.corpus-card.is-off { opacity: .78; }
.corpus-card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.corpus-title-wrap { min-width: 0; }
.corpus-title { margin: 0; font-size: 15px; font-weight: 640; line-height: 1.35; overflow-wrap: anywhere; }
.corpus-title-sub { margin-left: 6px; color: var(--fg-muted); font-size: 12px; font-weight: 500; }
.corpus-card-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 14px; margin-top: 5px; color: var(--fg-muted); font-size: 12px; }
.corpus-meta-item { display: inline-flex; align-items: center; gap: 4px; }
.corpus-tag-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 10px; }
.corpus-tag { display: inline-flex; align-items: center; max-width: 100%; padding: 3px 8px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); color: var(--fg); font-size: 11.5px; line-height: 1.4; overflow-wrap: anywhere; }
.corpus-tag.is-more { color: var(--fg-muted); }
.corpus-match-pill { flex: 0 0 auto; }

.corpus-times { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px 16px; margin: 12px 0 0; }
.corpus-times > div { min-width: 0; }
.corpus-times dt { color: var(--fg-muted); font-size: 11px; }
.corpus-times dd { margin: 2px 0 0; font-size: 12.5px; font-variant-numeric: tabular-nums; }

.corpus-progress { display: flex; flex-direction: column; gap: 6px; margin-top: 12px; }
.corpus-bar { height: 6px; border-radius: 999px; background: var(--surface-3); overflow: hidden; }
.corpus-bar > i { display: block; height: 100%; background: var(--primary); transition: width .4s linear; }
.corpus-progress-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; font-size: 12px; }

.corpus-card-error { margin: 12px 0 0; }
.corpus-ops { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border); }
.corpus-ops-spacer { flex: 1 1 auto; }
.corpus-delete-confirm { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }

/* 对话框 */
.corpus-mask {
  position: fixed; inset: 0; z-index: 1200;
  display: flex; align-items: flex-start; justify-content: center;
  padding: 5vh 16px; overflow-y: auto;
  background: rgba(10, 8, 6, .5);
}
.corpus-dialog {
  display: flex; flex-direction: column;
  width: min(760px, 100%); max-height: 90vh;
  box-shadow: var(--shadow-float);
}
.corpus-dialog .card-head { align-items: flex-start; flex: 0 0 auto; }
.corpus-dialog-body { overflow-y: auto; min-height: 0; }
.corpus-dialog-foot {
  display: flex; align-items: center; justify-content: flex-end; gap: 8px; flex: 0 0 auto;
  padding: 14px 18px; border-top: 1px solid var(--border);
}

.corpus-search { position: relative; }
.corpus-search-icon {
  position: absolute; left: 10px; top: 50%; transform: translateY(-50%);
  display: flex; color: var(--fg-muted); pointer-events: none;
}
.corpus-search input { padding-left: 32px; }
.corpus-search-state { margin: 4px 0 0; font-size: 12px; }
.corpus-results {
  display: flex; flex-direction: column; gap: 4px;
  max-height: 240px; overflow-y: auto;
  padding: 6px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface-2);
}
.corpus-res {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  width: 100%; padding: 8px 10px; border: 1px solid transparent; border-radius: 8px;
  background: var(--surface); color: var(--fg); font-size: 13px; white-space: normal;
  text-align: left; cursor: pointer;
}
.corpus-res:hover:not(:disabled) { background: var(--surface-3); }
.corpus-res.is-active:not(:disabled) { background: var(--surface-3); border-color: var(--border-strong); }
.corpus-res.is-selected { border-color: var(--primary); background: var(--primary-soft); }
.corpus-res.is-disabled { opacity: .55; cursor: default; }
.corpus-res-main { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.corpus-res-name { font-size: 13px; font-weight: 580; overflow-wrap: anywhere; }
.corpus-res-en { color: var(--fg-muted); font-size: 11.5px; overflow-wrap: anywhere; }
.corpus-res-side { display: inline-flex; align-items: center; gap: 8px; flex: 0 0 auto; font-size: 11.5px; }

.corpus-picked {
  display: flex; flex-direction: column; gap: 8px;
  margin-top: 8px; padding: 10px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface-2);
}
.corpus-picked-head { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; font-size: 12px; }
.corpus-picked-list { display: flex; flex-wrap: wrap; gap: 6px; max-height: 168px; overflow-y: auto; }
.corpus-chip {
  display: inline-flex; align-items: center; gap: 5px;
  max-width: 100%; min-height: 0; padding: 4px 8px;
  border: 1px solid var(--border); border-radius: 8px;
  background: var(--surface); color: var(--fg); font-size: 12px; line-height: 1.4;
  white-space: normal; cursor: pointer;
}
.corpus-chip:hover { border-color: var(--bad); color: var(--bad); }
.corpus-chip span { overflow-wrap: anywhere; }

.corpus-match { margin-bottom: 0; width: auto; }
.corpus-switches { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 18px; }

@media (max-width: 1023px) {
  .corpus-global-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .corpus-global-grid .field.wide { grid-column: 1 / -1; }
}

@media (max-width: 760px) {
  .corpus-times { grid-template-columns: 1fr; gap: 6px; }
  .corpus-global-foot { align-items: flex-start; flex-direction: column; }
  .corpus-global-foot .btn { width: 100%; }
  .corpus-card-head { flex-wrap: wrap; }
  .corpus-ops .btn { flex: 1 1 auto; }
  .corpus-ops-spacer { display: none; }
  .corpus-delete-confirm { width: 100%; }
  .corpus-delete-confirm .btn { flex: 1 1 auto; }
}

@media (max-width: 640px) {
  .sdb-corpus-page > .page-head { margin-bottom: 2px; }
  .corpus-global-grid { grid-template-columns: 1fr; }
  .corpus-global-grid .field.wide { grid-column: auto; }
  .corpus-mask { padding: 0; align-items: stretch; }
  .corpus-dialog {
    width: 100%; max-height: none; height: 100dvh;
    border: 0; border-radius: 0;
  }
  .corpus-dialog-foot {
    padding: 12px 14px calc(12px + env(safe-area-inset-bottom));
  }
  .corpus-dialog-foot .btn { flex: 1; }
  .corpus-results { max-height: 200px; }
  .corpus-picked-list { max-height: 140px; }
  .corpus-chip { min-height: 36px; padding: 6px 10px; }
  .corpus-res { min-height: 44px; }
}
</style>
