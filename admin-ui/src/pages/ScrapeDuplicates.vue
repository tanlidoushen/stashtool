<script setup>
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import AppIcon from '../components/AppIcon.vue'
import PagerBar from '../components/PagerBar.vue'

// 重复文件（docs/96 §16）：**按文件内容判重**——大小 + oshash + 强校验码（ed2k/sha1/md5），
// 候选池是全库视频文件，与 `stash_id` 数量无关（那是「这个场景关联了几条外部记录」，
// 一个场景同时挂 StashDB + ThePornDB 是正常形态，不是重复线索）。
// 判定在服务端，这一页给建议 + 手动删除：删除走 `POST /duplicates/delete`，服务端会再复核
// 一遍「是不是同一份内容」，真正落地靠 Stash 的 deleteFiles（同时删记录与物理文件），不可撤销。
// 第二页签是 Stash 自带的 phash 近似重复（`findDuplicateScenes`）：只展示、跳 Stash 人工合并。
const data = ref({ items: [], total: 0, page: 1, page_size: 20, pages: 1, stats: {} })
const page = ref(1)
const pageSize = ref(20)
const onlyIgnored = ref(false)
const busy = ref(false)
const scanning = ref(false)
const deleting = ref('')
const bulkBusy = ref(false)
const error = ref('')
const notice = ref('')
const copiedKey = ref('')
const stashUrl = ref('')

// 页签：files = 字节级重复（可清理）；similar = Stash phash 近似重复（只展示）
const mode = ref('files')
const similar = ref({ groups: [], total: 0, page: 1, page_size: 20, pages: 1, distance: 0 })
const similarBusy = ref(false)
const distance = ref(0)

const stale = computed(() => Boolean(data.value.stale))

const stats = computed(() => data.value.stats || {})
const verifyText = computed(() => {
  // 115 复核：填了多少条 sha1、拆了几组、否掉几组（不是同一份文件）
  const v = stats.value.verify || {}
  if (!v.enabled) return '关'
  return `填 ${v.filled || 0} · 拆 ${v.split || 0} · 弃 ${v.dropped || 0}`
})
const verifyHint = computed(() => {
  const v = stats.value.verify || {}
  if (!v.enabled) return '「设置 → 刮削 → 重复组用 115 校验码复核」已关闭：只按 oshash / 大小+时长判重'
  return `本轮从 115（CD2 GetSubFiles）取整文件 sha1 复核：查询 ${v.looked || 0} 个文件、`
    + `回填 ${v.filled || 0} 条；sha1 不一致的组会被拆开或整组撤掉（不提示清理）`
})
const groups = computed(() => data.value.items || [])
// 一键清理只碰「未忽略」的组：组数 - 忽略数
const cleanGroupCount = computed(() => Math.max(0,
  Number(stats.value.groups || 0) - Number(stats.value.ignored_count || 0)))
const emptyText = computed(() => {
  if (busy.value) return '正在读取…'
  if (onlyIgnored.value) return '还没有被忽略的组'
  return '没有发现重复文件'
})
// 组类型：同场景挂多份文件（清理=删该场景多余的那份） vs 跨场景同内容（先想清留哪条场景）
function scopeLabel(group) {
  return String(group.scope || (group.kind === 'scene' ? 'scene' : 'files')) === 'scene'
    ? '同场景多文件' : '跨场景同内容'
}
// 「疑似」= 只有大小+时长证据（没有 oshash/校验码交叉确认）：只提示，不能一键清理
function isWeak(group) {
  return String(group.confidence || 'strong') !== 'strong'
}
function evidenceLabel(group) {
  if (String(group.confidence || '') === 'weak') return '疑似（缺校验码）'
  return '证据：oshash / 校验码一致'
}
const similarNote = computed(() => similar.value.note || '')

async function loadSimilar(refresh = false) {
  similarBusy.value = true
  error.value = ''
  try {
    similar.value = await api.scrapeDuplicatesSimilar({
      distance: distance.value, page: similar.value.page || 1, page_size: 20,
      refresh: refresh ? 1 : 0,
    })
  } catch (e) {
    error.value = e.message || '读取近似重复失败'
  } finally {
    similarBusy.value = false
  }
}
function switchMode(next) {
  if (mode.value === next) return
  mode.value = next
  if (next === 'similar' && !(similar.value.groups || []).length) loadSimilar()
}
function changeDistance(value) {
  distance.value = value
  similar.value.page = 1
  loadSimilar(true)
}
function changeSimilarPage(next) {
  similar.value.page = next
  loadSimilar()
}

function formatBytes(bytes) {
  const size = Number(bytes || 0)
  if (!size) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
  let value = size
  let i = 0
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1 }
  return i === 0 ? `${Math.round(value)} B` : `${value.toFixed(1)} ${units[i]}`
}
function formatDuration(seconds) {
  const total = Math.round(Number(seconds || 0))
  if (!total) return '—'
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : `${m}:${String(s).padStart(2, '0')}`
}
function shortHash(value) {
  const text = String(value || '')
  return text ? `${text.slice(0, 12)}${text.length > 12 ? '…' : ''}` : '—'
}
function sceneHref(id) {
  return stashUrl.value ? `${stashUrl.value}/scenes/${encodeURIComponent(id)}` : ''
}
function groupPrint(group) {
  const keep = group.keep || {}
  const lines = [
    `组：${group.key}（指纹 ${group.signature || '—'}）`,
    `保留：${keep.path || '—'}（场景 ${keep.scene_id || '—'}）`,
    '待清理：',
  ]
  for (const member of group.members || []) {
    if (keep && member.path === keep.path && member.scene_id === keep.scene_id) continue
    lines.push(`- ${member.path}（场景 ${member.scene_id}，${formatBytes(member.size)}）`)
  }
  return lines.join('\n')
}

async function load() {
  busy.value = true
  error.value = ''
  try {
    data.value = await api.scrapeDuplicates({
      page: page.value, page_size: pageSize.value, ignored: onlyIgnored.value ? 1 : 0,
    })
    page.value = data.value.page || page.value
  } catch (e) {
    error.value = e.message || '读取失败'
  } finally {
    busy.value = false
  }
}

async function rescan() {
  scanning.value = true
  error.value = ''
  notice.value = ''
  try {
    const result = await api.scrapeDuplicatesScan()
    notice.value = `扫描完成：${result.groups || 0} 组，可回收 ${formatBytes(result.reclaim_bytes)}`
    page.value = 1
    await load()
  } catch (e) {
    error.value = e.message || '扫描失败'
  } finally {
    scanning.value = false
  }
}

function changePage(next) {
  page.value = next
  load()
}
function changePageSize(next) {
  pageSize.value = next
  page.value = 1
  load()
}
function switchIgnored(value) {
  if (onlyIgnored.value === value) return
  onlyIgnored.value = value
  page.value = 1
  load()
}

async function toggleIgnore(group) {
  const wanted = !group.ignored
  try {
    await api.scrapeDuplicatesIgnore(group.key, wanted)
    group.ignored = wanted
    notice.value = wanted ? '已忽略该组（只影响本页展示，不动文件）' : '已取消忽略'
    await load()
  } catch (e) {
    error.value = e.message || '保存忽略状态失败'
  }
}

async function copyList(group) {
  const text = groupPrint(group)
  try {
    await navigator.clipboard.writeText(text)
    copiedKey.value = group.key
    notice.value = '清理清单已复制到剪贴板'
    setTimeout(() => { if (copiedKey.value === group.key) copiedKey.value = '' }, 1800)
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
    if (ok) { notice.value = '清理清单已复制到剪贴板'; return }
    error.value = '复制失败：可手动选中路径复制'
  }
}

function isKeep(group, member) {
  const keep = group.keep || {}
  return member.scene_id === keep.scene_id && member.path === keep.path
}

function cleanMembers(group) {
  return (group.members || []).filter((member) => !isKeep(group, member))
}

// 真删：服务端会复核「同内容 + 非保留 + 删完场景还剩文件」，这里只负责确认与回显
async function removeTargets(group, targets, forceOshash = false) {
  deleting.value = group.key
  error.value = ''
  notice.value = ''
  try {
    const result = await api.scrapeDuplicatesDelete(group.key, targets, false, forceOshash)
    const removed = (result.deleted || []).length
    const failed = result.failed || []
    // 只有 oshash 证据、115 又取不到哈希的那几条：默认不删，问一次再带上 force 重发
    const soft = failed.filter((row) => row.code === 'oshash_unverified')
    const hard = failed.filter((row) => row.code !== 'oshash_unverified')
    if (removed) {
      notice.value = `已删除 ${removed} 个文件，释放 ${formatBytes(result.reclaim_bytes)}`
      const moved = (result.checksums || []).length
      if (moved) notice.value += ` · ${moved} 条的校验码（ed2k 等）已转到保留项`
    }
    if (hard.length) {
      const head = hard.slice(0, 3)
        .map((row) => `${row.path || ''}（${row.error || '未知原因'}）`).join('；')
      error.value = `有 ${hard.length} 条没删成：${head}${hard.length > 3 ? ' …' : ''}`
    }
    if (soft.length && !forceOshash) {
      const list = soft.map((row) => `- ${row.path}`).join('\n')
      const ok = window.confirm(
        `有 ${soft.length} 个文件只有 oshash 证据（首尾 64KB + 大小），115 侧取不到 sha1/md5：\n\n`
        + `${list}\n\n仍然删除？`)
      if (ok) {
        await removeTargets(group, soft.map((row) => ({ scene_id: row.scene_id, path: row.path })), true)
        return
      }
      if (!removed && !hard.length) error.value = '未删除：这些文件只有 oshash 证据，已放弃'
    } else if (soft.length) {
      error.value = `有 ${soft.length} 条仍没删成（只有 oshash 证据）：`
        + soft.slice(0, 2).map((row) => row.path || '').join('；')
    }
    if (!removed && !failed.length) error.value = '没有可删除的成员'
    if (result.plan && result.plan.truncated) {
      error.value = `这一组超过 ${result.plan.limit} 份，只处理了前 ${result.plan.limit} 份：再点一次继续`
    }
    await load()
  } catch (e) {
    error.value = e.message || '删除失败'
  } finally {
    deleting.value = ''
  }
}

async function removeMember(group, member) {
  const ok = window.confirm(
    `删除这一份重复文件？\n\n${member.path}\n\n`
    + '会删掉磁盘上的文件与 Stash 里的文件记录，不可撤销。'
    + '\n\n已算过的校验码（ed2k 等）会转到保留的那份上。')
  if (!ok) return
  await removeTargets(group, [{ scene_id: member.scene_id, path: member.path }])
}

async function removeGroup(group) {
  const rows = cleanMembers(group)
  if (!rows.length) return
  const lines = rows.map((member) => `- ${member.path}`).join('\n')
  const ok = window.confirm(
    `删除该组 ${rows.length} 个重复文件（共 ${formatBytes(group.reclaim_bytes)}）？\n\n${lines}\n\n`
    + '会删掉磁盘上的文件与 Stash 里的文件记录，不可撤销。'
    + '\n\n已算过的校验码（ed2k 等）会转到保留的那份上。')
  if (!ok) return
  await removeTargets(group, rows.map((member) => ({ scene_id: member.scene_id, path: member.path })))
}

// 一键清理：所有「未忽略」组里的可清理成员一次删完。
// 服务端顺序：dry_run 汇总计划 → 用户确认 → 实删（每条仍过 plan() 三道闸）。
// 只有 oshash 证据、115 又取不到 sha1/md5 的那几条默认不删，问一次再带 force 重发。
async function removeAll(forceOshash = false) {
  if (bulkBusy.value) return
  bulkBusy.value = true
  error.value = ''
  notice.value = ''
  try {
    const preview = await api.scrapeDuplicatesDeleteAll(true, forceOshash)
    const items = preview.items || []
    if (!items.length) {
      const blocked = (preview.blocked || []).length
      error.value = blocked
        ? `没有可删的文件：${blocked} 条都被判据拦住了（证据不足 / 删完场景就空了），逐组看行内说明`
        : '没有可删的重复文件'
      await load()
      return
    }
    if (!forceOshash) {
      const ok = window.confirm(
        `一键删除所有组的重复文件？\n\n` +
        `${preview.groups_to_clean} 组、${items.length} 个文件，合计 ${formatBytes(preview.reclaim_bytes)}。\n\n` +
        '会删掉磁盘上的文件与 Stash 里的文件记录，不可撤销；已忽略的组不动。\n\n' +
        '已算过的校验码（ed2k 等）会转到保留的那份上。')
      if (!ok) return
    }
    const result = await api.scrapeDuplicatesDeleteAll(false, forceOshash)
    const removed = (result.deleted || []).length
    const failed = result.failed || []
    const soft = failed.filter((row) => row.code === 'oshash_unverified')
    const hard = failed.filter((row) => row.code !== 'oshash_unverified')
    if (removed) {
      notice.value = `已删除 ${removed} 个文件，释放 ${formatBytes(result.reclaim_bytes)}（${result.groups_cleaned} 组）`
      const moved = (result.checksums || []).length
      if (moved) notice.value += ` · ${moved} 条的校验码（ed2k 等）已转到保留项`
    }
    if (hard.length) {
      const head = hard.slice(0, 3)
        .map((row) => `${row.path || ''}（${row.error || '未知原因'}）`).join('；')
      error.value = `有 ${hard.length} 条没删成：${head}${hard.length > 3 ? ' …' : ''}`
    }
    if (soft.length && !forceOshash) {
      const list = soft.slice(0, 5).map((row) => `- ${row.path}`).join('\n')
      const ok = window.confirm(
        `有 ${soft.length} 个文件只有 oshash 证据（首尾 64KB + 大小），115 侧取不到 sha1/md5：\n\n` +
        `${list}${soft.length > 5 ? '\n…' : ''}\n\n仍然删除？`)
      if (ok) {
        bulkBusy.value = false
        return removeAll(true)
      }
      if (!removed && !hard.length) error.value = '未删除：这些文件只有 oshash 证据，已放弃'
    } else if (soft.length) {
      error.value = `有 ${soft.length} 条仍没删成（只有 oshash 证据）`
    }
    if (result.groups_pending) {
      notice.value += ` · 还有 ${result.groups_pending} 组没轮到，再点一次继续`
    }
    if ((result.truncated_groups || []).length) {
      notice.value += ` · ${result.truncated_groups.length} 组超过单批上限，再点一次继续`
    }
    await load()
  } catch (e) {
    error.value = e.message || '一键清理失败'
  } finally {
    bulkBusy.value = false
  }
}

async function loadStashUrl() {
  // Stash 基址沿用刮削页的取法（/scrape/status 的 stash.url），拿不到就只显示数字
  try {
    const status = await api.scrapeStatus()
    stashUrl.value = String((status && status.stash && status.stash.url) || '').replace(/\/$/, '')
  } catch { stashUrl.value = '' }
}

onMounted(() => { loadStashUrl(); load() })
</script>

<template>
  <section>
    <header class="page-head">
      <div>
        <h1>重复文件</h1>
        <p class="muted">
          按<strong>文件内容</strong>判重：大小相同 + oshash 一致（没有 oshash 时要求「大小+时长」
          再用 ed2k / sha1 / md5 交叉确认）。候选池是<strong>全库视频文件</strong>——同场景挂多份、
          跨场景各存一份、没挂场景的孤儿文件都算，跟 <code>stash_id</code>（场景关联了几条外部记录）
          无关。默认只给建议，点「删除」才会真删（删前服务端再复核一遍是否同一份内容）。
          「一键清理全部」对<strong>未忽略</strong>的组一次性清理，忽略组与「疑似」组不动。
        </p>
      </div>
      <div class="actions">
        <button v-if="mode === 'files'" class="btn danger"
                :disabled="bulkBusy || busy || scanning || !cleanGroupCount"
                :title="cleanGroupCount ? '把所有未忽略组里的重复文件一次删完（先汇总计划，再确认）' : '没有可清理的组'"
                @click="removeAll()">
          <AppIcon name="trash" :size="15" />
          {{ bulkBusy ? '清理中…' : `一键清理全部（${cleanGroupCount} 组）` }}
        </button>
        <button class="btn" :disabled="scanning || busy || bulkBusy" @click="rescan">
          <AppIcon name="activity" :size="15" />{{ scanning ? '扫描中…' : '重新扫描' }}
        </button>
        <button class="btn primary" :disabled="busy || scanning || bulkBusy" @click="load()">
          <AppIcon name="refresh" :size="15" />刷新
        </button>
      </div>
    </header>

    <p v-if="error" class="banner bad"><AppIcon name="alert-circle" :size="16" />{{ error }}</p>
    <p v-if="notice" class="banner ok"><AppIcon name="check-circle" :size="16" />{{ notice }}</p>
    <p v-if="stale" class="banner warn">
      <AppIcon name="clock" :size="16" />缓存已过期（上次扫描 {{ stats.scanned_at || '—' }}），数据可能不是最新：点「重新扫描」刷新。
    </p>
    <p class="banner warn">
      <AppIcon name="shield" :size="16" />删除不可撤销：会同时删掉磁盘文件与 Stash 里的文件记录。
      清理前自己核对路径，避免误删仍在做种的源文件。
    </p>

    <div class="chips dup-stats">
      <span class="chip"><small>组数</small><b>{{ stats.groups || 0 }}</b></span>
      <span class="chip"><small>可回收</small><b>{{ formatBytes(stats.reclaim_bytes) }}</b></span>
      <span class="chip"><small>冗余文件</small><b>{{ stats.redundant_files || 0 }}</b></span>
      <span class="chip"><small>参与场景</small><b>{{ stats.scenes || 0 }}</b></span>
      <span class="chip" title="同场景挂了多份文件的组（清理=删该场景多余的那份）">
        <small>同场景</small><b>{{ stats.scene_groups || 0 }}</b>
      </span>
      <span class="chip" title="同一份内容被不同场景各存了一份（先想清留哪条场景）">
        <small>跨场景</small><b>{{ stats.cross_groups || 0 }}</b>
      </span>
      <span v-if="stats.weak_groups" class="chip" title="只有大小+时长证据，缺 oshash / 强校验码：只提示，不参与一键清理">
        <small>疑似</small><b class="bad-text">{{ stats.weak_groups }}</b>
      </span>
      <span class="chip" title="扫描的候选池大小（全库视频文件，与 stash_id 数量无关）">
        <small>扫描文件</small><b>{{ stats.scanned_files || 0 }}</b>
      </span>
      <span v-if="(stats.exclude_paths || []).length" class="chip"
            :title="`不参与判重的目录（设置 → 刮削 → 重复检测排除路径）：${(stats.exclude_paths || []).join('、')}`">
        <small>排除路径</small>
        <b>{{ (stats.exclude_paths || []).length }} 处 · {{ stats.excluded_files || 0 }} 文件</b>
      </span>
      <span class="chip"><small>忽略</small><b>{{ stats.ignored_count || 0 }}</b></span>
      <span class="chip" :title="verifyHint"><small>115 复核</small><b>{{ verifyText }}</b></span>
      <span class="chip"><small>扫描时间</small><b>{{ stats.scanned_at || '—' }}</b></span>
      <span class="chip">
        <small>上限</small>
        <b :class="stats.truncated ? 'bad-text' : ''">{{ stats.truncated ? '已截断' : '未截断' }}</b>
      </span>
      <span v-if="stats.partial" class="chip"
            title="有分页拉取失败，本轮结果是部分数据；建议重新扫描">
        <small>分页失败</small><b class="bad-text">{{ stats.failed_pages || 1 }} 页</b>
      </span>
    </div>

    <div class="dup-toolbar">
      <div class="seg">
        <button :class="['clib-seg-btn', { on: mode === 'files' && !onlyIgnored }]"
                @click="switchMode('files'); switchIgnored(false)">字节级重复</button>
        <button :class="['clib-seg-btn', { on: mode === 'files' && onlyIgnored }]"
                @click="switchMode('files'); switchIgnored(true)">
          已忽略（{{ stats.ignored_count || 0 }}）
        </button>
        <button :class="['clib-seg-btn', { on: mode === 'similar' }]"
                title="Stash 自带 findDuplicateScenes：phash 相同=同一段影片，不是同一份文件"
                @click="switchMode('similar')">
          近似重复（phash）
        </button>
      </div>
      <span v-if="mode === 'files'" class="muted small">
        共 {{ data.total || 0 }} 组 · 第 {{ data.page || 1 }} / {{ data.pages || 1 }} 页
      </span>
      <span v-else class="muted small">
        共 {{ similar.total || 0 }} 组 · 第 {{ similar.page || 1 }} / {{ similar.pages || 1 }} 页
      </span>
    </div>

    <template v-if="mode === 'files'">
    <p v-if="busy && !groups.length" class="banner plain">
      <AppIcon name="clock" :size="16" />正在读取扫描结果…
    </p>

    <div v-if="!busy && !groups.length" class="card">
      <div class="card-body empty-state">
        <AppIcon name="copy" :size="26" />
        <h2>{{ emptyText }}</h2>
        <p>候选池是全库视频文件（大小 + oshash + 校验码判重）；刚入库还没跑过扫描时点「重新扫描」。</p>
      </div>
    </div>

    <article v-for="group in groups" :key="group.key" class="card dup-card">
      <div class="card-body">
        <div class="dup-head">
          <div class="dup-head-main">
            <code class="dup-signature">{{ group.signature }}</code>
            <span class="badge">{{ scopeLabel(group) }}</span>
            <span class="badge" :class="isWeak(group) ? 'warn' : 'ok'">{{ evidenceLabel(group) }}</span>
            <span v-if="group.ignored" class="badge warn">已忽略</span>
            <span class="dup-reclaim">可回收 {{ formatBytes(group.reclaim_bytes) }}</span>
          </div>
          <div class="dup-head-actions">
            <button v-if="cleanMembers(group).length && !isWeak(group)" class="btn clib-mini danger"
                    :disabled="deleting === group.key" @click="removeGroup(group)">
              <AppIcon name="trash" :size="14" />{{ deleting === group.key ? '删除中…' : `清理该组（${cleanMembers(group).length}）` }}
            </button>
            <button class="btn clib-mini" @click="copyList(group)">
              <AppIcon name="copy" :size="14" />{{ copiedKey === group.key ? '已复制' : '复制清理清单' }}
            </button>
            <button class="btn clib-mini" @click="toggleIgnore(group)">
              <AppIcon :name="group.ignored ? 'eye' : 'eye-off'" :size="14" />
              {{ group.ignored ? '取消忽略' : '忽略该组' }}
            </button>
          </div>
        </div>

        <p class="dup-advice muted">{{ group.advice }}</p>

        <div class="dup-table-wrap">
          <table class="dup-table">
            <thead>
              <tr>
                <th class="col-scene">场景</th>
                <th>标题 / 路径</th>
                <th class="col-size">大小</th>
                <th class="col-duration">时长</th>
                <th class="col-codes">校验码</th>
                <th class="col-score">判断依据</th>
                <th class="col-act">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="member in group.members" :key="`${group.key}-${member.scene_id}-${member.path}`"
                  :class="{ 'is-keep': isKeep(group, member) }">
                <td class="col-scene">
                  <!-- 场景 id 与「保留 / 可清理」徽标放进可换行的 flex：id 位数多时徽标掉到第二行，
                       不会像以前那样把红底徽标顶出单元格、压到下一列标题上。 -->
                  <div class="scene-cell">
                    <a v-if="sceneHref(member.scene_id)" :href="sceneHref(member.scene_id)" target="_blank" rel="noopener">#{{ member.scene_id }}</a>
                    <span v-else-if="member.scene_id">#{{ member.scene_id }}</span>
                    <span v-else class="muted" title="这个文件没有被任何场景引用（场景被删/没建成）">未挂场景</span>
                    <span v-if="isKeep(group, member)" class="badge ok keep-badge">保留</span>
                    <span v-else class="badge clean-badge" :class="isWeak(group) ? 'warn' : 'bad'">
                      {{ isWeak(group) ? '待确认' : '可清理' }}
                    </span>
                  </div>
                </td>
                <td class="col-main">
                  <div class="dup-title">{{ member.scene_title || '（无标题）' }}</div>
                  <code class="dup-path" :title="member.path">{{ member.path }}</code>
                </td>
                <td class="col-size">{{ formatBytes(member.size) }}</td>
                <td class="col-duration">{{ formatDuration(member.duration) }}</td>
                <td class="col-codes">
                  <div v-if="member.oshash" class="code-line"><small>oshash</small> {{ shortHash(member.oshash) }}</div>
                  <div v-if="member.ed2k" class="code-line"><small>ed2k</small> {{ shortHash(member.ed2k) }}</div>
                  <div v-if="member.sha1" class="code-line"><small>sha1</small> {{ shortHash(member.sha1) }}</div>
                  <span v-if="!member.oshash && !member.ed2k && !member.sha1" class="muted">—</span>
                </td>
                <td class="col-score">
                  <ul class="dup-reasons">
                    <li v-for="reason in member.reasons || []" :key="reason">{{ reason }}</li>
                  </ul>
                </td>
                <td class="col-act">
                  <button v-if="!isKeep(group, member) && !isWeak(group)" class="btn clib-mini danger"
                          :disabled="deleting === group.key" @click="removeMember(group, member)">
                    <AppIcon name="trash" :size="13" />删除
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </article>

    <PagerBar v-if="groups.length" :page="data.page || 1" :pages="data.pages || 1"
              :total="data.total || 0" :page-size="pageSize" :disabled="busy || scanning"
              @update:page="changePage" @update:pageSize="changePageSize" />
    </template>

    <template v-else>
      <p class="banner plain">
        <AppIcon name="info" :size="16" />
        这里是 Stash 自带的查重（<code>findDuplicateScenes</code>）：按 <b>phash</b> 汉明距离分组，
        相同就是<strong>同一段影片</strong>——不同分辨率、不同压制、不同语言版本都会命中，
        所以它<strong>不是</strong>同一份文件，本页不提供删除。要处理请到 Stash 里合并场景。
      </p>
      <div class="dup-toolbar">
        <div class="seg">
          <button v-for="option in [{ d: 0, label: '距离 0（几乎同源）' }, { d: 4, label: '距离 4（更宽松）' }]"
                  :key="option.d" :class="['clib-seg-btn', { on: distance === option.d }]"
                  @click="changeDistance(option.d)">{{ option.label }}</button>
        </div>
        <span class="muted small">{{ similarNote }}</span>
      </div>

      <p v-if="similarBusy && !(similar.groups || []).length" class="banner plain">
        <AppIcon name="clock" :size="16" />Stash 正在算 phash 分组（全库一次，可能几十秒）…
      </p>
      <div v-else-if="!(similar.groups || []).length" class="card">
        <div class="card-body empty-state">
          <AppIcon name="copy" :size="26" />
          <h2>没有近似重复</h2>
          <p>当前距离下没有 phash 相同的场景组；把距离调到 4 会更宽松（也更容易误报）。</p>
        </div>
      </div>

      <article v-for="group in similar.groups" :key="group.key" class="card dup-card">
        <div class="card-body">
          <div class="dup-head">
            <div class="dup-head-main">
              <code class="dup-signature">{{ group.key }}</code>
              <span class="badge">{{ group.scenes.length }} 条场景</span>
              <span class="dup-reclaim">phash 相同：可能是同片的不同分辨率/压制，删不删自己判断</span>
            </div>
            <div class="dup-head-actions">
              <a v-if="stashUrl" class="btn clib-mini"
                 :href="`${stashUrl}/scenes/${group.scenes[0].id}`" target="_blank" rel="noopener">
                <AppIcon name="external" :size="14" />去 Stash 合并
              </a>
            </div>
          </div>
          <div class="dup-table-wrap">
            <table class="dup-table">
              <thead>
                <tr>
                  <th class="col-scene">场景</th>
                  <th>标题 / 路径</th>
                  <th class="col-size">大小</th>
                  <th class="col-duration">时长</th>
                  <th class="col-codes">分辨率</th>
                  <th class="col-score">工作室 / 演员</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="scene in group.scenes" :key="`${group.key}-${scene.id}`">
                  <td class="col-scene">
                    <a v-if="sceneHref(scene.id)" :href="sceneHref(scene.id)" target="_blank"
                       rel="noopener">#{{ scene.id }}</a>
                    <span v-else>#{{ scene.id }}</span>
                  </td>
                  <td class="col-main">
                    <div class="dup-title">{{ scene.title || '（无标题）' }}</div>
                    <code class="dup-path" :title="scene.path">{{ scene.path }}</code>
                  </td>
                  <td class="col-size">{{ formatBytes(scene.size) }}</td>
                  <td class="col-duration">{{ formatDuration(scene.duration) }}</td>
                  <td class="col-codes">{{ scene.width && scene.height ? `${scene.width}×${scene.height}` : '—' }}</td>
                  <td class="col-score">{{ scene.studio || '—' }}<span class="muted"> · {{ scene.performers }} 演员</span></td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </article>

      <PagerBar v-if="(similar.groups || []).length" :page="similar.page || 1"
                :pages="similar.pages || 1" :total="similar.total || 0" :page-size="20"
                :disabled="similarBusy" @update:page="changeSimilarPage" />
    </template>
  </section>
</template>

<style scoped>
.dup-stats { margin-bottom: 12px; }
.seg {
  display: inline-flex; padding: 3px; border: 1px solid var(--border);
  border-radius: 8px; background: var(--surface-2);
}
.dup-toolbar {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  gap: 10px; margin-bottom: 12px;
}
.dup-card { margin-top: 14px; }
.dup-head {
  display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between;
  gap: 10px;
}
.dup-head-main { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; }
.dup-signature {
  padding: 2px 7px; border: 1px solid var(--border); border-radius: 6px;
  background: var(--surface-2); font-size: 12px;
}
.dup-reclaim { color: var(--fg-muted); font-size: 12px; }
.dup-head-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.dup-advice { margin: 8px 0 12px; font-size: 12px; }
.dup-table-wrap { overflow-x: auto; }
.dup-table { width: 100%; border-collapse: collapse; font-size: 12px; table-layout: fixed; }
/* 列宽写死成百分比：长标题/长路径在单元格里换行，1440 下不再出现卡片内横向滚动 */
.dup-table .col-scene { width: 92px; }
.dup-table .col-size { width: 76px; }
.dup-table .col-duration { width: 68px; }
.dup-table .col-act { width: 78px; }
.dup-table .col-codes { width: 17%; }
.dup-table .col-score { width: 21%; }
.dup-table th {
  padding: 7px 8px; border-bottom: 1px solid var(--border);
  color: var(--fg-muted); font-size: 11px; font-weight: 570; text-align: left; white-space: nowrap;
}
.dup-table td { padding: 9px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
.dup-table tr:last-child td { border-bottom: 0; }
.dup-table tr.is-keep { background: var(--ok-soft); }
.keep-badge { background: var(--ok-soft); border-color: var(--ok); color: var(--ok); font-weight: 600; }
.clean-badge { background: var(--bad-soft); border-color: var(--bad); color: var(--bad); font-weight: 600; }
.col-scene, .col-size, .col-duration { white-space: nowrap; }
/* 场景列：id 与徽标横排，放不下时徽标换行（列宽写死 92px，不能靠 nowrap 硬撑出去） */
.scene-cell { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; min-width: 0; }
/* 判断依据是最后一列、内容最长：**必须允许换行**。以前这里跟其它列一起 nowrap，
   理由行会越过单元格右边界一直画到卡片外（1100–1200 宽实测溢出 29px，绿底行里就是
   「字跑出绿区」）。 */
.col-score { white-space: normal; }
.col-act { white-space: nowrap; text-align: right; }
.col-main { width: auto; }
.dup-title { color: var(--fg); font-weight: 550; margin-bottom: 3px; }
.dup-path {
  display: -webkit-box; overflow: hidden; -webkit-box-orient: vertical; -webkit-line-clamp: 3;
  /* 只在必要时断词：break-all 会把 Wales / 日期从中间劈开，读路径很难受 */
  white-space: normal; overflow-wrap: anywhere;
  color: var(--fg-muted); font-size: 11px;
  user-select: all; /* 点一下整条选中，方便单独复制路径 */
  cursor: text;
}
.code-line { color: var(--fg-muted); font-size: 11px; white-space: nowrap; }
.code-line small { color: var(--fg-faint); }
.dup-reasons { margin: 4px 0 0; padding-left: 14px; color: var(--fg-muted); font-size: 11px; }
.dup-reasons li { margin: 2px 0; overflow-wrap: anywhere; }

@media (max-width: 900px) {
  .col-size, .col-duration { display: none; }
  .dup-table, .dup-table tbody, .dup-table tr, .dup-table td { display: block; width: 100%; }
  .dup-table thead { display: none; }
  .dup-card .card-body { padding: 14px; }
  .dup-table tr {
    margin-bottom: 10px; padding: 10px; border: 1px solid var(--border); border-radius: 9px;
    background: var(--surface-2);
  }
  .dup-table tr.is-keep { background: var(--ok-soft); }
.keep-badge { background: var(--ok-soft); border-color: var(--ok); color: var(--ok); font-weight: 600; }
.clean-badge { background: var(--bad-soft); border-color: var(--bad); color: var(--bad); font-weight: 600; }
  .dup-table td { padding: 3px 0; border: 0; }
  .col-main { min-width: 0; max-width: none; }
  .dup-path { white-space: normal; overflow-wrap: anywhere; }
  /* 竖排卡片里没有列宽约束：nowrap 的校验码/理由照样能顶出卡片，一律允许换行 */
  .code-line { white-space: normal; overflow-wrap: anywhere; }
  /* 单条删除放到卡片右上角：竖排时它是最后一格，滚到卡片底部才看得见 */
  .dup-table tr { position: relative; }
  .dup-table td.col-act {
    position: absolute; top: 8px; right: 10px; padding: 0; text-align: right;
  }
  /* 竖排卡片里 .col-scene 的固定 92px 列宽还在生效（.dup-table .col-scene 特异性压过
     .dup-table td{width:100%}），扣掉给删除按钮留的 84px 只剩 8px，场景 id 与徽标会顶出卡片 */
  .dup-table td.col-scene { width: 100%; padding-right: 84px; }
}
@media (max-width: 640px) {
  .dup-toolbar { justify-content: flex-start; }
  .dup-head-actions { width: 100%; }
  /* 三个按钮（清理该组 / 复制清单 / 忽略）在 390 下并排太挤：两行两列，能换行 */
  .dup-head-actions .btn { flex: 1 1 calc(50% - 4px); justify-content: center; }
  .code-line { white-space: normal; overflow-wrap: anywhere; }
}
</style>
