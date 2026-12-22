<script setup>
import { computed, ref, watch } from 'vue'
import AppIcon from './AppIcon.vue'
import { ACTION_OPTIONS, ACTION_VALUES, BACKEND_OPTIONS, BACKEND_VALUES, SOURCE_LABELS }
  from '../download-rule-choices'

const props = defineProps({
  modelValue: { type: Array, default: () => [] },
  mode: { type: String, default: 'route' }, // route = 投递路由；classify = 完成后移动
})
const emit = defineEmits(['update:modelValue'])
const rows = ref([])
const isRoute = computed(() => props.mode === 'route')

function splitKeywords(text) {
  return String(text || '').split(/[,;，、]+/).map(s => s.trim()).filter(Boolean)
}

function fromList(value) {
  if (Array.isArray(value)) return value.map(v => String(v).toLowerCase()).filter(v => BACKEND_VALUES.includes(v))
  return String(value || '').split(/[,;，、\s]+/).map(s => s.trim().toLowerCase())
    .filter(v => BACKEND_VALUES.includes(v))
}

function normalize(list) {
  return (Array.isArray(list) ? list : []).map((row, index) => isRoute.value
    ? {
        label: String(row?.label || ''),
        keywords: Array.isArray(row?.keywords) ? row.keywords.map(String) : splitKeywords(row?.keywords),
        regex: String(row?.regex || ''),
        backend: BACKEND_VALUES.includes(row?.backend) ? row.backend : '',
        dir: String(row?.dir || ''),
        enabled: row?.enabled !== false,
      }
    : {
        id: String(row?.id || ''),
        label: String(row?.label || ''),
        from: fromList(row?.from),
        keywords: Array.isArray(row?.keywords) ? row.keywords.map(String) : splitKeywords(row?.keywords),
        regex: String(row?.regex || ''),
        dir: String(row?.dir || ''),
        action: ACTION_VALUES.includes(row?.action) ? row.action : 'move',
        enabled: row?.enabled !== false,
      }).map((row, index) => ({ ...row, _row: index + 1 }))
}

function withText(list) {
  return normalize(list).map(row => ({ ...row, _kw: row.keywords.join(', '),
                                       _from: row.from ? row.from.join(', ') : '' }))
}

function stripRow(row) {
  const { _kw, _from, _row, ...rest } = row
  return rest
}
function payload() {
  return rows.value.map(stripRow)
}

watch(() => props.modelValue, value => {
  const incoming = normalize(value).map(stripRow)
  const current = rows.value.map(stripRow)
  if (JSON.stringify(incoming) !== JSON.stringify(current)) {
    rows.value = withText(value)
  }
}, { immediate: true })
watch(isRoute, () => { rows.value = withText(props.modelValue) })

function commit(next) {
  rows.value = next
  emit('update:modelValue', payload())
}
function update(index, key, value) {
  commit(rows.value.map((row, i) => i === index ? { ...row, [key]: value } : row))
}
function updateKeywords(index, text) {
  // 输入过程中的空尾项不进规则，但输入框照常保留显示
  rows.value = rows.value.map((row, i) => i === index
    ? { ...row, _kw: text, keywords: splitKeywords(text) } : row)
  emit('update:modelValue', payload())
}
function toggleFrom(index, kind, checked) {
  const row = rows.value[index]
  const next = new Set(row.from)
  if (checked) next.add(kind); else next.delete(kind)
  commit(rows.value.map((item, i) => i === index ? { ...item, from: [...next] } : item))
}
function nextRuleId() {
  const used = new Set(rows.value.map(row => String(row.id || '').trim().toLowerCase()))
  let n = rows.value.length + 1
  while (used.has(`rule-${n}`)) n += 1
  return `rule-${n}`
}
function add() {
  const blank = isRoute.value
    ? { label: '', keywords: [], _kw: '', regex: '', backend: '', dir: '', enabled: true }
    : { id: nextRuleId(), label: '', from: [], keywords: [], _kw: '',
        regex: '', dir: '', action: 'move', enabled: true }
  commit([...rows.value, blank])
}
function remove(index) {
  commit(rows.value.filter((_, i) => i !== index))
}

const missing = computed(() => rows.value.filter(row => {
  if (isRoute.value) return !row.backend && !row.dir.trim()
  return !row.dir.trim()
}).length)
const duplicateIds = computed(() => {
  if (isRoute.value) return 0
  const seen = new Set()
  let dup = 0
  for (const row of rows.value) {
    const key = row.id.trim().toLowerCase()
    if (!key) continue
    if (seen.has(key)) dup += 1
    else seen.add(key)
  }
  return dup
})
// 后端口径（downloads/flow_rules.py）要提前在编辑器里给出来，别等保存时 400：
// 路由规则的离线落点必须是绝对路径、任何目录都不许含 ..、正则要能编译、移动规则 id 有字符集限制。
const badDirs = computed(() => rows.value.filter(row => {
  const dir = String(row.dir || '').trim()
  if (!dir) return false
  if (dir.split('/').includes('..')) return true
  return isRoute.value && !dir.startsWith('/')
}).length)
const badRegex = computed(() => rows.value.filter(row => {
  const text = String(row.regex || '').trim()
  if (!text) return false
  try { new RegExp(text); return false } catch { return true }
}).length)
const badIds = computed(() => {
  if (isRoute.value) return 0
  return rows.value.filter(row => {
    const id = String(row.id || '').trim().toLowerCase()
    return !!id && !/^[a-z0-9][a-z0-9_-]{0,31}$/.test(id)
  }).length
})
const hasProblem = computed(() => !!(missing.value || duplicateIds.value || badDirs.value || badRegex.value || badIds.value))
</script>

<template>
  <div class="custom-library-editor">
    <div v-if="rows.length" class="custom-library-list">
      <article v-for="(row, index) in rows" :key="row.id || index" class="custom-library-card">
        <div class="custom-library-card-head">
          <div>
            <strong>{{ row.label.trim() || (isRoute ? '新投递规则' : (row.id.trim() || '新移动规则')) }}</strong>
            <code>{{ isRoute
              ? `顺序 ${index + 1}${row.enabled ? '' : ' · 已停用'}`
              : `${row.id.trim() || '未填 id'}${row.enabled ? '' : ' · 已停用'}` }}</code>
          </div>
          <button type="button" class="btn icon-btn danger"
                  :aria-label="`删除第 ${index + 1} 条规则`" title="删除这条规则"
                  @click="remove(index)"><AppIcon name="trash" :size="14" /></button>
        </div>

        <div class="download-rule-grid">
          <label class="download-rule-check">
            <input type="checkbox" :checked="row.enabled" @change="update(index, 'enabled', $event.target.checked)" />
            启用
          </label>

          <template v-if="isRoute">
            <label>说明
              <input :value="row.label" type="text" placeholder="如：OnlyFans 走 PikPak"
                     @input="update(index, 'label', $event.target.value)" />
            </label>
            <label>主下载网盘
              <select :value="row.backend" @change="update(index, 'backend', $event.target.value)">
                <option value="">沿用全局主网盘</option>
                <option v-for="opt in BACKEND_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
              </select>
            </label>
            <label>离线落点（绝对路径，可留空）
              <input :value="row.dir" type="text" placeholder="留空=用该网盘默认落点；如 /三号"
                     @input="update(index, 'dir', $event.target.value)" />
            </label>
          </template>

          <template v-else>
            <label>规则 id（稳定短标识，唯一）
              <input :value="row.id" type="text" placeholder="如 individual / studio / 4k"
                     @input="update(index, 'id', $event.target.value)" />
            </label>
            <label>标签（任务详情里显示）
              <input :value="row.label" type="text" placeholder="如 个人 / 工作室 / 4K"
                     @input="update(index, 'label', $event.target.value)" />
            </label>
            <label>来源网盘（不勾=任意来源都适用）
              <span class="download-rule-sources">
                <span v-for="opt in BACKEND_OPTIONS" :key="opt.value">
                  <input type="checkbox" :checked="row.from.includes(opt.value)"
                         @change="toggleFrom(index, opt.value, $event.target.checked)" />
                  {{ SOURCE_LABELS[opt.value] || opt.label }}
                </span>
              </span>
            </label>
            <label>目标目录
              <input :value="row.dir" type="text" placeholder="相对「归类根目录」，如 20-1_个人；/ 开头=绝对路径"
                     @input="update(index, 'dir', $event.target.value)" />
            </label>
            <label>搬运方式
              <select :value="row.action" @change="update(index, 'action', $event.target.value)">
                <option v-for="opt in ACTION_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
              </select>
            </label>
          </template>

          <label>名称关键词（逗号分隔；留空=不按关键词）
            <input :value="row._kw" type="text" placeholder="如 onlyfans, fansly"
                   @input="updateKeywords(index, $event.target.value)" />
          </label>
          <label>名称正则（可选，与关键词任一命中）
            <input :value="row.regex" type="text" placeholder="如 ^Sample.*1080p"
                   @input="update(index, 'regex', $event.target.value)" />
          </label>
        </div>
      </article>
    </div>
    <div v-else class="custom-library-empty">
      <AppIcon :name="isRoute ? 'send' : 'layers'" :size="22" />
      <span v-if="isRoute">还没有路由规则：所有任务都按「主下载网盘」走，超时/报错再按「启用备用网盘」兜底。</span>
      <span v-else>还没有移动规则：沿用旧口径——命中「个人关键词」进个人子目录，其余进工作室子目录。</span>
    </div>
    <div class="custom-library-footer">
      <button type="button" class="btn" @click="add"><AppIcon name="plus" :size="14" />添加规则</button>
      <small class="muted">{{ isRoute
        ? '从上往下第一条命中的生效；关键词与正则任一命中即算命中，两者都不填=匹配所有任务。'
        : '从上往下第一条命中的生效；来源网盘不勾=任意来源；全部不命中时落到「工作室子目录」兜底。' }}</small>
    </div>
    <p v-if="hasProblem" class="field-warning">
      <AppIcon name="alert-circle" :size="14" />
      <span v-if="missing">有 {{ missing }} 条规则缺少必填项（{{ isRoute ? '主下载网盘或离线落点至少一项' : '目标目录' }}）。</span>
      <span v-if="duplicateIds">有 {{ duplicateIds }} 个规则 id 重复（id 必须全局唯一）。</span>
      <span v-if="badDirs">{{ isRoute
        ? `有 ${badDirs} 条离线落点不是绝对路径（必须以 / 开头，或用「沿用全局主网盘」留空）。`
        : `有 ${badDirs} 条目标目录含 ..（不允许跳出归类根目录）。` }}</span>
      <span v-if="badRegex">有 {{ badRegex }} 条正则不是合法表达式（保存会被后端拒绝）。</span>
      <span v-if="badIds">有 {{ badIds }} 个规则 id 不合法（只能用小写字母 / 数字 / - / _，最长 32 位，不能以符号开头）。</span>
    </p>
  </div>
</template>

<style scoped>
.download-rule-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
.download-rule-grid label {
  display: grid;
  gap: 5px;
  color: var(--fg-muted);
  font-size: 11px;
}
.download-rule-check {
  align-content: end;
  display: flex !important;
  align-items: center;
  gap: 6px;
  min-height: 34px;
}
.download-rule-sources {
  display: flex;
  gap: 14px;
  min-height: 34px;
  align-items: center;
  color: var(--fg);
  font-size: 12px;
}
.download-rule-sources > span {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
@media (max-width: 760px) {
  .download-rule-grid { grid-template-columns: 1fr; }
}
</style>
