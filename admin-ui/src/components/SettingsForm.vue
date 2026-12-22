<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { api } from '../api'
import { ADVANCED_KEYS, PAGE_MANAGED_KEYS, WIDE_TYPES } from '../config-ui'
import AppIcon from './AppIcon.vue'
import CollapsibleCard from './CollapsibleCard.vue'
import ClientProfilesEditor from './ClientProfilesEditor.vue'
import CustomLibrariesEditor from './CustomLibrariesEditor.vue'
import DownloadFlowRulesEditor from './DownloadFlowRulesEditor.vue'
import OrderList from './OrderList.vue'

const props = defineProps({
  schema: { type: Object, required: true },
  group: { type: String, required: true },
  focusKey: { type: String, default: '' },
})
const emit = defineEmits(['saved', 'state'])

const values = ref({})
const saved = ref({})
const loading = ref(true)
const saving = ref(false)
const message = ref('')
const messageType = ref('ok')
const showAdvanced = ref(false)
const catalog = ref([])
let loadVersion = 0

const fields = computed(() => (props.schema.fields || [])
  .filter(f => f.group === props.group && !PAGE_MANAGED_KEYS.has(f.key)))
const mainFields = computed(() => fields.value.filter(f => !ADVANCED_KEYS.has(f.key)))
const advancedFields = computed(() => fields.value.filter(f => ADVANCED_KEYS.has(f.key)))
const allRestart = computed(() => mainFields.value.length > 0 && mainFields.value.every(f => f.restart))
const dirty = computed(() => JSON.stringify(values.value) !== JSON.stringify(saved.value))

function notifyState() {
  emit('state', { dirty: dirty.value, saving: saving.value, loading: loading.value, allRestart: allRestart.value })
}
watch([dirty, saving, loading, allRestart], notifyState)

async function loadCatalog() {
  try { catalog.value = (await api.libraryCatalog()).items } catch { catalog.value = [] }
}

function normalise(field, value) {
  if (field.key === 'CUSTOM_LIBRARIES' || field.key === 'EMBY_CLIENT_PROFILES'
      || field.key === 'DOWNLOAD_ROUTE_RULES' || field.key === 'DOWNLOAD_CLASSIFY_RULES') {
    return Array.isArray(value) ? value : []
  }
  if (field.type === 'json') return JSON.stringify(value ?? (Array.isArray(field.default) ? [] : {}), null, 2)
  if (field.type === 'tags') return Array.isArray(value) ? value.join(', ') : (value || '')
  if (field.type === 'order') return Array.isArray(value) ? value.join('\n') : (value || '')
  return value
}
function toPayload(field, value) {
  if (field.key === 'CUSTOM_LIBRARIES' || field.key === 'EMBY_CLIENT_PROFILES'
      || field.key === 'DOWNLOAD_ROUTE_RULES' || field.key === 'DOWNLOAD_CLASSIFY_RULES') return value
  if (field.type === 'json') return JSON.parse(value || 'null')
  if (field.type === 'tags') return String(value).split(',').map(s => s.trim()).filter(Boolean)
  if (field.type === 'order') return String(value).split('\n').map(s => s.trim()).filter(Boolean)
  if (field.type === 'int') return Number(value)
  return value
}

async function load() {
  const version = ++loadVersion
  if (!props.group || !(props.schema.fields || []).length) { loading.value = false; return }
  loading.value = true
  message.value = ''
  try {
    const data = await api.settings()
    if (version !== loadVersion) return
    const scoped = {}
    for (const field of props.schema.fields || []) {
      if (data[field.key] !== undefined) scoped[field.key] = normalise(field, data[field.key])
    }
    values.value = scoped
    saved.value = JSON.parse(JSON.stringify(scoped))
  } catch (error) {
    if (version === loadVersion) {
      message.value = error.message
      messageType.value = 'bad'
    }
  } finally {
    if (version === loadVersion) loading.value = false
  }
  await focusField()
}

async function save() {
  saving.value = true
  message.value = ''
  const patch = {}
  try {
    for (const field of fields.value) {
      if (JSON.stringify(values.value[field.key]) !== JSON.stringify(saved.value[field.key])) {
        patch[field.key] = toPayload(field, values.value[field.key])
      }
    }
    if (!Object.keys(patch).length) {
      message.value = '没有改动'
      messageType.value = 'ok'
      return
    }
    const res = await api.save(patch)
    await load()
    message.value = res.restart_required?.length
      ? `已保存；重启后生效：${res.restart_required.join('、')}`
      : '已保存并立即生效'
    messageType.value = res.restart_required?.length ? 'warn' : 'ok'
    emit('saved', patch)
  } catch (error) {
    message.value = `保存失败：${error.message}`
    messageType.value = 'bad'
  } finally {
    saving.value = false
  }
}
function reset() {
  values.value = JSON.parse(JSON.stringify(saved.value))
  message.value = ''
}

// 自定义库「从 Stash 导入」是立即写盘的：只把这一项的 values/saved 同步成服务器状态，
// 不能整页 load()（会连带丢掉其它字段的未保存修改）。
async function reloadLibraries() {
  const field = (props.schema.fields || []).find(item => item.key === 'CUSTOM_LIBRARIES')
  if (!field) return
  try {
    const data = await api.settings()
    const value = normalise(field, data[field.key])
    values.value = { ...values.value, CUSTOM_LIBRARIES: value }
    saved.value = { ...saved.value, CUSTOM_LIBRARIES: JSON.parse(JSON.stringify(value)) }
  } catch {
    /* 读取失败就保持现状，导入结果仍由子组件的提示条展示 */
  }
}

async function focusField() {
  if (!props.focusKey || loading.value) return
  if (ADVANCED_KEYS.has(props.focusKey)) showAdvanced.value = true
  await nextTick()
  requestAnimationFrame(() => {
    const row = document.querySelector(`[data-field-key="${props.focusKey}"]`)
    if (!row) return
    row.scrollIntoView({ behavior: 'smooth', block: 'center' })
    row.classList.add('focused')
    const control = row.querySelector('input, select, textarea, button')
    control?.focus({ preventScroll: true })
    setTimeout(() => row.classList.remove('focused'), 1800)
  })
}

defineExpose({ save, reset, dirty, saving })
watch(() => props.group, load)
watch(() => (props.schema?.fields || []).length, count => { if (count) load() })
watch(() => props.focusKey, focusField)
onMounted(() => { loadCatalog(); load() })
</script>

<template>
  <div class="settings-form">
    <p v-if="message" :class="['banner', messageType]">
      <AppIcon :name="messageType === 'bad' ? 'alert-circle' : messageType === 'warn' ? 'clock' : 'check-circle'" :size="16" />
      <span>{{ message }}</span>
    </p>
    <div v-if="loading" class="settings-form-loading muted">正在读取设置…</div>

    <template v-else>
      <div class="setting-list">
        <div v-for="field in mainFields" :key="field.key" :data-field-key="field.key"
             :class="['setting-row', { wide: WIDE_TYPES.has(field.type) }]">
          <div class="setting-copy">
            <strong><label :for="`${group}-${field.key}`">{{ field.label }}</label><span v-if="field.restart && !allRestart" class="tag">需重启</span></strong>
            <small v-if="field.help">{{ field.help }}</small>
          </div>
          <div class="setting-control">
            <CustomLibrariesEditor v-if="field.key === 'CUSTOM_LIBRARIES'" v-model="values[field.key]" @refresh="reloadLibraries" />
            <ClientProfilesEditor v-else-if="field.key === 'EMBY_CLIENT_PROFILES'" v-model="values[field.key]" />
            <DownloadFlowRulesEditor v-else-if="field.key === 'DOWNLOAD_ROUTE_RULES'" v-model="values[field.key]" mode="route" />
            <DownloadFlowRulesEditor v-else-if="field.key === 'DOWNLOAD_CLASSIFY_RULES'" v-model="values[field.key]" mode="classify" />
            <OrderList v-else-if="field.type === 'order'" :model-value="values[field.key] || ''"
                       :catalog="catalog" @update:model-value="values[field.key] = $event" />
            <textarea v-else-if="field.type === 'json'" :id="`${group}-${field.key}`"
                      v-model="values[field.key]" rows="7" spellcheck="false" />
            <textarea v-else-if="field.type === 'textarea'" :id="`${group}-${field.key}`"
                      v-model="values[field.key]" rows="12" spellcheck="false" />
            <select v-else-if="field.type === 'select'" :id="`${group}-${field.key}`" v-model="values[field.key]">
              <option v-for="choice in field.choices" :key="choice.value" :value="choice.value">{{ choice.label }}</option>
            </select>
            <label v-else-if="field.type === 'bool'" class="switch-row">
              <span class="switch"><input :id="`${group}-${field.key}`" v-model="values[field.key]" type="checkbox" /><span class="switch-track" /></span>
              <span class="muted">{{ values[field.key] ? '已开启' : '已关闭' }}</span>
            </label>
            <input v-else-if="field.type === 'int'" :id="`${group}-${field.key}`" v-model.number="values[field.key]" type="number" />
            <input v-else-if="field.type === 'password'" :id="`${group}-${field.key}`" v-model="values[field.key]" type="password" autocomplete="new-password" />
            <input v-else :id="`${group}-${field.key}`" v-model="values[field.key]" type="text" />
          </div>
        </div>
      </div>

      <CollapsibleCard v-if="advancedFields.length" v-model:open="showAdvanced"
                       title="高级项" :subtitle="`${advancedFields.length} 项不常用参数`" icon="settings">
        <div class="setting-list">
          <div v-for="field in advancedFields" :key="field.key" :data-field-key="field.key"
               :class="['setting-row', { wide: WIDE_TYPES.has(field.type) }]">
            <div class="setting-copy"><strong><label :for="`${group}-${field.key}`">{{ field.label }}</label></strong><small v-if="field.help">{{ field.help }}</small></div>
            <div class="setting-control">
              <textarea v-if="field.type === 'json'" :id="`${group}-${field.key}`" v-model="values[field.key]" rows="5" />
              <textarea v-else-if="field.type === 'textarea'" :id="`${group}-${field.key}`" v-model="values[field.key]" rows="5" spellcheck="false" />
              <input v-else-if="field.type === 'int'" :id="`${group}-${field.key}`" v-model.number="values[field.key]" type="number" />
              <input v-else :id="`${group}-${field.key}`" v-model="values[field.key]" type="text" />
            </div>
          </div>
        </div>
      </CollapsibleCard>
    </template>
  </div>
</template>
