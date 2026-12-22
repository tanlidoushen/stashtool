<script setup>
// 连接卡（API Key 版）：站点 / API Key / 回源代理 / 代理优先 + TLS。
// stashdb.org 是纯 API：一把 API Key（`ApiKey` 请求头）同时覆盖浏览、图片与收藏，
// 不再保存账号密码，也没有「登录/续期」这一层。
// 写 STASHDB_* 到 PATCH /admin/api/settings，再 POST /auth/verify；成功后自增
// state.authVersion，由页面重读 /config 与 /auth-status（组件不自己发窗口请求）。
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '../api'
import { bumpAuth, state } from './useStashdbView'

const expanded = ref(true)
const loading = ref(false)
const saving = ref(false)
const message = ref('')
const error = ref('')
const form = ref({
  url: 'https://stashdb.org',
  apiKey: '',
  proxy: '',
  preferProxy: true,
  verifyTls: true,
})
const keySet = ref(false)

const connected = computed(() => !!(state.config && state.config.enabled && state.auth && state.auth.loggedIn))
const siteLabel = computed(() => (state.config && state.config.base) || form.value.url || 'stashdb.org')
const accountName = computed(() => {
  const me = state.auth && state.auth.me
  return me && me.name ? me.name : ''
})
const accountUrl = computed(() => {
  const base = siteLabel.value.replace(/\/+$/, '')
  return `${base}/account`
})

// 已连接且配置齐全时默认折成一行；掉线/未配置自动展开，别让人找不到入口。
// settled 保证只在首次拿到 config/auth 时决定默认折叠，之后不影响用户手动展开。
let settled = false
watch([() => state.config, () => state.auth], ([config, auth]) => {
  if (!config || settled) return
  settled = true
  expanded.value = !(config.enabled && auth && auth.loggedIn)
}, { immediate: true })

watch(connected, (value) => {
  if (!value) expanded.value = true
})

async function loadSettings() {
  try {
    const data = await api.settings()
    form.value.url = data.STASHDB_URL || form.value.url
    form.value.proxy = data.STASHDB_PROXY || ''
    form.value.preferProxy = data.STASHDB_PREFER_PROXY !== false
    form.value.verifyTls = data.STASHDB_VERIFY_TLS !== false
    keySet.value = data.STASHDB_API_KEY === '******'
    form.value.apiKey = ''
  } catch (e) {
    error.value = `读取设置失败：${e.message}`
  }
}

/** 后端密码字段 GET 返回掩码；空着就别写，免得把真 Key 覆盖成空串。 */
function patchBody() {
  const patch = {
    STASHDB_URL: (form.value.url || '').trim(),
    STASHDB_PROXY: (form.value.proxy || '').trim(),
    STASHDB_PREFER_PROXY: !!form.value.preferProxy,
    STASHDB_VERIFY_TLS: !!form.value.verifyTls,
  }
  if (form.value.apiKey.trim()) patch.STASHDB_API_KEY = form.value.apiKey.trim()
  return patch
}

function verifyErrorText(result) {
  const code = (result && result.error) || ''
  if (code === 'not_configured') return '还没填 API Key：在 StashDB 账号页生成后粘贴进来。'
  if (code === 'not_authorized') return 'API Key 被拒：可能已重置或复制不全，去账号页重新生成一把。'
  if (code === 'env_locked') return (result && result.detail) || 'API Key 由环境变量提供，改这里不生效。'
  if (code === 'upstream_failed') return `连不上站点：${(result && result.detail) || '网络或代理不可用'}`
  return (result && result.detail) || code || '验证失败'
}

async function doVerify(apiKey) {
  const result = await api.stashdbVerify(apiKey ? { apiKey } : {})
  if (result && result.ok) {
    const name = (result.me && result.me.name) || ''
    message.value = name ? `API Key 有效，已连接为 ${name}。` : 'API Key 有效。'
    error.value = ''
    form.value.apiKey = ''
    bumpAuth()
    await loadSettings()
    return true
  }
  error.value = verifyErrorText(result)
  return false
}

async function saveAndVerify() {
  if (saving.value) return
  saving.value = true
  error.value = ''
  message.value = ''
  try {
    await api.save(patchBody())
    // 刚填的 Key 直接用于验证；没填则验配置里已存的那把
    await doVerify(form.value.apiKey.trim())
  } catch (e) {
    error.value = e.status === 409
      ? `这些配置由环境变量提供，改这里不生效：${e.message}`
      : `保存失败：${e.message}`
  } finally {
    saving.value = false
  }
}

async function verifyOnly() {
  if (loading.value) return
  loading.value = true
  error.value = ''
  message.value = ''
  try {
    await doVerify(form.value.apiKey.trim())
  } catch (e) {
    error.value = `验证请求失败：${e.message}`
  } finally {
    loading.value = false
  }
}

onMounted(loadSettings)
</script>

<template>
  <section class="sdb-connect card" :class="{ 'is-compact': connected && !expanded }">
    <!-- 折起态：一行状态 + 改 Key（标准卡片与按钮，不做胶囊卡） -->
    <div v-if="connected && !expanded" class="sdb-connect-row">
      <span class="sdb-dot" aria-hidden="true"></span>
      <div class="sdb-connect-copy">
        <strong>已连接 {{ siteLabel }}</strong>
        <small>
          API Key 认证<template v-if="accountName"> · 账号 {{ accountName }}</template>
        </small>
      </div>
      <button type="button" class="btn quiet" @click="expanded = true">连接设置</button>
    </div>

    <template v-else>
      <div class="card-head">
        <div>
          <h3>{{ connected ? '连接设置' : '连接 StashDB' }}</h3>
          <p>
            {{ connected
              ? '改完保存会重新校验一次；API Key 留空表示不修改。'
              : '只需一把 API Key：浏览、图片、收藏都用它，账号密码不再保存。' }}
          </p>
        </div>
        <button v-if="connected" type="button" class="btn quiet" @click="expanded = false">收起</button>
      </div>
      <div class="card-body">
        <div v-if="error" class="banner bad">{{ error }}</div>
        <div v-else-if="message" class="banner ok">{{ message }}</div>
        <div v-if="!state.config" class="muted small">读取连接配置…</div>
        <template v-else>
          <div class="sdb-connect-grid">
            <label class="field">
              <span>站点地址</span>
              <input v-model="form.url" type="url" placeholder="https://stashdb.org" spellcheck="false">
              <small>不带 /graphql；换其它 stash-box 实例时填它的根地址。</small>
            </label>
            <label class="field">
              <span>API Key</span>
              <input
                v-model="form.apiKey"
                type="password"
                autocomplete="off"
                spellcheck="false"
                :placeholder="keySet ? '已保存，留空表示不修改' : '粘贴 StashDB 账号页的 API Key'"
              >
              <small>
                StashDB 站内「账号设置 → API Key」生成；
                <a :href="accountUrl" target="_blank" rel="noopener noreferrer">打开账号页 ↗</a>
              </small>
            </label>
            <label class="field">
              <span>回源代理</span>
              <input v-model="form.proxy" type="text" placeholder="http://127.0.0.1:7890" spellcheck="false">
              <small>留空表示直连；GraphQL、图片、收藏都走它。</small>
            </label>
            <div class="field sdb-connect-toggles">
              <label class="sdb-toggle-row">
                <span class="switch">
                  <input v-model="form.preferProxy" type="checkbox">
                  <span class="switch-track"></span>
                </span>
                <span>优先走代理<small>关掉后先直连，失败再换代理。</small></span>
              </label>
              <label class="sdb-toggle-row">
                <span class="switch">
                  <input v-model="form.verifyTls" type="checkbox">
                  <span class="switch-track"></span>
                </span>
                <span>校验 TLS<small>自签证书的私有 stash-box 才需要关。</small></span>
              </label>
            </div>
          </div>
          <div class="sdb-connect-actions">
            <button type="button" class="btn primary" :disabled="saving" @click="saveAndVerify">
              {{ saving ? '保存并验证中…' : '保存并验证' }}
            </button>
            <button type="button" class="btn" :disabled="loading" @click="verifyOnly">
              {{ loading ? '验证中…' : (keySet ? '验证已保存的 Key' : '验证 Key') }}
            </button>
            <span v-if="accountName" class="sdb-connect-ok num">已验证：{{ accountName }}</span>
            <span v-if="state.auth && state.auth.lastErr" class="sdb-connect-err">
              上次失败：{{ state.auth.lastErr }}
            </span>
          </div>
        </template>
      </div>
    </template>
  </section>
</template>

<style scoped>
.sdb-connect { margin-bottom: 14px; }

/* 折起态也用标准卡片：圆角恒为 .card 的 --radius，不再是胶囊 */
.sdb-connect.is-compact { background: var(--surface-2); }

.sdb-connect-row {
  display: flex; align-items: center; gap: 12px; padding: 13px 16px;
}
.sdb-dot {
  width: 8px; height: 8px; flex: none; border-radius: 50%;
  background: var(--ok); box-shadow: 0 0 0 3px var(--ok-soft);
}
.sdb-connect-copy { flex: 1; min-width: 0; }
.sdb-connect-copy strong { display: block; font-size: 13px; font-weight: 600; overflow-wrap: anywhere; }
.sdb-connect-copy small { display: block; margin-top: 2px; color: var(--fg-muted); font-size: 11px; overflow-wrap: anywhere; }
.sdb-connect-grid {
  display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px 20px;
}
.sdb-connect-grid .field { min-width: 0; }
.sdb-connect-grid input { min-height: 37px; }
.sdb-connect-grid .field small a { color: var(--link); }
.sdb-connect-toggles { display: grid; gap: 10px; }
.sdb-toggle-row { display: flex; align-items: flex-start; gap: 10px; font-size: 12px; }
.sdb-toggle-row > span:last-child { display: grid; gap: 2px; }
.sdb-toggle-row small { color: var(--fg-muted); font-size: 11px; line-height: 1.45; }
.sdb-connect-actions {
  display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
  margin-top: 16px; padding-top: 14px; border-top: 1px solid var(--border);
}
.sdb-connect-err { color: var(--bad); font-size: 11px; word-break: break-word; }
.sdb-connect-ok { color: var(--ok); font-size: 11px; }

@media (max-width: 768px) {
  .sdb-connect-grid { grid-template-columns: 1fr; }
}
@media (max-width: 640px) {
  .sdb-connect-grid input { font-size: 16px; min-height: 44px; }
  .sdb-connect-actions .btn { min-height: 44px; }

  /* 折起态在手机上改成两行：圆点+文案一行、按钮独占一行。 */
  .sdb-connect-row {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr);
    gap: 4px 10px;
    align-items: center;
  }
  .sdb-connect-row .btn {
    grid-column: 1 / -1;
    width: 100%;
    margin-top: 8px;
  }
}
</style>
