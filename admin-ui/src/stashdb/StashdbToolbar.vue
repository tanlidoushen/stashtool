<script setup>
// 浏览页筛选条（docs/90 §16）：照 MoviePilot AppFilterBar 的位置关系，但控件一律用管理界面的
// 通用件（.tabs/.tab、.btn、.card/.card-body、.pill），与概览/网关/设置页同一套视觉。
// 桌面一行放「搜索 + 排序 + 筛选」；次级条件收进「筛选 (n)」面板，面板里按字段分块。
//
// 生效方式（2026-12 用户反馈后改）：面板里的条件全部写**草稿**，点面板底部的「应用筛选」
// 才一次性写进 store（页面据此重抓窗口）；「撤销更改」把草稿退回已应用状态。
// 排序/方向、每页条数、加载方式、窗口与缓存不攒草稿——它们是翻看方式，不是筛选条件，
// 而且改完要立刻看到效果。逐项即时生效的老做法会让「点一下 → 重抓 1000 条」把调条件变成等窗口。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../api'
import AppIcon from '../components/AppIcon.vue'
import {
  GENDER_PRESETS, GENDER_RULE_FIELDS, GENDER_RULE_OPS, MAX_GENDER_RULES, PER_PAGE_CHOICES,
  applyDraft, discardDraft, draft, draftAddGenderRule, draftApplyGenderPreset,
  draftChanges, draftClearGenderRules, draftProblem, draftRemoveGenderRule, draftUpdateGenderRule,
  formatDateValue, loadDraft, parseDraftRange, requestReload, setDirection, setPageMode,
  setPanelOpen, setPerPage, setSort, togglePrefetch, setPrefetchCount, state,
  CARD_DENSITIES, CARD_DENSITY_LABELS, clearSeen, setDensity, setHideSeen,
  activeFilterComboName, applyFilterCombo, deleteFilterCombo, saveFilterCombo,
} from './useStashdbView'
import { presetsOf } from './presetStore'
import './filters.css'


const AGE_MAX = 120

// 「人气」是唯一透传上游 SceneSortEnum.POPULARITY 的排序（其余四项都是窗口内本地排），
// 它带方向（↑升序 / ↓降序）；与发行日期区间互斥（窗口要按日期序覆盖区间）。
const SORT_CHOICES = [
  { value: 'default', label: '默认' },
  { value: 'age', label: '女演员年龄' },
  { value: 'submissions', label: '提交数' },
  { value: 'date', label: '发行日期' },
  { value: 'popularity', label: '人气' },
]

const cacheNotice = ref('')
const cacheBusy = ref(false)
// 本地库索引手动同步（在库比对靠它；默认 60 分钟才自动同步一次，刚刮削入库的会漏）
const localBusy = ref(false)
const localNote = ref('')
const applyError = ref('')
// 面板开合放在 store 里：页面空态的「打开筛选」按钮也要能开它
const expanded = computed({
  get: () => state.panelOpen,
  set: (value) => setPanelOpen(value),
})

// 面板是「挂在吸顶条下面的浮层」：页面滚到列表中间时点开筛选，面板就地展开、
// 列表不位移，比「面板回到文档流」那一版（整条筛选连面板一起跑出视口，看着像消失）稳。
// 面板高度按视口剩余空间封顶，超出部分在面板内滚动（手机上单列排版约 890px，比视口高）。
const barEl = ref(null)
const panelMax = ref('')

function syncPanelMax() {
  const bar = barEl.value
  if (!bar) return
  const room = window.innerHeight - bar.getBoundingClientRect().bottom - 14
  panelMax.value = `${Math.max(220, Math.round(room))}px`
}

watch(expanded, async (open) => {
  if (!open) return
  applyError.value = ''
  await nextTick()
  syncPanelMax()
})

onMounted(() => {
  // 进页面时把草稿对齐到已应用状态（store 可能在别处被改过：深链恢复 / 清空条件）
  loadDraft()
  window.addEventListener('resize', syncPanelMax)
  window.addEventListener('orientationchange', syncPanelMax)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', syncPanelMax)
  window.removeEventListener('orientationchange', syncPanelMax)
})

const localDisabled = computed(() => !(state.config && state.config.localMatch))
const busy = computed(() => state.loading)
const refreshMinutes = computed(() => Number((state.config && state.config.refreshMinutes) || 0) || 60)

/**
 * 手动同步本地库索引：`POST /stashdb/refresh-scenes` 重建「stashdb 场景 id → 本地场景」
 * 映射，然后按不刷上游缓存的路径重取这一页（窗口在服务端按新索引重新筛，
 * 不重取的话前端拿到的还是上一次的过滤结果）。
 */
async function syncLocalIndex() {
  if (localBusy.value) return
  localBusy.value = true
  localNote.value = ''
  try {
    const res = await api.stashdbRefreshScenes()
    if (res && res.enabled === false) {
      localNote.value = '未开启本地库比对'
      return
    }
    if (!res || res.ok === false) {
      localNote.value = `同步失败：${(res && res.error) || '本地库没响应'}`
      return
    }
    localNote.value = `已同步 ${Number(res.count || 0)} 条映射，正在按新索引重筛`
    requestReload(false)
  } catch (e) {
    localNote.value = `同步失败：${e.message}`
  } finally {
    localBusy.value = false
  }
}

/** 面板里已生效的条件数（排序在轨道上常驻，不算进来）。
 *  标签 / 演员 / 工作室在 `state.scope` 里，和面板字段不是同一层结构，但用户看到的是
 *  「一共加了几个条件」，所以一起算——否则只加一个标签时按钮还是光的（与演员页不一致）。 */
const activeCount = computed(() => {
  const view = state.view
  const scope = state.scope || {}
  let count = 0
  if (scope.tags && scope.tags.length) count += 1
  if (scope.performers && scope.performers.length) count += 1
  if (scope.studios && scope.studios.length) count += 1
  if (view.genderRules && view.genderRules.length) count += 1
  if (view.breast !== 'none') count += 1
  if (view.femaleAgeMin || view.femaleAgeMax) count += 1
  if (view.hideYoungFemaleAge) count += 1
  if (view.noAgeFemale !== 'none') count += 1
  if (view.releaseFrom || view.releaseTo) count += 1
  if (view.localFilter !== 'none') count += 1
  return count
})

// 方向就是用户点出来的那个：年龄/提交数同样能切（setSort 会先给这一项的自然方向）
const effectiveDirection = computed(() => state.view.direction)
const directionTitle = computed(() => {
  const label = (SORT_CHOICES.find((item) => item.value === state.view.method) || SORT_CHOICES[0]).label
  const now = effectiveDirection.value === 'desc' ? '降序' : '升序'
  const next = effectiveDirection.value === 'desc' ? '升序' : '降序'
  return `当前排序「${label}」是${now}，点击切为${next}`
})
const dateActive = computed(() => !!(state.view.releaseFrom || state.view.releaseTo))

function sortDisabled(value) {
  return value === 'popularity' && dateActive.value
}

const SORT_HINTS = {
  default: '默认：按 StashDB 最近更新（UPDATED_AT）排序，新入库的场景在前；发现流下则是该栏目的顺序',
  age: '女演员年龄：按场景里最年轻女演员拍摄时的年龄排',
  submissions: '提交数：所有指纹的提交次数合计，越多越靠前',
  date: '发行日期：按发行 / 拍摄日期排',
  popularity: '人气：透传 StashDB 的 POPULARITY 排序（与发行日期区间互斥）',
}

function sortTitle(item) {
  if (sortDisabled(item.value)) return '已加发行日期条件：窗口要按日期序覆盖区间，人气排序不可用'
  return SORT_HINTS[item.value] || ''
}

// ---- 设备级浏览偏好 + 常用条件组合（docs/90 §35） ----

const comboName = ref('')
const comboNameInput = ref(null)
const comboPick = ref('')
const comboNotice = ref('')
const savedFilters = computed(() => presetsOf('browse'))
const activeCombo = computed(() => activeFilterComboName())

// 没有预设时也给入口：展开筛选面板并把焦点送到「筛选预设」的名称输入框
function openPresetSave() {
  setPanelOpen(true)
  nextTick(() => {
    const el = comboNameInput.value
    if (!el) return
    el.scrollIntoView({ block: 'nearest' })
    el.focus()
  })
}

function saveCombo() {
  const result = saveFilterCombo(comboName.value)
  if (!result.ok) {
    comboNotice.value = result.message || '保存失败'
    return
  }
  comboPick.value = String(comboName.value || '').trim()
  comboName.value = ''
  comboNotice.value = `已保存「${comboPick.value}」`
  window.setTimeout(() => { comboNotice.value = '' }, 3000)
}

function applyComboByName(rawName) {
  const name = String(rawName ?? '').trim()
  if (!name) return
  if (applyFilterCombo(name)) {
    comboPick.value = name
    comboNotice.value = `已应用「${name}」`
    setPanelOpen(false)
    window.setTimeout(() => { comboNotice.value = '' }, 3000)
  }
}

function applyCombo() {
  applyComboByName(comboPick.value)
}

function removeCombo() {
  if (!comboPick.value) return
  const name = comboPick.value
  if (deleteFilterCombo(name)) {
    comboPick.value = ''
    comboNotice.value = `已删除「${name}」`
    window.setTimeout(() => { comboNotice.value = '' }, 3000)
  }
}

function clearSeenNow() {
  clearSeen()
  comboNotice.value = '已清空已看记录'
  window.setTimeout(() => { comboNotice.value = '' }, 3000)
}

// ---------------------------------------------------------------- 草稿状态

const changes = computed(() => draftChanges())
const dirty = computed(() => changes.value.length > 0)
const problem = computed(() => draftProblem())

const draftRange = computed(() => parseDraftRange())
const fromBad = computed(() => !draftRange.value.from.ok)
const toBad = computed(() => !draftRange.value.to.ok)

/** 日期两端将解析成什么区间（只填年份时直接告诉用户补成了哪一天）。 */
const rangePreview = computed(() => {
  const { from, to } = draftRange.value
  if (!from.ok || !to.ok) return ''
  if (!from.value && !to.value) return '不限'
  const left = from.value ? formatDateValue(from.value) : '不限'
  const right = to.value ? formatDateValue(to.value) : '不限'
  return `${left} – ${right}`
})

/** 已生效的发行日期区间（面板收起后也能从 badge 之外看到当前值）。 */
const appliedRange = computed(() => {
  const from = state.view.releaseFrom
  const to = state.view.releaseTo
  if (!from && !to) return '不限'
  return `${from ? formatDateValue(from) : '不限'} – ${to ? formatDateValue(to) : '不限'}`
})

function applyDraftNow() {
  const result = applyDraft()
  if (!result.ok) {
    applyError.value = result.message || '还有条件没填对'
    return
  }
  applyError.value = ''
  setPanelOpen(false)
}

function discardChanges() {
  applyError.value = ''
  discardDraft()
}

function clearDraftRelease() {
  draft.releaseFromText = ''
  draft.releaseToText = ''
}

// 📅：把当前值塞进隐藏的原生 date 输入再 showPicker()（必须由用户手势里调用）
const pickFrom = ref(null)
const pickTo = ref(null)

function openPicker(which) {
  const el = which === 'from' ? pickFrom.value : pickTo.value
  if (!el) return
  const cur = which === 'from' ? draft.releaseFromText : draft.releaseToText
  el.value = /^\d{4}-\d{2}-\d{2}$/.test(String(cur ?? '').trim()) ? cur : ''
  try {
    el.showPicker()
  } catch (err) {
    el.focus()
    el.click()
  }
}

function onPicked(which, event) {
  const value = event.target.value
  if (!value) return
  if (which === 'from') draft.releaseFromText = value
  else draft.releaseToText = value
}

function toggleExpand() {
  expanded.value = !expanded.value
}

async function clearCache() {
  if (cacheBusy.value) return
  cacheBusy.value = true
  cacheNotice.value = ''
  try {
    const data = await api.stashdbClearCache('windows')
    cacheNotice.value = `已清窗口缓存（${(data && data.cleared) || 0}）`
    requestReload(true)
    window.setTimeout(() => { cacheNotice.value = '' }, 4000)
  } catch (e) {
    cacheNotice.value = `清缓存失败：${e.message}`
  } finally {
    cacheBusy.value = false
  }
}
</script>

<template>
  <section ref="barEl" class="sdb-bar" :class="{ 'is-open': expanded }" aria-label="浏览筛选与排序">
    <div class="sdb-bar-main">
      <div class="sdb-bar-search">
        <slot name="search" />
      </div>

      <span class="sdb-bar-label">排序</span>

      <div class="tabs sdb-sort-tabs" role="group" aria-label="排序">
        <button
          v-for="item in SORT_CHOICES"
          :key="item.value"
          type="button"
          class="tab"
          :class="{ active: state.view.method === item.value }"
          :disabled="sortDisabled(item.value)"
          :title="sortTitle(item)"
          @click="setSort(item.value)"
        >{{ item.label }}</button>
        <button
          type="button"
          class="tab sdb-dir"
          :title="directionTitle"
          @click="setDirection(state.view.direction === 'desc' ? 'asc' : 'desc')"
        >{{ effectiveDirection === 'desc' ? '↓' : '↑' }}</button>
      </div>

      <button
        type="button"
        class="btn sdb-fbtn sdb-filter-btn"
        :class="{ 'is-on': expanded || activeCount > 0, 'is-dirty': dirty }"
        :aria-expanded="expanded"
        :title="dirty ? '有未应用的改动（面板底部点「应用筛选」）' : '展开筛选条件'"
        @click="toggleExpand"
      >
        <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
          <path d="M2 3.4h12L9.2 8.6v4.2l-2.4 1.2V8.6L2 3.4Z" stroke-linejoin="round" />
        </svg>
        <span>{{ expanded ? '收起筛选' : '筛选' }}</span>
        <span v-if="!expanded && activeCount > 0" class="pill">{{ activeCount }}</span>
        <span v-if="dirty" class="sdb-dirty-dot" aria-hidden="true"></span>
      </button>
    </div>

    <!-- 预设常驻行：保存过的筛选预设一键套用（不用展开面板、不用再选下拉）；
         一条都没保存过时也占位显示，避免用户找不到入口 -->
    <div class="sdb-presetbar" role="group" aria-label="筛选预设">
      <span class="sdb-flabel">预设</span>
      <template v-if="savedFilters.length">
        <button
          v-for="combo in savedFilters"
          :key="combo.name"
          type="button"
          class="sdb-chip"
          :class="{ 'is-on': combo.name === activeCombo }"
          :aria-pressed="combo.name === activeCombo"
          :title="combo.name === activeCombo ? `当前生效条件就是预设「${combo.name}」` : `一键套用预设「${combo.name}」`"
          @click="applyComboByName(combo.name)"
        >{{ combo.name }}</button>
      </template>
      <template v-else>
        <span class="sdb-preset-empty">还没有保存的筛选预设</span>
        <button
          type="button"
          class="btn quiet"
          title="把当前已生效的筛选条件存成预设（同名覆盖）；保存后这里会出现一键按钮"
          @click="openPresetSave"
        ><AppIcon name="plus" :size="14" />保存当前条件</button>
      </template>
    </div>

    <div v-if="expanded" class="card sdb-bar-panel" :style="{ maxHeight: panelMax }">
      <div class="card-body sdb-panel-body">
        <div class="sdb-panel-grid">
          <!-- 页面提供的块（标签选择器 / 演员·工作室）也进同一个栅格，才能跨列排布 -->
          <slot name="advanced" />

          <div class="sdb-field sdb-field-wide">
            <label class="sdb-field-label">筛选预设</label>
            <div class="sdb-field-row">
              <select v-model="comboPick" class="sdb-select" aria-label="已保存的筛选预设" :disabled="!savedFilters.length">
                <option value="">{{ savedFilters.length ? '选择已保存的预设…' : '还没有保存的预设' }}</option>
                <option v-for="combo in savedFilters" :key="combo.name" :value="combo.name">{{ combo.name }}</option>
              </select>
              <button type="button" class="btn" :disabled="!comboPick" title="套用这个预设（会立即重新抓取）" @click="applyCombo">应用</button>
              <button type="button" class="btn quiet" :disabled="!comboPick" title="删除这个预设" @click="removeCombo">删除</button>
              <span class="sdb-row-sep" aria-hidden="true"></span>
              <input
                ref="comboNameInput"
                v-model="comboName"
                type="text"
                class="sdb-combo-name"
                placeholder="给当前已生效条件起个名字"
                aria-label="筛选预设名称"
                maxlength="40"
                spellcheck="false"
                @keydown.enter.prevent="saveCombo"
              >
              <button type="button" class="btn" :disabled="!comboName.trim()" title="把当前已生效的筛选条件存成预设（同名覆盖；工具栏会出现一键预设按钮）" @click="saveCombo">保存当前</button>
              <small v-if="comboNotice" class="muted">{{ comboNotice }}</small>
            </div>
          </div>

          <div class="sdb-field sdb-field-half">
            <label class="sdb-field-label">演员条件</label>
            <div class="sdb-rule-list">
              <div
                v-for="(rule, index) in draft.genderRules"
                :key="index"
                class="clib-row clib-cond sdb-rule"
              >
                <select
                  class="clib-cond-field"
                  :value="rule.gender"
                  aria-label="条件字段"
                  @change="draftUpdateGenderRule(index, { gender: $event.target.value })"
                >
                  <option
                    v-for="field in GENDER_RULE_FIELDS"
                    :key="field.value"
                    :value="field.value"
                    :title="field.hint"
                  >{{ field.label }}</option>
                </select>
                <select
                  class="clib-cond-mod"
                  :value="rule.op"
                  aria-label="比较方式"
                  @change="draftUpdateGenderRule(index, { op: $event.target.value })"
                >
                  <option v-for="op in GENDER_RULE_OPS" :key="op.value" :value="op.value">{{ op.label }}</option>
                </select>
                <span class="sdb-rule-num-wrap">
                  <input
                    class="sdb-rule-num"
                    type="number"
                    min="0"
                    max="50"
                    inputmode="numeric"
                    aria-label="人数"
                    :value="rule.value"
                    @change="draftUpdateGenderRule(index, { value: $event.target.value })"
                  >
                  <span class="sdb-rule-unit">位</span>
                </span>
                <span class="clib-row-tail">
                  <button
                    type="button"
                    class="btn clib-mini danger"
                    title="删除这条条件"
                    @click="draftRemoveGenderRule(index)"
                  >删除</button>
                </span>
              </div>

              <div class="sdb-rule-foot">
                <button
                  v-if="draft.genderRules.length < MAX_GENDER_RULES"
                  type="button"
                  class="btn clib-mini"
                  title="再加一条条件（多条条件需同时满足）"
                  @click="draftAddGenderRule()"
                >＋ 条件</button>
                <button
                  v-if="draft.genderRules.length"
                  type="button"
                  class="btn clib-mini"
                  title="清空全部演员条件"
                  @click="draftClearGenderRules()"
                >清空</button>
                <span v-if="draft.genderRules.length > 1" class="sdb-rule-and">以上条件同时满足</span>
              </div>
            </div>

            <div class="sdb-presets">
              <span class="sdb-presets-label">预设</span>
              <button
                v-for="preset in GENDER_PRESETS"
                :key="preset.key"
                type="button"
                class="btn clib-mini"
                :title="preset.hint"
                @click="draftApplyGenderPreset(preset)"
              >{{ preset.label }}</button>
            </div>
            <small class="muted">没有条件 = 不限制；多条条件需同时满足</small>
          </div>

          <div class="sdb-field">
            <label class="sdb-field-label">胸型</label>
            <select
              v-model="draft.breast"
              aria-label="胸型"
            >
              <option value="none">不限</option>
              <option value="natural">天然</option>
              <option value="fake">假体</option>
            </select>
          </div>

          <div class="sdb-field">
            <label class="sdb-field-label">本地库</label>
            <select
              v-model="draft.localFilter"
              :disabled="localDisabled"
              aria-label="本地库筛选"
            >
              <option value="none">全部（不过滤）</option>
              <option value="hide">隐藏已在库的</option>
              <option value="only">只看已在库的</option>
            </select>
            <small v-if="localDisabled" class="muted">未开启本地库比对</small>
            <div v-else class="sdb-local-sync">
              <button
                type="button"
                class="btn clib-mini"
                :disabled="localBusy"
                :title="`重新拉一遍本地库的 stash_id 映射（不刷新上游窗口）；默认每 ${refreshMinutes} 分钟自动同步一次`"
                @click="syncLocalIndex"
              >{{ localBusy ? '同步中…' : '同步本地库' }}</button>
              <small class="muted">{{ localNote || `索引每 ${refreshMinutes} 分钟自动同步` }}</small>
            </div>
          </div>

          <div class="sdb-field sdb-field-half">
            <label class="sdb-field-label">女演员年龄</label>
            <div class="sdb-field-row">
              <input
                v-model.number="draft.femaleAgeMin"
                type="number"
                min="0"
                :max="AGE_MAX"
                inputmode="numeric"
                class="sdb-num num"
                aria-label="女演员最小年龄"
                placeholder="最小"
              >
              <span class="sdb-dash">–</span>
              <input
                v-model.number="draft.femaleAgeMax"
                type="number"
                min="0"
                :max="AGE_MAX"
                inputmode="numeric"
                class="sdb-num num"
                aria-label="女演员最大年龄"
                placeholder="最大"
              >
              <span class="sdb-row-sep" aria-hidden="true"></span>
              <input
                v-model.number="draft.hideYoungFemaleAge"
                type="number"
                min="0"
                :max="AGE_MAX"
                inputmode="numeric"
                class="sdb-num num"
                aria-label="隐藏最年轻女演员不超过该年龄的场景"
                placeholder="0"
                title="隐藏最年轻女演员不超过该年龄的场景；0 = 不隐藏"
              >
              <small class="muted">岁以下隐藏</small>
            </div>
            <div class="sdb-field-row">
              <select
                v-model="draft.noAgeFemale"
                class="sdb-select"
                aria-label="没有年龄数据的女演员"
              >
                <option value="none">无年龄数据：不限</option>
                <option value="hide">隐藏「算不出年龄」的场景</option>
                <option value="only">只看「算不出年龄」</option>
              </select>
            </div>
          </div>

          <div class="sdb-field sdb-field-half">
            <label class="sdb-field-label">发行日期</label>
            <div class="sdb-field-row">
              <span class="sdb-date-tag">起</span>
              <span class="sdb-date-field">
                <input
                  v-model="draft.releaseFromText"
                  type="text"
                  class="sdb-date"
                  :class="{ 'is-bad': fromBad }"
                  placeholder="年-月-日"
                  title="起始日期：可填 年 / 年-月 / 年-月-日（只填年 = 该年 1 月 1 日），也可点右侧日历选到具体某一天；留空 = 不限"
                  aria-label="发行日期起"
                  spellcheck="false"
                >
                <button
                  type="button"
                  class="sdb-cal"
                  title="从日历选择起始日期"
                  aria-label="从日历选择起始日期"
                  @click="openPicker('from')"
                >
                  <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
                    <rect x="2.2" y="3.6" width="11.6" height="10.2" rx="1.8" />
                    <path d="M2.2 6.8h11.6M5.6 2.2v2.6M10.4 2.2v2.6" stroke-linecap="round" />
                  </svg>
                </button>
                <input
                  ref="pickFrom"
                  type="date"
                  class="sdb-date-picker"
                  aria-hidden="true"
                  tabindex="-1"
                  @change="onPicked('from', $event)"
                >
              </span>
              <span class="sdb-dash">–</span>
              <span class="sdb-date-tag">止</span>
              <span class="sdb-date-field">
                <input
                  v-model="draft.releaseToText"
                  type="text"
                  class="sdb-date"
                  :class="{ 'is-bad': toBad }"
                  placeholder="年-月-日"
                  title="结束日期：可填 年 / 年-月 / 年-月-日（只填年 = 该年 12 月 31 日），也可点右侧日历选到具体某一天；留空 = 不限"
                  aria-label="发行日期止"
                  spellcheck="false"
                >
                <button
                  type="button"
                  class="sdb-cal"
                  title="从日历选择结束日期"
                  aria-label="从日历选择结束日期"
                  @click="openPicker('to')"
                >
                  <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
                    <rect x="2.2" y="3.6" width="11.6" height="10.2" rx="1.8" />
                    <path d="M2.2 6.8h11.6M5.6 2.2v2.6M10.4 2.2v2.6" stroke-linecap="round" />
                  </svg>
                </button>
                <input
                  ref="pickTo"
                  type="date"
                  class="sdb-date-picker"
                  aria-hidden="true"
                  tabindex="-1"
                  @change="onPicked('to', $event)"
                >
              </span>
              <!-- 只在真有内容时出现：空框没有可清的东西，还能让这一行在手机上不折行 -->
              <span v-if="draft.releaseFromText || draft.releaseToText" class="sdb-date-actions">
                <button
                  type="button"
                  class="btn quiet"
                  title="清空日期输入（点「应用筛选」后改为不限）"
                  @click="clearDraftRelease"
                >清空</button>
              </span>
            </div>
            <small v-if="fromBad || toBad" class="error">
              按 YYYY[-MM[-DD]] 填，非法输入不生效
            </small>
            <small v-else class="muted">
              可填 年 / 年-月 / 年-月-日（只填年 = 整年，点日历可选到具体某天）· 当前输入 = {{ rangePreview }}
            </small>
            <small class="muted">已生效：{{ appliedRange }}</small>
          </div>

          <div class="sdb-field sdb-field-wide">
            <label class="sdb-field-label">浏览</label>
            <div class="sdb-field-row">
              <div class="tabs sdb-mode-tabs" role="group" aria-label="卡片密度">
                <button
                  v-for="mode in CARD_DENSITIES"
                  :key="mode"
                  type="button"
                  class="tab"
                  :class="{ active: state.density === mode }"
                  :title="mode === 'compact' ? '紧凑：卡片更小，手机上两列' : (mode === 'large' ? '大图：卡片更大，一屏看得少' : '标准卡片大小')"
                  @click="setDensity(mode)"
                >{{ CARD_DENSITY_LABELS[mode] }}</button>
              </div>
              <label class="switch-row" title="隐藏点开过的场景（记录保存在本机；卡片淡化显示，方便区分）">
                <span class="switch">
                  <input type="checkbox" :checked="state.hideSeen" @change="setHideSeen($event.target.checked)">
                  <span class="switch-track" />
                </span>
                <span class="small">隐藏已看</span>
              </label>
              <button
                type="button"
                class="btn quiet"
                :disabled="!state.seenIds.length"
                :title="`清空本机记录的已看场景（当前 ${state.seenIds.length} 条）`"
                @click="clearSeenNow"
              >清空已看 ({{ state.seenIds.length }})</button>
            </div>
          </div>

          <div class="sdb-field sdb-field-wide sdb-field-foot">
            <label class="sdb-field-label">窗口与缓存</label>
            <div class="sdb-field-row">
              <div class="tabs sdb-mode-tabs" role="group" aria-label="列表加载方式">
                <button
                  type="button"
                  class="tab"
                  :class="{ active: state.pageMode !== 'pager' }"
                  title="滚到底自动续页"
                  @click="setPageMode('scroll')"
                >无限滚动</button>
                <button
                  type="button"
                  class="tab"
                  :class="{ active: state.pageMode === 'pager' }"
                  title="底部上一页 / 下一页，一次只取一页"
                  @click="setPageMode('pager')"
                >翻页</button>
              </div>
              <template v-if="state.pageMode !== 'pager'">
                <label class="switch-row" title="打开时按结果总数自适应抓满整段窗口（≤5 万条）">
                  <span class="switch">
                    <input type="checkbox" :checked="state.prefetch.enabled" @change="togglePrefetch()">
                    <span class="switch-track" />
                  </span>
                  <span class="small">全量窗口</span>
                </label>
                <input
                  v-if="state.prefetch.enabled"
                  :value="state.prefetch.count"
                  type="number"
                  min="250"
                  step="250"
                  class="sdb-num num"
                  title="窗口大小（条）；至少盖住当前页，上限 50000"
                  aria-label="窗口条数"
                  @change="setPrefetchCount($event.target.value)"
                >
              </template>
              <select
                class="sdb-select"
                :value="String(state.perPage)"
                aria-label="每页条数"
                @change="setPerPage($event.target.value)"
              >
                <option v-for="size in PER_PAGE_CHOICES" :key="size" :value="String(size)">{{ size }} 条/页</option>
                <option v-if="!PER_PAGE_CHOICES.includes(Number(state.perPage))" :value="String(state.perPage)">
                  {{ state.perPage }} 条/页
                </option>
              </select>
              <button type="button" class="btn" :disabled="busy" title="强制回源重抓这段窗口" @click="requestReload(true)">
                ↻ 刷新
              </button>
              <button type="button" class="btn quiet sdb-push" :disabled="cacheBusy" title="清掉磁盘上的窗口缓存" @click="clearCache">
                清缓存
              </button>
              <small v-if="cacheNotice" class="muted">{{ cacheNotice }}</small>
            </div>
          </div>
        </div>

        <!-- 应用条：面板内所有条件都攒在这里，点「应用筛选」才生效（吸在面板底部，长面板也看得见） -->
        <div class="savebar sdb-applybar">
          <small v-if="applyError" class="dirty-hint">{{ applyError }}</small>
          <small v-else-if="problem" class="dirty-hint">{{ problem }}</small>
          <small v-else-if="dirty" class="dirty-hint">待应用：{{ changes.join('、') }}</small>
          <small v-else class="muted">条件与当前结果一致；改完点「应用筛选」才生效</small>
          <div class="actions">
            <button type="button" class="btn quiet" :disabled="!dirty" @click="discardChanges">撤销更改</button>
            <button
              type="button"
              class="btn primary"
              :disabled="!dirty || !!problem"
              title="把这些条件一次性生效并重新抓取"
              @click="applyDraftNow"
            >
              <AppIcon name="check" :size="15" />{{ busy ? '应用中…' : '应用筛选' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
/* 滚动时吸在顶栏下面；背景用页面底色，卡片不会从缝里透出来。
   ⚠️ 面板是挂在它下面的**浮层**（absolute + max-height + 面板内滚动），所以这里始终 sticky：
   面板若回到文档流（旧做法），页面滚到列表中间时点开筛选，整条筛选会连面板一起跑到视口上方，
   用户看到的就是「点了筛选，浮层直接没了」（2026-12 手机端反馈）。
   那版当初是为了解决「面板比视口高、sticky 把下半截钉在屏幕外」，现在改由面板自己滚动解决。 */
.sdb-bar {
  position: sticky;
  top: 64px;
  z-index: 20;
  padding: 8px 0;
  margin: -8px 0 0;
  background: var(--bg);
  border-bottom: 1px solid transparent;
  transition: border-color .15s ease;
}

.sdb-bar.is-open { border-bottom-color: var(--border); }

/* 预设常驻行：与工具条同一行宽，上方一条 1px 线分节 */
.sdb-presetbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  min-width: 0;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--border);
}
.sdb-presetbar .sdb-preset-empty { font-size: 12px; color: var(--fg-faint); }

.sdb-bar-main {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  min-width: 0;
}

/* 搜索：位置容器（图标与清除键由页面绝对定位，输入框用全局 input 样式） */
.sdb-bar-search {
  position: relative;
  display: flex;
  align-items: center;
  flex: 1 1 260px;
  min-width: 0;
}

.sdb-bar-label {
  flex: none;
  color: var(--fg-muted);
  font-size: 12px;
}

.sdb-sort-tabs { flex: none; }

.sdb-dir { min-width: 34px; justify-content: center; font-variant-numeric: tabular-nums; }

.sdb-filter-btn { flex: none; }

/* 展开面板：挂在吸顶条下面，像一块浮层。高度按视口剩余空间封顶（JS 量 bar 底部写 maxHeight），
   超出部分在面板内滚动——手机上单列排版约 890px、比视口高，不外滚就会永远看不到「窗口与缓存」。 */
.sdb-bar-panel {
  position: absolute;
  top: 100%;
  left: 0;
  right: 0;
  z-index: 2;
  overflow-y: auto;
  overscroll-behavior: contain;
  -webkit-overflow-scrolling: touch;
  border-color: var(--border-strong);
  box-shadow: var(--shadow-float);
  animation: sdb-panel-in .16s ease-out;
}

/* 出现带一点淡入下滑，避免整块面板在视口里「啪」地砸下来 */
@keyframes sdb-panel-in {
  from { opacity: 0; transform: translateY(-6px); }
  to { opacity: 1; transform: none; }
}

@media (prefers-reduced-motion: reduce) {
  .sdb-bar-panel { animation: none; }
}

.sdb-panel-body { padding: 18px; }

.sdb-panel-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(236px, 1fr));
  gap: 16px 20px;
}

/* 应用条：复用全局 .savebar（吸底、涨浮动阴影、dirty-hint）；面板里拉满宽度、贴住底边 */
.sdb-applybar {
  position: sticky;
  bottom: 0;
  max-width: none;
  margin: 16px 0 -18px;
  padding: 10px 0 12px;
  border: 0;
  border-top: 1px solid var(--border);
  border-radius: 0;
  background: var(--surface);
  box-shadow: none;
}

/* 字段骨架：Toolbar 自己的块用 scoped 这份，页面 slot 出来的块用页面里那份 .sdb-page .sdb-field* */
.sdb-field {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.sdb-field-wide { grid-column: 1 / -1; }

/* 内容少/控件多的字段按两列走，让每行都填满 */
.sdb-field-half { grid-column: span 2; }

.sdb-field-foot {
  padding-top: 14px;
  border-top: 1px solid var(--border);
}

.sdb-field-label {
  color: var(--fg);
  font-size: 12px;
  font-weight: 570;
}

/* 本地库：手动「同步本地库」+ 自动同步周期提示（在库筛选靠这份索引） */
.sdb-local-sync {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.sdb-combo-name { flex: 1 1 220px; width: 220px; min-width: 0; }

.sdb-field-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

/* 加载方式分段（无限滚动 / 翻页）：塞在字段行里，不要 .tabs 的 18px 底距 */
.sdb-mode-tabs { flex: none; margin-bottom: 0; }

/* 分段组：桌面换行（.tabs 默认 max-content + flex-wrap:nowrap，会挤出横向滚动条），手机横滚 */
.sdb-bar .tabs { flex-wrap: wrap; }

.sdb-field-tabs { width: 100%; }

.sdb-num {
  width: 78px;
  flex: none;
  text-align: center;
}

.sdb-date {
  width: 104px;
  flex: none;
  text-align: center;
}

/* 占位符是「示例」不是「值」：比全局 placeholder 再淡一档，避免被当成已填好的年份 */
.sdb-date::placeholder { color: var(--fg-faint); }

/* 「起 / 止」小标签：两个空框长得一样，光靠占位符分不出哪端是开始 */
.sdb-date-tag {
  flex: none;
  color: var(--fg-muted);
  font-size: 11px;
}

.sdb-date.is-bad { border-color: var(--bad); }

/* 文本框 + 日历按钮：外层做定位锚点，隐藏的原生 date 输入盖在上面当 showPicker() 的落点
   （opacity:0 才能弹出，display:none / visibility:hidden 调不起来） */
.sdb-date-field {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
}

.sdb-cal {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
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

.sdb-date-actions { display: inline-flex; align-items: center; gap: 6px; flex: none; }

/* 演员条件：条件行复用「自定义媒体库」那套 .clib-row/.clib-cond 造型（同一套控件语言） */
.sdb-rule-list { display: flex; flex-direction: column; gap: 6px; }

.sdb-rule { padding: 6px 8px; background: var(--surface-2); }

.sdb-rule-num-wrap { display: inline-flex; align-items: center; gap: 4px; flex: 0 0 auto; }

.sdb-rule-num {
  flex: 0 0 auto;
  width: 64px;
  min-height: 32px;
  padding: 4px 6px;
  text-align: center;
}

.sdb-rule-foot { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }

.sdb-rule-unit { font-size: 11px; color: var(--fg-muted); }

.sdb-rule-and { font-size: 11px; color: var(--fg-faint); }

.sdb-presets { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 8px; }

.sdb-presets-label { font-size: 11px; color: var(--fg-faint); }

.sdb-date-picker {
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

.sdb-select { width: auto; min-width: 104px; flex: none; }

.sdb-dash { color: var(--fg-faint); font-size: 12px; }

.sdb-row-sep {
  width: 1px;
  height: 20px;
  margin: 0 2px;
  background: var(--border);
}

.sdb-push { margin-left: auto; }

@media (max-width: 1023px) {
  .sdb-field, .sdb-field-half { grid-column: 1 / -1; }
}

@media (max-width: 760px) {
  /* 手机：条件行分两排（字段独占一排，比较 / 人数 / 删除同排），
     不跟 .clib-cond 的「每个控件各占一行」——那样一条条件要 4 行高。 */
  .sdb-rule { flex-direction: row; flex-wrap: wrap; align-items: center; gap: 6px; }

  .sdb-rule .clib-cond-field { flex: 1 1 100%; width: auto; max-width: none; }

  .sdb-rule .clib-cond-mod { flex: 1 1 0; width: auto; max-width: none; min-width: 0; }

  .sdb-rule .clib-row-tail { margin-left: auto; }

  /* 手机上输入框跟按钮同高（44px 触控目标），行内不要高低不齐 */
  .sdb-rule-num { min-height: 44px; }

  /* 应用条上按钮是主要动作，给够触控高度 */
  .sdb-applybar .btn { min-height: 40px; }
}

@media (max-width: 640px) {
  .sdb-bar { top: calc(58px + env(safe-area-inset-top)); padding: 6px 0; }

  /* 收起态压成两行：搜索 + 筛选按钮同一行，排序轨道独占一行。
     原先三行各占满宽（约 200px 高）吸在顶栏下面，手机屏被吃掉近四分之一。 */
  .sdb-bar-main {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 8px;
  }

  .sdb-bar-label { display: none; }

  /* 显式给行号：栅格里 auto-placement 是「稀疏」的，只写列号会让按钮被排到排序轨道下面那行 */
  .sdb-bar-search { grid-column: 1; grid-row: 1; min-width: 0; }

  .sdb-filter-btn { grid-column: 2; grid-row: 1; }

  /* 排序轨道：五项 + 方向在 390px 下排不下，改成换行（横滚会把方向键藏到屏幕外） */
  .sdb-sort-tabs {
    grid-column: 1 / -1;
    grid-row: 2;
    width: 100%;
    margin-bottom: 0;
    flex-wrap: wrap;
  }

  .sdb-panel-body { padding: 15px; }
  .sdb-panel-grid { grid-template-columns: minmax(0, 1fr); gap: 14px; }

  .sdb-applybar { margin: 14px 0 -15px; flex-wrap: wrap; }
  .sdb-applybar .actions { width: 100%; }
  .sdb-applybar .actions .btn { flex: 1 1 0; justify-content: center; }

  .sdb-bar .sdb-sort-tabs,
  .sdb-bar .sdb-field-tabs { padding-bottom: 2px; }

  /* 排序轨道：收紧内边距让「默认/年龄/提交数/发行日期/人气/方向」在 390px 排一行，
     实在放不下才换行（横滚会把方向键藏到屏幕外） */
  .sdb-bar .sdb-sort-tabs { flex-wrap: wrap; overflow: visible; gap: 4px; }
  .sdb-bar .sdb-sort-tabs .tab { padding-left: 9px; padding-right: 9px; }
  .sdb-bar .sdb-field-tabs { flex-wrap: nowrap; overflow-x: auto; }
  .sdb-num { width: 88px; }
  /* 手机上把日期框收窄到能容下「起 – 止」同一行（dash 不会掉到行尾）； */
  .sdb-date { width: 96px; }
  /* 有内容时「清空」会自动折到下一行，靠右收尾，别孤零零挂在起/止下面 */
  .sdb-date-actions { margin-left: auto; }
  .sdb-push { margin-left: 0; }
  .sdb-combo-name { flex: 1 1 100%; width: 100%; min-height: 44px; font-size: 16px; }
}
</style>
