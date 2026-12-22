// 前端请求/图片/错误工具集（零依赖，可 node 直接单测）：
// - toQueryString：把非空参数拼查询串（api.js 过去本地 qsParams；深链/页面共用同一口径）；
// - withAdminKey / imageSrc / faviconSrc / flagSrc：鉴权图片地址（img 标签带不了 X-Admin-Token，
//   token 只能挂 api_key 查询串）；detailMediaTools 让详情页一行接入本地包装；
// - mapApiError：HTTP 错误 → 统一 {code, detail}（3 个详情页过去各写一份相同的 mapError）；
// - buildDeepLink：路径 + 非空查询参数 + 可选 hash。

export function toQueryString(params = {}) {
  const qs = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    qs.set(key, String(value))
  }
  return qs.toString()
}

export function buildDeepLink(path, params = {}, hash = '') {
  const qs = toQueryString(params)
  return `${path}${qs ? `?${qs}` : ''}${hash ? `#${hash}` : ''}`
}

export function withAdminKey(url, key) {
  if (!key) return url
  return `${url}${url.includes('?') ? '&' : '?'}api_key=${encodeURIComponent(key)}`
}

function normalizedBase(base, fallback = '/admin/api/stashdb') {
  return String(base || fallback).replace(/\/+$/, '')
}

export function imageSrc(base, imageId, maxheight, key) {
  if (!imageId) return ''
  return withAdminKey(
    `${normalizedBase(base)}/img/${encodeURIComponent(imageId)}?maxheight=${maxheight}`,
    key,
  )
}

export function faviconSrc(base, domain, key) {
  return domain ? withAdminKey(`${normalizedBase(base)}/favicon/${encodeURIComponent(domain)}`, key) : ''
}

export function flagSrc(base, country, key) {
  const code = String(country ?? '').trim().toLowerCase()
  return code ? withAdminKey(`${normalizedBase(base)}/flag/${encodeURIComponent(code)}.svg`, key) : ''
}

/** 详情页本地包装：保留模板里 withKey/imageSrc/faviconUrl/flagUrl 原名。 */
export function detailMediaTools(baseValue, keyValue) {
  const base = () => normalizedBase(typeof baseValue === 'function' ? baseValue() : baseValue)
  const key = () => (typeof keyValue === 'function' ? keyValue() : keyValue)
  return {
    withKey: (url) => withAdminKey(url, key()),
    imageSrc: (imageId, maxheight) => imageSrc(base(), imageId, maxheight, key()),
    faviconUrl: (domain) => faviconSrc(base(), domain, key()),
    flagUrl: (country) => flagSrc(base(), country, key()),
  }
}

export function mapApiError(err) {
  const status = err && err.status
  const message = String((err && err.message) ?? '').trim()
  if (status === 401) return { code: 'unauthorized', detail: message }
  if (status === 400) return { code: 'bad_request', detail: message }
  if (status === 404) return { code: 'not_found', detail: message }
  return { code: 'upstream_failed', detail: message }
}
