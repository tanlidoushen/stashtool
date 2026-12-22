<script setup>
// 文件刮削·队列卡（docs/96 §5）。
//
// 设计口径：
// 1. **状态即动作**：只有该状态有意义的动作才出现。最关键的一条——「跳过」不是失败，
//    重排一次还会被同一个判据跳过，所以跳过行给的是「强制重刮」（forced=true 绕过判据）。
// 2. **跳过要说清为什么**：reason 由 worker 落库（already_scraped / fingerprint_miss …），
//    这里翻成「原因 + 下一步该干什么」，不再让人看一句「已有 2 个 stash_id」猜。
// 3. **需处理聚合**：失败 + 跳过是真正要人管的两种终态，单独一个页签。
// 4. **批量**：补刮/归类批量跳过后，一条条点太蠢；勾选后一次强制重刮。
// 5. 轮询：有活跃任务 5s，空闲 20s，页面不可见时不刷。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../api'
import { replace } from '../router'
import AppIcon from './AppIcon.vue'
import PagerBar from './PagerBar.vue'

const props = defineProps({
  status: { type: Object, default: () => ({}) },
  types: { type: Object, default: () => ({ western: '欧美', jav: 'JAV' }) },
})
const emit = defineEmits(['notify'])

const STATES = {
  queued: { label: '排队中', tone: 'info' },
  scanning: { label: '扫描入库', tone: 'info' },
  resolving: { label: '定位场景', tone: 'info' },
  scraping: { label: '刮削中', tone: 'info' },
  writing: { label: '写库中', tone: 'info' },
  done: { label: '完成', tone: 'ok' },
  skipped: { label: '跳过', tone: 'warn' },
  failed: { label: '失败', tone: 'bad' },
}
const ACTIVE = new Set(['queued', 'scanning', 'resolving', 'scraping', 'writing'])
const FINAL = new Set(['done', 'skipped', 'failed'])

// 跳过原因 → 人话 + 下一步。reason 缺省（老台账）时只显示 detail。
const REASONS = {
  already_scraped: { label: '已刮过', hint: '库里已有元数据；想重写这次就点「强制重刮」' },
  fingerprint_miss: { label: '指纹未命中', hint: 'stash-box 没有匹配；先确认源 key，或手动填场景 id' },
  no_fingerprint: { label: '无指纹', hint: '文件还没算 phash；强制重刮会先扫一遍' },
  not_video: { label: '不是视频', hint: '后缀不受支持或文件损坏' },
  too_small: { label: '体积太小', hint: '低于「设置 → 刮削 → 最小体积」，被拦在入队口' },
  jav_not_implemented: { label: 'JAV 未接入', hint: 'JAV 源还没实现，判定完就跳过' },
  jav_route_empty: { label: 'JAV 路由为空', hint: '在「刮削源」里给 JAV 配一条源链' },
  manual: { label: '手动跳过', hint: '你自己点的跳过' },
}
const EVENT_KINDS = {
  scan: '扫描', scene: '定位', sources: '源', fingerprint: '指纹', duration: '时长',
  merge: '合并', cover: '封面', tags: '标签', write: '写库', enrich: '附加活',
  skip: '跳过', retry: '重试', failed: '失败', done: '完成', notify: '通知',
}

const items = ref([])
const total = ref(0)
const pages = ref(1)
const page = ref(1)
const pageSize = ref(20)
const filter = ref('')
const stats = ref({ by_state: {} })
const filterCounts = ref({})
const busy = ref(false)
const healBusy = ref(false)      // 一键补资料/重刮进行中（dry_run + 执行，别让连点叠任务）
const lastRefresh = ref(0)
const selected = ref([])          // 勾选的任务 id
const expanded = ref(0)
const detail = ref(null)
const detailBusy = ref(false)
// 素材状态（scene_id → POST /assets/check 的结果）。只做「看得见」的提示：
// 拿不到就当没检出（显示「—」），绝不阻塞列表渲染。
const assetMap = ref({})
let assetSeq = 0
// 重复文件（docs/96 §16）：scene_id → 所在重复组。后端只读扫描缓存，
// 队列轮询不会触发扫描（真扫要查上万个场景），所以这是纯附加提示。
const dupMap = ref({})
const dupMeta = ref({ scanned_at: '', scanned_ts: 0, cached: false, stale: false })
const dupStats = ref({})
let dupSeq = 0

const MISSING_LABELS = {
  sprite: '雪碧图', preview_mp4: '预览 mp4', preview_webp: '预览 webp', ed2k: 'ed2k',
}

let timer = null
let ticks = 0

const byState = computed(() => stats.value.by_state || {})
const activeCount = computed(() => ['queued', 'scanning', 'resolving', 'scraping', 'writing']
  .reduce((sum, key) => sum + (byState.value[key] || 0), 0))
// 需处理 = 后端同一口径（failed + 需要人管的 skipped；already_scraped/manual 不算）。
// 老响应里没有 attention 字段时退回 failed+skipped。
const attentionCount = computed(() => {
  const explicit = stats.value.attention
  if (explicit !== undefined && explicit !== null) return Number(explicit) || 0
  return (byState.value.failed || 0) + (byState.value.skipped || 0)
})
const tabs = computed(() => ([
  { key: '', label: '全部', count: stats.value.total ?? total.value },
  { key: 'active', label: '进行中', count: activeCount.value },
  { key: 'attention', label: '需处理', count: attentionCount.value },
  { key: 'done', label: '已完成', count: byState.value.done || 0 },
]))
const pollText = computed(() => (activeCount.value ? '进行中每 5 秒刷新' : '空闲每 20 秒刷新'))
const lastText = computed(() => (lastRefresh.value ? clock(lastRefresh.value) : '—'))
const finalOnPage = computed(() => items.value.filter(row => FINAL.has(row.state)))
const allSelected = computed(() => finalOnPage.value.length > 0
  && finalOnPage.value.every(row => selected.value.includes(row.id)))
const selectedFailed = computed(() => items.value.filter(row => selected.value.includes(row.id)
  && row.state === 'failed').length)
const clearedCount = computed(() => (byState.value.done || 0) + (byState.value.skipped || 0))
const stashUrl = computed(() => String((props.status && props.status.stash && props.status.stash.url) || '').replace(/\/$/, ''))
// 批量条里的「补资料」：选中的终态行里，素材有缺口的那些 scene_id（去重）
const selectedAssets = computed(() => {
  const ids = []
  for (const row of items.value) {
    if (!selected.value.includes(row.id) || !FINAL.has(row.state) || !row.scene_id) continue
    if (!rowMissing(row).length) continue
    const sid = String(row.scene_id)
    if (!ids.includes(sid)) ids.push(sid)
  }
  return ids
})

function stateMeta(state) { return STATES[state] || { label: state || '—', tone: 'muted' } }
// 台账里的 detail 是 worker 写的中文串；老版本留下的是「已有 2 个 stash_id」这种生词，
// 这里统一翻成「已关联 N 条源记录」，顺带把 stash_id 这个容易误读（以为是文件指纹）的词说清。
function humanDetail(row) {
  const detail = String((row && row.detail) || '')
  const matched = detail.match(/^已有\s*(\d+)\s*个\s*stash_id$/)
  if (matched) return `已关联 ${matched[1]} 条源记录（StashDB / ThePornDB 等）`
  return detail
}
function reasonMeta(row) {
  const reason = REASONS[row.reason]
  if (reason) return reason
  if (row.state === 'skipped') {
    const detail = humanDetail(row)
    return { label: '跳过', hint: detail ? `${detail}（要重写就点「强制重刮」）` : '要重写就点「强制重刮」' }
  }
  if (row.state === 'failed') return { label: '失败', hint: row.error || row.detail || '看事件流水' }
  return null
}
function fileName(row) {
  const parts = String(row.path || '').split('/').filter(Boolean)
  return parts[parts.length - 1] || (row.scene_id ? `场景 #${row.scene_id}` : `任务 #${row.id}`)
}
function dirName(row) {
  const parts = String(row.path || '').split('/').filter(Boolean)
  return parts.length > 1 ? parts.slice(0, -1).slice(-2).join('/') : ''
}
function clock(seconds) {
  const value = Number(seconds || 0)
  if (!value) return '—'
  const date = new Date(value * 1000)
  const pad = n => String(n).padStart(2, '0')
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
function elapsedText(row) {
  // 终态看台账里的耗时；进行中按 started_at 现算（每次轮询都会动，能看出还在跑）
  if (FINAL.has(row.state)) return row.elapsed ? `${Number(row.elapsed).toFixed(1)}s` : '—'
  if (!row.started_at) return '待取'
  const live = Date.now() / 1000 - Number(row.started_at)
  if (live < 60) return `${live.toFixed(0)}s`
  return `${Math.floor(live / 60)}m${String(Math.floor(live % 60)).padStart(2, '0')}s`
}
function fullPath(row) { return row.path || (row.scene_id ? `场景 #${row.scene_id}` : '') }
function typeLabel(row) { return row.content_type ? (props.types[row.content_type] || row.content_type) : '自动' }
function eventKind(kind) { return EVENT_KINDS[kind] || kind }
function offset(at, row) {
  if (!row || !row.started_at) return ''
  const diff = Number(at || 0) - Number(row.started_at || 0)
  return diff >= 0 ? `+${diff.toFixed(diff < 10 ? 1 : 0)}s` : `${diff.toFixed(0)}s`
}
function notify(tone, text) { emit('notify', { tone, text }) }

// ---------------------------------------------------------------- 素材状态
function assetsOf(row) {
  const sid = String((row && row.scene_id) || '')
  return sid ? assetMap.value[sid] || null : null
}
function rowMissing(row) {
  const info = assetsOf(row)
  return info && Array.isArray(info.missing) ? info.missing : []
}
function missingText(row) {
  return rowMissing(row).map(key => MISSING_LABELS[key] || key).join('、')
}
// 素材状态还没查回来（或查失败）时，按钮只给「未检出」的说明，别谎称「素材齐全」
function repairTitle(row) {
  const info = assetsOf(row)
  if (!info || info.error) return '素材状态未检出（刷新后再试）'
  if (rowMissing(row).length) return `只补：${missingText(row)}（不覆盖元数据）`
  return '素材齐全'
}
function spriteChip(info) {
  const sprite = info && info.sprite
  if (!sprite) return { key: 'sprite', label: '雪碧图 —', tone: '', hint: '未检出' }
  const frames = Number(sprite.frames || 0)
  const seconds = sprite.interval_ms ? `${(Number(sprite.interval_ms) / 1000).toFixed(1)}s` : '—'
  const detail = `帧数 ${frames || '—'} · 首间隔 ${seconds}（标准 ~10s，±3s）`
  if (sprite.ok) return { key: 'sprite', label: '雪碧图', tone: 'ok', hint: detail }
  if (sprite.reason === 'no_vtt') {
    return { key: 'sprite', label: '雪碧图未生成', tone: 'warn', hint: '没有 VTT：点「补资料」让 Stash 生成' }
  }
  if (sprite.reason === 'vtt_unreadable') {
    return { key: 'sprite', label: '雪碧图未知', tone: '', hint: 'VTT 读取失败（网络/权限），不算缺失' }
  }
  if (sprite.reason === 'too_few_frames') {
    return { key: 'sprite', label: '雪碧图异常', tone: 'bad', hint: `只有 ${frames} 帧，拖动预览用不了` }
  }
  if (sprite.reason === 'image_missing') {
    return { key: 'sprite', label: '雪碧图异常', tone: 'bad', hint: '时间轴正常，但 sprite 图片取不到' }
  }
  return { key: 'sprite', label: '雪碧图异常', tone: 'bad', hint: detail }
}
function previewChip(info) {
  const preview = info && info.preview
  if (!preview) return { key: 'preview', label: '预览 —', tone: '', hint: '未检出' }
  if (preview.ok) return { key: 'preview', label: '预览', tone: 'ok', hint: 'mp4 预览 + webp 动图都在' }
  const gaps = []
  if (preview.mp4 === false) gaps.push('mp4')
  if (preview.webp === false) gaps.push('webp')
  if (!gaps.length) return { key: 'preview', label: '预览未知', tone: '', hint: '探测失败（Stash 没响应），不算缺失' }
  if (gaps.length === 2) return { key: 'preview', label: '预览缺', tone: 'bad', hint: 'mp4 与 webp 都取不到' }
  return { key: 'preview', label: `预览缺 ${gaps[0]}`, tone: 'bad', hint: `缺 ${gaps[0]} 预览` }
}
function ed2kChip(info) {
  const ed2k = info && info.ed2k
  if (!ed2k) return { key: 'ed2k', label: 'ed2k —', tone: '', hint: '未检出' }
  if (ed2k.present) {
    return { key: 'ed2k', label: 'ed2k', tone: 'ok', hint: ed2k.value || '校验码库里有 ed2k' }
  }
  return { key: 'ed2k', label: 'ed2k 缺', tone: 'warn', hint: '校验码库没有：点「补资料」采集（受体积上限约束）' }
}
function assetChips(row) {
  const info = assetsOf(row)
  if (!info || info.error) return []
  return [spriteChip(info), previewChip(info), ed2kChip(info)]
}

function pageSceneIds() {
  const ids = []
  for (const row of items.value) {
    const sid = String(row.scene_id || '')
    if (/^\d+$/.test(sid) && !ids.includes(sid)) ids.push(sid)
  }
  return ids.slice(0, 20)                  // 一页最多 20 个，一次批量
}

async function loadAssets() {
  const ids = pageSceneIds()
  if (!ids.length) { assetMap.value = {}; return }
  if (typeof api.scrapeAssetsCheck !== 'function') return   // 老前端包：静默跳过
  const seq = ++assetSeq
  try {
    const result = await api.scrapeAssetsCheck(ids)
    if (seq !== assetSeq) return           // 期间又翻页/刷新了，丢掉旧结果
    assetMap.value = (result && result.items) || {}
  } catch (e) {
    // 素材状态是附加信息：失败不弹错，也不影响列表
  }
}

// ---------------------------------------------------------------- 重复文件（docs/96 §16）
function formatBytes(bytes) {
  const size = Number(bytes || 0)
  if (!size) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
  let value = size
  let i = 0
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1 }
  return i === 0 ? `${Math.round(value)} B` : `${value.toFixed(1)} ${units[i]}`
}

// 本页所有 scene_id（不做 20 条上限：map 端点自己在服务端截到 200）
function pageSceneIdList() {
  const ids = []
  for (const row of items.value) {
    const sid = String(row.scene_id || '')
    if (/^\d+$/.test(sid) && !ids.includes(sid)) ids.push(sid)
  }
  return ids
}

async function loadDuplicates() {
  const ids = pageSceneIdList()
  if (!ids.length) { dupMap.value = {}; return }
  if (typeof api.scrapeDuplicatesMap !== 'function') return
  const seq = ++dupSeq
  try {
    const result = await api.scrapeDuplicatesMap(ids)
    if (seq !== dupSeq) return
    dupMap.value = (result && result.groups) || {}
    dupMeta.value = {
      scanned_at: String((result && result.scanned_at) || ''),
      scanned_ts: Number((result && result.scanned_ts) || 0),
      cached: !!(result && result.cached),
      stale: !!(result && result.stale),
    }
    dupStats.value = (result && result.stats) || {}
  } catch (e) {
    // 重复建议也是附加信息：失败不弹错
  }
}

// 本行在组里对应哪一份：只按路径认（同一场景常有两条 file 记录）。
// 只挂 scene_id 的任务不知道对应哪个文件，回 null，别替它断言「本行是保留/可清理」。
function dupSelf(group, row) {
  const path = String((row && row.path) || '')
  if (!path) return null
  return (group.members || []).find(m => String(m.path || '') === path) || null
}

function dupInfo(row) {
  const sid = String((row && row.scene_id) || '')
  const groups = (sid && dupMap.value[sid]) || []
  // 已忽略的组不再在队列里催
  const active = groups.filter(group => !group.ignored)
  if (!active.length) return null
  let self = null
  let cleanable = 0
  let reclaim = 0
  for (const group of active) {
    self = self || dupSelf(group, row)
    reclaim += Number(group.reclaim_bytes || 0)
    for (const member of group.members || []) {
      if (member.recommendation === '可清理') cleanable += 1
    }
  }
  return { groups: active, self, cleanable, reclaim, redundant: !!self && self.recommendation === '可清理' }
}

function dupHint(info) {
  const parts = []
  if (!info.self) {
    // 只挂场景 id 的任务不知道对应哪一份文件，别替它断言
    const keepPath = (info.groups.map(g => g.keep && g.keep.path).filter(Boolean)[0]) || ''
    parts.push(`该场景有重复文件${keepPath ? `，建议保留：${keepPath}` : ''}`)
  } else if (info.redundant) {
    const keepPath = (info.groups.map(g => g.keep && g.keep.path).filter(Boolean)[0]) || ''
    parts.push(`本行这份是「可清理」的那份${keepPath ? `，建议保留：${keepPath}` : ''}`)
  } else {
    parts.push('本行是建议保留的那份')
  }
  parts.push(`可回收 ${formatBytes(info.reclaim)}`)
  parts.push('点「详情」看完整清单')
  return parts.join(' · ')
}

function dupPrint(info) {
  const lines = []
  for (const group of info.groups) {
    lines.push(`组 ${group.key}（${group.signature}）· 可回收 ${formatBytes(group.reclaim_bytes)}`)
    for (const member of group.members || []) {
      lines.push(`  [${member.recommendation}] 场景 ${member.scene_id} · ${formatBytes(member.size)} · ${member.path}`)
    }
  }
  return lines.join('\n')
}

async function copyDup(row) {
  const info = dupInfo(row)
  if (!info) return
  const text = dupPrint(info)
  try {
    await navigator.clipboard.writeText(text)
    notify('ok', '重复清理清单已复制')
  } catch (e) {
    // 非 https / 无剪贴板权限时退回 textarea 选中复制
    const area = document.createElement('textarea')
    area.value = text
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    let ok = false
    try { ok = document.execCommand('copy') } catch { ok = false }
    document.body.removeChild(area)
    notify(ok ? 'ok' : 'bad', ok ? '重复清理清单已复制' : '复制失败，请手动选择路径')
  }
}

function openDuplicates() { replace('/scrape/duplicates') }

function isSelfMember(row, member) {
  const path = String((row && row.path) || '')
  return !!path && String(member.path || '') === path
}

// 行内徽标按任务 id 缓存一份，模板里别一行算三遍
const dupBadges = computed(() => {
  const out = {}
  for (const row of items.value) {
    const info = dupInfo(row)
    if (!info) continue
    const members = info.groups.reduce((sum, group) => sum + Number(group.member_count || 0), 0)
    if (!info.self) {
      out[row.id] = { tone: 'warn', text: `重复·该场景 ${members} 份`, hint: dupHint(info) }
    } else if (info.redundant) {
      out[row.id] = { tone: 'bad', text: '重复·本行可清理', hint: dupHint(info) }
    } else {
      out[row.id] = {
        tone: 'warn',
        text: info.cleanable ? `重复·另有 ${info.cleanable} 份` : '重复·本行保留',
        hint: dupHint(info),
      }
    }
  }
  return out
})

const dupHead = computed(() => {
  const groups = Number(dupStats.value.groups || 0)
  const redundant = Number(dupStats.value.redundant_files || 0)
  const bytes = formatBytes(dupStats.value.reclaim_bytes)
  if (!dupMeta.value.cached) {
    return { label: '重复文件 · 未扫描', tone: '', hint: '还没有重复检测结果：点击打开「重复文件」页跑一次扫描（约 3 秒）' }
  }
  const when = `${dupMeta.value.scanned_at || '—'}${dupMeta.value.stale ? '（已过期）' : ''}`
  return {
    label: `重复 ${groups} 组 · ${bytes}`,
    tone: redundant ? 'warn' : '',
    hint: `按内容判重的重复文件：${redundant} 份冗余、可回收 ${bytes}，扫描于 ${when}。` +
      '只给建议，不删文件；点击打开「重复文件」页',
  }
})


// ---------------------------------------------------------------- 列表
async function load(silent = false) {
  if (!silent) busy.value = true
  try {
    const list = await api.scrapeTasks(filter.value, page.value, pageSize.value)
    items.value = list.items || []
    total.value = Number(list.total || 0)
    pages.value = Math.max(1, Number(list.pages || 1))
    page.value = Number(list.page || 1)
    if (list.stats) stats.value = list.stats
    filterCounts.value = list.stats || {}
    lastRefresh.value = Math.floor(Date.now() / 1000)
    const ids = new Set(items.value.map(row => row.id))
    selected.value = selected.value.filter(id => ids.has(id))
    if (expanded.value && !ids.has(expanded.value)) { expanded.value = 0; detail.value = null }
    loadAssets()                     // 不 await：素材状态不阻塞列表渲染
    loadDuplicates()                 // 同上：只读扫描缓存，不触发扫描
  } catch (e) {
    if (!silent) notify('bad', e.message)
  } finally {
    busy.value = false
  }
}

function tick() {
  ticks += 1
  if (document.hidden) return
  if (activeCount.value || ticks % 4 === 0) load(true)
}

function setFilter(key) {
  filter.value = key
  page.value = 1
  selected.value = []
  load()
}
function goPage(next) { page.value = next; load() }
function setPageSize(size) { pageSize.value = size; page.value = 1; load() }

// ---------------------------------------------------------------- 选择
function isSelected(id) { return selected.value.includes(id) }
function toggleSelect(id) {
  selected.value = isSelected(id) ? selected.value.filter(x => x !== id) : [...selected.value, id]
}
function toggleSelectAll() {
  if (allSelected.value) {
    const ids = new Set(finalOnPage.value.map(row => row.id))
    selected.value = selected.value.filter(id => !ids.has(id))
    return
  }
  const merged = new Set(selected.value)
  finalOnPage.value.forEach(row => merged.add(row.id))
  selected.value = [...merged]
}
function clearSelection() { selected.value = [] }

// ---------------------------------------------------------------- 动作
async function retry(row, forced) {
  if (forced) {
    const ok = window.confirm(`强制重刮「${fileName(row)}」？\n\n会绕过「已刮过」判据，把扫描 → 指纹 → 合并 → 写库整条链重跑一遍（含附加活）。`)
    if (!ok) return
  }
  try {
    await api.scrapeRetry(row.id, forced)
    notify('ok', forced ? `已强制重刮 #${row.id}` : `已重试 #${row.id}`)
    if (expanded.value === row.id) await showDetail(row.id, true)
    await load(true)
  } catch (e) { notify('bad', e.message) }
}

async function skip(row) {
  if (!window.confirm(`跳过「${fileName(row)}」？\n\n正在跑的任务只标记结果，当前文件会继续跑完。`)) return
  try {
    await api.scrapeSkip(row.id)
    notify('ok', `已跳过 #${row.id}`)
    await load(true)
  } catch (e) { notify('bad', e.message) }
}

async function runBatch(action) {
  if (!selected.value.length) return
  const label = action === 'force' ? '强制重刮' : '重试'
  if (!window.confirm(`对选中的 ${selected.value.length} 条执行「${label}」？`)) return
  try {
    const result = await api.scrapeBatch(selected.value, action)
    notify('ok', `${label} ${result.updated} 条${result.ignored ? `，忽略 ${result.ignored} 条（不在终态）` : ''}`)
    clearSelection()
    await load(true)
  } catch (e) { notify('bad', e.message) }
}

// 「补资料」：只补雪碧图 / 预览 / ed2k，不动标题等元数据（mode='assets'）
async function repairRow(row) {
  const missing = rowMissing(row)
  if (!missing.length) return
  const ok = window.confirm(`为「${fileName(row)}」补资料？\n\n将补：${missingText(row)}\n只补雪碧图 / 预览 / ed2k，不覆盖标题等元数据。`)
  if (!ok) return
  try {
    await api.scrapeEnqueue({ scene_ids: [String(row.scene_id)], mode: 'assets' })
    notify('ok', `已入队补资料 #${row.scene_id}`)
    await load(true)
  } catch (e) { notify('bad', e.message) }
}

async function repairSelected() {
  const ids = selectedAssets.value
  if (!ids.length) return
  const ok = window.confirm(`对选中的 ${ids.length} 个场景补资料？\n\n只补雪碧图 / 预览 / ed2k，不覆盖标题等元数据。`)
  if (!ok) return
  try {
    const result = await api.scrapeEnqueue({ scene_ids: ids, mode: 'assets' })
    notify('ok', `补资料已入队 ${result.created} 个${result.skipped ? `（重复 ${result.skipped}）` : ''}`)
    clearSelection()
    await load(true)
  } catch (e) { notify('bad', e.message) }
}

// 「一键补资料 / 重刮」：一次处理整本台账里的高亮点（不是只看当前页）
// - 素材有缺口（雪碧图 / 预览 / ed2k）的终态场景 → 排 mode=assets 任务（不动元数据）
// - failed 任务 → 普通重试；skipped 里的 fingerprint_miss / no_fingerprint 也普通重试
//   （已刮过的 already_scraped 与手动跳过不动，硬重刮等于白跑外网）
// 先 dry_run 拿计划再确认，执行时复用同一份定语（assets 检查有 180s TTL，第二次不会重打）。
async function healAll() {
  if (healBusy.value) return
  healBusy.value = true
  try {
    const plan = await api.scrapeHeal(true)
    const gaps = Number(plan.missing_scenes || 0)
    const failed = Number(plan.failed_tasks || 0)
    const skippedRetry = Number(plan.retryable_skipped || 0)
    const unchecked = Number(plan.unchecked_scenes || 0)
    const missingText = Object.entries(plan.missing || {})
      .filter(([, count]) => Number(count) > 0)
      .map(([key, count]) => `${MISSING_LABELS[key] || key} ${count}`)
      .join(' / ')
    if (!gaps && !failed && !skippedRetry) {
      notify('ok', unchecked
        ? `查了 ${plan.checked_scenes} 个场景：${unchecked} 个没查出结果（Stash 没响应？），其余素材齐全、没有待处理任务。`
        : `没有高亮点：${plan.checked_scenes} 个场景素材齐全，也没有待处理任务。`)
      return
    }
    const lines = [`一键处理（台账里 ${plan.checked_scenes} 个场景已定位）？`, '']
    if (gaps) lines.push(`· 补资料 ${gaps} 个场景（缺 ${missingText || '素材'}）——只补雪碧图 / 预览 / ed2k，不覆盖元数据`)
    if (failed) lines.push(`· 重试失败任务 ${failed} 条——整条刮削链重跑`)
    if (skippedRetry) lines.push(`· 重试指纹未命中的跳过行 ${skippedRetry} 条——源恢复/补指纹后可能命中（已刮过的不动）`)
    if (unchecked) lines.push(`· ${unchecked} 个场景素材状态没查出来，先跳过`)
    if (plan.scenes_truncated) lines.push('', `本轮只查前 ${plan.checked_scenes} 个场景，剩下的再点一次。`)
    if (!window.confirm(lines.join('\n'))) return
    const result = await api.scrapeHeal(false)
    const bits = []
    if (result.queued_assets) bits.push(`补资料入队 ${result.queued_assets} 个`)
    if (result.duplicate_assets) bits.push(`已在队列 ${result.duplicate_assets} 个`)
    if (result.retried) bits.push(`失败重试 ${result.retried} 条`)
    if (result.retried_skipped) bits.push(`跳过重试 ${result.retried_skipped} 条`)
    notify('ok', bits.length ? `已处理：${bits.join('、')}` : '高亮点已处理完，没有新任务')
    await load(true)
  } catch (e) { notify('bad', e.message) } finally { healBusy.value = false }
}

async function clearLedger() {
  const skipped = byState.value.skipped || 0
  const done = byState.value.done || 0
  if (!clearedCount.value) { notify('ok', '没有可清理的台账记录（失败会保留）'); return }
  const ok = window.confirm(`清理台账：删除后不可恢复。\n\n将删除 已完成 ${done} 条 + 跳过 ${skipped} 条；失败记录保留。`)
  if (!ok) return
  try {
    const result = await api.scrapeClearFinished(['done', 'skipped'])
    notify('ok', `已清理 ${result.removed} 条`)
    await load(true)
  } catch (e) { notify('bad', e.message) }
}

async function showDetail(id, keep) {
  if (expanded.value === id && !keep) { expanded.value = 0; detail.value = null; return }
  expanded.value = id
  detailBusy.value = true
  try {
    detail.value = await api.scrapeTask(id)
    // 详情打开时按任务刷新这一条的素材状态（有 scene_id 才有意义）
    if (detail.value && detail.value.scene_id && typeof api.scrapeTaskAssets === 'function') {
      api.scrapeTaskAssets(id).then(info => {
        if (info && info.scene_id) assetMap.value = { ...assetMap.value, [String(info.scene_id)]: info }
      }).catch(() => {})
    }
  } catch (e) {
    notify('bad', e.message)
    detail.value = null
  } finally { detailBusy.value = false }
}

async function copyPath(row) {
  const text = fullPath(row)
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    notify('ok', '路径已复制')
  } catch (e) { notify('bad', '复制失败，请手动选择文本') }
}

onMounted(async () => {
  await load()
  timer = window.setInterval(tick, 5000)
})
onBeforeUnmount(() => { if (timer) window.clearInterval(timer) })
watch(() => props.status && props.status.stats, (next) => { if (next) stats.value = next })
</script>

<template>
  <div class="card sq-card">
    <div class="card-head">
      <div class="sq-title">
        <h2>刮削队列</h2>
        <p class="muted">台账永久保留 · {{ pollText }} · 最后刷新 {{ lastText }}</p>
      </div>
      <div class="actions sq-head-actions">
        <div class="clib-seg">
          <button v-for="tab in tabs" :key="tab.key"
                  :class="['clib-seg-btn', { on: filter === tab.key }]" @click="setFilter(tab.key)">
            {{ tab.label }}<b class="sq-count">{{ tab.count }}</b>
          </button>
        </div>
        <button class="btn clib-mini primary" :disabled="busy || healBusy"
                :title="'一次处理整本台账里的高亮点：素材有缺口的补资料、失败任务重试（已刮过的跳过行不动）'"
                @click="healAll">
          <AppIcon name="zap" :size="13" />{{ healBusy ? '处理中…' : '一键补资料/重刮' }}
        </button>
        <button class="btn clib-mini" :class="{ 'sq-dup-warn': dupHead.tone === 'warn' }" :title="dupHead.hint"
                @click="openDuplicates">
          <AppIcon name="copy" :size="13" />{{ dupHead.label }}
        </button>
        <button class="btn clib-mini" :disabled="busy" title="立即刷新" @click="load()">
          <AppIcon name="refresh" :size="13" />刷新
        </button>
        <button class="btn clib-mini quiet" :title="`删除已完成/跳过的台账记录（失败保留）`" @click="clearLedger">
          <AppIcon name="trash" :size="13" />清理台账
        </button>
      </div>
    </div>

    <div class="card-body sq-body">
      <div v-if="selected.length" class="sq-bulk">
        <span>已选 <b>{{ selected.length }}</b> 条</span>
        <span class="sq-bulk-hint muted">跳过/完成的行用「强制重刮」，失败的行用「重试」；只缺素材就点「补资料」</span>
        <div class="actions">
          <button v-if="selectedAssets.length" class="btn clib-mini primary"
                  :title="'只补雪碧图 / 预览 / ed2k，不覆盖元数据'" @click="repairSelected">
            <AppIcon name="download" :size="13" />补资料（{{ selectedAssets.length }}）
          </button>
          <button class="btn clib-mini primary" @click="runBatch('force')">
            <AppIcon name="refresh" :size="13" />强制重刮
          </button>
          <button class="btn clib-mini" :disabled="!selectedFailed" @click="runBatch('retry')">重试</button>
          <button class="btn clib-mini quiet" @click="clearSelection">取消选择</button>
        </div>
      </div>

      <p v-if="!items.length" class="sq-empty muted">
        <template v-if="filter === 'attention'">没有需要处理的任务。失败与跳过都会出现在这里。</template>
        <template v-else-if="filter === 'active'">没有排队或进行中的任务。归类完成的文件会自动入队。</template>
        <template v-else-if="filter === 'done'">还没有完成的任务。</template>
        <template v-else>队列为空。归类完成的文件会自动出现在这里；也可以在上面手动粘贴路径入队。</template>
      </p>

      <div v-else class="sq-list">
        <div class="sq-thead">
          <button class="sq-check" :class="{ on: allSelected }" :title="allSelected ? '取消本页终态任务' : '选中本页终态任务'"
                  @click="toggleSelectAll">
            <AppIcon :name="allSelected ? 'check' : 'box'" :size="12" />
          </button>
          <span>文件 / 原因</span>
          <span>状态</span>
          <span>素材</span>
          <span>命中源</span>
          <span class="sq-right">耗时</span>
          <span class="sq-right">操作</span>
        </div>

        <div v-for="row in items" :key="row.id" class="sq-item">
          <div :class="['sq-row', { open: expanded === row.id }]">
            <button v-if="FINAL.has(row.state)" class="sq-check" :class="{ on: isSelected(row.id) }"
                    :title="isSelected(row.id) ? '取消选择' : '选择'"
                    @click.stop="toggleSelect(row.id)">
              <AppIcon v-if="isSelected(row.id)" name="check" :size="12" />
            </button>
            <span v-else class="sq-check disabled" title="进行中的任务不能批量操作">
              <AppIcon name="clock" :size="12" />
            </span>

            <button class="sq-name" :title="fullPath(row)" @click="showDetail(row.id)">
              <span class="sq-fileline">
                <strong class="sq-file">{{ fileName(row) }}</strong>
                <span v-if="dupBadges[row.id]" :class="['sq-dup', dupBadges[row.id].tone]"
                      :title="dupBadges[row.id].hint">{{ dupBadges[row.id].text }}</span>
              </span>
              <small v-if="dirName(row)" class="sq-path">{{ dirName(row) }}</small>
              <small :class="['sq-reason', row.state === 'failed' ? 'bad' : '']"
                     :title="(reasonMeta(row) || {}).hint || ''">
                <template v-if="reasonMeta(row) && row.state !== 'done'">
                  <b>{{ reasonMeta(row).label }}</b>
                  <span v-if="row.state === 'skipped' && row.detail" class="sq-sep">· {{ humanDetail(row) }}</span>
                  <span v-else-if="row.state === 'failed' && (row.error || row.detail)" class="sq-sep">· {{ row.error || row.detail }}</span>
                </template>
                <template v-else-if="row.detail">{{ row.detail }}</template>
                <template v-else-if="row.state === 'queued'">等待 worker 取</template>
                <template v-else>—</template>
              </small>
            </button>

            <div class="sq-state">
              <span :class="['pill', stateMeta(row.state).tone]">{{ stateMeta(row.state).label }}</span>
              <small class="sq-meta-line">
                {{ typeLabel(row) }}<template v-if="row.forced"> · 强制</template>
                <template v-if="row.attempts > 1"> · 第 {{ row.attempts }} 次</template>
                <template v-if="row.created_at"> · {{ relTime(row.created_at) }}</template>
                <template v-if="row.state === 'done' && rowMissing(row).length"> · 素材待补</template>
              </small>
            </div>

            <div class="sq-assets">
              <span v-if="!assetChips(row).length" class="sq-assets-none">—</span>
              <span v-for="chip in assetChips(row)" :key="chip.key"
                    :class="['sq-a', `sq-a-${chip.key}`, chip.tone]" :title="chip.hint"><i class="sq-a-dot" />{{ chip.label }}</span>
            </div>

            <div class="sq-hits">
              <span v-for="source in row.sources" :key="source" class="badge">{{ source }}</span>
              <span v-if="!row.sources.length" class="muted">—</span>
            </div>

            <div class="sq-right sq-elapsed">{{ elapsedText(row) }}</div>

            <div class="sq-ops">
              <button class="btn clib-mini" :title="expanded === row.id ? '收起详情' : '展开事件流水'"
                      @click="showDetail(row.id)">{{ expanded === row.id ? '收起' : '详情' }}</button>
              <button v-if="row.state === 'failed'" class="btn clib-mini primary" @click="retry(row, false)">重试</button>
              <button v-else-if="row.state === 'skipped' || row.state === 'done'" class="btn clib-mini"
                      :class="{ primary: row.state === 'skipped' }"
                      :title="'绕过「已刮过」，整条链重跑'"
                      @click="retry(row, true)">强制重刮</button>
              <button v-else class="btn clib-mini danger" :title="'标记跳过（当前文件会继续跑完）'"
                      @click="skip(row)">{{ row.state === 'queued' ? '取消排队' : '跳过' }}</button>
              <button v-if="row.scene_id" class="btn clib-mini"
                      :class="{ primary: row.state === 'done' && rowMissing(row).length > 0 }"
                      :disabled="!rowMissing(row).length"
                      :title="repairTitle(row)"
                      @click="repairRow(row)">补资料</button>
            </div>
          </div>

          <div v-if="expanded === row.id" class="sq-detail">
            <p v-if="detailBusy && !detail" class="muted">读取中…</p>
            <template v-else-if="detail">
              <div class="sq-detail-top">
                <span class="chip"><small>场景</small>
                  <a v-if="stashUrl && detail.scene_id" :href="`${stashUrl}/scenes/${detail.scene_id}`"
                     target="_blank" rel="noopener">#{{ detail.scene_id }}
                    <AppIcon name="external" :size="11" /></a>
                  <b v-else>{{ detail.scene_id ? `#${detail.scene_id}` : '未入库' }}</b>
                </span>
                <span class="chip"><small>类型</small><b>{{ typeLabel(detail) }}</b></span>
                <span class="chip"><small>耗时</small><b>{{ elapsedText(detail) }}</b></span>
                <span class="chip"><small>尝试</small><b>{{ detail.attempts }} 次</b></span>
                <span class="chip"><small>入队</small><b>{{ clock(detail.created_at) }}</b></span>
                <span v-if="detail.finished_at" class="chip"><small>结束</small><b>{{ clock(detail.finished_at) }}</b></span>
                <span v-if="detail.position" class="chip"><small>排队位</small><b>{{ detail.position }}</b></span>
              </div>

              <div class="sq-detail-path">
                <code>{{ fullPath(detail) || '—' }}</code>
                <button class="btn clib-mini quiet" title="复制路径" @click="copyPath(detail)">
                  <AppIcon name="copy" :size="12" />复制
                </button>
              </div>

              <p v-if="detail.error" class="banner bad"><AppIcon name="alert-circle" :size="14" />{{ detail.error }}</p>
              <p v-else-if="detail.state === 'skipped' && reasonMeta(detail)" class="banner warn">
                <AppIcon name="info" :size="14" />
                <span><b>{{ reasonMeta(detail).label }}</b> · {{ reasonMeta(detail).hint }}</span>
              </p>

              <div v-if="dupInfo(detail)" class="sq-dup-panel">
                <div class="sq-dup-head">
                  <b><AppIcon name="copy" :size="13" />重复文件</b>
                  <span v-for="group in dupInfo(detail).groups" :key="`sig-${group.key}`" class="badge">{{ group.signature }}</span>
                  <span class="muted small">同一份内容存在多份（大小 + oshash / 校验码判定）；只给建议，本页不删文件</span>
                  <div class="actions">
                    <button class="btn clib-mini" title="复制「保留 / 可清理」清单" @click="copyDup(detail)">
                      <AppIcon name="copy" :size="12" />复制清理清单
                    </button>
                    <button class="btn clib-mini quiet" @click="openDuplicates">重复文件页</button>
                  </div>
                </div>
                <ul class="sq-dup-list">
                  <template v-for="group in dupInfo(detail).groups" :key="`g-${group.key}`">
                    <li v-for="member in group.members" :key="`${group.key}-${member.scene_id}-${member.path}`"
                        :class="['sq-dup-row', { self: isSelfMember(detail, member) }]">
                      <span :class="['badge', member.recommendation === '可清理' ? 'bad' : 'ok']">{{ member.recommendation }}</span>
                      <span class="sq-dup-path" :title="member.path">{{ member.path }}</span>
                      <small class="sq-dup-size">{{ formatBytes(member.size) }} · #{{ member.scene_id }}</small>
                      <small class="sq-dup-reason">{{ (member.reasons || []).join(' · ') }}</small>
                    </li>
                  </template>
                </ul>
              </div>

              <ul class="sq-events">
                <li v-for="event in (detail.events || [])" :key="event.id" :class="`k-${event.kind}`">
                  <span class="sq-dot" />
                  <span class="sq-event-time">{{ clock(event.at) }}<i>{{ offset(event.at, detail) }}</i></span>
                  <b>{{ eventKind(event.kind) }}</b>
                  <span class="sq-event-msg">{{ event.message }}</span>
                </li>
                <li v-if="!(detail.events || []).length" class="muted">没有事件流水。</li>
              </ul>
            </template>
          </div>
        </div>
      </div>

      <PagerBar :page="page" :pages="pages" :total="total" :page-size="pageSize"
                :disabled="busy" @update:page="goPage" @update:pageSize="setPageSize" />
    </div>
  </div>
</template>

<style scoped>
/* 只写本卡片的版式；颜色 / 圆角 / 按钮一律用全局令牌与共享类，别在这里重定义 */
.sq-card .card-head { align-items: center; }
.sq-title { min-width: 0; }
.sq-head-actions { justify-content: flex-end; }
.sq-count { margin-left: 6px; padding: 0 5px; border-radius: 999px; background: var(--surface-3); color: var(--fg-muted); font-size: 10.5px; font-variant-numeric: tabular-nums; }
.sq-head-actions .clib-seg-btn.on .sq-count { color: var(--primary-fg); background: rgba(255, 255, 255, .22); }
/* 页签容器用全局 .clib-seg（别在组件里再复制一份） */
.sq-body { padding-top: 14px; }

.sq-bulk { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 12px; padding: 8px 12px; border: 1px solid var(--border); border-radius: 9px; background: var(--primary-soft); font-size: 12px; }
.sq-bulk b { color: var(--fg); font-variant-numeric: tabular-nums; }
.sq-bulk-hint { margin-right: auto; font-size: 11px; }

.sq-empty { margin: 0; padding: 28px 8px; text-align: center; }

.sq-thead, .sq-row { display: grid; grid-template-columns: 30px minmax(0, 1fr) 128px 168px 100px 54px 196px; align-items: center; gap: 10px; }
.sq-thead { padding: 0 8px 8px; border-bottom: 1px solid var(--border); color: var(--fg-muted); font-size: 11px; font-weight: 560; }
.sq-right { text-align: right; }
.sq-item + .sq-item .sq-row { border-top: 1px solid var(--border); }
.sq-row { padding: 9px 8px; border-radius: 8px; }
.sq-row:hover { background: var(--surface-2); }
.sq-row.open { background: var(--surface-2); }

.sq-check { width: 22px; height: 22px; display: inline-grid; place-items: center; padding: 0; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--fg-faint); cursor: pointer; }
.sq-check:hover { border-color: var(--border-strong); color: var(--fg); }
.sq-check.on { border-color: var(--primary); background: var(--primary); color: var(--primary-fg); }
.sq-check.disabled { border-style: dashed; cursor: default; }
.sq-thead .sq-check { border-color: transparent; background: transparent; }

.sq-name { min-width: 0; overflow: hidden; display: flex; flex-direction: column; align-items: stretch; justify-content: flex-start; gap: 1px; padding: 0; border: 0; background: none; color: var(--fg); text-align: left; cursor: pointer; }
/* 这三个是 flex 列的子项：不给 min-width:0 / width:100%，长文本（nowrap）会把盒子撑到
   min-content 宽度或缩成内容宽然后被 UA 的居中样式摆到中间，overflow:hidden 也压不住
   （实测 390 下横向溢出 94px、1440 下文件名看起来"居中"） */
.sq-file { width: 100%; min-width: 0; overflow: hidden; font-size: 12.5px; font-weight: 570; line-height: 1.4; text-overflow: ellipsis; white-space: nowrap; }
.sq-path { width: 100%; min-width: 0; overflow: hidden; color: var(--fg-faint); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
.sq-reason { width: 100%; min-width: 0; overflow: hidden; color: var(--fg-muted); font-size: 11px; line-height: 1.35; text-overflow: ellipsis; white-space: nowrap; }
.sq-reason b { font-weight: 570; }
.sq-reason .sq-sep { margin-left: 5px; }
.sq-reason.bad { color: var(--bad); }

/* 文件名行 = 文件名 + 重复徽标：徽标 flex:none，长文件名照旧省略，不把徽标挤出去 */
.sq-fileline { display: flex; align-items: baseline; gap: 6px; width: 100%; min-width: 0; }
.sq-fileline .sq-file { width: auto; flex: 1 1 auto; }
.sq-dup { flex: none; padding: 0 5px; border: 1px solid var(--border); border-radius: 5px; background: var(--surface-2); color: var(--fg-muted); font-size: 10px; font-weight: 560; line-height: 15px; white-space: nowrap; }
.sq-dup.warn { border-color: var(--warn); color: var(--warn); }
.sq-dup.bad { border-color: var(--bad); background: var(--bad-soft); color: var(--bad); }
.sq-dup-warn { border-color: var(--warn); }

.sq-state { min-width: 0; display: flex; flex-direction: column; gap: 3px; }
/* 状态徽标与素材徽标都用全局 .pill（.ok / .warn / .bad 三档色），这里只管换行不溢出 */
.sq-assets { display: flex; flex-wrap: wrap; gap: 4px; min-width: 0; }
/* 素材徽标：与状态胶囊区分开（6px 圆角 + 小圆点 + 中性底，不用 999px 胶囊） */
.sq-a { display: inline-flex; align-items: center; gap: 4px; max-width: 100%; padding: 0 6px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-2); color: var(--fg-muted); font-size: 10.5px; line-height: 17px; white-space: nowrap; }
.sq-a-dot { width: 5px; height: 5px; flex: none; border-radius: 50%; background: var(--fg-faint); }
.sq-a.ok .sq-a-dot { background: var(--ok); }
.sq-a.warn { color: var(--warn); }
.sq-a.warn .sq-a-dot { background: var(--warn); }
.sq-a.bad { color: var(--bad); border-color: var(--bad); }
.sq-a.bad .sq-a-dot { background: var(--bad); }
.sq-a.ok { color: var(--fg-muted); }
.sq-assets-none { color: var(--fg-faint); font-size: 11px; }
.sq-meta-line { min-width: 0; max-width: 100%; overflow: hidden; color: var(--fg-faint); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }

.sq-hits { display: flex; flex-wrap: wrap; gap: 4px; min-width: 0; overflow: hidden; }
/* 命中源可能是很长的动作说明：徽标必须能在列内省略，不能越过网格线压到「耗时」列 */
.sq-hits .badge { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sq-elapsed { color: var(--fg-muted); font-size: 11.5px; font-variant-numeric: tabular-nums; white-space: nowrap; }

.sq-ops { display: flex; flex-wrap: wrap; gap: 4px; justify-content: flex-end; }
.sq-ops .btn { flex: none; }

.sq-detail { margin: 0 8px 10px 40px; padding: 12px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface); }
.sq-detail-top { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.sq-detail-top .chip a { display: inline-flex; align-items: center; gap: 3px; color: var(--link); font-weight: 570; text-decoration: none; }
.sq-detail-top .chip a:hover { text-decoration: underline; }
.sq-detail-path { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
.sq-detail-path code { flex: 1; min-width: 0; overflow-wrap: anywhere; font-size: 11px; color: var(--fg-muted); }
.sq-detail .banner { margin-bottom: 10px; }
/* 重复文件块（详情面板）：保留 / 可清理清单，只读 */
.sq-dup-panel { margin-bottom: 10px; padding: 10px 12px; border: 1px solid var(--border); border-left: 3px solid var(--warn); border-radius: 9px; background: var(--surface-2); }
.sq-dup-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 8px; font-size: 12px; }
.sq-dup-head b { display: inline-flex; align-items: center; gap: 4px; }
.sq-dup-head .actions { display: flex; gap: 6px; margin-left: auto; }
.sq-dup-list { display: flex; flex-direction: column; gap: 6px; margin: 0; padding: 0; list-style: none; }
.sq-dup-row { display: grid; grid-template-columns: 58px minmax(0, 1fr) auto; align-items: baseline; gap: 2px 8px; font-size: 11.5px; }
.sq-dup-row .badge { justify-self: start; }
.sq-dup-path { min-width: 0; overflow-wrap: anywhere; color: var(--fg-muted); }
.sq-dup-row.self .sq-dup-path { color: var(--fg); font-weight: 570; }
.sq-dup-size { color: var(--fg-faint); font-size: 10.5px; white-space: nowrap; }
.sq-dup-reason { grid-column: 2 / -1; color: var(--fg-faint); font-size: 10.5px; }

.sq-events { display: flex; flex-direction: column; gap: 5px; margin: 0; padding: 0; list-style: none; font-size: 11.5px; }
.sq-events li { display: grid; grid-template-columns: 8px 96px 52px minmax(0, 1fr); align-items: baseline; gap: 8px; }
.sq-events li.muted { display: block; }
.sq-events b { color: var(--fg); font-weight: 560; }
.sq-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--border-strong); }
.sq-events li.k-write .sq-dot, .sq-events li.k-done .sq-dot { background: var(--ok); }
.sq-events li.k-failed .sq-dot, .sq-events li.k-skip .sq-dot { background: var(--bad); }
.sq-events li.k-retry .sq-dot, .sq-events li.k-enrich .sq-dot { background: var(--warn); }
.sq-event-time { color: var(--fg-faint); font-variant-numeric: tabular-nums; }
.sq-event-time i { margin-left: 4px; font-style: normal; opacity: .75; }
.sq-event-msg { min-width: 0; color: var(--fg-muted); overflow-wrap: anywhere; }

/* 断点按「名称列还放得下文件名 + 徽标」定，不是按手机算的：
   桌面网格的固定列合计 676px + 6×10 gap，名称列是 minmax(0,1fr) —— 侧栏还在（>1020）
   而视口 1030–1230 时 1fr 只剩 0–114px，`.sq-dup` 是 flex:none 撑不进去，会**盖到状态 pill 上**
   （实测 1060 下徽标右侧比 pill 左边多出 100px，截图里「重复·该场景 2 份」被「完成」压掉一半）。
   所以窄屏三行版提前到 1360：1360 以下名称列撑不到 255px，不如换成竖排。 */
@media (max-width: 1360px) {
  .sq-thead { display: none; }
  /* 窄屏三行：名称/状态 → 素材徽标独占一行（异常标签变长也不会换行挤到按钮旁）→ 元信息/操作 */
  .sq-row { grid-template-columns: 26px minmax(0, 1fr) minmax(0, 46%); grid-template-areas: "check name state" "check assets assets" "check meta ops"; gap: 4px 10px; padding: 10px 6px; }
  .sq-row > .sq-check { grid-area: check; align-self: start; margin-top: 2px; }
  .sq-name { grid-area: name; }
  /* 状态列：上限放在「轨道」上（minmax(0, 46%)），别写在 .sq-state 的 max-width 上——
     百分比 max-width 会按该列自身宽度解析，把容器压成十几像素、状态 pill 溢出容器。 */
  .sq-state { grid-area: state; align-items: flex-end; text-align: right; justify-self: end; }
  .sq-state .pill { max-width: 100%; overflow: hidden; }
  .sq-hits, .sq-elapsed { grid-area: meta; }
  .sq-hits { display: none; }
  /* 两行网格里第二行左侧让给素材徽标（换行不溢出），耗时与状态里的相对时间重复，窄屏省掉 */
  .sq-elapsed { display: none; }
  .sq-assets { grid-area: assets; justify-self: start; max-width: 100%; flex-wrap: nowrap; overflow: hidden; gap: 3px; }
  .sq-a { font-size: 10px; padding: 0 4px; }
  .sq-ops { grid-area: ops; gap: 6px; }
  /* 与全站 .btn 高度一致（36px）：比原来的 32px 好点，又不破坏按钮语言 */
  .sq-ops .btn { min-height: 36px; padding: 4px 10px; }
  .sq-detail { margin-left: 6px; }
  /* 重复块：窄屏改成两列（建议徽标 + 路径），体积/理由换到下一行 */
  .sq-dup-row { grid-template-columns: 54px minmax(0, 1fr); }
  .sq-dup-size { grid-column: 2; }
  .sq-dup-head .actions { width: 100%; margin-left: 0; }
  /* 徽标允许换行：名称列极窄时（手机）徽标自己掉到下一行，而不是挤到隔壁列 */
  .sq-fileline { flex-wrap: wrap; row-gap: 2px; }
  .sq-head-actions { width: 100%; }
  .sq-head-actions .clib-seg { order: 3; width: 100%; overflow-x: auto; }
  .sq-head-actions .clib-seg-btn { flex: 1 0 auto; justify-content: center; }
}
@media (max-width: 720px) {
  .sq-meta-line { display: none; }
  /* 手机只留「雪碧图 / 预览」两枚：ed2k 在 390 下会把第三枚挤到第二行，状态可在详情里看 */
  .sq-a-ed2k { display: none; }
  /* 操作按钮独占一行：留在第三列会把它撑到 ~177px（按钮的 max-content），
     名称列只剩 95px —— 重复徽标 104px 直接放不下被裁掉。改成 ops 跨两列后名称列 ~224px。 */
  .sq-row { grid-template-areas: "check name state" "check assets assets" "check meta meta" "check ops ops"; }
  .sq-ops { justify-self: end; }
}
@media (max-width: 560px) {
  .sq-bulk-hint { display: none; }
  /* 手机：文件名独占一行，徽标掉到下一行（236px 的名称列放不下「标题 + 104px 徽标」也不至于裁字） */
  .sq-fileline .sq-file { flex: 1 1 100%; }
  .sq-events li { grid-template-columns: 8px 82px 46px minmax(0, 1fr); gap: 6px; }
}
</style>
