<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { api } from '../api'
import AppIcon from '../components/AppIcon.vue'
import { store as appStore } from '../store'
import { useClipboard } from '../composables/useClipboard'

// 原 stash2Alist 的能力，整套搬进管理界面：取流方式 + 网盘映射 + 直链试算。
const MASK = '******'
const MODE_HINTS = {
  redirect: 'Stash 自己的 302 原样交给客户端；原生 Stash 直接从挂载读字节（不返回 302）时会自动回落成转发。',
  alist: '按映射把 Stash 路径换成 Alist/OpenList 路径，向它要 /d/ 直链；拿不到的走服务器代取。',
  cd2: '按 CloudDrive2 的固定格式自己拼直链，最省一次往返。协议不用管：按客户端访问本服务的协议自动选基址。',
  proxy: '服务器跟 302 取字节再转发：占上行带宽，但客户端连不到网盘时最稳。',
}
const values = ref({
  STREAM_MODE: 'redirect', ALIST_URL: '', ALIST_TOKEN: '', CD2_URL: '', CD2_URL_HTTP: '',
  STREAM_MIXED_CONTENT: 'direct', STREAM_PATH_MAP: [], STREAM_LINK_TTL: 3600,
})
const snapshot = ref('')
const state = ref({
  cache: { entries: 0, capacity: 0 }, modes: [], configured: {}, rules: 0,
  bases: [], host: '', mixed_content: { value: 'direct', label: '' },
})
const tokenTouched = ref(false)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const testInput = ref('')
const testResult = ref(null)
const testBusy = ref(false)
const probe = ref([])
const probeBusy = ref(false)
const { copied, copy } = useClipboard()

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
const usesCd2 = computed(() => values.value.STREAM_MODE === 'cd2')
const usesAlist = computed(() => values.value.STREAM_MODE === 'alist')
const ruleCount = computed(() => (values.value.STREAM_PATH_MAP || []).filter(rule => rule && rule.local).length)

// 选了会自己算直链的模式却缺配置/缺映射时先说实话，别等播不出来才发现
const modeWarning = computed(() => {
  const mode = values.value.STREAM_MODE
  if (mode === 'cd2' && !values.value.CD2_URL && !values.value.CD2_URL_HTTP) {
    return 'cd2 模式还没填任何 CloudDrive2 地址，算不出直链，会逐级回落到 Stash 302 → 服务器转发。'
  }
  if (mode === 'alist' && !values.value.ALIST_URL) {
    return 'alist 模式还没填 Alist 地址，取流会回落到 Stash 302 → 服务器转发。'
  }
  if ((mode === 'alist' || mode === 'cd2') && !ruleCount.value) {
    return `${mode} 模式还没有路径映射规则，任何路径都算不出直链。`
  }
  return ''
})

async function load(silent = false) {
  if (silent !== true && dirty.value && !window.confirm('重新读取会丢掉未保存的修改，继续？')) return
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
  load(true)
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

function resolvedOf(key) {
  const item = (state.value.bases || []).find(base => base.key === key)
  return item && item.dynamic ? item.url : ''
}

function probeOf(key) {
  return (probe.value || []).find(item => item.key === key) || null
}

function probeText(item) {
  if (!item) return ''
  if (item.ok) {
    const size = (item.content_range || '').split('/')[1]
    const gb = size ? ` · ${(Number(size) / 1e9).toFixed(2)} GB` : ''
    return `可达 · ${item.status}${gb} · ${item.ms}ms`
  }
  return `不通 · ${item.error || `HTTP ${item.status || '无响应'}`}${item.ms ? ` · ${item.ms}ms` : ''}`
}

async function runProbe() {
  const raw = testInput.value.trim()
  probeBusy.value = true
  error.value = ''
  try {
    const params = !raw ? {} : (raw.startsWith('/') ? { path: raw } : { scene: raw })
    probe.value = (await api.streamLinkProbe(params)).results || []
  } catch (e) { error.value = e.message } finally { probeBusy.value = false }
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
  <section :class="{ 'has-savebar': dirty }">
    <header class="page-head">
      <div>
        <h1>直链加速</h1>
        <p class="muted">决定视频流怎么出：让客户端直连网盘、自己拼 CloudDrive2 地址，或由服务器转发。原 stash2Alist 的能力已经并入这一页。</p>
      </div>
      <div class="actions">
        <button class="btn" :disabled="busy" @click="load()"><AppIcon name="refresh" :size="15" />重新读取</button>
        <button class="btn primary" :disabled="busy || !dirty" :title="dirty ? '保存直链设置' : '没有未保存的修改'" @click="save">
          <AppIcon name="save" :size="15" />{{ busy ? '保存中…' : '保存' }}
        </button>
      </div>
    </header>

    <p v-if="error" class="banner bad"><AppIcon name="alert-circle" :size="16" />{{ error }}</p>
    <p v-if="notice" class="banner ok"><AppIcon name="check-circle" :size="16" />{{ notice }}</p>

    <div class="card">
      <div class="card-head">
        <div><h2>取流方式</h2><p class="muted">所有客户端（网页端 + App）共用一套；改完保存即刻生效。</p></div>
      </div>
      <div class="card-body">
        <div class="mode-grid">
          <button v-for="mode in modes" :key="mode.value"
                  :class="['mode-card', { active: values.STREAM_MODE === mode.value }]"
                  :aria-pressed="values.STREAM_MODE === mode.value"
                  @click="values.STREAM_MODE = mode.value">
            <span class="mode-radio"><AppIcon v-if="values.STREAM_MODE === mode.value" name="check" :size="11" :stroke-width="3" /></span>
            <strong>{{ mode.label }}</strong>
            <small>{{ MODE_HINTS[mode.value] || '' }}</small>
          </button>
        </div>
        <p v-if="modeWarning" class="banner warn mode-warning">
          <AppIcon name="alert-circle" :size="16" />{{ modeWarning }}
        </p>
      </div>
    </div>

    <div :class="['card', 'provider', { 'is-unused': !usesCd2 }]">
      <div class="card-head">
        <div>
          <h2>CloudDrive2 直链 <span :class="['badge', usesCd2 ? 'ok' : '']">{{ usesCd2 ? '当前使用' : '当前模式未使用' }}</span></h2>
          <p class="muted">同一台 CloudDrive2 通常有两个入口。两条都填，按<strong>客户端访问本服务的协议</strong>自动选：http 请求走 http 地址（局域网不绕公网），https 请求走 https 地址。</p>
        </div>
        <div class="actions">
          <button class="btn" :disabled="probeBusy || !(values.CD2_URL || values.CD2_URL_HTTP)"
                  :title="testInput.trim() ? '逐个探测两个 CloudDrive2 地址上的这条文件' : '逐个探测两个 CloudDrive2 地址是否可达'"
                  @click="runProbe">
            <AppIcon name="play" :size="14" />{{ probeBusy ? '检测中…' : '检测地址' }}
          </button>
        </div>
      </div>
      <div class="card-body">
        <div class="form-grid">
          <div class="field wide">
            <label for="cd2-url-https">CloudDrive2 地址 · 公网<span class="scheme-badge is-https">https</span></label>
            <input id="cd2-url-https" v-model.trim="values.CD2_URL" type="text" placeholder="https://cd2.example.com:8081" spellcheck="false" />
            <small>https 请求拿它拼直链；这一栏空着时 http 请求也没有地址可用。</small>
            <p v-if="probeOf('CD2_URL')" :class="['probe-line', probeOf('CD2_URL').ok ? 'ok' : 'bad']">
              <AppIcon :name="probeOf('CD2_URL').ok ? 'check-circle' : 'alert-circle'" :size="14" />
              <span>检测：{{ probeText(probeOf('CD2_URL')) }}</span>
            </p>
          </div>
          <div class="field wide">
            <label for="cd2-url-http">CloudDrive2 地址 · 局域网<span class="scheme-badge is-http">http</span></label>
            <input id="cd2-url-http" v-model.trim="values.CD2_URL_HTTP" type="text" placeholder="19798 或 http://{host}:19798" spellcheck="false" />
            <small><strong>Stash 与 CD2 同机时只填端口</strong>（如 <code>19798</code>），主机自动取客户端访问本服务的那个，换 IP / 主机名都不用改配置；也可写完整地址。留空则 http 请求也走公网地址。</small>
            <p v-if="resolvedOf('CD2_URL_HTTP')" class="probe-line">
              <span>解析为 <code>{{ resolvedOf('CD2_URL_HTTP') }}</code> · 本页主机 <code>{{ state.host || '—' }}</code></span>
            </p>
            <p v-if="probeOf('CD2_URL_HTTP')" :class="['probe-line', probeOf('CD2_URL_HTTP').ok ? 'ok' : 'bad']">
              <AppIcon :name="probeOf('CD2_URL_HTTP').ok ? 'check-circle' : 'alert-circle'" :size="14" />
              <span>检测：{{ probeText(probeOf('CD2_URL_HTTP')) }}</span>
            </p>
          </div>
          <div class="field wide">
            <label for="mixed">https 页面只拿到 http 直链时</label>
            <select id="mixed" v-model="values.STREAM_MIXED_CONTENT">
              <option value="direct">照样给 http 直链</option>
              <option value="proxy">回落服务器转发</option>
            </select>
            <small>对 alist / cd2 自己拼的直链都生效；只有「https 访问 + 没有 https 地址」才会触发。给直链省带宽，但网页端会被浏览器当混合内容拦掉。</small>
          </div>
        </div>
      </div>
    </div>

    <div :class="['card', 'provider', { 'is-unused': !usesAlist }]">
      <div class="card-head">
        <div>
          <h2>Alist / OpenList <span :class="['badge', usesAlist ? 'ok' : '']">{{ usesAlist ? '当前使用' : '当前模式未使用' }}</span></h2>
          <p class="muted">直链由 Alist 自己发：路径映射成 Alist 路径后请求 <code>/d/</code>，地址与协议都归 Alist 管，本页不按访问协议改写。</p>
        </div>
      </div>
      <div class="card-body">
        <div class="form-grid">
          <div class="field wide">
            <label for="alist-url">Alist / OpenList 地址</label>
            <input id="alist-url" v-model.trim="values.ALIST_URL" type="url" placeholder="http://alist.example.com:5244" spellcheck="false" />
            <small>只用于 alist 模式；留空则 alist 模式不可用。</small>
          </div>
          <div class="field wide">
            <label for="alist-token">Alist 令牌</label>
            <input id="alist-token" v-model.trim="values.ALIST_TOKEN" type="password"
                   :placeholder="state.configured.alist_token ? '已配置，留空=不修改' : '路径需要认证时才填'"
                   autocomplete="new-password" @input="tokenTouched = true" />
            <small>作为 <code>Authorization</code> 请求头透传给 Alist。</small>
          </div>
          <div class="field">
            <label for="ttl">Alist 直链缓存（秒）</label>
            <input id="ttl" v-model.number="values.STREAM_LINK_TTL" type="number" min="0" step="60" />
            <small>只缓存 Alist 要回来的直链；带 <code>?t=</code> 过期时间的按剩余时间自动缩短，0 = 不缓存。CD2 直链是现拼的，不走缓存。</small>
          </div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>路径映射</h2><p class="muted">最长前缀匹配：Stash 里的路径前缀 → Alist / CloudDrive2 里的路径前缀。目标留空表示「去掉前缀后原样拼」；没有命中规则的路径算不出直链。</p></div>
        <div class="actions"><button class="btn" @click="addRule"><AppIcon name="plus" :size="15" />添加规则</button></div>
      </div>
      <div class="card-body">
        <div v-if="!ruleCount" class="empty-state" style="min-height:150px;padding:18px">
          <AppIcon name="link" :size="26" />
          <p>还没有映射规则。例如：<code>/netdisk/CloudDrive</code> → Alist <code>/115</code>、CD2 留空。</p>
        </div>
        <div v-else class="map-list">
          <div class="map-head"><span>#</span><span>Stash 路径前缀</span><span>Alist 路径</span><span>CloudDrive2 路径</span><span /></div>
          <div v-for="(rule, index) in values.STREAM_PATH_MAP" :key="index" class="map-row">
            <span class="map-idx">{{ index + 1 }}</span>
            <input v-model.trim="rule.local" placeholder="/netdisk/CloudDrive" spellcheck="false" :aria-label="`第 ${index + 1} 条规则的 Stash 路径前缀`" />
            <input v-model.trim="rule.alist" placeholder="/115（可留空）" spellcheck="false" :aria-label="`第 ${index + 1} 条规则的 Alist 路径`" />
            <input v-model.trim="rule.cd2" placeholder="留空=去掉前缀" spellcheck="false" :aria-label="`第 ${index + 1} 条规则的 CloudDrive2 路径`" />
            <button class="btn quiet" :aria-label="`删除第 ${index + 1} 条规则`" @click="removeRule(index)">
              <AppIcon name="trash" :size="14" />
            </button>
          </div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>试算与缓存</h2><p class="muted">填场景（<code>scene-179</code> 或 <code>179</code>）或一条 Stash 文件路径，看实际会算出什么地址；填了之后再点上面的「检测地址」，探测的就是这条文件。</p></div>
        <div class="actions">
          <span class="small muted">缓存 {{ state.cache.entries }} / {{ state.cache.capacity }} 条</span>
          <button class="btn" :disabled="busy" @click="clearCache"><AppIcon name="trash" :size="14" />清空缓存</button>
        </div>
      </div>
      <div class="card-body">
        <div class="test-row">
          <input v-model.trim="testInput" placeholder="scene-179 或 /netdisk/CloudDrive/115/…" spellcheck="false" @keyup.enter="runTest" />
          <button class="btn primary" :disabled="testBusy" @click="runTest"><AppIcon name="play" :size="14" />{{ testBusy ? '试算中…' : '试算' }}</button>
        </div>
        <div v-if="testResult" class="test-result">
          <p :class="['banner', testResult.ok ? 'ok' : 'bad']">
            <AppIcon :name="testResult.ok ? 'check-circle' : 'alert-circle'" :size="16" />
            {{ testResult.ok ? `算出了直链（本次按 ${testResult.scheme || '当前'} 协议）` : (testResult.reason || '没有算出直链') }}
          </p>
          <dl>
            <dt>模式</dt><dd>{{ testResult.mode }}</dd>
            <dt>Stash 路径</dt><dd><code>{{ testResult.path }}</code></dd>
            <dt>映射后</dt><dd><code>{{ testResult.mapped || '（未命中规则）' }}</code></dd>
            <template v-if="testResult.base">
              <dt>用的基址</dt>
              <dd><code>{{ testResult.base }}</code>{{ testResult.scheme_match === false ? '（没有同协议基址，退回这一条）' : '' }}</dd>
            </template>
          </dl>
          <div v-if="testResult.urls" class="url-pair">
            <div v-for="key in ['http', 'https']" :key="key" class="url-row">
              <span class="url-label"><span :class="['scheme-badge', key === 'https' ? 'is-https' : 'is-http']">{{ key }}</span>访问会拿到</span>
              <code>{{ testResult.urls[key] || '（没有可用基址）' }}</code>
              <button v-if="testResult.urls[key]" class="btn quiet copy-btn"
                      :title="`复制 ${key} 直链`" @click="copy(testResult.urls[key])">
                <AppIcon :name="copied === testResult.urls[key] ? 'check' : 'copy'" :size="13" />{{ copied === testResult.urls[key] ? '已复制' : '复制' }}
              </button>
            </div>
          </div>
        </div>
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
      <p>每次播放按顺序尝试：① 当前模式算直链（alist / cd2）→ ② Stash 自己的 302 → ③ 服务器转发。算不出来就往后落一级，不会把半截地址丢给播放器。</p>
      <p><strong>cd2 模式按访问协议选基址</strong>：http 请求优先用「http / 局域网」那条，https 请求优先用「https / 公网」那条；没有同协议的才退回另一条（http 页面升到 https 地址不算混合内容，反过来会被浏览器拦掉，这时由「https 页面只拿到 http 直链时」决定给直链还是回落转发）。302 响应带 <code>Cache-Control: no-store</code>，避免客户端把按另一协议算出来的链接缓存住。</p>
      <p>局域网地址里写 <code>{host}</code> 或只填端口时，主机取本次请求的 <code>Host</code>（反代看 <code>X-Forwarded-Host</code>）：用哪个 IP / 域名访问 stashtool，直链就用哪个。</p>
      <p>上游 Stash 自己的 302 仍按老口径：https 页面 + http 直链一律回落服务器转发 —— 那条地址不是本页配的，判断不了客户端能不能访问。</p>
      <p>网页端能播跨域直链，是因为 <code>basehtmlplayer.js</code> 里的 <code>crossOrigin</code> 已被本服务运行时改写掉；这是 302 直连能在浏览器里工作的前提。</p>
    </details>
  </section>
</template>

<style scoped>
.has-savebar { padding-bottom: 64px; }
.scheme-badge {
  display: inline-block; margin-left: 6px; padding: 1px 6px; border-radius: 999px;
  border: 1px solid var(--border); background: var(--surface-3);
  color: var(--fg-muted); font-size: 11px; font-weight: 600; letter-spacing: .02em;
  white-space: nowrap;
}
.scheme-badge.is-https { border-color: var(--ok); color: var(--ok); }
.scheme-badge.is-http { border-color: var(--border); color: var(--fg-muted); }
.field label { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.card-head h2 .badge { margin-left: 8px; vertical-align: middle; transform: translateY(-1px); }
/* 当前模式用不到的网盘卡片淡出；鼠标进入或聚焦时恢复正常，不影响编辑 */
.provider.is-unused .card-body { opacity: .68; }
.provider.is-unused .card-body:hover,
.provider.is-unused .card-body:focus-within { opacity: 1; }
.mode-warning { margin: 14px 0 0; }
.probe-line {
  display: flex; align-items: flex-start; gap: 6px; margin: 6px 0 0;
  font-size: 12px; white-space: normal; word-break: break-word;
}
.probe-line.ok { color: var(--ok); }
.probe-line.bad { color: var(--bad); }
.probe-line svg { flex: none; margin-top: 2px; }
.url-pair { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; }
.url-row { display: flex; align-items: flex-start; gap: 8px; flex-wrap: wrap; }
.url-label { flex: none; display: inline-flex; align-items: center; gap: 4px; color: var(--fg-muted); font-size: 12px; }
.url-label .scheme-badge { margin-left: 0; }
.url-row code { flex: 1 1 320px; min-width: 0; word-break: break-all; line-height: 1.7; }
/* 行内小按钮：全局 button 基础规则是 36px 高（0,1,1），这里靠父类提升特异性压回去 */
.test-result .copy-btn { min-height: 26px; padding: 2px 8px; font-size: 11px; }
.mode-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
.mode-grid .mode-card {
  display: flex; flex-direction: column; gap: 6px; text-align: left; padding: 14px 16px;
  /* 全局 button 基础规则是 align-items:center（0,1,1），这里必须用父类把它压回左对齐 */
  align-items: flex-start;
  border: 1px solid var(--border); border-radius: 12px; background: var(--surface-2);
  color: var(--fg); cursor: pointer; transition: border-color .15s, background .15s;
  /* 全局 button 带 nowrap：说明文字必须能换行，否则卡片被撑破成横向滚动 */
  white-space: normal;
}
.mode-card:hover { border-color: var(--ring); }
.mode-card small { white-space: normal; }
.mode-card.active { border-color: var(--primary); background: var(--surface-3); }
.mode-card small { color: var(--fg-muted); line-height: 1.5; }
.mode-radio {
  width: 18px; height: 18px; flex: none; border-radius: 50%;
  border: 1.5px solid var(--border); display: grid; place-items: center;
}
.mode-card.active .mode-radio { border-color: var(--primary); color: var(--primary); background: var(--primary-soft); }
.map-list { display: flex; flex-direction: column; gap: 8px; }
.map-head, .map-row {
  display: grid; gap: 8px; align-items: center;
  grid-template-columns: 26px minmax(0, 1.2fr) minmax(0, 1fr) minmax(0, 1fr) 44px;
}
.map-head { color: var(--fg-muted); font-size: 12px; }
.map-idx { color: var(--fg-muted); font-size: 11px; text-align: center; font-variant-numeric: tabular-nums; }
.test-row { display: flex; gap: 8px; align-items: center; }
.test-row input { flex: 1; }
.test-result dl { display: grid; grid-template-columns: 110px 1fr; gap: 6px 12px; margin: 10px 0 0; }
.test-result dt { color: var(--fg-muted); font-size: 13px; }
.test-result dd { margin: 0; word-break: break-all; }
@media (max-width: 1279px) {
  .mode-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 720px) {
  .mode-grid { grid-template-columns: 1fr; }
  .map-head { display: none; }
  .map-row { grid-template-columns: 1fr; }
  .map-idx { display: none; }
  .test-row { flex-direction: column; align-items: stretch; }
  .test-row .btn { width: 100%; }
  .test-result dl { grid-template-columns: 1fr; }
}
</style>
