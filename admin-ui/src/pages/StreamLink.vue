<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { api } from '../api'
import AppIcon from '../components/AppIcon.vue'
import { store as appStore } from '../store'

// 原 stash2Alist 的能力，整套搬进管理界面：取流方式 + 网盘映射 + 直链试算。
const MASK = '******'
const MODE_HINTS = {
  redirect: 'Stash 自己的 302 原样交给客户端；原生 Stash 直接从挂载读字节（不返回 302）时会自动回落成转发。',
  alist: '按映射把 Stash 路径换成 Alist/OpenList 路径，向它要 /d/ 直链；拿不到的走服务器代取。',
  cd2: '按 CloudDrive2 的固定格式自己拼直链，最省一次往返。地址必须是客户端能访问到的那个域名，否则会和页面协议/主机对不上。',
  proxy: '服务器跟 302 取字节再转发：占上行带宽，但客户端连不到网盘时最稳。',
}
const values = ref({
  STREAM_MODE: 'redirect', ALIST_URL: '', ALIST_TOKEN: '', CD2_URL: '',
  STREAM_PATH_MAP: [], STREAM_LINK_TTL: 3600,
})
const snapshot = ref('')
const state = ref({ cache: { entries: 0, capacity: 0 }, modes: [], configured: {}, rules: 0 })
const tokenTouched = ref(false)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const testInput = ref('')
const testResult = ref(null)
const testBusy = ref(false)

function payload() {
  const out = { ...values.value }
  if (!tokenTouched.value || out.ALIST_TOKEN === MASK) delete out.ALIST_TOKEN
  out.STREAM_PATH_MAP = (out.STREAM_PATH_MAP || []).filter(rule => rule && rule.local)
  return out
}
const dirty = computed(() => !!snapshot.value && JSON.stringify(payload()) !== snapshot.value)
watch(dirty, value => { appStore.formDirty = value }, { immediate: true })
onUnmounted(() => { if (dirty.value) appStore.formDirty = false })

const modes = computed(() => (state.value.modes && state.value.modes.length ? state.value.modes : [
  { value: 'redirect', label: 'Stash 302 透传' },
  { value: 'alist', label: 'Alist 直链' },
  { value: 'cd2', label: 'CloudDrive2 直链' },
  { value: 'proxy', label: '服务器转发' },
]))

async function load() {
  error.value = ''
  busy.value = true
  try {
    const [settings, info] = await Promise.all([api.settings(), api.streamLink()])
    const next = { ...values.value }
    for (const key of Object.keys(next)) {
      if (key in settings) next[key] = settings[key]
    }
    next.STREAM_PATH_MAP = Array.isArray(next.STREAM_PATH_MAP) ? next.STREAM_PATH_MAP : []
    values.value = next
    tokenTouched.value = false
    state.value = info
    snapshot.value = JSON.stringify(payload())
    notice.value = ''
  } catch (e) { error.value = e.message } finally { busy.value = false }
}

async function save() {
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const patch = payload()
    await api.save(patch)
    values.value.ALIST_TOKEN = patch.ALIST_TOKEN ?? MASK
    tokenTouched.value = false
    state.value = await api.streamLink()
    snapshot.value = JSON.stringify(payload())
    notice.value = '已保存，下一次取流请求就按新设置走'
  } catch (e) { error.value = e.message } finally { busy.value = false }
}

function discard() {
  if (!snapshot.value) return
  load()
  notice.value = '已撤销未保存的修改'
}

function addRule() {
  values.value.STREAM_PATH_MAP = [...(values.value.STREAM_PATH_MAP || []),
    { local: '', alist: '', cd2: '' }]
}
function removeRule(index) {
  const rules = [...(values.value.STREAM_PATH_MAP || [])]
  rules.splice(index, 1)
  values.value.STREAM_PATH_MAP = rules
}

async function runTest() {
  const raw = testInput.value.trim()
  if (!raw) return
  testBusy.value = true
  testResult.value = null
  error.value = ''
  try {
    const params = raw.startsWith('/') ? { path: raw } : { scene: raw }
    testResult.value = await api.streamLinkTest(params)
  } catch (e) { error.value = e.message } finally { testBusy.value = false }
}

async function clearCache() {
  busy.value = true
  try {
    const result = await api.clearStreamCache()
    state.value = { ...state.value, cache: result.cache }
    notice.value = `已清空 ${result.removed} 条直链缓存`
  } catch (e) { error.value = e.message } finally { busy.value = false }
}

onMounted(load)
</script>

<template>
  <section>
    <header class="page-head">
      <div>
        <h1>直链加速</h1>
        <p class="muted">决定视频流怎么出：让客户端直连网盘、自己拼 CloudDrive2 地址，或由服务器转发。原 stash2Alist 的能力已经并在这一页。</p>
      </div>
      <div class="actions">
        <button class="btn" :disabled="busy" @click="load"><AppIcon name="refresh" :size="15" />重新读取</button>
        <button class="btn primary" :disabled="busy || !dirty" @click="save"><AppIcon name="save" :size="15" />{{ busy ? '保存中…' : '保存' }}</button>
      </div>
    </header>

    <p v-if="error" class="banner bad"><AppIcon name="alert-circle" :size="16" />{{ error }}</p>
    <p v-if="notice" class="banner ok"><AppIcon name="check-circle" :size="16" />{{ notice }}</p>

    <div class="card">
      <div class="card-head"><div><h2>取流方式</h2><p class="muted">所有客户端（网页端 + App）共用一套；改完保存即刻生效。</p></div></div>
      <div class="mode-grid">
        <button v-for="mode in modes" :key="mode.value"
                :class="['mode-card', { active: values.STREAM_MODE === mode.value }]"
                @click="values.STREAM_MODE = mode.value">
          <span class="mode-radio"><i /></span>
          <strong>{{ mode.label }}</strong>
          <small>{{ MODE_HINTS[mode.value] || '' }}</small>
        </button>
      </div>
    </div>

    <div class="card">
      <div class="card-head"><div><h2>网盘地址</h2><p class="muted">只填当前模式用得到的；密钥不会下发到客户端。</p></div></div>
      <div class="form-grid">
        <div class="field wide">
          <label for="alist-url">Alist / OpenList 地址</label>
          <input id="alist-url" v-model.trim="values.ALIST_URL" type="url" placeholder="http://alist.local:5244" spellcheck="false" />
          <small>alist 模式用它请求 <code>/d/&lt;路径&gt;</code> 拿直链。</small>
        </div>
        <div class="field wide">
          <label for="alist-token">Alist 令牌</label>
          <input id="alist-token" v-model.trim="values.ALIST_TOKEN" type="password"
                 :placeholder="state.configured.alist_token ? '已配置，留空=不修改' : '路径需要认证时才填'"
                 autocomplete="new-password" @input="tokenTouched = true" />
          <small>作为 <code>Authorization</code> 请求头透传给 Alist。</small>
        </div>
        <div class="field wide">
          <label for="cd2-url">CloudDrive2 地址</label>
          <input id="cd2-url" v-model.trim="values.CD2_URL" type="url" placeholder="https://cd2.example.com:8081" spellcheck="false" />
          <small>必须是<strong>客户端能访问到</strong>的地址（协议与主机都取自它）。网页端走 https 时，这里也必须是 https。</small>
        </div>
        <div class="field">
          <label for="ttl">直链缓存（秒）</label>
          <input id="ttl" v-model.number="values.STREAM_LINK_TTL" type="number" min="0" step="60" />
          <small>带 <code>?t=</code> 过期时间的签名链接会自动按剩余时间缩短；0 = 不缓存。</small>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>路径映射</h2><p class="muted">最长前缀匹配：Stash 里的路径前缀 → Alist / CloudDrive2 里的路径前缀。目标留空表示「去掉前缀后原样拼」。</p></div>
        <div class="actions"><button class="btn" @click="addRule"><AppIcon name="plus" :size="15" />添加规则</button></div>
      </div>
      <div v-if="!(values.STREAM_PATH_MAP || []).length" class="empty-state" style="min-height:150px;padding:18px">
        <AppIcon name="link" :size="26" />
        <p>还没有映射规则。例如：<code>/netdisk/CloudDrive</code> → Alist <code>/115</code>、CD2 留空。</p>
      </div>
      <div v-else class="map-list">
        <div class="map-head"><span>Stash 路径前缀</span><span>Alist 路径</span><span>CloudDrive2 路径</span><span /></div>
        <div v-for="(rule, index) in values.STREAM_PATH_MAP" :key="index" class="map-row">
          <input v-model.trim="rule.local" placeholder="/netdisk/CloudDrive" spellcheck="false" />
          <input v-model.trim="rule.alist" placeholder="/115（可留空）" spellcheck="false" />
          <input v-model.trim="rule.cd2" placeholder="留空=去掉前缀" spellcheck="false" />
          <button class="btn quiet" :aria-label="`删除第 ${index + 1} 条规则`" @click="removeRule(index)">
            <AppIcon name="trash" :size="14" />
          </button>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>试算与缓存</h2><p class="muted">填场景（<code>scene-179</code> 或 <code>179</code>）或一条 Stash 文件路径，看看实际会算出什么地址。</p></div>
        <div class="actions">
          <span class="small muted">缓存 {{ state.cache.entries }} / {{ state.cache.capacity }} 条</span>
          <button class="btn" :disabled="busy" @click="clearCache"><AppIcon name="trash" :size="14" />清空缓存</button>
        </div>
      </div>
      <div class="test-row">
        <input v-model.trim="testInput" placeholder="scene-179 或 /netdisk/CloudDrive/115/…" spellcheck="false" @keyup.enter="runTest" />
        <button class="btn primary" :disabled="testBusy" @click="runTest"><AppIcon name="play" :size="14" />{{ testBusy ? '试算中…' : '试算' }}</button>
      </div>
      <div v-if="testResult" class="test-result">
        <p :class="['banner', testResult.ok ? 'ok' : 'bad']">
          <AppIcon :name="testResult.ok ? 'check-circle' : 'alert-circle'" :size="16" />
          {{ testResult.ok ? '算出了直链' : (testResult.reason || '没有算出直链') }}
        </p>
        <dl>
          <dt>模式</dt><dd>{{ testResult.mode }}</dd>
          <dt>Stash 路径</dt><dd><code>{{ testResult.path }}</code></dd>
          <dt>映射后</dt><dd><code>{{ testResult.mapped || '（未命中规则）' }}</code></dd>
          <template v-if="testResult.url"><dt>直链</dt><dd><code>{{ testResult.url }}</code></dd></template>
        </dl>
      </div>
    </div>

    <div v-if="dirty" class="savebar">
      <small class="dirty-hint">直链设置有未保存的修改</small>
      <div class="actions">
        <button class="btn quiet" @click="discard">撤销</button>
        <button class="btn primary" :disabled="busy" @click="save"><AppIcon name="save" :size="15" />保存</button>
      </div>
    </div>

    <details class="technical-details">
      <summary>取流顺序与回落</summary>
      <p>每次播放按顺序尝试：① 当前模式算直链（alist / cd2）→ ② Stash 自己的 302 → ③ 服务器转发。任何一步算不出、或者直链协议和页面不一致（https 页面 + http 直链会被浏览器当混合内容拦掉），都会自动落到下一级，不会把浏览器会拦的地址丢给播放器。</p>
      <p>网页端能播跨域直链，是因为 <code>basehtmlplayer.js</code> 里的 <code>crossOrigin</code> 已被本服务运行时改写掉；这是 302 直连能在浏览器里工作的前提。</p>
    </details>
  </section>
</template>

<style scoped>
.mode-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
.mode-card {
  display: flex; flex-direction: column; gap: 6px; text-align: left; padding: 14px 16px;
  border: 1px solid var(--border); border-radius: 12px; background: var(--surface-2);
  color: var(--fg); cursor: pointer; transition: border-color .15s, background .15s;
  /* 全局 button 带 nowrap：说明文字必须能换行，否则卡片被撑破成横向滚动 */
  white-space: normal;
}
.mode-card:hover { border-color: var(--ring); }
.mode-card small { white-space: normal; }
.mode-card.active { border-color: var(--primary); background: var(--surface-3); }
.mode-card small { color: var(--fg-muted); line-height: 1.5; }
.mode-radio { width: 16px; height: 16px; border-radius: 50%; border: 1.5px solid var(--border); display: grid; place-items: center; }
.mode-card.active .mode-radio { border-color: var(--primary); }
.mode-card.active .mode-radio i { width: 8px; height: 8px; border-radius: 50%; background: var(--primary); }
.map-list { display: flex; flex-direction: column; gap: 8px; }
.map-head, .map-row { display: grid; grid-template-columns: 1.2fr 1fr 1fr 44px; gap: 8px; align-items: center; }
.map-head { color: var(--fg-muted); font-size: 12px; }
.test-row { display: flex; gap: 8px; align-items: center; }
.test-row input { flex: 1; }
.test-result dl { display: grid; grid-template-columns: 110px 1fr; gap: 6px 12px; margin: 10px 0 0; }
.test-result dt { color: var(--fg-muted); font-size: 13px; }
.test-result dd { margin: 0; word-break: break-all; }
@media (max-width: 720px) {
  .map-head { display: none; }
  .map-row { grid-template-columns: 1fr; }
}
</style>
