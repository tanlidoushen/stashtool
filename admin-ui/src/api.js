// 极简 API 客户端。所有请求走 /admin/api（dev 由 vite proxy 转发）。
import { toQueryString } from './stashdb/uiUtils'

const BASE = '/admin/api'

export function token() {
  return localStorage.getItem('stashtool_token') || ''
}

async function request(path, options = {}) {
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) }
  const t = token()
  if (t) headers['X-Admin-Token'] = t
  const resp = await fetch(BASE + path, { ...options, headers })
  const text = await resp.text()
  let data = null
  try { data = text ? JSON.parse(text) : null } catch { data = text }
  if (!resp.ok) {
    const err = new Error((data && data.detail) || resp.statusText)
    err.status = resp.status
    throw err
  }
  return data
}

export const api = {
  status: () => request('/status'),
  schema: () => request('/settings/schema'),
  settings: () => request('/settings'),
  save: (patch) => request('/settings', { method: 'PATCH', body: JSON.stringify(patch) }),
  checkStash: () => request('/actions/test-stash', { method: 'POST' }),
  clearImages: () => request('/actions/clear-image-cache', { method: 'POST' }),
  diagnostics: () => request('/diagnostics/run', { method: 'POST' }),
  logs: (lines = 300) => request(`/logs?lines=${lines}`),
  libraries: (all = false) => request(all ? '/libraries?all=1' : '/libraries'),
  libraryCatalog: () => request('/library-catalog'),
  libraryPathSuggest: (q = '', limit = 30) => request(`/library-paths/suggest?q=${encodeURIComponent(q)}&limit=${limit}`),
  libraryPathPreview: (paths = '') => request(`/library-path/preview?paths=${encodeURIComponent(paths)}`),
  tags: (q = '', limit = 20) => request(`/tags?q=${encodeURIComponent(q)}&limit=${limit}`),
  lookup: (kind = 'tag', q = '', limit = 20) =>
    request(`/lookup?kind=${encodeURIComponent(kind)}&q=${encodeURIComponent(q)}&limit=${limit}`),
  savedFilters: (counts = true) => request(`/saved-filters${counts ? '?counts=1' : ''}`),
  importSavedFilters: (body) =>
    request('/saved-filters/import', { method: 'POST', body: JSON.stringify(body) }),
  previewLibraryFilter: (body) =>
    request('/library-filter/preview', { method: 'POST', body: JSON.stringify(body) }),
  publicBan: (refresh = false) => request(refresh ? '/public-ban?refresh=1' : '/public-ban'),
  scripts: () => request('/scripts'),
  saveScripts: (body) => request('/scripts', { method: 'PUT', body: JSON.stringify(body) }),
  bridges: () => request('/bridges'),
  saveBridges: (body) => request('/bridges', { method: 'PUT', body: JSON.stringify(body) }),
  covers: () => request('/covers'),
  refreshCovers: () => request('/covers/refresh', { method: 'POST' }),
  generateCovers: (id = '') =>
    request('/covers/generate', { method: 'POST', body: JSON.stringify(id ? { id } : {}) }),
  backupUrl: () => '/admin/api/backup',
  restore: (body) => request('/restore', { method: 'POST', body: JSON.stringify(body) }),
  streamLink: () => request('/stream-link'),
  streamLinkTest: (params) => {
    const qs = new URLSearchParams(Object.entries(params || {}).filter(([, v]) => v))
    return request(`/stream-link/test?${qs.toString()}`)
  },
  clearStreamCache: () => request('/stream-link/clear-cache', { method: 'POST' }),
  streamLinkProbe: (params) => {
    const qs = new URLSearchParams(Object.entries(params || {}).filter(([, v]) => v))
    return request(`/stream-link/probe?${qs.toString()}`)
  },
  // ---- StashDB 浏览（docs/90）
  stashdbConfig: () => request('/stashdb/config'),
  stashdbDisplay: () => request('/stashdb/display'),
  stashdbAuthStatus: () => request('/stashdb/auth-status'),
  // 保存/校验 API Key（body 可带 {apiKey}；不带就验配置里的）
  stashdbVerify: (body) =>
    request('/stashdb/auth/verify', { method: 'POST', body: JSON.stringify(body || {}) }),
  stashdbWindow: (body) =>
    request('/stashdb/window', { method: 'POST', body: JSON.stringify(body) }),
  stashdbSearchTags: (q = '', limit = 0) => {
    const qs = new URLSearchParams({ q })
    if (limit) qs.set('limit', String(limit))
    return request(`/stashdb/tag-search?${qs.toString()}`)
  },
  // 演员 / 工作室名称搜索（筛选面板的实体选择器，docs/90 §20）
  stashdbEntitySearch: (type = 'performer', q = '', limit = 12) => {
    const qs = new URLSearchParams({ type, q, limit: String(limit) })
    return request(`/stashdb/entity-search?${qs.toString()}`)
  },
  stashdbFavTags: () => request('/stashdb/fav-tags'),
  stashdbAddFavTag: (id, name) =>
    request('/stashdb/fav-tags', { method: 'POST', body: JSON.stringify({ id, name }) }),
  stashdbRemoveFavTag: (id) =>
    request(`/stashdb/fav-tags?id=${encodeURIComponent(id)}`, { method: 'DELETE' }),
  stashdbRefreshScenes: () => request('/stashdb/refresh-scenes', { method: 'POST' }),
  stashdbResolveScenes: (ids) =>
    request('/stashdb/resolve-scenes', { method: 'POST', body: JSON.stringify({ ids }) }),
  stashdbQuickTags: () => request('/stashdb/quick-tags'),
  // 语料组编辑器回显已选标签：stashdb tag id → {id, zh, en, sceneCount}
  stashdbTagsByIds: (ids = []) =>
    request(`/stashdb/tags/by-ids?ids=${encodeURIComponent((ids || []).join(','))}`),
  // 演员详情页（docs/90 §13）：详情 / 出演场景 / 场景搭档
  // 场景详情页（docs/90 §19.1）
  stashdbScene: (id, refresh = false) =>
    request(`/stashdb/scene/${encodeURIComponent(id)}${refresh ? '?refresh=1' : ''}`),
  stashdbPerformer: (id, refresh = false) =>
    request(`/stashdb/performer/${encodeURIComponent(id)}${refresh ? '?refresh=1' : ''}`),
  stashdbPerformerFavorite: (id, favorite) =>
    request(`/stashdb/performer/${encodeURIComponent(id)}/favorite`, {
      method: 'POST', body: JSON.stringify({ favorite: !!favorite }),
    }),
  stashdbPerformerScenes: (id, params = {}) => {
    const qs = new URLSearchParams()
    for (const [key, value] of Object.entries(params)) {
      if (value === undefined || value === null || value === '') continue
      qs.set(key, String(value))
    }
    return request(`/stashdb/performer/${encodeURIComponent(id)}/scenes?${qs.toString()}`)
  },
  stashdbPerformerPairings: (id, params = {}) => {
    const qs = new URLSearchParams()
    for (const [key, value] of Object.entries(params)) {
      if (value === undefined || value === null || value === '') continue
      qs.set(key, String(value))
    }
    return request(`/stashdb/performer/${encodeURIComponent(id)}/pairings?${qs.toString()}`)
  },
  // 演员页「TPDB 场景」页签（docs/90 §34）：本地 Stash 里的 theporndb 链接 → TPDB API
  stashdbPerformerTpdb: (id, params = {}) =>
    request(`/stashdb/performer/${encodeURIComponent(id)}/tpdb?${toQueryString(params)}`),
  // 筛选面板的候选项（站点/标签 + 总条数）：后台预取该演员的 TPDB 全量时调
  stashdbPerformerTpdbFacets: (id, refresh = false) =>
    request(`/stashdb/performer/${encodeURIComponent(id)}/tpdb/facets${refresh ? '?refresh=1' : ''}`),
  // 工作室详情页（docs/90 §14）：详情 / 场景 / 演员 / 子工作室
  stashdbStudio: (id, refresh = false) =>
    request(`/stashdb/studio/${encodeURIComponent(id)}${refresh ? '?refresh=1' : ''}`),
  stashdbStudioScenes: (id, params = {}) =>
    request(`/stashdb/studio/${encodeURIComponent(id)}/scenes?${toQueryString(params)}`),
  stashdbStudioPerformers: (id, params = {}) =>
    request(`/stashdb/studio/${encodeURIComponent(id)}/performers?${toQueryString(params)}`),
  stashdbStudioSubstudios: (id, params = {}) =>
    request(`/stashdb/studio/${encodeURIComponent(id)}/substudios?${toQueryString(params)}`),
  stashdbQuickSync: (key, full = false) =>
    request('/stashdb/quick-tags/sync', { method: 'POST', body: JSON.stringify({ key, full }) }),
  // 语料管理（docs/91）：新增 / 改周期暂停 / 删除 / 取消 / 全局定时设置
  stashdbQuickAdd: (body) =>
    request('/stashdb/quick-tags', { method: 'POST', body: JSON.stringify(body || {}) }),
  stashdbQuickPatch: (key, body) =>
    request(`/stashdb/quick-tags/${encodeURIComponent(key)}`, {
      method: 'PATCH', body: JSON.stringify(body || {}),
    }),
  stashdbQuickDelete: (key, purge = false) =>
    request(`/stashdb/quick-tags/${encodeURIComponent(key)}?purge=${purge ? 1 : 0}`, {
      method: 'DELETE',
    }),
  stashdbQuickCancel: (key) =>
    request(`/stashdb/quick-tags/${encodeURIComponent(key)}/cancel`, { method: 'POST' }),
  stashdbQuickSettings: (body) =>
    request('/stashdb/quick-tags/settings', { method: 'POST', body: JSON.stringify(body || {}) }),
  stashdbClearCache: (kind = 'all') =>
    request(`/stashdb/cache/clear?kind=${encodeURIComponent(kind)}`, { method: 'POST' }),

  // ---- 下载管理（docs/95）：磁力 → 115 离线（不落本地）→ PikPak 兜底（落本地）→ 归类
  downloadsStatus: () => request('/downloads/status'),
  downloadsList: (state = '', page = 1, pageSize = 20) =>
    request(`/downloads?${toQueryString({ state, page, page_size: pageSize })}`),
  downloadsTask: (id) => request(`/downloads/${id}`),
  downloadsSubmit: (body) => request('/downloads', { method: 'POST', body: JSON.stringify(body || {}) }),
  downloadsFromTorrent: (body) => request('/downloads/torrent', { method: 'POST', body: JSON.stringify(body || {}) }),
  // PornoLab 种子 → 磁力（解析 + 记账；第二次命中本地记录，不再请求站点）
  downloadsMagnet: (body) => request('/downloads/magnet', { method: 'POST', body: JSON.stringify(body || {}) }),
  downloadsProbe: () => request('/downloads/probe', { method: 'POST' }),
  downloadsCheck: (id) => request(`/downloads/${id}/check`, { method: 'POST' }),
  downloadsRetry: (id) => request(`/downloads/${id}/retry`, { method: 'POST' }),
  downloadsCancel: (id) => request(`/downloads/${id}/cancel`, { method: 'POST' }),

  // ---- 文件刮削（docs/96）：扫描入库 → 指纹匹配 → 多源合并 → 写回
  scrapeStatus: () => request('/scrape/status'),
  scrapeTasks: (state = '', page = 1, pageSize = 20) =>
    request(`/scrape/tasks?${toQueryString({ state, page, page_size: pageSize })}`),
  scrapeTask: (id) => request(`/scrape/tasks/${id}`),
  scrapeEnqueue: (body) => request('/scrape/tasks', { method: 'POST', body: JSON.stringify(body || {}) }),
  scrapeRetry: (id, forced) => request(`/scrape/tasks/${id}/retry`, {
    method: 'POST',
    body: JSON.stringify(forced === undefined ? {} : { forced: !!forced }),
  }),
  scrapeBatch: (ids, action) => request('/scrape/tasks/batch', {
    method: 'POST', body: JSON.stringify({ ids, action }),
  }),
  scrapeSkip: (id) => request(`/scrape/tasks/${id}/skip`, { method: 'POST' }),
  scrapeClearFinished: (states) => request('/scrape/clear-finished', {
    method: 'POST', body: JSON.stringify(states ? { states } : {}),
  }),
  scrapePause: () => request('/scrape/pause', { method: 'POST' }),
  scrapeResume: () => request('/scrape/resume', { method: 'POST' }),
  scrapeConfig: () => request('/scrape/config'),
  scrapeSaveConfig: (body) => request('/scrape/config', { method: 'PUT', body: JSON.stringify(body || {}) }),
  scrapeProbe: () => request('/scrape/sources/probe', { method: 'POST' }),
  scrapeBackfillPreview: (path, onlyUnscraped = true) =>
    request(`/scrape/backfill/preview?${toQueryString({ path, only_unscraped: onlyUnscraped ? 1 : 0 })}`),
  scrapeBackfill: (body) => request('/scrape/backfill', { method: 'POST', body: JSON.stringify(body || {}) }),
  scrapeNotifyTest: () => request('/scrape/notify/test', { method: 'POST' }),
  // 一键处理队列里的「高亮点」：素材缺口 → 补资料，失败任务 → 重试（dry_run 只回计划）
  scrapeHeal: (dryRun = false) => request('/scrape/heal', {
    method: 'POST', body: JSON.stringify({ dry_run: !!dryRun }),
  }),
  // 素材状态与补资料（docs/96 §13）：雪碧图 / 预览 webp+mp4 / ed2k
  scrapeAssetsCheck: (sceneIds) => request('/scrape/assets/check', {
    method: 'POST', body: JSON.stringify({ scene_ids: sceneIds || [] }),
  }),
  scrapeTaskAssets: (id) => request(`/scrape/tasks/${id}/assets`),
  // 重复文件（docs/96 §16）：按文件内容判重（大小+oshash+校验码），只给建议，不做破坏性删除
  scrapeDuplicates: (params = {}) => request(`/scrape/duplicates?${toQueryString(params)}`),
  // Stash 自带 findDuplicateScenes（phash 近似重复）：只展示，跳 Stash 人工处理
  scrapeDuplicatesSimilar: (params = {}) => request(`/scrape/duplicates/similar?${toQueryString(params)}`),
  // 队列行上的重复徽标：只读扫描缓存，绝不触发扫描
  scrapeDuplicatesMap: (sceneIds = []) =>
    request(`/scrape/duplicates/map?${toQueryString({ scene_ids: (sceneIds || []).join(',') })}`),
  scrapeDuplicatesScan: () => request('/scrape/duplicates/scan', { method: 'POST' }),
  scrapeDuplicatesIgnore: (key, ignored) => request('/scrape/duplicates/ignore', {
    method: 'POST', body: JSON.stringify({ key, ignored: !!ignored }),
  }),
  // 真删文件：targets 省略 = 整组的可清理成员；dry_run 只回计划不动文件
  // forceOshash：只有 oshash 证据且 115 复核拿不到哈希时，页面二次确认后才传 true
  scrapeDuplicatesDelete: (key, targets, dryRun = false, forceOshash = false) =>
    request('/scrape/duplicates/delete', {
      method: 'POST',
      body: JSON.stringify({
        key, targets: targets || null, dry_run: !!dryRun, force_oshash: !!forceOshash,
      }),
    }),
  // 一键清理：所有「未忽略」组的可清理成员（服务端仍逐条复核对账号，忽略组不动）
  scrapeDuplicatesDeleteAll: (dryRun = false, forceOshash = false) =>
    request('/scrape/duplicates/delete-all', {
      method: 'POST',
      body: JSON.stringify({ dry_run: !!dryRun, force_oshash: !!forceOshash }),
    }),
  // PornoLab：哪些 tid 已经推送过下载（下载按钮置灰用）
  pornolabDownloaded: (tids) => request(`/stashdb/pornolab/downloaded?tids=${encodeURIComponent((tids || []).join(','))}`),
  downloadsPause: () => request('/downloads/pause', { method: 'POST' }),
  downloadsResume: () => request('/downloads/resume', { method: 'POST' }),
}
