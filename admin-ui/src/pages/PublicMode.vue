<script setup>
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import AppIcon from '../components/AppIcon.vue'

defineProps({ embedded: { type: Boolean, default: false } })
const settings = ref(null)
const libraries = ref([])
const error = ref('')
const notice = ref('')
const noticeType = ref('ok')
const busy = ref(false)
const enabled = computed(() => !!settings.value?.PUBLIC_MODE)
const hidden = computed(() => new Set(settings.value?.PUBLIC_HIDE_LIBRARIES || []))
const limit = computed(() => Number(settings.value?.PUBLIC_SCENE_LIMIT || 0))
const imageMask = computed(() => settings.value?.PUBLIC_IMAGE_MASK !== false)
const hideNoImage = computed(() => settings.value?.PUBLIC_HIDE_NO_IMAGE !== false)
const testVideo = computed(() => settings.value?.PUBLIC_TEST_VIDEO !== false)
const testVideoUrl = computed(() => settings.value?.PUBLIC_TEST_VIDEO_URL || '')
// 卡片预览源（一键开关）：存后端 CARD_PREVIEW_MODE，注入脚本每 4s 读 PublicMode/Configuration
const PREVIEW_LABELS = { mp4: '预览片 mp4', webp: '动画 WebP', auto: '自动' }
const previewMode = computed(() => settings.value?.CARD_PREVIEW_MODE || 'mp4')
const previewPublicWebp = computed(() => settings.value?.CARD_PREVIEW_PUBLIC_WEBP !== false)
const previewSound = computed(() => settings.value?.CARD_PREVIEW_SOUND !== false)
const effectivePreview = computed(() => {
  if (enabled.value && previewPublicWebp.value) return '动画 WebP（公共模式锁定）'
  return PREVIEW_LABELS[previewMode.value] || previewMode.value
})
// 锁定时下拉被公共模式覆盖：禁用它，免得「显示 mp4、实际用 WebP」让人以为还能选
const previewLocked = computed(() => enabled.value && previewPublicWebp.value)
const DEFAULT_TEST_VIDEO_URL = 'https://media.w3.org/2010/05/sintel/trailer.mp4'

// 屏蔽标签（与 sjp 公共模式的 ban_tags 同口径）
const banTags = computed(() => settings.value?.PUBLIC_BAN_TAGS || [])
const ban = ref(null)          // /admin/api/public-ban：{scene_count, missing, tags}
const tagQuery = ref('')
const tagHits = ref([])
const tagBusy = ref(false)
let tagTimer = 0
const bannedCount = computed(() => Number(ban.value?.scene_count || 0))
const missingTags = computed(() => ban.value?.missing || [])

async function load() {
  error.value = ''
  try {
    const [config, libs] = await Promise.all([api.settings(), api.libraries(true)])
    settings.value = config
    libraries.value = libs.items || []
  } catch (e) { error.value = e.message }
  loadBan()
}
async function loadBan(refresh = false) {
  try { ban.value = await api.publicBan(refresh) } catch { ban.value = null }
}
async function save(patch) {
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const result = await api.save(patch)
    settings.value = { ...settings.value, ...patch }
    noticeType.value = result.restart_required?.length ? 'warn' : 'ok'
    notice.value = result.restart_required?.length ? `已保存；需重启：${result.restart_required.join('、')}` : '已保存，立即生效'
    loadBan()
  } catch (e) { error.value = e.message } finally { busy.value = false }
}
function toggleMode() { save({ PUBLIC_MODE: !enabled.value }) }
function toggleHidden(id) {
  const next = new Set(hidden.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  save({ PUBLIC_HIDE_LIBRARIES: [...next] })
}
function saveLimit(event) { save({ PUBLIC_SCENE_LIMIT: Number(event.target.value || 0) }) }
function toggleImageMask() { save({ PUBLIC_IMAGE_MASK: !imageMask.value }) }
function toggleHideNoImage() { save({ PUBLIC_HIDE_NO_IMAGE: !hideNoImage.value }) }
function toggleTestVideo() { save({ PUBLIC_TEST_VIDEO: !testVideo.value }) }
function savePreviewMode(event) { save({ CARD_PREVIEW_MODE: String(event.target.value || 'mp4') }) }
function togglePreviewPublicWebp() { save({ CARD_PREVIEW_PUBLIC_WEBP: !previewPublicWebp.value }) }
function togglePreviewSound() { save({ CARD_PREVIEW_SOUND: !previewSound.value }) }
function saveTestVideoUrl(event) {
  const url = String(event.target.value || '').trim() || DEFAULT_TEST_VIDEO_URL
  save({ PUBLIC_TEST_VIDEO_URL: url })
}

function onTagInput() {
  const q = tagQuery.value.trim()
  clearTimeout(tagTimer)
  if (!q) { tagHits.value = []; return }
  tagTimer = setTimeout(async () => {
    try { tagHits.value = (await api.tags(q, 12)).items || [] } catch { tagHits.value = [] }
  }, 220)
}
function addBanTag(name) {
  const value = String(name || '').trim()
  if (!value) return
  tagQuery.value = ''
  tagHits.value = []
  if (banTags.value.some(t => t.toLowerCase() === value.toLowerCase())) return
  save({ PUBLIC_BAN_TAGS: [...banTags.value, value] })
}
function removeBanTag(name) {
  save({ PUBLIC_BAN_TAGS: banTags.value.filter(t => t !== name) })
}
async function refreshBan() {
  tagBusy.value = true
  await loadBan(true)
  tagBusy.value = false
}
onMounted(load)
</script>

<template>
  <section>
    <header :class="embedded ? 'panel-head' : 'page-head'"><div><component :is="embedded ? 'h3' : 'h1'">公共模式</component><p class="muted">临时隐藏媒体库、屏蔽标签并限制场景数量，不修改任何 Stash 数据。</p></div><span :class="['badge', enabled ? 'warn' : 'ok']">{{ enabled ? '公共模式已开启' : '当前为自用模式' }}</span></header>
    <p v-if="error" class="banner bad"><AppIcon name="alert-circle" :size="16" />{{ error }}</p>
    <p v-if="notice" :class="['banner', noticeType]"><AppIcon :name="noticeType === 'ok' ? 'check-circle' : 'clock'" :size="16" />{{ notice }}</p>

    <template v-if="settings">
      <div class="card public-hero">
        <span class="public-hero-icon"><AppIcon :name="enabled ? 'eye' : 'shield'" :size="22" /></span>
        <div class="public-hero-copy"><h2>{{ enabled ? '正在对外展示精简内容' : '完整媒体库仅自己可见' }}</h2><p>{{ enabled ? `已隐藏 ${hidden.size} 个媒体库 · 屏蔽 ${banTags.length} 个标签 · 场景上限 ${limit || '不限'}` : '开启后按下方规则隐藏内容；关闭立即恢复完整媒体库。' }}</p></div>
        <button :class="['btn', enabled ? 'danger' : 'primary']" :disabled="busy" @click="toggleMode"><AppIcon :name="enabled ? 'x' : 'eye'" :size="16" />{{ enabled ? '关闭公共模式' : '开启公共模式' }}</button>
      </div>

      <div class="card">
        <div class="card-head"><div><h2>隐藏的媒体库</h2><p>勾选的库不会出现在客户端导航中，修改会立即保存。</p></div><span class="badge">{{ hidden.size }} / {{ libraries.length }} 已隐藏</span></div>
        <div class="card-body"><div v-if="libraries.length" class="library-pick-grid"><label v-for="lib in libraries" :key="lib.id" class="library-pick"><input type="checkbox" :checked="hidden.has(lib.id)" :disabled="busy" @change="toggleHidden(lib.id)" /><span><strong>{{ lib.name }}</strong></span></label></div><div v-else class="empty-state"><AppIcon name="library" :size="28" /><p>还没有媒体库，请先在「设置 → 媒体库」中配置。</p></div></div>
      </div>

      <div class="card">
        <div class="card-head"><div><h2>屏蔽的标签</h2><p>带这些标签的影片在公共模式下完全不出现：列表、搜索、推荐、详情、图片和播放请求都会被拒绝。</p></div><span class="badge">{{ banTags.length }} 个标签</span></div>
        <div class="card-body">
          <div v-if="banTags.length" class="chips ban-chips">
            <span v-for="tag in banTags" :key="tag" class="chip ban-chip">
              <span>{{ tag }}</span>
              <button type="button" class="ban-remove" :disabled="busy" :aria-label="`不再屏蔽 ${tag}`" @click="removeBanTag(tag)"><AppIcon name="x" :size="12" /></button>
            </span>
          </div>
          <p v-else class="small muted">还没有屏蔽任何标签；添加后整个标签下的影片都会隐藏。</p>
          <div class="ban-add">
            <input v-model="tagQuery" type="text" placeholder="输入标签名搜索，回车添加" :disabled="busy" @input="onTagInput" @keydown.enter.prevent="addBanTag(tagQuery)" />
            <button class="btn" type="button" :disabled="busy || !tagQuery.trim()" @click="addBanTag(tagQuery)"><AppIcon name="plus" :size="16" />添加</button>
            <button class="btn quiet" type="button" :disabled="tagBusy" @click="refreshBan"><AppIcon name="refresh" :size="16" />刷新统计</button>
          </div>
          <div v-if="tagHits.length" class="ban-hits">
            <button v-for="hit in tagHits" :key="hit.name" type="button" class="ban-hit" :disabled="busy" @click="addBanTag(hit.name)">
              <span>{{ hit.name }}</span><small class="muted">{{ hit.scene_count }} 部影片</small>
            </button>
          </div>
          <p v-if="ban && banTags.length" class="small muted ban-summary">{{ enabled ? '当前屏蔽' : '这些标签共' }} {{ bannedCount }} 部影片{{ enabled ? '，新片带这些标签时最多 15 分钟同步' : '，开启公共模式后生效' }}<template v-if="missingTags.length">；Stash 里找不到：{{ missingTags.join('、') }}</template></p>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><div><h2>场景数量上限</h2><p>同时限制场景列表的总数与单页条数；0 表示不限制。</p></div></div>
        <div class="card-body"><div class="inline-limit"><input type="number" min="0" :value="limit" :disabled="busy" aria-label="场景数量上限" @change="saveLimit" /><span class="small muted">当前：{{ limit || '不限' }} · 输入后离开字段即保存</span></div></div>
      </div>

      <div class="card">
        <div class="card-head"><div><h2>公开展示保护</h2><p>只在公共模式开启时生效；图片仅改变网页显示，原图保持不变。</p></div></div>
        <div class="card-body public-protection">
          <div class="public-option"><div><strong>隐藏没有封面的影片和演员</strong><p>没有封面的影片、没有头像的演员不出现在列表与搜索里（与 sjp 公共模式同口径）。</p></div><label class="switch-row"><span class="switch"><input type="checkbox" :checked="hideNoImage" :disabled="busy" @change="toggleHideNoImage" /><span class="switch-track" /></span><span class="small muted">{{ hideNoImage ? '已开启' : '已关闭' }}</span></label></div>
          <div class="public-option"><div><strong>图片模糊遮罩</strong><p>给网页里的封面、剧照和详情图加模糊与暗色遮罩。</p></div><label class="switch-row"><span class="switch"><input type="checkbox" :checked="imageMask" :disabled="busy" @change="toggleImageMask" /><span class="switch-track" /></span><span class="small muted">{{ imageMask ? '已开启' : '已关闭' }}</span></label></div>
          <div class="public-option"><div><strong>使用公开测试视频</strong><p>播放、下载、背景视频和卡片预览统一替换，不暴露真实视频地址。</p></div><label class="switch-row"><span class="switch"><input type="checkbox" :checked="testVideo" :disabled="busy" @change="toggleTestVideo" /><span class="switch-track" /></span><span class="small muted">{{ testVideo ? '已开启' : '已关闭' }}</span></label></div>
          <div v-if="testVideo" class="public-video-url"><label for="public-test-video-url">公开测试视频地址</label><input id="public-test-video-url" :value="testVideoUrl" type="url" :disabled="busy" spellcheck="false" @change="saveTestVideoUrl" /><small class="muted">默认使用 W3C 公开测试 MP4；留空后离开字段会恢复默认地址。</small></div>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><div><h2>卡片预览</h2><p>网页端卡片悬停/点按时的动态预览源；改完最多 4 秒在已打开的页面上生效，不用重新下发脚本。</p></div><span class="badge">{{ effectivePreview }}</span></div>
        <div class="card-body public-protection">
          <div class="public-option"><div><strong>预览源</strong><p>mp4 是 Stash 生成的预览片（带声音）；动画 WebP 是一张动图，没有声音、也不占一个视频解码器（NAS 上更省）。这个开关对所有浏览器与客户端 WebView 统一生效。</p></div><label class="switch-row preview-mode-select"><select :value="previewMode" :disabled="busy || previewLocked" :title="previewLocked ? '公共模式已锁定动画 WebP：先关掉下面的「公共模式下强制动画 WebP」才能改预览源' : ''" aria-label="卡片预览源" @change="savePreviewMode"><option value="mp4">预览片 mp4（带声音）</option><option value="webp">动画 WebP（无声音）</option><option value="auto">自动（先 mp4，失败退 WebP）</option></select></label></div>
          <div class="public-option"><div><strong>公共模式下强制动画 WebP</strong><p>公共模式会把 mp4 预览换成公开测试片，卡片上不该出现测试片；开着时预览源自动锁成动画 WebP。关掉则仍按上面的预览源。</p></div><label class="switch-row"><span class="switch"><input type="checkbox" :checked="previewPublicWebp" :disabled="busy" @change="togglePreviewPublicWebp" /><span class="switch-track" /></span><span class="small muted">{{ previewPublicWebp ? '已开启' : '已关闭' }}</span></label></div>
          <div class="public-option"><div><strong>预览出声</strong><p>鼠标悬停与触屏点按共用一个开关；只有 mp4 预览有声音，动画 WebP 本身没有音轨。浏览器自动播策略拦下带声音的播放时会自动退回静音。</p></div><label class="switch-row"><span class="switch"><input type="checkbox" :checked="previewSound" :disabled="busy" @change="togglePreviewSound" /><span class="switch-track" /></span><span class="small muted">{{ previewSound ? '已开启' : '已关闭' }}</span></label></div>
          <p class="small muted">当前实际使用：{{ effectivePreview }}</p>
        </div>
      </div>
    </template>
    <div v-else-if="!error" class="card empty-state"><AppIcon name="eye" :size="30" /><p>正在读取公共模式配置…</p></div>
  </section>
</template>

<style scoped>
.ban-chips { margin-bottom: 10px; }
.ban-chip { flex-direction: row; align-items: center; gap: 6px; padding: 4px 6px 4px 10px; }
.ban-remove { display: inline-flex; align-items: center; justify-content: center; width: 18px; height: 18px; padding: 0; border: 0; border-radius: 50%; color: var(--fg-muted); background: transparent; cursor: pointer; }
.ban-remove:hover { color: var(--bad); background: var(--bad-soft); }
.ban-add { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.ban-add input { flex: 1 1 220px; min-width: 0; }
.ban-hits { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
.ban-hit { display: inline-flex; align-items: baseline; gap: 6px; padding: 5px 9px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface-2); color: var(--fg); font-size: 12px; cursor: pointer; }
.ban-hit:hover { border-color: var(--primary); background: var(--primary-soft); }
.ban-summary { margin: 10px 0 0; }
.preview-mode-select select { min-width: 210px; }
</style>
