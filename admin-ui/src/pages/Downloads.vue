<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api'
import AppIcon from '../components/AppIcon.vue'
import PagerBar from '../components/PagerBar.vue'
import { replace, settingsPath } from '../router'

// 下载管理（docs/95）：这一页只看进度 + 手动提交 + 体检。
// **参数不在这里改** —— 走「设置 → 下载」（schema 驱动，保存后调度器下一轮就按新参数跑）。
//
// 列表口径对齐「文件刮削」队列（docs/96 §13）：
// - 页签 = 状态筛选并带计数（全部 / 进行中 / 需处理 / 已完成）；计数来自 `/downloads` 的 stats，
//   页面上不再另算一套（旧的「进行中 / 完成 / 失败」统计 chip 已删，避免两套数字打架）。
// - grid 行（不是 table）：列固定 = 名称/原因、状态、来源·后端、进度、大小、更新、操作；
//   名称与副信息单行省略，全名走 title。批量勾选本轮不做。
// - 失败行：原因列直接显示 error（红色），操作区给「重试」「核对」。
// - 详情 = 事件流水（按 kind 上色 + 时间 + 相对偏移），顶部保留 infoHash / 各路径 / 缓存账号。
// - 窄屏：900 以下藏次要列、操作换行；720 以下收成两行卡片（名称一行，状态+进度+操作一行）。
const STATES = {
  queued: { label: '排队中', tone: 'info' },
  downloading: { label: '下载中', tone: 'info' },
  copying: { label: '复制到本地', tone: 'info' },
  classifying: { label: '归类入桶', tone: 'info' },
  uploading: { label: '归档到 115', tone: 'info' },
  done: { label: '完成', tone: 'ok' },
  failed: { label: '失败', tone: 'bad' },
  cancelled: { label: '已取消', tone: 'muted' },
}
const ACTIVE = new Set(['queued', 'downloading', 'copying', 'classifying', 'uploading'])

// 阶段（后端 tasks.stage 落的是英文短词）→ 中文：界面不混英文
const STAGES = {
  prepare: '准备落点',
  'skip-local': '跳过本地',
  local: '本地就位',
  ingest: '入库刮削',
  'archive-submit': '归档起跑',
  archive: '复制+刮削并行',
  classify: '归类入桶',
  rescan: '重扫合并',
  upload: '上传归档',
}

// 事件 kind → 中文 + 色档（后端 event() 落的就是这些 kind；未知的一律中性灰，不猜）
const EVENT_KINDS = {
  create: { label: '入库', tone: 'muted' },
  'submit-115': { label: '提交 115', tone: 'info' },
  'submit-pikpak': { label: '提交 PikPak', tone: 'info' },
  'repush-115': { label: '重投 115', tone: 'warn' },
  '115-done': { label: '115 完成', tone: 'ok' },
  'pikpak-done': { label: 'PikPak 完成', tone: 'ok' },
  'pikpak-cancel': { label: '撤 PikPak', tone: 'warn' },
  'copy-local': { label: '复制本地', tone: 'info' },
  'skip-local': { label: '跳过本地', tone: 'info' },
  'local-done': { label: '本地就位', tone: 'ok' },
  'classify-start': { label: '归类开始', tone: 'info' },
  'classify-move': { label: '归类搬移', tone: 'ok' },
  'classify-clean': { label: '清理中转站', tone: 'muted' },
  'classify-done': { label: '归类完成', tone: 'ok' },
  'ingest-enqueue': { label: '入库入队', tone: 'info' },
  'ingest-done': { label: '入库刮削完成', tone: 'ok' },
  'ingest-skip': { label: '刮削跳过', tone: 'warn' },
  'ingest-missing': { label: '刮削任务缺失', tone: 'warn' },
  checksum: { label: '采集校验码', tone: 'info' },
  'checksum-relink': { label: 'ed2k 改挂', tone: 'ok' },
  'source-removed': { label: '删本地副本', tone: 'muted' },
  'source-remove-failed': { label: '删本地副本失败', tone: 'bad' },
  'rescan-submit': { label: '提交重扫', tone: 'info' },
  'rescan-done': { label: '重扫合并完成', tone: 'ok' },
  'upload-115': { label: '上传归档', tone: 'info' },
  'upload-done': { label: '归档完成', tone: 'ok' },
  'scrape-enqueue': { label: '刮削入队', tone: 'info' },
  downgrade: { label: '降级复核', tone: 'warn' },
  'remove-115': { label: '删 115 任务', tone: 'warn' },
  'remove-115-error': { label: '删 115 失败', tone: 'bad' },
  'pikpak-error': { label: 'PikPak 报错', tone: 'bad' },
  retry: { label: '重试', tone: 'warn' },
  cancel: { label: '取消', tone: 'bad' },
  fail: { label: '失败', tone: 'bad' },
  done: { label: '完成', tone: 'ok' },
}

const status = ref({ enabled: false, paused: false, config: {}, stats: { by_state: {}, active: 0 }, next_cron_at: 0 })
const items = ref([])
const filter = ref('')
const busy = ref(false)
const error = ref('')
const notice = ref('')
const probeState = ref(null)
const probeBusy = ref(false)
const submitText = ref('')
const submitName = ref('')
const submitting = ref(false)
const expanded = ref(0)
const taskDetail = ref(null)
const detailBusy = ref(false)
// 台账永久保留（没有删除/清理），列表必须分页
const page = ref(1)
const pageSize = ref(20)
const total = ref(0)
const pages = ref(1)
const lastRefresh = ref(0)
let timer = null
let ticks = 0

const stats = computed(() => status.value.stats || { by_state: {}, active: 0 })
const byState = computed(() => stats.value.by_state || {})
const activeCount = computed(() => [...ACTIVE]
  .reduce((sum, key) => sum + (byState.value[key] || 0), 0))
// 页签 = 筛选 + 计数：点「需处理」发的就是 state=failed，计数也用同一个 by_state.failed
const tabs = computed(() => ([
  { key: '', label: '全部', count: Number(stats.value.total ?? total.value ?? 0) },
  { key: 'active', label: '进行中', count: activeCount.value },
  { key: 'failed', label: '需处理', count: byState.value.failed || 0 },
  { key: 'done', label: '已完成', count: byState.value.done || 0 },
]))
const pollText = computed(() => (activeCount.value ? '进行中每 8 秒刷新' : '空闲每 30 秒刷新'))
const lastText = computed(() => (lastRefresh.value ? clock(lastRefresh.value) : '—'))
const nextCron = computed(() => {
  const stamp = Number(status.value.next_cron_at || 0)
  return stamp ? new Date(stamp * 1000).toLocaleString() : '—'
})
const cfg = computed(() => status.value.config || {})
const minutes = seconds => Math.round(Number(seconds || 0) / 60)
// 事件流水：展示一律时间正序（旧→新）。
// 后端 `/downloads/{id}` 默认 desc（新→旧，兼容老调用方），也支持 `?order=asc`；这里按 at + id
// 显式排序而不是简单 reverse —— 同一秒里的多条事件靠 id 保序，接口将来改默认顺序也不会翻车。
const events = computed(() => [...((taskDetail.value || {}).events || [])]
  .sort((a, b) => (Number(a.at || 0) - Number(b.at || 0)) || (Number(a.id || 0) - Number(b.id || 0))))
const account = computed(() => {
  try { return JSON.parse((taskDetail.value || {}).cd2_account || '{}') || {} } catch (e) { return {} }
})
const mainPath = computed(() => {
  const row = taskDetail.value || {}
  return row.classify_path || row.local_path || row.path_115 || row.path_pikpak || row.upload_dir || ''
})

function openSettings() {
  replace(settingsPath('downloads'))
}

function stateMeta(state) {
  return STATES[state] || { label: state || '—', tone: 'muted' }
}
function stageText(stage) {
  const key = String(stage || '')
  return STAGES[key] || key
}
function eventMeta(kind) {
  return EVENT_KINDS[kind] || { label: kind || '—', tone: 'muted' }
}
function fmtSize(bytes) {
  const value = Number(bytes || 0)
  if (!value) return '—'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let size = value
  let index = 0
  while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1 }
  return `${size.toFixed(size >= 10 || index === 0 ? 0 : 1)} ${units[index]}`
}
function fmtTime(seconds) {
  const value = Number(seconds || 0)
  if (!value) return '—'
  return new Date(value * 1000).toLocaleString()
}
function clock(seconds) {
  const value = Number(seconds || 0)
  if (!value) return '—'
  const pad = n => String(n).padStart(2, '0')
  const date = new Date(value * 1000)
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}
function relTime(seconds) {
  const value = Number(seconds || 0)
  if (!value) return '—'
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - value))
  if (diff < 60) return '刚刚'
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`
  return `${Math.floor(diff / 86400)} 天前`
}
function displayName(task) {
  return task.name || task.info_hash || `任务 #${task.id}`
}
// 名称下面那行就是「原因」：失败行显示 error，其余显示 detail（进度一句话）
function reasonText(task) {
  if (task.state === 'failed') return task.error || task.detail || '失败（看事件流水）'
  if (task.state === 'cancelled') return task.detail || '已取消'
  if (task.state === 'queued') return task.detail || '等待调度器取'
  return task.detail || '—'
}
function reasonTitle(task) {
  const text = reasonText(task)
  return text === (task.detail || '') ? text : `${text}${task.detail ? `\n${task.detail}` : ''}`
}
function sourceText(task) {
  const source = task.source || '—'
  return task.backend ? `${source} · ${task.backend}` : source
}
function progressText(task) {
  const value = Number(task.progress || 0)
  return `${value >= 100 ? 100 : value.toFixed(0)}%`
}
function offset(at) {
  const base = Number(((taskDetail.value || {}).created_at) || 0)
  if (!base) return ''
  const diff = Number(at || 0) - base
  const pad = n => String(n).padStart(2, '0')
  if (diff === 0) return '+0s'
  if (diff < 60) return `+${diff}s`
  if (diff < 3600) return `+${Math.floor(diff / 60)}m${pad(diff % 60)}s`
  if (diff < 86400) return `+${Math.floor(diff / 3600)}h${pad(Math.floor((diff % 3600) / 60))}m`
  return `+${Math.floor(diff / 86400)}d${Math.floor((diff % 86400) / 3600)}h`
}

// ---------------------------------------------------------------- 读取 / 轮询
async function load() {
  busy.value = true
  error.value = ''
  try {
    const [info, list] = await Promise.all([
      api.downloadsStatus(),
      api.downloadsList(filter.value, page.value, pageSize.value),
    ])
    status.value = info
    applyList(list)
  } catch (e) { error.value = e.message } finally { busy.value = false }
}

function applyList(list) {
  items.value = list.items || []
  total.value = Number(list.total || 0)
  pages.value = Math.max(1, Number(list.pages || 1))
  const current = Number(list.page || 1)
  if (current !== page.value) page.value = current
  // stats / enabled 用列表回的那份（同一次请求的口径）；paused 只信 /status，别被列表覆盖
  status.value = {
    ...status.value,
    stats: list.stats || status.value.stats,
    enabled: list.enabled === undefined ? status.value.enabled : list.enabled,
  }
  lastRefresh.value = Math.floor(Date.now() / 1000)
  if (expanded.value && !items.value.some(row => row.id === expanded.value)) {
    expanded.value = 0
    taskDetail.value = null
  }
}

async function refreshList() {
  try {
    const list = await api.downloadsList(filter.value, page.value, pageSize.value)
    applyList(list)
  } catch (e) { /* 自动刷新失败不打断页面 */ }
}

function tick() {
  ticks += 1
  if (document.hidden) return
  // 有活跃任务 8 秒一轮，空闲 30 秒一轮（2 秒的 tick 粒度只用来数拍子，不发请求）
  if (ticks % (activeCount.value ? 4 : 15) === 0) refreshList()
}

function goPage(next) {
  if (next === page.value) return
  page.value = next
  refreshList()
}

function setPageSize(size) {
  pageSize.value = size
  page.value = 1
  refreshList()
}

function setFilter(value) {
  if (filter.value === value) return
  filter.value = value
  page.value = 1
  expanded.value = 0
  taskDetail.value = null
  refreshList()
}

// ---------------------------------------------------------------- 调度开关
async function togglePause() {
  const wasPaused = !!status.value.paused
  const call = wasPaused ? api.downloadsResume : api.downloadsPause
  if (typeof call !== 'function') { error.value = '接口未就绪：api.downloadsPause / downloadsResume'; return }
  try {
    const result = await call()
    const paused = result && typeof result.paused === 'boolean' ? result.paused : !wasPaused
    status.value = { ...status.value, paused }
    notice.value = paused ? '已暂停：新任务仍可入队，调度器不取。' : '已继续调度'
    error.value = ''
  } catch (e) { error.value = e.message }
}

// ---------------------------------------------------------------- 动作
async function runProbe() {
  probeBusy.value = true
  error.value = ''
  try {
    probeState.value = await api.downloadsProbe()
    notice.value = '体检完成'
  } catch (e) { error.value = e.message } finally { probeBusy.value = false }
}

async function submit() {
  const lines = submitText.value.split('\n').map(line => line.trim()).filter(Boolean)
  if (!lines.length) { error.value = '先贴一条磁力 / ed2k / 直链'; return }
  submitting.value = true
  error.value = ''
  let ok = 0
  const failures = []
  for (const line of lines) {
    try {
      await api.downloadsSubmit({ magnet: line, name: lines.length === 1 ? submitName.value : '' })
      ok += 1
    } catch (e) { failures.push(`${line.slice(0, 40)}…：${e.message}`) }
  }
  submitting.value = false
  if (ok) submitText.value = ''
  notice.value = ok ? `已提交 ${ok} 条任务` : ''
  if (failures.length) error.value = failures.join('；')
  await refreshList()
}

async function act(kind, task) {
  error.value = ''
  const id = task.id
  try {
    if (kind === 'check') {
      await api.downloadsCheck(id)
      notice.value = `已核对 #${id}`
    }
    if (kind === 'retry') {
      await api.downloadsRetry(id)
      notice.value = `已重试 #${id}`
    }
    if (kind === 'cancel') {
      if (!window.confirm(`取消「${displayName(task)}」并撤掉云端任务？`)) return
      await api.downloadsCancel(id)
      notice.value = `已取消 #${id}`
    }
    await refreshList()
    if (expanded.value === id) await showDetail(id, true)
  } catch (e) { error.value = e.message }
}

async function showDetail(id, keep) {
  if (expanded.value === id && !keep) { expanded.value = 0; taskDetail.value = null; return }
  expanded.value = id
  detailBusy.value = true
  try {
    taskDetail.value = await api.downloadsTask(id)
  } catch (e) {
    error.value = e.message
    taskDetail.value = null
  } finally { detailBusy.value = false }
}

async function copyPath() {
  const text = mainPath.value
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    notice.value = '路径已复制'
  } catch (e) { error.value = '复制失败，请手动选择文本' }
}

onMounted(async () => {
  await load()
  timer = window.setInterval(tick, 2000)
})
onUnmounted(() => { if (timer) window.clearInterval(timer) })
</script>

<template>
  <section>
    <header class="page-head">
      <div>
        <h1>下载管理</h1>
        <p class="muted">
          磁力先交 115 离线（落点只是中转站）；几分钟没下完就同时投给 PikPak，谁先完成用谁的。
          115 下好的<strong>不复制到本地盘</strong>，直接把中转站里的条目移动到「个人 / 工作室」的分卷桶（不改名）；
          只有 115 失败、PikPak 兜底成功的那批才复制到本地盘。离线下载长时间没进展会降级成定时核对，
          下完后的复制 / 入库 / 搬桶 / 重扫一直密集监控，不会误判成失败。
        </p>
      </div>
      <div class="actions">
        <button class="btn" :disabled="busy" @click="load()"><AppIcon name="refresh" :size="15" />重新读取</button>
        <button class="btn" :disabled="probeBusy" @click="runProbe">
          <AppIcon name="activity" :size="15" />{{ probeBusy ? '体检中…' : '测试连接' }}
        </button>
        <button class="btn" :title="status.paused ? '恢复调度（立刻开始取任务）' : '只停调度，进行中的任务跑完这一轮就停在那儿'"
                @click="togglePause">
          <AppIcon :name="status.paused ? 'play' : 'pause'" :size="15" />{{ status.paused ? '继续' : '暂停' }}
        </button>
        <button class="btn primary" @click="openSettings">
          <AppIcon name="settings" :size="15" />下载设置
        </button>
      </div>
    </header>

    <p v-if="error" class="banner bad"><AppIcon name="alert-circle" :size="16" />{{ error }}</p>
    <p v-if="notice" class="banner ok"><AppIcon name="check-circle" :size="16" />{{ notice }}</p>
    <p v-if="!status.enabled" class="banner warn">
      <AppIcon name="alert-circle" :size="16" />下载调度当前未启用，
      <button class="inline-link" @click="openSettings">去「设置 → 下载」打开</button>
    </p>
    <p v-if="status.paused" class="banner warn">
      <AppIcon name="alert-circle" :size="16" />已暂停：新任务仍可入队，调度器不取。
    </p>

    <div class="card">
      <div class="card-head">
        <div>
          <h2>调度状态</h2>
          <p class="muted">密集监控每 {{ cfg.poll || 30 }} 秒一轮；{{ minutes(cfg.fallback) || 5 }} 分钟没下完改投 PikPak；
            超过 {{ minutes(cfg.hot) || 60 }} 分钟还在离线下载才降级为 cron 复核（下完后的复制/入库/搬桶/重扫一直密集监控）。
            参数在「设置 → 下载」里改，保存即生效。</p>
        </div>
        <span :class="['pill', status.paused ? 'warn' : (status.enabled ? 'ok' : 'muted')]">
          {{ status.paused ? '已暂停' : (status.enabled ? '已启用' : '未启用') }}
        </span>
      </div>
      <div class="card-body">
        <!-- 这里只放「配置底数」；任务计数在列表页签上（一套数字，别两套） -->
        <div class="chips">
          <span class="chip"><AppIcon name="server" :size="13" />CD2 <b>{{ cfg.folder_115 ? '已配置' : '未配置落点' }}</b></span>
          <span v-if="cfg.folder_115" class="chip"><small>115 落点</small><b>{{ cfg.folder_115 }}</b></span>
          <span v-if="cfg.folder_pikpak" class="chip"><small>PikPak 落点</small><b>{{ cfg.folder_pikpak }}</b></span>
          <span v-if="cfg.local_dir" class="chip"><small>本地盘</small><b>{{ cfg.local_dir }}</b></span>
          <span v-if="cfg.classify_root" class="chip">
            <small>归类</small>
            <b>{{ cfg.classify_enabled === false ? '已关闭' : cfg.classify_root }}</b>
          </span>
          <span v-if="cfg.classify_root && cfg.classify_enabled !== false" class="chip">
            <small>桶</small><b>{{ cfg.classify_personal }} / {{ cfg.classify_studio }} · {{ cfg.bucket_prefix }}NNN · {{ cfg.bucket_size }} 项</b>
          </span>
          <span v-if="cfg.upload_dir" class="chip"><small>115 归档（旧）</small><b>{{ cfg.upload_dir }}</b></span>
          <span class="chip"><small>磁力记录</small><b>{{ stats.magnets || 0 }}</b></span>
          <span class="chip"><small>下次 cron 复核</small><b>{{ nextCron }}</b></span>
        </div>

        <div v-if="probeState" class="probe-grid">
          <div :class="['probe-box', probeState.cd2.ok ? 'ok' : 'bad']">
            <strong>CloudDrive2</strong>
            <span v-if="probeState.cd2.ok">
              就绪 · {{ probeState.cd2.user || '已登录' }} · 落点 {{ probeState.cd2.folder_entries }} 项
              <template v-if="probeState.cd2.account">（{{ probeState.cd2.account.cloudName }}@{{ probeState.cd2.account.path }}）</template>
            </span>
            <span v-else>{{ probeState.cd2.error || '连不上' }}</span>
          </div>
          <div :class="['probe-box', probeState.pikpak.ok ? 'ok' : 'bad']">
            <strong>PikPak</strong>
            <span v-if="probeState.pikpak.ok">登录有效 · 落点 {{ probeState.pikpak.folder_entries }} 项</span>
            <span v-else>{{ probeState.pikpak.error || '不可用' }}</span>
          </div>
        </div>
      </div>
    </div>

    <div class="card dl-card">
      <div class="card-head">
        <div class="dl-title">
          <h2>任务列表</h2>
          <p class="muted">台账永久保留 · {{ pollText }} · 最后刷新 {{ lastText }}</p>
        </div>
        <div class="actions dl-head-actions">
          <div class="clib-seg">
            <button v-for="tab in tabs" :key="tab.key"
                    :class="['clib-seg-btn', { on: filter === tab.key }]" @click="setFilter(tab.key)">
              {{ tab.label }}<b class="dl-count">{{ tab.count }}</b>
            </button>
          </div>
          <button class="btn clib-mini" :disabled="busy" title="立即刷新" @click="load()">
            <AppIcon name="refresh" :size="13" />刷新
          </button>
        </div>
      </div>

      <div class="card-body dl-body">
        <p v-if="!items.length" class="dl-empty muted">
          <template v-if="filter === 'failed'">没有需要处理的任务。失败的任务会在「需处理」里。</template>
          <template v-else-if="filter === 'active'">没有排队或进行中的任务。提交的磁力会先排在这里，调度器按 5 秒粒度取。</template>
          <template v-else-if="filter === 'done'">还没有完成的任务。下载 + 归类跑完的记录会留在这里。</template>
          <template v-else>还没有任务。下面贴一条磁力，或在 StashDB / PornoLab 结果里点「下载」。</template>
        </p>

        <div v-else class="dl-list">
          <div class="dl-thead">
            <span>名称 / 原因</span>
            <span>状态</span>
            <span>来源 · 后端</span>
            <span class="dl-right">进度</span>
            <span class="dl-right">大小</span>
            <span class="dl-right">更新</span>
            <span class="dl-right">操作</span>
          </div>

          <div v-for="task in items" :key="task.id" class="dl-item">
            <div :class="['dl-row', { open: expanded === task.id }]">
              <button class="dl-name" :title="displayName(task)" @click="showDetail(task.id)">
                <strong class="dl-file">{{ displayName(task) }}</strong>
                <small :class="['dl-reason', task.state === 'failed' ? 'bad' : '']" :title="reasonTitle(task)">
                  {{ reasonText(task) }}
                </small>
              </button>

              <div class="dl-state">
                <span :class="['pill', stateMeta(task.state).tone]">{{ stateMeta(task.state).label }}</span>
                <!-- 阶段和状态同词时（classifying + classify 都是「归类入桶」）不再重复一遍 -->
                <small v-if="task.stage && stageText(task.stage) !== stateMeta(task.state).label"
                       class="dl-stage" :title="`阶段：${stageText(task.stage)}`">{{ stageText(task.stage) }}</small>
              </div>

              <div class="dl-src" :title="sourceText(task)">{{ sourceText(task) }}</div>

              <div class="dl-progress" :title="`${progressText(task)}`">{{ progressText(task) }}</div>

              <div class="dl-size">{{ fmtSize(task.size) }}</div>

              <div class="dl-updated" :title="fmtTime(task.updated_at)">{{ relTime(task.updated_at) }}</div>

              <div class="dl-ops">
                <button class="btn clib-mini" :title="expanded === task.id ? '收起事件流水' : '展开事件流水'"
                        @click="showDetail(task.id)">{{ expanded === task.id ? '收起' : '详情' }}</button>
                <button v-if="['failed', 'cancelled'].includes(task.state)" class="btn clib-mini primary"
                        title="重置并重新提交" @click="act('retry', task)">重试</button>
                <button v-if="ACTIVE.has(task.state) || task.state === 'failed'" class="btn clib-mini"
                        title="立即核对一轮（云端状态 + 落点目录）" @click="act('check', task)">核对</button>
                <button v-if="['queued', 'downloading'].includes(task.state)" class="btn clib-mini danger"
                        title="取消（同时撤掉云端任务）" @click="act('cancel', task)">取消</button>
              </div>
            </div>

            <div v-if="expanded === task.id" class="dl-detail">
              <p v-if="detailBusy && !taskDetail" class="muted">读取中…</p>
              <template v-else-if="taskDetail">
                <div class="dl-detail-top">
                  <span class="chip"><small>infoHash</small><code class="dl-hash">{{ taskDetail.info_hash || '—' }}</code></span>
                  <span class="chip"><small>后端</small><b>{{ taskDetail.backend || '—' }}</b></span>
                  <span class="chip"><small>进度</small><b>{{ progressText(taskDetail) }}</b></span>
                  <span class="chip"><small>大小</small><b>{{ fmtSize(taskDetail.size) }}</b></span>
                  <span class="chip"><small>入队</small><b>{{ clock(taskDetail.created_at) }}</b></span>
                  <span v-if="taskDetail.finished_at" class="chip"><small>结束</small><b>{{ clock(taskDetail.finished_at) }}</b></span>
                  <span v-if="taskDetail.stage" class="chip"><small>阶段</small><b>{{ stageText(taskDetail.stage) }}</b></span>
                  <span v-if="account.cloudName" class="chip">
                    <small>缓存账号</small><b>{{ account.cloudName }}<template v-if="account.path"> @ {{ account.path }}</template></b>
                  </span>
                  <span v-if="account.adopted" class="chip"><small>115</small><b>沿用已有任务</b></span>
                  <span v-if="account.repushed" class="chip"><small>115</small><b>撤旧重投过</b></span>
                </div>

                <div class="dl-paths">
                  <div v-if="taskDetail.path_115"><span class="muted">115 源</span><code>{{ taskDetail.path_115 }}</code></div>
                  <div v-if="taskDetail.path_pikpak"><span class="muted">PikPak 源</span><code>{{ taskDetail.path_pikpak }}</code></div>
                  <div v-if="taskDetail.local_path"><span class="muted">本地</span><code>{{ taskDetail.local_path }}</code></div>
                  <div v-if="taskDetail.upload_dir && !taskDetail.classify_path">
                    <span class="muted">归档</span><code>{{ taskDetail.upload_dir }}</code>
                  </div>
                  <div v-if="taskDetail.classify_path">
                    <span class="muted">归类</span>
                    <code>{{ taskDetail.classify_label || (taskDetail.classify_class === 'individual' ? '个人' : taskDetail.classify_class === 'studio' ? '工作室' : taskDetail.classify_class) }} · {{ taskDetail.classify_path }}<template v-if="taskDetail.classify_count">（{{ taskDetail.classify_count }} 项）</template></code>
                  </div>
                  <div v-if="mainPath" class="dl-copy">
                    <button class="btn clib-mini quiet" title="复制主要路径" @click="copyPath">
                      <AppIcon name="copy" :size="12" />复制路径
                    </button>
                  </div>
                </div>

                <p v-if="taskDetail.error" class="banner bad">
                  <AppIcon name="alert-circle" :size="14" />{{ taskDetail.error }}
                </p>

                <ul class="dl-events">
                  <li v-for="event in events" :key="event.id || `${event.at}-${event.kind}`" :class="`k-${eventMeta(event.kind).tone}`">
                    <span class="dl-dot" />
                    <span class="dl-event-head">
                      <span class="dl-event-time">{{ clock(event.at) }}</span>
                      <i class="dl-event-off">{{ offset(event.at) }}</i>
                      <b>{{ eventMeta(event.kind).label }}</b>
                    </span>
                    <span class="dl-event-msg">{{ event.message }}</span>
                  </li>
                  <li v-if="!events.length" class="muted">没有事件流水。</li>
                </ul>
              </template>
            </div>
          </div>
        </div>

        <PagerBar :page="page" :pages="pages" :total="total" :page-size="pageSize"
                  :disabled="busy" @update:page="goPage" @update:pageSize="setPageSize" />
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div><h2>手动提交</h2><p class="muted">一行一条：磁力 / ed2k / http(s) 直链（.torrent 链接也可以）/ 裸 infoHash。</p></div>
      </div>
      <div class="card-body">
        <textarea v-model="submitText" rows="3" class="magnet-input" placeholder="magnet:?xt=urn:btih:…"></textarea>
        <div class="submit-row">
          <input v-model="submitName" class="name-input" placeholder="名称（仅单条时生效，可留空）" />
          <button class="btn primary" :disabled="submitting || !status.enabled" @click="submit">
            <AppIcon name="download" :size="15" />{{ submitting ? '提交中…' : '提交下载' }}
          </button>
          <span v-if="!status.enabled" class="muted small">先到「设置 → 下载」启用</span>
          <span v-else-if="status.paused" class="muted small">已暂停：可以入队，调度器恢复后才开始跑</span>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.inline-link { padding: 0; border: 0; background: none; color: var(--link); font-size: inherit; cursor: pointer; text-decoration: underline; }
.probe-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 10px; margin-top: 14px; }
.probe-box { display: flex; flex-direction: column; gap: 4px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; font-size: 12px; background: var(--surface-2); }
.probe-box.ok { border-color: var(--ok); }
.probe-box.bad { border-color: var(--bad); }
.probe-box strong { font-size: 12px; }
.magnet-input, .name-input { width: 100%; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--fg); padding: 8px 10px; font-size: 12px; font-family: inherit; }
.magnet-input { min-height: 64px; resize: vertical; font-family: ui-monospace, SFMono-Regular, monospace; }
.submit-row { display: flex; align-items: center; gap: 10px; margin-top: 10px; flex-wrap: wrap; }
.name-input { flex: 1 1 260px; }
.small { font-size: 11px; }

/* 页签容器用全局 .clib-seg（别在页面里再复制一份，padding 会漂） */
.dl-head-actions { justify-content: flex-end; }
.dl-title { min-width: 0; }
.dl-count { margin-left: 6px; padding: 0 5px; border-radius: 999px; background: var(--surface-3); color: var(--fg-muted); font-size: 10.5px; font-variant-numeric: tabular-nums; }
.dl-head-actions .clib-seg-btn.on .dl-count { color: var(--primary-fg); background: rgba(255, 255, 255, .22); }
.dl-body { padding-top: 14px; }
.dl-empty { margin: 0; padding: 28px 8px; text-align: center; }

/* 固定列宽 + 行高一致：名称吃剩余宽度，其余列宽写死（不随内容漂） */
.dl-thead, .dl-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 100px 118px 56px 76px 80px minmax(0, 190px);
  align-items: center;
  gap: 10px;
}
.dl-thead { padding: 0 8px 8px; border-bottom: 1px solid var(--border); color: var(--fg-muted); font-size: 11px; font-weight: 560; }
.dl-right { text-align: right; }
.dl-item + .dl-item .dl-row { border-top: 1px solid var(--border); }
.dl-row { padding: 9px 8px; border-radius: 8px; }
.dl-row:hover { background: var(--surface-2); }
.dl-row.open { background: var(--surface-2); }

/* 这三个是 flex 列的子项：必须 width:100% + min-width:0，否则 nowrap 会把盒子撑到 min-content
   （docs/96 §13.4：390 下溢出 94px；只给 min-width:0 又会被 UA 的 button 居中样式摆到中间） */
.dl-name { width: 100%; min-width: 0; display: flex; flex-direction: column; align-items: stretch; justify-content: flex-start; gap: 1px; padding: 0; border: 0; background: none; color: var(--fg); text-align: left; cursor: pointer; }
.dl-file { width: 100%; min-width: 0; overflow: hidden; font-size: 12.5px; font-weight: 570; line-height: 1.4; text-overflow: ellipsis; white-space: nowrap; }
.dl-reason { width: 100%; min-width: 0; overflow: hidden; color: var(--fg-muted); font-size: 11px; line-height: 1.35; text-overflow: ellipsis; white-space: nowrap; }
.dl-reason.bad { color: var(--bad); }

.dl-state { min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.dl-stage { min-width: 0; overflow: hidden; color: var(--fg-faint); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
/* 状态标签统一用全局 .pill（别在页面里另造一套 .state-pill） */
.dl-state .pill { max-width: 100%; overflow: hidden; }

.dl-src { min-width: 0; overflow: hidden; color: var(--fg-muted); font-size: 11.5px; text-overflow: ellipsis; white-space: nowrap; }
.dl-progress, .dl-size, .dl-updated { text-align: right; color: var(--fg-muted); font-size: 11.5px; font-variant-numeric: tabular-nums; white-space: nowrap; }
.dl-progress { color: var(--fg); }
.dl-ops { display: flex; flex-wrap: wrap; gap: 4px; justify-content: flex-end; }
.dl-ops .btn { flex: none; }

.dl-detail { margin: 0 8px 10px; padding: 12px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface); }
.dl-detail-top { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.dl-detail-top .chip { max-width: 100%; }
.dl-hash { font-size: 10.5px; overflow-wrap: anywhere; }
.dl-paths { display: flex; flex-direction: column; gap: 4px; margin-bottom: 10px; }
.dl-paths div { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; min-width: 0; font-size: 11.5px; }
.dl-paths code { flex: 1 1 200px; min-width: 0; font-size: 11px; overflow-wrap: anywhere; color: var(--fg-muted); }
.dl-detail .banner { margin-bottom: 10px; }

.dl-events { display: flex; flex-direction: column; gap: 5px; margin: 0; padding: 0; list-style: none; font-size: 11.5px; }
/* 时间 / 耗时 / kind 三栏各自定宽 + 消息吃剩余宽度。之前把「时间 + 耗时」塞进一个固定 92px 的
   flex 格子里，`+60m00s` 这种长耗时溢出格宽直接压到 kind 文字上（用户截图实测）。
   三栏用 grid 定宽后，任何长度的耗时都只在自己那格省略，不会再叠字。
   窄屏时这一格整体换到消息上面一行。 */
.dl-events li { display: grid; grid-template-columns: 8px 204px minmax(0, 1fr); align-items: baseline; gap: 8px; }
.dl-events li.muted { display: block; }
.dl-event-head { display: grid; grid-template-columns: 52px 52px minmax(0, 1fr); column-gap: 6px; align-items: baseline; min-width: 0; }
.dl-event-head b { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dl-events b { color: var(--fg); font-weight: 560; }
.dl-event-time { font-variant-numeric: tabular-nums; white-space: nowrap; }
.dl-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--border-strong); }
.dl-events li.k-ok .dl-dot { background: var(--ok); }
.dl-events li.k-bad .dl-dot { background: var(--bad); }
.dl-events li.k-warn .dl-dot { background: var(--warn); }
.dl-events li.k-info .dl-dot { background: var(--link); }
.dl-event-time { color: var(--fg-faint); font-variant-numeric: tabular-nums; }
.dl-event-off { font-style: normal; color: var(--fg-faint); opacity: .75; font-variant-numeric: tabular-nums; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.dl-event-msg { min-width: 0; color: var(--fg-muted); overflow-wrap: anywhere; }

/* ≤1440：固定列（状态/来源/进度/大小/更新/操作）合计 ~620px，名称列在这个宽度带只剩一百多像素，
   文件名与原因被压成省略号，而进度/大小/更新几列却大片留白（用户实测 1200 左右就是这样）。
   这一段改成两行：第一行「名称（吃满）+ 状态」，第二行「来源 · 进度 · 大小 · 更新 + 操作」——
   信息一条不丢，只是换行，名称列从此不再被固定列挤死。 */
@media (max-width: 1440px) {
  .dl-thead { display: none; }
  .dl-row {
    grid-template-columns: minmax(0, 1fr) auto auto auto auto;
    grid-template-areas:
      "name name name name state"
      "src progress size updated ops";
    gap: 4px 12px;
    padding: 10px 8px;
  }
  .dl-name { grid-area: name; }
  .dl-state { grid-area: state; align-items: flex-end; text-align: right; justify-self: end; max-width: none; }
  .dl-src { grid-area: src; }
  .dl-progress { grid-area: progress; }
  .dl-size { grid-area: size; }
  .dl-updated { grid-area: updated; }
  .dl-ops { grid-area: ops; }
  .dl-detail { margin-left: 8px; }
}

/* 900 以下：藏次要列（来源·后端 / 大小 / 更新），名称 + 状态一行，进度 + 操作一行（操作可换行） */
@media (max-width: 900px) {
  .dl-thead { display: none; }
  .dl-row {
    grid-template-columns: minmax(0, 1fr) auto;
    grid-template-areas: "name state" "progress ops";
    gap: 6px 10px;
    padding: 10px 6px;
  }
  .dl-name { grid-area: name; }
  .dl-state { grid-area: state; align-items: flex-end; text-align: right; max-width: 46%; justify-self: end; }
  .dl-src, .dl-size, .dl-updated { display: none; }
  .dl-progress { grid-area: progress; justify-self: start; text-align: left; }
  .dl-ops { grid-area: ops; gap: 6px; }
  .dl-ops .btn { min-height: 32px; padding: 4px 10px; }
  .dl-detail { margin-left: 0; }
  .dl-head-actions { width: 100%; }
  .dl-head-actions .clib-seg { order: 3; width: 100%; overflow-x: auto; }
  .dl-head-actions .clib-seg-btn { flex: 1 0 auto; justify-content: center; }
}

/* 720 以下：收成两行卡片 —— 名称第一行，状态 + 进度 + 操作第二行（不横向溢出） */
@media (max-width: 720px) {
  .dl-row {
    grid-template-columns: auto auto minmax(0, 1fr);
    grid-template-areas: "name name name" "state progress ops";
    gap: 4px 8px;
  }
  .dl-state { justify-self: start; align-items: flex-start; text-align: left; max-width: none; }
  .dl-stage { display: none; }
  .dl-ops { justify-self: end; gap: 4px; }
  .dl-ops .btn { min-height: 30px; padding: 3px 8px; font-size: 11.5px; }
  /* 名称那一格里只留「名称 + 失败原因」：普通行的 detail 在手机上跟状态/进度重复，收掉行高才稳 */
  .dl-reason { display: none; }
  .dl-reason.bad { display: block; }
  .dl-state .pill { font-size: 10.5px; padding: 2px 6px; }
}

/* 560 以下：事件流水改成「时间 + kind」一行、消息一行（少一列，长名字不再挤成竖条） */
@media (max-width: 560px) {
  .dl-events li { grid-template-columns: 8px minmax(0, 1fr); gap: 1px 6px; }
  .dl-dot { align-self: start; margin-top: 5px; }
  .dl-event-head { grid-column: 2; flex-wrap: wrap; gap: 2px 8px; }
  .dl-event-time { width: auto; }
  .dl-event-msg { grid-column: 2; }
  .dl-file { font-size: 12px; }
}
</style>
