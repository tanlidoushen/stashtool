<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { api } from '../api'
import AppIcon from '../components/AppIcon.vue'
import ScrapeQueueCard from '../components/ScrapeQueueCard.vue'
import { replace, settingsPath } from '../router'

// 文件刮削（docs/96）：归类完成自动触发 / 手动路径 / 按目录补刮。
// 源与路由在这一页编辑（PAGE_MANAGED_KEYS）；行为参数在「设置 → 刮削」。
// 队列（状态机、筛选、批量动作、事件流水）在 components/ScrapeQueueCard.vue。
const status = ref({ enabled: false, paused: false, stats: { by_state: {} }, config: {}, routes: {}, sources: [], content_types: {} })
const busy = ref(false)
const error = ref('')
const notice = ref('')

const draft = reactive({ routes: {}, sources: [], watch_dirs: [] })
const dirty = ref(false)
const ctype = ref('western')
const probeRows = ref([])
const probeBusy = ref(false)

const manualText = ref('')
const manualType = ref('')
const manualForced = ref(false)
const manualMode = ref('metadata')      // metadata=只刮削元数据；assets=补资料
const submitting = ref(false)

const backfillPath = ref('')
const onlyUnscraped = ref(true)
const backfillMode = ref('metadata')

// 两种模式：只刮削元数据（不跑附加活）/ 补资料（只补雪碧图·预览·ed2k，不覆盖元数据）
const MODE_OPTS = [
  { value: 'metadata', label: '只刮削元数据' },
  { value: 'assets', label: '补资料' },
]
const assetsMode = computed(() => manualMode.value === 'assets')
const backfillAssetsMode = computed(() => backfillMode.value === 'assets')
// 补资料针对「这条场景缺什么」，与「有没有 stash_id」无关，所以不套「只补未刮」
const effectiveOnlyUnscraped = computed(() => (backfillAssetsMode.value ? false : onlyUnscraped.value))
const preview = ref(null)
const previewBusy = ref(false)
const backfillBusy = ref(false)

const cfg = computed(() => status.value.config || {})
const types = computed(() => status.value.content_types || { western: '欧美', jav: 'JAV' })
const typeKeys = computed(() => Object.keys(types.value))
const routeIds = computed(() => draft.routes[ctype.value] || [])
const routeSources = computed(() => routeIds.value.map(id => draft.sources.find(s => s.id === id)).filter(Boolean))
const unusedSources = computed(() => draft.sources.filter(s => !routeIds.value.includes(s.id)))

function shortPath(path) {
  const parts = String(path || '').split('/').filter(Boolean)
  return parts.slice(-2).join('/') || path || '—'
}
function openSettings() { replace(settingsPath('scrape')) }

function cloneConfig(payload) {
  draft.routes = JSON.parse(JSON.stringify(payload.routes || {}))
  draft.sources = JSON.parse(JSON.stringify(payload.sources || []))
  draft.watch_dirs = JSON.parse(JSON.stringify(payload.watch_dirs || []))
  dirty.value = false
}

// 队列卡自己的提示（重试 / 跳过 / 清理结果）也走页面顶部这条 banner，别搞两套
function onNotify(payload) {
  if (!payload) return
  if (payload.tone === 'bad') { error.value = payload.text; notice.value = '' }
  else { notice.value = payload.text; error.value = '' }
}

async function load() {
  busy.value = true
  error.value = ''
  try {
    const [info, config] = await Promise.all([api.scrapeStatus(), api.scrapeConfig()])
    status.value = info
    if (!dirty.value) cloneConfig(config)
  } catch (e) { error.value = e.message } finally { busy.value = false }
}

async function togglePause() {
  try {
    if (status.value.paused) await api.scrapeResume()
    else await api.scrapePause()
    status.value = { ...status.value, paused: !status.value.paused }
    notice.value = status.value.paused ? '已暂停：新任务仍可入队，worker 不取。' : '已继续'
  } catch (e) { error.value = e.message }
}

async function runProbe() {
  probeBusy.value = true
  try {
    const result = await api.scrapeProbe()
    probeRows.value = result.sources || []
    notice.value = '源探测完成'
  } catch (e) { error.value = e.message } finally { probeBusy.value = false }
}

async function testTG() {
  try {
    const result = await api.scrapeNotifyTest()
    if (result.ok) notice.value = '测试消息已发送'
    else error.value = result.error || '发送失败'
  } catch (e) { error.value = e.message }
}

// ---- 源编辑
function markDirty() { dirty.value = true }
function moveSource(index, delta) {
  const rows = [...routeIds.value]
  const target = index + delta
  if (target < 0 || target >= rows.length) return
  const [row] = rows.splice(index, 1)
  rows.splice(target, 0, row)
  draft.routes[ctype.value] = rows
  markDirty()
}
function removeFromRoute(index) {
  const rows = [...routeIds.value]
  rows.splice(index, 1)
  draft.routes[ctype.value] = rows
  markDirty()
}
function addToRoute(id) {
  const rows = [...routeIds.value]
  if (!rows.includes(id)) rows.push(id)
  draft.routes[ctype.value] = rows
  markDirty()
}
function toggleEnabled(source) {
  source.enabled = !source.enabled
  markDirty()
}
const newSource = reactive({ id: '', name: '', endpoint: '', domain: '', fingerprint: true })
function addSource() {
  const id = newSource.id.trim().toLowerCase()
  if (!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(id)) { error.value = '源 id 只允许小写字母/数字/-/_'; return }
  if (draft.sources.some(s => s.id === id)) { error.value = `源 id 已存在：${id}`; return }
  if (!/^https?:\/\//.test(newSource.endpoint.trim())) { error.value = 'endpoint 必须是 http(s) 地址'; return }
  draft.sources.push({
    id, name: newSource.name.trim() || id, endpoint: newSource.endpoint.trim().replace(/\/$/, ''),
    kind: 'stash_box', fingerprint: newSource.fingerprint, domain: newSource.domain.trim(), enabled: true,
  })
  addToRoute(id)
  Object.assign(newSource, { id: '', name: '', endpoint: '', domain: '', fingerprint: true })
  notice.value = '已添加源（记得保存）'
}
function addWatchDir() {
  draft.watch_dirs.push({ path: '', content_type: ctype.value, enabled: true })
  markDirty()
}
function removeWatchDir(index) { draft.watch_dirs.splice(index, 1); markDirty() }

async function saveConfig() {
  error.value = ''
  try {
    const watchDirs = draft.watch_dirs
      .filter(row => String(row.path || '').trim())
      .map(row => ({ path: String(row.path).trim(), content_type: row.content_type || ctype.value,
                     enabled: !!row.enabled }))
    const result = await api.scrapeSaveConfig({
      routes: draft.routes, sources: draft.sources, watch_dirs: watchDirs,
    })
    dirty.value = false
    notice.value = '刮削源配置已保存'
    status.value = { ...status.value, routes: result.routes, sources: status.value.sources }
    await load()
  } catch (e) { error.value = e.message }
}

// ---- 手动 / 补刮
async function submitManual() {
  const paths = manualText.value.split('\n').map(line => line.trim()).filter(Boolean)
  if (!paths.length) { error.value = '先贴至少一个路径 / 场景 id'; return }
  const sceneIds = paths.filter(p => /^\d+$/.test(p))
  const filePaths = paths.filter(p => !/^\d+$/.test(p))
  if (assetsMode.value && filePaths.length) {
    error.value = '补资料只接受场景 id（路径请先走「只刮削元数据」入库）'
    return
  }
  submitting.value = true
  error.value = ''
  try {
    const result = await api.scrapeEnqueue({
      paths: filePaths, scene_ids: sceneIds, content_type: manualType.value,
      forced: manualForced.value, mode: manualMode.value,
    })
    notice.value = assetsMode.value
      ? `补资料已入队 ${result.created} 个（重复跳过 ${result.skipped}）`
      : `已入队 ${result.created} 个（重复跳过 ${result.skipped}）`
    manualText.value = ''
  } catch (e) { error.value = e.message } finally { submitting.value = false }
}

async function previewBackfill() {
  if (!backfillPath.value.trim()) { error.value = '先填一个目录（Stash 或 CD2 路径）'; return }
  previewBusy.value = true
  error.value = ''
  try {
    preview.value = await api.scrapeBackfillPreview(backfillPath.value.trim(), effectiveOnlyUnscraped.value)
  } catch (e) { error.value = e.message } finally { previewBusy.value = false }
}

async function runBackfill() {
  if (!preview.value) return
  const count = Math.min(preview.value.total, preview.value.limit)
  const what = backfillAssetsMode.value ? '补资料' : '刮削'
  if (!window.confirm(`把这 ${count} 条登记进${what}队列？（单批上限 ${preview.value.limit} 条）`)) return
  backfillBusy.value = true
  try {
    const result = await api.scrapeBackfill({
      path: preview.value.stash_path, only_unscraped: effectiveOnlyUnscraped.value,
      content_type: manualType.value, forced: manualForced.value, mode: backfillMode.value,
    })
    notice.value = backfillAssetsMode.value
      ? `补资料已入队 ${result.created} 条（重复 ${result.skipped}，目录共 ${result.total} 条）`
      : `补刮已入队 ${result.created} 条（重复 ${result.skipped}，目录共 ${result.total} 条）`
    preview.value = null
  } catch (e) { error.value = e.message } finally { backfillBusy.value = false }
}

onMounted(load)
</script>

<template>
  <section>
    <header class="page-head">
      <div>
        <h1>文件刮削</h1>
        <p class="muted">
          归类完成 → 扫描入库 → 指纹查库（stashdb / theporndb / fansdb，可调顺序）→ 多源合并 → 写回 Stash。
          欧美链路已实现；JAV 只有类型判定与路由槽位。参数在「设置 → 刮削」。
        </p>
      </div>
      <div class="actions">
        <button class="btn" :disabled="busy" @click="load()"><AppIcon name="refresh" :size="15" />重新读取</button>
        <button class="btn" :disabled="probeBusy" @click="runProbe">
          <AppIcon name="activity" :size="15" />{{ probeBusy ? '探测中…' : '探测源' }}
        </button>
        <button class="btn" @click="testTG"><AppIcon name="send" :size="15" />测试 TG</button>
        <button class="btn" @click="togglePause">
          <AppIcon :name="status.paused ? 'play' : 'pause'" :size="15" />{{ status.paused ? '继续' : '暂停' }}
        </button>
        <button class="btn primary" @click="openSettings"><AppIcon name="settings" :size="15" />刮削设置</button>
      </div>
    </header>

    <p v-if="error" class="banner bad"><AppIcon name="alert-circle" :size="16" />{{ error }}</p>
    <p v-if="notice" class="banner ok"><AppIcon name="check-circle" :size="16" />{{ notice }}</p>
    <p v-if="!status.enabled" class="banner warn">
      <AppIcon name="alert-circle" :size="16" />文件刮削当前未启用，
      <button class="inline-link" @click="openSettings">去「设置 → 刮削」打开</button>
    </p>
    <p v-if="status.paused" class="banner warn"><AppIcon name="alert-circle" :size="16" />已暂停：新任务仍可入队，worker 不取。</p>

    <div class="chips scrape-status">
      <span class="chip">
        <small>worker</small>
        <b :class="status.worker_running ? 'ok-text' : 'bad-text'">{{ status.worker_running ? '运行中' : '未运行' }}</b>
      </span>
      <span class="chip"><small>扫描</small><b>{{ cfg.scan_mode === 'fast' ? '只算 phash' : '预览 + 雪碧图 + phash' }}</b></span>
      <span class="chip"><small>源并发</small><b>{{ cfg.concurrency }}</b></span>
      <span class="chip"><small>跳过已刮</small><b>{{ cfg.skip_scraped ? '开' : '关' }}</b></span>
      <span class="chip"><small>时长校验</small><b>{{ cfg.duration_check ? '开' : '关' }}</b></span>
      <span class="chip"><small>路径前缀</small><b>{{ cfg.stash_prefix || '—' }}</b></span>
      <span class="chip"><small>补刮单批</small><b>{{ cfg.backfill_limit }} 条</b></span>
    </div>

    <ScrapeQueueCard :status="status" :types="types" @notify="onNotify" />

    <div class="card">
      <div class="card-head">
        <div><h2>手动刮削</h2><p class="muted">一行一个：Stash/CD2 路径、目录，或场景 id。类型留「自动」时按标签/文件名/指纹判定。</p></div>
      </div>
      <div class="card-body">
        <textarea v-model="manualText" rows="3" class="path-input" placeholder="/netdisk/CloudDrive/115/…/xxx.mp4&#10;29749"></textarea>
        <div class="submit-row">
          <div class="seg mode-seg">
            <label v-for="opt in MODE_OPTS" :key="opt.value"
                   :class="['clib-seg-btn', { active: manualMode === opt.value }]">
              <input v-model="manualMode" type="radio" name="manual-mode" :value="opt.value" class="mode-radio" />{{ opt.label }}
            </label>
          </div>
          <select v-model="manualType" class="mini-select">
            <option value="">自动</option>
            <option v-for="key in typeKeys" :key="key" :value="key">{{ types[key] }}</option>
          </select>
          <label class="check"><input v-model="manualForced" type="checkbox" />强制重刮（已刮过的也跑）</label>
          <button class="btn primary" :disabled="submitting || !status.enabled" @click="submitManual">
            <AppIcon name="play" :size="15" />{{ submitting ? '提交中…' : (assetsMode ? '补资料入队' : '入队') }}
          </button>
          <span v-if="!status.enabled" class="muted small">先到「设置 → 刮削」启用</span>
        </div>
        <p v-if="assetsMode" class="muted small mode-hint">
          补资料模式：只补雪碧图 / 预览（mp4 + webp）/ ed2k，不覆盖标题等元数据。只接受场景 id。
        </p>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div>
          <h2>按目录补刮</h2>
          <p class="muted">
            从 Stash 里挑出目录下的场景分批登记；单批上限 {{ cfg.backfill_limit }} 条。
            「只刮削元数据」按「没有 stash_id」筛，「补资料」只补雪碧图 / 预览 / ed2k（不覆盖元数据）。
          </p>
        </div>
      </div>
      <div class="card-body">
        <div class="submit-row">
          <div class="seg mode-seg">
            <label v-for="opt in MODE_OPTS" :key="opt.value"
                   :class="['clib-seg-btn', { active: backfillMode === opt.value }]">
              <input v-model="backfillMode" type="radio" name="backfill-mode" :value="opt.value" class="mode-radio" />{{ opt.label }}
            </label>
          </div>
          <input v-model="backfillPath" class="path-input one-line" placeholder="/netdisk/CloudDrive/115/… 或 /115/…" />
          <label class="check"><input v-model="onlyUnscraped" type="checkbox" :disabled="backfillAssetsMode" />只补未刮</label>
          <button class="btn" :disabled="previewBusy" @click="previewBackfill">{{ previewBusy ? '统计中…' : '预览数量' }}</button>
          <button class="btn primary" :disabled="!preview || backfillBusy || !preview.total" @click="runBackfill">
            {{ backfillBusy ? '入队中…' : (backfillAssetsMode ? '补资料入队' : '登记入队') }}
          </button>
        </div>
        <p v-if="backfillAssetsMode" class="muted small mode-hint">
          补资料模式：只补雪碧图 / 预览（mp4 + webp）/ ed2k，不覆盖标题等元数据；此时不再按「未刮」筛选。
        </p>
        <div v-if="preview" class="preview-box">
          <p><strong>{{ preview.total }}</strong> 条可用（本次最多 {{ preview.limit }} 条）· <code>{{ preview.stash_path }}</code></p>
          <ul class="preview-list">
            <li v-for="row in preview.sample" :key="row.id">
              <span class="muted">#{{ row.id }}</span> {{ row.title || shortPath(row.path) }}
            </li>
          </ul>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div>
          <h2>刮削源</h2>
          <p class="muted">顺序 = 单值字段优先级；API Key 只从 Stash 的 stash-box 配置读（缺 key 的源会显示「key 缺失」，不参与刮削）。</p>
        </div>
        <div class="actions">
          <div class="seg">
            <button v-for="key in typeKeys" :key="key"
                    :class="['clib-seg-btn', { active: ctype === key }]" @click="ctype = key">
              {{ types[key] }}<template v-if="key === 'jav' && !cfg.jav_enabled">（未接入）</template>
            </button>
          </div>
        </div>
      </div>
      <div class="card-body">
        <p v-if="ctype === 'jav' && !cfg.jav_enabled" class="banner warn">
          <AppIcon name="alert-circle" :size="16" />JAV 槽位已预留：类型判定与路由已就位，刮削源尚未接入（到「设置 → 刮削」打开开关也不会真的刮）。
        </p>
        <p v-if="!routeSources.length" class="muted">
          {{ ctype === 'jav' ? 'JAV 路由为空：接入源之后在这里加进来。' : '该类型还没有源。' }}
        </p>
        <div v-for="(source, index) in routeSources" :key="source.id" class="source-row">
          <div class="source-main">
            <div class="source-title">
              <strong>{{ source.name }}</strong>
              <span class="badge">{{ index === 0 ? '主源' : '补充' }}</span>
              <span :class="['badge', source.enabled ? 'ok' : 'warn']">{{ source.enabled ? '启用' : '停用' }}</span>
              <span :class="['badge', (status.sources.find(s => s.id === source.id) || {}).key_ready ? 'ok' : 'bad']">
                {{ (status.sources.find(s => s.id === source.id) || {}).key_ready ? 'key 就绪' : 'key 缺失' }}
              </span>
              <span v-if="source.fingerprint" class="badge">指纹</span>
            </div>
            <code class="source-endpoint">{{ source.endpoint }}</code>
          </div>
          <div class="source-actions">
            <button class="btn clib-mini" :disabled="index === 0" @click="moveSource(index, -1)">↑</button>
            <button class="btn clib-mini" :disabled="index === routeSources.length - 1" @click="moveSource(index, 1)">↓</button>
            <button class="btn clib-mini" @click="toggleEnabled(source)">{{ source.enabled ? '停用' : '启用' }}</button>
            <button class="btn clib-mini danger" @click="removeFromRoute(index)">移出</button>
          </div>
        </div>

        <div v-if="unusedSources.length" class="row-inline">
          <span class="muted small">未加入路由：</span>
          <button v-for="source in unusedSources" :key="source.id" class="btn clib-mini" @click="addToRoute(source.id)">
            + {{ source.name }}
          </button>
        </div>

        <details class="add-source">
          <summary>添加源</summary>
          <div class="add-grid">
            <input v-model="newSource.id" placeholder="id（小写，如 stashdb）" />
            <input v-model="newSource.name" placeholder="显示名" />
            <input v-model="newSource.endpoint" placeholder="https://…/graphql" />
            <input v-model="newSource.domain" placeholder="域名（演员交叉引用用，可留空）" />
            <label class="check"><input v-model="newSource.fingerprint" type="checkbox" />支持指纹</label>
            <button class="btn" @click="addSource">添加</button>
          </div>
        </details>

        <div v-if="probeRows.length" class="probe-grid">
          <div v-for="row in probeRows" :key="row.id" :class="['probe-box', row.ok ? 'ok' : 'bad']">
            <strong>{{ row.name }}</strong>
            <span v-if="row.ok">就绪 · {{ row.ms }}ms</span>
            <span v-else>{{ row.error || '不可用' }}</span>
          </div>
        </div>

        <div class="watch-block">
          <div class="watch-head">
            <strong>监控目录</strong>
            <span class="muted small">每 {{ cfg.watch_minutes }} 分钟列一次，把新文件登记进队列（CD2 视角路径）。</span>
            <button class="btn clib-mini" @click="addWatchDir">+ 目录</button>
          </div>
          <p v-if="!draft.watch_dirs.length" class="muted small">未配置。归类完成与手动入口已经够用；要把手动丢进桶的文件也自动发现时再加。</p>
          <div v-for="(dir, index) in draft.watch_dirs" :key="index" class="watch-row">
            <input v-model="dir.path" placeholder="/115/成人影视/20_欧美AV/20-2_工作室/目录001" @input="markDirty" />
            <select v-model="dir.content_type" @change="markDirty">
              <option v-for="key in typeKeys" :key="key" :value="key">{{ types[key] }}</option>
            </select>
            <label class="check"><input v-model="dir.enabled" type="checkbox" @change="markDirty" />启用</label>
            <button class="btn clib-mini danger" @click="removeWatchDir(index)">删除</button>
          </div>
        </div>
      </div>
    </div>

    <div v-if="dirty" class="savebar">
      <span>刮削源 / 监控目录有未保存的改动</span>
      <div class="actions">
        <button class="btn" @click="load()">撤销</button>
        <button class="btn primary" @click="saveConfig">保存</button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.page-head .actions { justify-content: flex-end; }
.inline-link { padding: 0; border: 0; background: none; color: var(--link); font-size: inherit; cursor: pointer; text-decoration: underline; }
.small { font-size: 11px; }
.seg { display: inline-flex; padding: 3px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); }
.clib-seg-btn { padding: 4px 10px; border: 0; border-radius: 6px; background: none; color: var(--fg-muted); font-size: 12px; cursor: pointer; }
.clib-seg-btn.active { color: var(--fg); background: var(--surface); box-shadow: var(--shadow-card); }
/* 模式单选：label 里藏原生 radio（保留键盘可达），外观与页签同一套 */
.mode-seg .clib-seg-btn { display: inline-flex; align-items: center; gap: 6px; }
.mode-radio { width: 12px; height: 12px; margin: 0; accent-color: var(--primary); }
.mode-hint { margin: 6px 0 0; }

/* 参数总览条：一行看完「worker 在不在、扫描多重、跳过开没开」 */
.scrape-status { margin-bottom: 16px; }
.scrape-status .chip { flex-direction: row; align-items: baseline; gap: 6px; padding: 5px 10px; }
.scrape-status .chip small { font-size: 11px; }
.scrape-status .chip b { font-size: 12px; font-weight: 570; }
.ok-text { color: var(--ok); }
.bad-text { color: var(--bad); }

.source-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 0; border-bottom: 1px solid var(--border); }
.source-row:last-of-type { border-bottom: 0; }
.source-main { min-width: 0; display: flex; flex-direction: column; gap: 4px; }
.source-title { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.source-endpoint { font-size: 11px; color: var(--fg-muted); overflow-wrap: anywhere; }
.source-actions { display: flex; gap: 4px; flex-wrap: wrap; flex: none; }
.row-inline { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 10px; }
.add-source { margin-top: 12px; }
.add-source summary { cursor: pointer; color: var(--fg-muted); font-size: 12px; }
.add-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px; margin-top: 8px; }
.add-grid input { border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--fg); padding: 7px 9px; font-size: 12px; }
.check { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--fg-muted); }
.probe-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; margin-top: 12px; }
.probe-box { display: flex; flex-direction: column; gap: 3px; padding: 9px 11px; border: 1px solid var(--border); border-radius: 8px; font-size: 12px; background: var(--surface-2); }
.probe-box.ok { border-color: var(--ok); }
.probe-box.bad { border-color: var(--bad); }
.watch-block { margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--border); }
.watch-head { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.watch-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 8px; }
.watch-row input { flex: 1 1 320px; min-width: 0; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--fg); padding: 7px 9px; font-size: 12px; }
.watch-row select, .mini-select { border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--fg); padding: 6px 8px; font-size: 12px; }

.path-input { width: 100%; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--fg); padding: 8px 10px; font-size: 12px; min-height: 64px; resize: vertical; font-family: ui-monospace, SFMono-Regular, monospace; }
.path-input.one-line { min-height: 0; height: 34px; }
.submit-row { display: flex; align-items: center; gap: 10px; margin-top: 10px; flex-wrap: wrap; }
.preview-box { margin-top: 10px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); font-size: 12px; }
.preview-box p { margin: 0 0 6px; overflow-wrap: anywhere; }
.preview-list { margin: 0; padding-left: 16px; color: var(--fg-muted); font-size: 11px; display: flex; flex-direction: column; gap: 2px; }

.savebar { position: sticky; bottom: 0; display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 16px; padding: 12px 16px; border: 1px solid var(--border); border-top-width: 2px; border-top-color: var(--primary); border-radius: 10px; background: var(--surface); box-shadow: var(--shadow-card); font-size: 12px; }

@media (max-width: 720px) {
  .source-row { flex-direction: column; align-items: stretch; }
  .source-actions { justify-content: flex-end; }
  .savebar { flex-direction: column; align-items: stretch; }
}
</style>
