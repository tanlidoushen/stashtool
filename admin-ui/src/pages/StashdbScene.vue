<script setup>
// StashDB 场景详情页（docs/90 §19.3）：返回头 → 基本信息 / 剧照 → 简介 / 外链 / 指纹 + 右侧演员 / 标签。
// 只读：编辑、投票、合并等写操作一律回 StashDB 原站（底部给外链）。
// 页面只由地址栏驱动：route.params.id 决定场景。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, token } from '../api'
import AppIcon from '../components/AppIcon.vue'
import { useRoute, useRouter } from '../router'
import { browseSession } from '../stashdb/browseSession'
import { markSeen, persist as persistView, state as viewState } from '../stashdb/useStashdbView'
import '../stashdb/filters.css'
import { buildDeepLink, detailMediaTools, mapApiError } from '../stashdb/uiUtils'

const route = useRoute()
const router = useRouter()

const API_BASE = '/admin/api/stashdb'
const PERF_PATH = '/stashdb/performer/'
const STUDIO_PATH = '/stashdb/studio/'
const MAX_THUMBS = 12

const sceneId = computed(() => String((route.params && route.params.id) || '').trim())
const detail = ref(null)      // { siteUrl, scene }
const config = ref(null)      // /stashdb/config（在库比对、播放地址、搜索链接）
const loading = ref(false)
const loadError = ref(null)
const imageIndex = ref(0)
const detailsExpanded = ref(false)
const localHit = ref(null)    // { url, localId } 命中本地库
const localChecked = ref(false)
const lightboxOpen = ref(false)

const scene = computed(() => (detail.value && detail.value.scene) || null)

function text(value) {
  return value === null || value === undefined ? '' : String(value)
}

// ---------------------------------------------------------------- 地址与图片

const siteUrl = computed(() => {
  const raw = (detail.value && detail.value.siteUrl) || (config.value && config.value.base) || 'https://stashdb.org'
  return String(raw).replace(/\/+$/, '')
})

const imgBase = computed(() => {
  const raw = (config.value && config.value.imageBase) || API_BASE
  return String(raw).replace(/\/+$/, '')
})

const externalUrl = computed(() => (scene.value ? `${siteUrl.value}/scenes/${scene.value.id}` : siteUrl.value))

// 图片地址（api_key 鉴权）/ favicon：统一实现在 stashdb/uiUtils.js
const { withKey, imageSrc, faviconUrl } = detailMediaTools(() => imgBase.value, () => token())

// ---------------------------------------------------------------- 展示字段

const images = computed(() => {
  const list = scene.value && scene.value.images
  return Array.isArray(list) ? list.filter((item) => item && item.id) : []
})
const thumbImages = computed(() => images.value.slice(0, MAX_THUMBS))
const mainImage = computed(() => images.value[imageIndex.value] || images.value[0] || null)

// 当前列表上下文（docs/90 §35）：从一个已加载列表点进来时可用 ←/→ 或按钮翻上一部 / 下一部
const listNav = computed(() => {
  const ids = browseSession.navIds || []
  const index = ids.indexOf(sceneId.value)
  if (index < 0) return { index: -1, total: ids.length, prev: '', next: '' }
  return { index, total: ids.length, prev: ids[index - 1] || '', next: ids[index + 1] || '' }
})

function goSibling(id) {
  if (!id) return
  lightboxOpen.value = false
  router.push(`/stashdb/scene/${id}`)
}

function goPrevScene() { goSibling(listNav.value.prev) }
function goNextScene() { goSibling(listNav.value.next) }

// ---- 页内大图浮层（←/→ 翻图，Esc 关闭） ----

function openLightbox() {
  if (mainImage.value) lightboxOpen.value = true
}

function closeLightbox() {
  lightboxOpen.value = false
}

function lightboxStep(delta) {
  const total = images.value.length
  if (!total) return
  imageIndex.value = (imageIndex.value + delta + total) % total
}

function onSceneKeydown(event) {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return
  const target = event.target
  const tag = target && target.tagName ? String(target.tagName).toUpperCase() : ''
  const typing = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!(target && target.isContentEditable)
  if (event.key === 'Escape') {
    if (lightboxOpen.value) {
      event.preventDefault()
      closeLightbox()
    }
    return
  }
  if (typing) return
  if (lightboxOpen.value) {
    if (event.key === 'ArrowLeft') { event.preventDefault(); lightboxStep(-1) }
    else if (event.key === 'ArrowRight') { event.preventDefault(); lightboxStep(1) }
    return
  }
  if (event.key === 'ArrowLeft' && listNav.value.prev) {
    event.preventDefault()
    goPrevScene()
  } else if (event.key === 'ArrowRight' && listNav.value.next) {
    event.preventDefault()
    goNextScene()
  }
}

const performers = computed(() => (scene.value && Array.isArray(scene.value.performers) ? scene.value.performers : []))

// ---- 演员行：与列表卡片（stashdb/card.js renderPerformersHTML）同口径 ----
// 头像竖版海报比例 + 性别/收藏底色兜底 + 右下角国旗 + 左上角收藏星，
// 第二行 = 性别字形 + 拍摄时年龄 + 胸型图标；排序也是「女 → 其它 → 男，同组收藏优先、年龄升序」。
const BREAST_MARKS = { NATURAL: '🍈', FAKE: '💉', UNKNOWN: '❔' }
const BREAST_LABELS = { NATURAL: '天然', FAKE: '增强(假体)', UNKNOWN: '未知' }
const AVATAR_BG = {
  FEMALE: 'linear-gradient(135deg, #f093fb 0%, #f5576c 100%)',
  MALE: 'linear-gradient(135deg, #4facfe 0%, #00f2fe 100%)',
  OTHER: 'linear-gradient(135deg, #9c27b0 0%, #673ab7 100%)',
  FAVORITE_FEMALE: 'linear-gradient(135deg, #FFD700 0%, #FFA500 100%)',
  FAVORITE_MALE: 'linear-gradient(135deg, #FFD700 0%, #FF8C00 100%)',
  FAVORITE_OTHER: 'linear-gradient(135deg, #FFD700 0%, #DAA520 100%)',
}

function isFemale(p) {
  return !!p && (p.gender === 'FEMALE' || p.gender === 'TRANSGENDER_FEMALE')
}

function breastKind(p) {
  const kind = String((p && p.breastType) || '').toUpperCase()
  if (kind === 'NATURAL') return 'NATURAL'
  if (kind === 'FAKE') return 'FAKE'
  return kind ? 'UNKNOWN' : ''
}

function avatarBg(p) {
  if (p.favorite) {
    if (p.gender === 'FEMALE') return AVATAR_BG.FAVORITE_FEMALE
    if (p.gender === 'MALE') return AVATAR_BG.FAVORITE_MALE
    return AVATAR_BG.FAVORITE_OTHER
  }
  if (p.gender === 'FEMALE') return AVATAR_BG.FEMALE
  if (p.gender === 'MALE') return AVATAR_BG.MALE
  return AVATAR_BG.OTHER
}

function perfRank(p) {
  if (isFemale(p)) return 0
  return p.gender === 'MALE' ? 2 : 1
}

const perfRows = computed(() => {
  const rows = performers.value.filter((p) => p && p.id).map((p) => {
    const kind = breastKind(p)
    return {
      id: p.id,
      name: p.name || '',
      as: p.as || '',
      initial: (p.name || '?').slice(0, 1).toUpperCase(),
      avatarUrl: p.images && p.images.length ? imageSrc(p.images[0].id, 200) : '',
      flagUrl: p.country ? withKey(`${imgBase.value}/flag/${String(p.country).toLowerCase()}.svg`) : '',
      country: p.country || '',
      favorite: !!p.favorite,
      genderIcon: p.genderIcon || '⚧',
      age: Number(p.ageAtScene) || 0,
      breastMark: kind ? BREAST_MARKS[kind] : '',
      breastLabel: kind ? BREAST_LABELS[kind] : '',
      breastUnknown: kind === 'UNKNOWN',
      bg: avatarBg(p),
      rank: perfRank(p),
    }
  })
  return rows.sort((a, b) => {
    if (a.rank !== b.rank) return a.rank - b.rank
    if (a.favorite !== b.favorite) return a.favorite ? -1 : 1
    if (a.age !== b.age) {
      if (!a.age) return 1
      if (!b.age) return -1
      return a.age - b.age
    }
    return a.name.localeCompare(b.name)
  })
})
const tags = computed(() => (scene.value && Array.isArray(scene.value.tags) ? scene.value.tags : []))
const fingerprints = computed(() => (scene.value && Array.isArray(scene.value.fingerprints) ? scene.value.fingerprints : []))
const urls = computed(() => (scene.value && Array.isArray(scene.value.urls) ? scene.value.urls : []))

const studio = computed(() => (scene.value && scene.value.studio) || null)
const studioLogo = computed(() => {
  const list = (studio.value && studio.value.images) || []
  return list.length && list[0] && list[0].id ? imageSrc(list[0].id, 80) : ''
})

const dateText = computed(() => {
  const s = scene.value
  if (!s) return ''
  const rel = text(s.releaseDate)
  const prod = text(s.productionDate)
  if (rel && prod && rel !== prod) return `${rel} · 拍摄 ${prod}`
  return rel || prod
})

const metaParts = computed(() => {
  if (!scene.value) return []
  return [dateText.value, scene.value.durationText, scene.value.code].filter(Boolean)
})

const detailsText = computed(() => text(scene.value && scene.value.details).trim())
const detailsLong = computed(() => detailsText.value.length > 320)
const detailsShown = computed(() => (
  !detailsLong.value || detailsExpanded.value ? detailsText.value : `${detailsText.value.slice(0, 320)}…`
))

const fingerprintSummary = computed(() => {
  const n = fingerprints.value.length
  if (!n) return '无指纹'
  return `${n} 个指纹`
})

function femaleNames() {
  return performers.value
    .filter((p) => p && (p.gender === 'FEMALE' || p.gender === 'TRANSGENDER_FEMALE'))
    .map((p) => p.name)
    .filter(Boolean)
}

/** 磁力/全局搜索关键词：与卡片同口径（工作室 + 日期 + 女演员名）。 */
const searchKeyword = computed(() => {
  if (!scene.value) return ''
  const parts = []
  if (studio.value && studio.value.name) parts.push(studio.value.name)
  const raw = text(scene.value.releaseDate || scene.value.productionDate)
  const bits = raw.split('-')
  if (bits.length === 3) parts.push(`${bits[0].slice(-2)}.${bits[1]}.${bits[2]}`)
  parts.push(...femaleNames())
  return parts.join(' ')
})

const magnetHref = computed(() => {
  const base = (config.value && config.value.search && config.value.search.magnetUrl) || ''
  if (!base || !scene.value) return ''
  const keyword = text(scene.value.title) || searchKeyword.value
  if (!keyword) return ''
  return `${base}${encodeURIComponent(keyword)}`
})

const globalHref = computed(() => {
  const base = (config.value && config.value.search && config.value.search.globalSearchUrl) || ''
  if (!base || !searchKeyword.value) return ''
  return `${base}${encodeURIComponent(searchKeyword.value)}&indexerIds=8&type=search`
})

const playUrl = computed(() => {
  if (!localHit.value) return ''
  if (localHit.value.url) return localHit.value.url
  const base = (config.value && config.value.playerUrl) || ''
  if (!base || !localHit.value.localId) return ''
  return `${String(base).replace(/\/+$/, '')}/scenes/${localHit.value.localId}`
})

const localBadge = computed(() => {
  if (!localChecked.value) return ''
  return localHit.value ? '在库' : '不在库'
})

// ---------------------------------------------------------------- 请求

const mapError = mapApiError

async function loadConfig() {
  try {
    config.value = await api.stashdbConfig()
  } catch {
    config.value = null
  }
}

let detailSeq = 0

async function loadDetail(options = {}) {
  const id = sceneId.value
  const mine = ++detailSeq
  detail.value = null
  loadError.value = null
  imageIndex.value = 0
  detailsExpanded.value = false
  localHit.value = null
  localChecked.value = false
  if (!id) {
    loadError.value = { code: 'missing_id', detail: '' }
    loading.value = false
    return
  }
  loading.value = true
  try {
    const res = await api.stashdbScene(id, !!(options && options.refresh))
    if (mine !== detailSeq) return
    if (res && res.error) {
      loadError.value = { code: res.error, detail: text(res.detail) }
      return
    }
    if (!res || !res.scene) {
      loadError.value = { code: 'not_found', detail: '' }
      return
    }
    detail.value = res
    markSeen([id])
    resolveLocal()
  } catch (err) {
    if (mine !== detailSeq) return
    loadError.value = mapError(err)
  } finally {
    if (mine === detailSeq) loading.value = false
  }
}

/** 「在库」：只查当前这一个场景 ID；本地比对没开就跳过（不显示「不在库」）。 */
async function resolveLocal() {
  const enabled = !!(config.value && config.value.localMatch)
  if (!enabled || !sceneId.value) return
  try {
    const data = await api.stashdbResolveScenes([sceneId.value])
    if (data && data.enabled === false) return
    const hit = ((data && data.results) || []).find((row) => row && row.id === sceneId.value && row.found)
    localHit.value = hit ? { url: hit.url || '', localId: hit.localId || '' } : null
    localChecked.value = true
  } catch {
    /* 在库标记是增强信息，失败不影响浏览 */
  }
}

const errorInfo = computed(() => {
  const err = loadError.value
  if (!err) return null
  switch (err.code) {
    case 'missing_id':
      return { cls: 'bad', text: '地址里缺少场景 ID：请从「StashDB 浏览」的卡片进入。', action: 'back' }
    case 'not_configured':
      return { cls: 'warn', text: '还没有可用的 StashDB 连接：先在「StashDB 浏览」页的连接卡填站点与 API Key。', action: 'back' }
    case 'not_authorized':
      return { cls: 'warn', text: 'API Key 无效或已重置：在「StashDB 浏览」页的连接卡重新粘贴一把后再打开。', action: 'back' }
    case 'unauthorized':
      return { cls: 'bad', text: '管理 Token 无效（401）：在概览页填一次与 ACCESS_TOKEN 相同的值。', action: 'back' }
    case 'bad_request':
      return { cls: 'bad', text: `场景 ID 无效（应为 StashDB 的 UUID）：${err.detail || '请求被拒绝'}`, action: 'back' }
    case 'not_found':
      return { cls: 'warn', text: '上游找不到这个场景：可能已被删除或合并，或 ID 有误。', action: 'back' }
    default:
      return { cls: 'bad', text: `StashDB 上游失败：${err.detail || '网络或代理不可用，稍后点「重试」。'}`, action: 'retry' }
  }
})

// ---------------------------------------------------------------- 交互

function selectImage(index) {
  imageIndex.value = index
}

function goBack() {
  router.push('/stashdb')
}

function openPerformer(id) {
  if (!id) return
  router.push(`${PERF_PATH}${id}`)
}

function openStudio(id) {
  if (!id) return
  router.push(`${STUDIO_PATH}${id}`)
}

// ---------------------------------------------------------------- 标签选择
// 场景标签从「点一下就跳走」改成「多选 + 一次应用」：先在本卡里搜索/勾选，
// 再带组合方式跳到浏览页，避免为了试组合条件反复来回跳。

const TAG_MODIFIERS = [
  { value: 'ALL', label: '全部包含' },
  { value: 'OR', label: '任一' },
  { value: 'EXCLUDE', label: '排除' },
]
const tagQuery = ref('')
const tagSelected = ref([])
const tagModifier = ref('ALL')

// 语料与抓取里配置的标签组（STASHDB_QUICK_TAGS）→ 这些标签在场景标签栏里置顶并高亮
const corpusTagIds = ref(new Set())

async function loadCorpusTags() {
  try {
    const data = await api.stashdbQuickTags()
    const ids = new Set()
    for (const row of (data && Array.isArray(data.tags) ? data.tags : [])) {
      if (!row) continue
      if (Array.isArray(row.tagIds)) {
        row.tagIds.forEach((id) => { if (id) ids.add(String(id)) })
      } else if (row.tagId) {
        ids.add(String(row.tagId))
      }
    }
    corpusTagIds.value = ids
  } catch {
    /* 语料标记是增强信息，拿不到就保持上游原顺序 */
  }
}

function inCorpus(id) {
  return !!id && corpusTagIds.value.has(String(id))
}

// 置顶：语料标签在前（各自保持原有顺序），其余跟在后面
const sortedTags = computed(() => {
  if (!corpusTagIds.value.size) return tags.value
  const pinned = []
  const rest = []
  for (const tag of tags.value) {
    if (tag && inCorpus(tag.id)) pinned.push(tag)
    else rest.push(tag)
  }
  return pinned.concat(rest)
})

const filteredTags = computed(() => {
  const q = tagQuery.value.trim().toLowerCase()
  if (!q) return sortedTags.value
  return sortedTags.value.filter((tag) => {
    const zh = text(tag.zh).toLowerCase()
    const en = text(tag.name).toLowerCase()
    return zh.includes(q) || en.includes(q)
  })
})

function isTagSelected(id) {
  return tagSelected.value.some((tag) => tag.id === id)
}

function toggleSceneTag(tag) {
  if (!tag || !tag.id) return
  if (isTagSelected(tag.id)) {
    tagSelected.value = tagSelected.value.filter((item) => item.id !== tag.id)
    return
  }
  tagSelected.value = [...tagSelected.value, { id: tag.id, name: tag.zh || tag.name || '' }]
}

function clearTagSelection() {
  tagSelected.value = []
}

function applyTagFilter() {
  const picked = tagSelected.value.filter((tag) => tag && tag.id)
  if (!picked.length) return
  viewState.scope.tags = picked.map((tag) => ({ ...tag }))
  viewState.tagModifier = tagModifier.value
  // 名字写进本地偏好：浏览页 onMounted 先 loadPersisted()，不落盘会只剩 UUID 前缀
  persistView()
  router.push(buildDeepLink('/stashdb', {
    tags: picked.map((tag) => tag.id).join(','),
    tagmod: tagModifier.value !== 'ALL' ? tagModifier.value : '',
  }))
}

function onFaviconError(event) {
  const node = event && event.target
  if (node && node.style) node.style.visibility = 'hidden'
}

watch(sceneId, () => {
  tagQuery.value = ''
  tagSelected.value = []
  tagModifier.value = 'ALL'
  loadDetail()
})

onMounted(async () => {
  window.addEventListener('keydown', onSceneKeydown)
  loadCorpusTags()
  await loadConfig()
  await loadDetail()
})

onBeforeUnmount(() => {
  detailSeq += 1
  window.removeEventListener('keydown', onSceneKeydown)
})
</script>

<template>
  <section class="sdb-scn">
    <div class="sdb-scn-top">
      <button type="button" class="sdb-scn-back" @click="goBack">← StashDB 浏览</button>
      <template v-if="scene && listNav.total > 1 && listNav.index >= 0">
        <button type="button" class="btn quiet sdb-scn-act" :disabled="!listNav.prev" title="上一部（←）" @click="goPrevScene">‹ 上一部</button>
        <button type="button" class="btn quiet sdb-scn-act" :disabled="!listNav.next" title="下一部（→）" @click="goNextScene">下一部 ›</button>
        <span class="sdb-scn-navpos muted num" title="来自刚才的 StashDB 浏览列表">第 {{ listNav.index + 1 }} / {{ listNav.total }} 部</span>
      </template>
      <template v-if="scene">
        <a v-if="playUrl" class="btn sdb-scn-play" :href="playUrl" target="_blank" rel="noopener noreferrer" title="本地 Stash 已有此场景，点击播放">▶ 本地播放</a>
        <a v-else-if="localBadge" class="sdb-scn-badge" :class="{ on: localHit }">{{ localBadge }}</a>
        <a v-else-if="magnetHref" class="btn quiet sdb-scn-act" :href="magnetHref" target="_blank" rel="noopener noreferrer" title="用场景标题做磁力搜索"><AppIcon name="search" :size="14" />磁力搜索</a>
        <a v-if="globalHref" class="btn quiet sdb-scn-act" :href="globalHref" target="_blank" rel="noopener noreferrer" title="用工作室 + 发行日期 + 女演员名做全局搜索"><AppIcon name="globe" :size="14" />全局搜索</a>
        <a class="btn quiet sdb-scn-act" :href="externalUrl" target="_blank" rel="noopener noreferrer" title="在 StashDB 原站打开（编辑 / 指纹投票）">在 StashDB 打开 ↗</a>
        <button type="button" class="btn quiet sdb-scn-act" :disabled="loading" @click="loadDetail({ refresh: true })">刷新</button>
      </template>
    </div>

    <div v-if="errorInfo" class="banner" :class="errorInfo.cls">
      <span>{{ errorInfo.text }}</span>
      <button v-if="errorInfo.action === 'retry'" type="button" class="btn quiet" @click="loadDetail()">重试</button>
      <button v-else type="button" class="btn quiet" @click="goBack">返回浏览</button>
    </div>

    <div v-else-if="loading && !scene" class="sdb-scn-loading">正在抓取场景详情…</div>

    <template v-else-if="scene">
      <header class="sdb-scn-head">
        <h1 class="sdb-scn-title">
          {{ scene.title || '无标题' }}
          <span v-if="scene.deleted" class="sdb-scn-del">已删除</span>
        </h1>
        <div class="sdb-scn-meta">
          <button v-if="studio" type="button" class="sdb-scn-studio" @click="openStudio(studio.id)" :title="`打开工作室 ${studio.name}`">
            <img v-if="studioLogo" :src="studioLogo" alt="" loading="lazy">
            <span>{{ studio.name }}</span>
          </button>
          <span v-for="part in metaParts" :key="part" class="sdb-scn-pill">{{ part }}</span>
          <span v-if="scene.director" class="sdb-scn-pill">导演 {{ scene.director }}</span>
          <span class="sdb-scn-pill">{{ performers.length }} 位演员 · {{ tags.length }} 个标签 · {{ images.length }} 张图</span>
        </div>
      </header>

      <div class="sdb-scn-body">
        <div class="sdb-scn-main">
          <figure class="sdb-scn-photo">
            <button
              v-if="mainImage"
              type="button"
              class="sdb-scn-photo-main"
              :aria-label="`查看大图（第 ${imageIndex + 1} 张；点击打开浮层，←/→ 翻图）`"
              @click="openLightbox"
            >
              <img :src="imageSrc(mainImage.id, 900)" :alt="scene.title || '场景剧照'" loading="lazy">
            </button>
            <div v-else class="sdb-scn-photo-main sdb-scn-photo-empty" aria-hidden="true">无剧照</div>

            <div v-if="thumbImages.length > 1" class="sdb-scn-thumbs">
              <button
                v-for="(img, index) in thumbImages"
                :key="img.id"
                type="button"
                class="sdb-scn-thumb"
                :class="{ active: index === imageIndex }"
                :aria-label="`查看第 ${index + 1} 张`"
                :aria-pressed="index === imageIndex"
                @click="selectImage(index)"
              >
                <img :src="imageSrc(img.id, 200)" alt="" loading="lazy">
              </button>
            </div>
          </figure>

          <section class="sdb-scn-card">
            <h2 class="sdb-scn-h2">简介</h2>
            <p v-if="detailsText" class="sdb-scn-details">{{ detailsShown }}</p>
            <p v-else class="sdb-scn-muted">上游没有填简介。</p>
            <button
              v-if="detailsLong"
              type="button"
              class="btn quiet sdb-scn-more"
              @click="detailsExpanded = !detailsExpanded"
            >{{ detailsExpanded ? '收起' : '展开全文' }}</button>
          </section>

          <section v-if="urls.length" class="sdb-scn-card">
            <h2 class="sdb-scn-h2">外链 ({{ urls.length }})</h2>
            <ul class="sdb-scn-links">
              <li v-for="item in urls" :key="item.url">
                <img v-if="item.domain" :src="faviconUrl(item.domain)" alt="" width="14" height="14" loading="lazy" @error="onFaviconError">
                <span class="sdb-scn-link-site">{{ item.site || item.domain }}</span>
                <a :href="item.url" target="_blank" rel="noopener noreferrer">{{ item.url }}</a>
              </li>
            </ul>
          </section>

          <section v-if="fingerprints.length" class="sdb-scn-card">
            <h2 class="sdb-scn-h2">指纹 ({{ fingerprintSummary }})</h2>
            <ul class="sdb-scn-fps">
              <li v-for="fp in fingerprints" :key="fp.hash">
                <code>{{ fp.hash }}</code>
                <span>{{ fp.algorithm }}</span>
                <span v-if="fp.durationText">{{ fp.durationText }}</span>
                <span class="sdb-scn-muted">{{ fp.submissions }} 次提交</span>
              </li>
            </ul>
          </section>
        </div>

        <aside class="sdb-scn-side">
          <section v-if="performers.length" class="sdb-scn-card">
            <h2 class="sdb-scn-h2">演员 ({{ performers.length }})</h2>
            <ul class="sdb-scn-perfs">
              <li v-for="row in perfRows" :key="row.id">
                <button type="button" class="sdb-scn-perf" :title="`打开演员页：${row.name}`" @click="openPerformer(row.id)">
                  <span class="sdb-scn-perf-avatar" :style="{ background: row.bg }">
                    <img v-if="row.avatarUrl" class="avatar" :src="row.avatarUrl" alt="" loading="lazy">
                    <span v-else>{{ row.initial }}</span>
                    <span v-if="row.favorite" class="fav" title="收藏">⭐</span>
                    <img v-if="row.flagUrl" class="flag" :src="row.flagUrl" :alt="row.country" loading="lazy">
                  </span>
                  <span class="sdb-scn-perf-body">
                    <span class="sdb-scn-perf-name">{{ row.name }}</span>
                    <span v-if="row.as" class="sdb-scn-perf-as">饰 {{ row.as }}</span>
                    <span class="sdb-scn-perf-marks">
                      <span>{{ row.genderIcon }}</span>
                      <span v-if="row.age">{{ row.age }}岁</span>
                      <span
                        v-if="row.breastMark"
                        class="breast"
                        :class="{ unknown: row.breastUnknown }"
                        :title="`胸型：${row.breastLabel}`"
                      >{{ row.breastMark }}</span>
                    </span>
                  </span>
                </button>
              </li>
            </ul>
          </section>

          <section v-if="tags.length" class="sdb-scn-card sdb-scn-tagcard">
            <div class="sdb-fbar">
              <h2 class="sdb-scn-h2">标签 ({{ tags.length }})</h2>
              <input
                v-model="tagQuery"
                type="search"
                class="sdb-scn-tagsearch"
                placeholder="在本场景的标签里找…"
                aria-label="搜索本场景的标签"
                autocomplete="off"
                spellcheck="false"
              >
            </div>
            <div class="sdb-fchips sdb-scn-tags">
              <button
                v-for="tag in filteredTags"
                :key="tag.id"
                type="button"
                class="sdb-chip is-plain"
                :class="{ 'is-on': isTagSelected(tag.id), 'is-corpus': inCorpus(tag.id) }"
                :aria-pressed="isTagSelected(tag.id)"
                :title="`${isTagSelected(tag.id) ? '取消选择' : '加入筛选'}：${tag.name}${inCorpus(tag.id) ? '（语料标签）' : ''}`"
                @click="toggleSceneTag(tag)"
              >
                <span class="sdb-chip-name">{{ tag.zh || tag.name }}</span>
                <small v-if="tag.zh && tag.name && tag.zh !== tag.name" class="sdb-chip-n">{{ tag.name }}</small>
              </button>
            </div>
            <p v-if="!filteredTags.length" class="sdb-scn-muted sdb-scn-tagnone">
              没有匹配的标签，换个词试试。
            </p>

            <div v-if="tagSelected.length" class="sdb-fbar sdb-scn-tagfoot">
              <span class="sdb-flabel">已选 {{ tagSelected.length }}</span>
              <div class="tabs" role="group" aria-label="标签组合方式">
                <button
                  v-for="mod in TAG_MODIFIERS"
                  :key="mod.value"
                  type="button"
                  class="tab"
                  :class="{ active: tagModifier === mod.value }"
                  :aria-pressed="tagModifier === mod.value"
                  @click="tagModifier = mod.value"
                >{{ mod.label }}</button>
              </div>
              <div class="sdb-fend">
                <button type="button" class="btn quiet" @click="clearTagSelection">清空</button>
                <button type="button" class="btn primary" @click="applyTagFilter">在浏览页筛选</button>
              </div>
            </div>
          </section>

          <section v-if="!performers.length && !tags.length" class="sdb-scn-card">
            <p class="sdb-scn-muted">上游没有登记演员和标签。</p>
          </section>
        </aside>
      </div>
    </template>

    <!-- 页内大图浮层：点大图 / 缩略图后的主图打开，←/→ 翻图，Esc / 点遮罩关闭（docs/90 §35） -->
    <div
      v-if="lightboxOpen && mainImage"
      class="sdb-scn-lb"
      role="dialog"
      aria-modal="true"
      aria-label="场景剧照大图"
      @click.self="closeLightbox"
    >
      <div class="sdb-scn-lb-inner">
        <button type="button" class="sdb-scn-lb-close" aria-label="关闭大图（Esc）" @click="closeLightbox">✕</button>
        <button
          v-if="images.length > 1"
          type="button"
          class="sdb-scn-lb-step prev"
          aria-label="上一张（←）"
          @click="lightboxStep(-1)"
        >‹</button>
        <button
          v-if="images.length > 1"
          type="button"
          class="sdb-scn-lb-step next"
          aria-label="下一张（→）"
          @click="lightboxStep(1)"
        >›</button>
        <img class="sdb-scn-lb-img" :src="imageSrc(mainImage.id, 1800)" :alt="scene && scene.title ? scene.title : '场景剧照'">
        <div class="sdb-scn-lb-bar">
          <span class="sdb-scn-lb-count num">{{ imageIndex + 1 }} / {{ images.length }}</span>
          <a class="btn quiet" :href="imageSrc(mainImage.id, 2000)" target="_blank" rel="noopener noreferrer">原图 ↗</a>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.sdb-scn { display: flex; flex-direction: column; gap: 14px; min-width: 0; }
.sdb-scn-top { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.sdb-scn-back {
  padding: 0; border: 0; color: var(--fg-muted); background: transparent;
  font-size: 12px;
}
.sdb-scn-back:hover { color: var(--fg); }
.sdb-scn-play { margin-left: 4px; }
.sdb-scn-badge {
  margin-left: 4px; padding: 3px 9px; border: 1px solid var(--border); border-radius: 8px;
  color: var(--fg-muted); font-size: 11px;
}
.sdb-scn-badge.on { border-color: var(--primary); color: var(--primary); background: var(--primary-soft); }
.sdb-scn-act { min-height: 28px; padding: 0 10px; font-size: 12px; }
.sdb-scn-loading { padding: 32px; color: var(--fg-muted); font-size: 13px; text-align: center; }

.sdb-scn-head { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.sdb-scn-title {
  margin: 0; color: var(--fg); font-size: 22px; line-height: 1.3; word-break: break-word;
}
.sdb-scn-del {
  margin-left: 8px; padding: 1px 7px; border-radius: 6px;
  color: var(--bad); background: var(--bad-soft); font-size: 11px; vertical-align: middle;
}
.sdb-scn-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.sdb-scn-studio {
  display: inline-flex; align-items: center; gap: 6px; max-width: 260px;
  padding: 3px 9px; border: 1px solid var(--border); border-radius: 8px;
  color: var(--fg); background: var(--surface); font-size: 12px;
}
.sdb-scn-studio img { width: 18px; height: 18px; border-radius: 4px; object-fit: cover; flex: none; }
.sdb-scn-studio span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sdb-scn-studio:hover { border-color: var(--primary); }
.sdb-scn-pill {
  padding: 3px 9px; border: 1px solid var(--border); border-radius: 8px;
  color: var(--fg-muted); background: var(--surface); font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.sdb-scn-body { display: grid; grid-template-columns: minmax(0, 1fr) 320px; gap: 14px; align-items: start; }
.sdb-scn-main, .sdb-scn-side { display: flex; flex-direction: column; gap: 14px; min-width: 0; }

.sdb-scn-photo { display: flex; flex-direction: column; gap: 8px; margin: 0; }
.sdb-scn-photo-main {
  display: block; width: 100%; padding: 0; overflow: hidden;
  border: 1px solid var(--border); border-radius: 12px;
  background: var(--surface-2); aspect-ratio: 16 / 9;
}
button.sdb-scn-photo-main { cursor: zoom-in; }
.sdb-scn-photo-main img { width: 100%; height: 100%; object-fit: cover; }
.sdb-scn-navpos { font-size: 11px; white-space: nowrap; }
.sdb-scn-photo-empty {
  display: flex; align-items: center; justify-content: center;
  color: var(--fg-faint); font-size: 12px;
}
.sdb-scn-thumbs { display: flex; flex-wrap: wrap; gap: 6px; }
.sdb-scn-thumb {
  width: 76px; height: 48px; padding: 0; overflow: hidden;
  border: 1px solid var(--border); border-radius: 7px; background: var(--surface-2);
}
.sdb-scn-thumb img { width: 100%; height: 100%; object-fit: cover; }
.sdb-scn-thumb.active { border-color: var(--primary); box-shadow: 0 0 0 1px var(--primary); }

.sdb-scn-card {
  display: flex; flex-direction: column; gap: 8px;
  padding: 12px 14px; border: 1px solid var(--border); border-radius: 12px;
  background: var(--surface); min-width: 0;
}
.sdb-scn-h2 { margin: 0; color: var(--fg-muted); font-size: 11px; font-weight: 600; letter-spacing: .04em; }
.sdb-scn-details { margin: 0; color: var(--fg); font-size: 13px; line-height: 1.7; white-space: pre-wrap; word-break: break-word; }
.sdb-scn-more { align-self: flex-start; min-height: 26px; padding: 0 8px; font-size: 11px; }
.sdb-scn-muted { margin: 0; color: var(--fg-faint); font-size: 12px; }

.sdb-scn-links, .sdb-scn-fps, .sdb-scn-perfs { display: flex; flex-direction: column; gap: 6px; margin: 0; padding: 0; list-style: none; }
.sdb-scn-links li { display: flex; align-items: center; gap: 6px; min-width: 0; font-size: 12px; }
.sdb-scn-links img { flex: none; }
.sdb-scn-link-site { flex: none; max-width: 120px; overflow: hidden; color: var(--fg-muted); text-overflow: ellipsis; white-space: nowrap; }
.sdb-scn-links a { overflow: hidden; color: var(--primary); text-overflow: ellipsis; white-space: nowrap; text-decoration: none; }
.sdb-scn-links a:hover { text-decoration: underline; }

.sdb-scn-fps li { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 11px; color: var(--fg-muted); }
.sdb-scn-fps code { color: var(--fg); font-size: 11px; }

.sdb-scn-perf {
  display: flex; align-items: center; gap: 9px; width: 100%; min-width: 0;
  padding: 6px; border: 1px solid transparent; border-radius: 10px;
  background: transparent; text-align: left;
}
.sdb-scn-perf:hover { border-color: var(--border); background: var(--surface-2); }
/* 头像：竖版海报比例 + 性别/收藏底色兜底（与列表卡片 .sdb-perf-avatar 同款） */
.sdb-scn-perf-avatar {
  position: relative; flex: none; width: 40px; height: 52px; border-radius: 8px; overflow: hidden;
  display: flex; align-items: center; justify-content: center;
  color: #fff; font-size: 15px; font-weight: 600;
  transition: transform .12s, box-shadow .12s;
}
.sdb-scn-perf:hover .sdb-scn-perf-avatar { transform: translateY(-1px); box-shadow: 0 3px 8px rgba(0, 0, 0, .26); }
.sdb-scn-perf-avatar img.avatar { display: block; width: 100%; height: 100%; object-fit: cover; object-position: top; }
.sdb-scn-perf-avatar .flag {
  position: absolute; right: 1px; bottom: 1px; width: 14px; height: 10px;
  border-radius: 2px; object-fit: cover; box-shadow: 0 0 0 1px rgba(0, 0, 0, .25);
}
.sdb-scn-perf-avatar .fav { position: absolute; left: 1px; top: 1px; font-size: 9px; line-height: 1; }
.sdb-scn-perf-body { display: flex; flex-direction: column; gap: 1px; min-width: 0; flex: 1; }
.sdb-scn-perf-name { overflow: hidden; color: var(--fg); font-size: 12.5px; line-height: 1.25; text-overflow: ellipsis; white-space: nowrap; }
.sdb-scn-perf-as { overflow: hidden; color: var(--fg-faint); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
.sdb-scn-perf-marks {
  display: flex; align-items: center; gap: 4px;
  color: var(--fg-muted); font-size: 11px; line-height: 1.2; font-variant-numeric: tabular-nums;
}
.sdb-scn-perf-marks .breast.unknown { opacity: .45; }

/* 标签卡：标题 + 搜索 / 标签云 / 已选条 三行都走 filters.css 的骨架
   （与演员详情、浏览页同一种 chip / 工具条 / 页签），卡片本身不再加内边距，
   否则行内的 14px 会和卡片 12px 叠成两层留白。 */
.sdb-scn-tagcard { padding: 0; gap: 0; overflow: hidden; }
.sdb-scn-tagcard .sdb-fbar .sdb-scn-h2 { flex: none; }
.sdb-scn-tagsearch {
  flex: 1 1 120px; min-width: 0; max-width: 210px; min-height: 32px; padding: 2px 9px;
  border: 1px solid var(--border); border-radius: 8px;
  background: var(--input-bg); font-size: 12px;
}
.sdb-scn-tags {
  align-content: flex-start;
  max-height: 224px; overflow-y: auto;
  scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent;
}
/* 语料与抓取里配置的标签：置顶 + 高亮（选中态 is-on 优先，仍是实心主色） */
.sdb-scn-tags .sdb-chip.sdb-chip.is-corpus:not(.is-on) {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary-soft-fg);
}
.sdb-scn-tags .sdb-chip.sdb-chip.is-corpus:not(.is-on):hover {
  border-color: var(--primary);
}
.sdb-scn-tags .sdb-chip.is-corpus .sdb-chip-name { font-weight: 600; }
.sdb-scn-tags .sdb-chip.is-corpus:not(.is-on) .sdb-chip-n { color: var(--primary-soft-fg); opacity: .7; }
.sdb-scn-tagfoot { border-top: 1px solid var(--border); row-gap: 8px; }
.sdb-scn-tagfoot .tabs { width: auto; }
/* 侧栏只有 320px：模式页签和按钮必然换行，换行后让「清空 / 在浏览页筛选」分站两端，
   而不是一起缩到右边留下半行空白 */
.sdb-scn-tagfoot .sdb-fend { flex: 1 1 100%; margin-left: 0; justify-content: space-between; }
/* 「已选 N」在手机上也要看得见：filters.css 的通用窄屏规则会把工具条行首标签隐掉
   （那是给「排序」用的），这里按更具体的选择器放回来。 */
.sdb-scn-tagcard .sdb-scn-tagfoot > .sdb-flabel { display: inline; }
.sdb-scn-tagnone { padding: 0 14px 12px; }

@media (max-width: 1023px) {
  .sdb-scn-body { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 640px) {
  .sdb-scn-title { font-size: 18px; }
  .sdb-scn-act { flex: 1 1 auto; }
  .sdb-scn-thumb { width: 64px; height: 42px; }
  /* 标签卡：搜索独占一行（16px 防 iOS 聚焦缩放），标签云与已选条的内边距/触控尺寸
     统一交给 filters.css */
  .sdb-scn-tagsearch { flex: 1 1 100%; max-width: none; min-height: 44px; font-size: 16px; }
  .sdb-scn-tagfoot .tabs { width: 100%; }
}

/* ---- 页内大图浮层（docs/90 §35） ---- */
.sdb-scn-lb {
  position: fixed; inset: 0; z-index: 60;
  display: flex; align-items: center; justify-content: center;
  padding: 24px; background: rgba(6, 8, 12, .8);
}
.sdb-scn-lb-inner {
  position: relative; display: flex; flex-direction: column; gap: 10px;
  max-width: min(1200px, 96vw); max-height: 94vh;
}
.sdb-scn-lb-img {
  display: block; max-width: 100%; max-height: calc(94vh - 62px);
  margin: 0 auto; border-radius: 12px; background: #0b0d12;
  object-fit: contain; box-shadow: 0 12px 40px rgba(0, 0, 0, .5);
}
.sdb-scn-lb-close {
  position: absolute; top: -8px; right: -8px; z-index: 2;
  width: 34px; height: 34px; border: 1px solid var(--border-strong);
  border-radius: 8px; background: var(--surface); color: var(--fg);
}
.sdb-scn-lb-step {
  position: absolute; top: 50%; z-index: 2;
  width: 38px; height: 54px; margin-top: -27px;
  display: flex; align-items: center; justify-content: center;
  border: 1px solid var(--border-strong); border-radius: 10px;
  background: rgba(20, 22, 28, .72); color: #f5f7fa; font-size: 22px; line-height: 1;
}
.sdb-scn-lb-step.prev { left: -48px; }
.sdb-scn-lb-step.next { right: -48px; }
.sdb-scn-lb-step:hover { border-color: var(--primary); color: var(--primary); }
.sdb-scn-lb-bar {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 8px 10px; border: 1px solid var(--border); border-radius: 10px;
  background: var(--surface);
}
.sdb-scn-lb-count { color: var(--fg-muted); font-size: 12px; }

@media (max-width: 640px) {
  .sdb-scn-lb { padding: 10px; }
  .sdb-scn-lb-step.prev { left: 4px; }
  .sdb-scn-lb-step.next { right: 4px; }
  .sdb-scn-lb-step { width: 34px; height: 46px; margin-top: -23px; }
}
</style>