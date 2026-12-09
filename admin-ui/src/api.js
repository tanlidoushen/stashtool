// 极简 API 客户端。所有请求走 /admin/api（dev 由 vite proxy 转发）。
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
}
