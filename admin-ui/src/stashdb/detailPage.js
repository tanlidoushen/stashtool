// 详情页（演员 / 工作室）共用纯工具：零依赖，可 node 直接 import 单测。
// 从 StashdbPerformer.vue / StashdbStudio.vue 抽出重复的：
// 文本兜底、标签归一与地址、加载/标签错误文案、排序方向文案、破图隐藏、首字母头像。

export function text(value) {
  return value === null || value === undefined ? '' : String(value)
}

export function normalizeTab(value, tabs, options = {}) {
  const { aliases = {}, fallback = 'scenes' } = options
  const raw = String(value || '').trim()
  const tab = aliases[raw] || raw
  return tabs.includes(tab) ? tab : fallback
}

export function detailTabPath(basePath, id, tab) {
  if (!id) return ''
  return tab === 'scenes' ? `${basePath}${id}` : `${basePath}${id}?tab=${tab}`
}

export function loadErrorInfo(err, subject) {
  if (!err) return null
  switch (err.code) {
    case 'missing_id':
      return { cls: 'bad', text: `地址里缺少${subject} ID：请从「StashDB 浏览」的卡片进入。`, action: 'back' }
    case 'not_configured':
      return { cls: 'warn', text: '还没有可用的 StashDB 连接：先在「StashDB 浏览」页的连接卡填站点与 API Key，再回到这里。', action: 'back' }
    case 'not_authorized':
      return { cls: 'warn', text: 'API Key 无效或已重置：在「StashDB 浏览」页的连接卡重新粘贴一把后再打开。', action: 'back' }
    case 'unauthorized':
      return { cls: 'bad', text: '管理 Token 无效（401）：在概览页填一次与 ACCESS_TOKEN 相同的值。', action: 'back' }
    case 'bad_request':
      return { cls: 'bad', text: `${subject} ID 无效（应为 StashDB 的 UUID）：${err.detail || '请求被拒绝'}`, action: 'back' }
    case 'not_found':
      return { cls: 'warn', text: `上游找不到这个${subject}：可能已被删除，或 ID 有误。`, action: 'back' }
    case 'upstream_failed':
      return { cls: 'bad', text: `StashDB 上游失败：${err.detail || '网络或代理不可用，稍后点「重试」。'}`, action: 'retry' }
    default:
      return { cls: 'bad', text: `加载失败：${err.detail || err.code}`, action: 'retry' }
  }
}

export function tabErrorInfo(err, options = {}) {
  const { notFoundWarn = false } = options
  if (!err) return null
  if (err.code === 'not_configured') {
    return { cls: 'warn', text: '还没有可用的 StashDB 连接：先去「StashDB 浏览」页连接。', link: true }
  }
  if (err.code === 'not_authorized') {
    return { cls: 'warn', text: 'API Key 无效或已重置：去「StashDB 浏览」页的连接卡重新验证。', link: true }
  }
  if (err.code === 'unauthorized') {
    return { cls: 'bad', text: '管理 Token 无效（401）：在概览页填一次与 ACCESS_TOKEN 相同的值。', link: false }
  }
  if (err.code === 'bad_request') {
    return { cls: 'bad', text: `请求参数被拒绝：${err.detail || '未知原因'}`, link: false }
  }
  if (notFoundWarn && err.code === 'not_found') {
    return { cls: 'warn', text: '上游找不到这个工作室：可能已被删除，或 ID 有误。', link: false }
  }
  return { cls: 'bad', text: `StashDB 上游失败：${err.detail || '网络或代理不可用，稍后重试'}`, link: false }
}

export function sortDirLabel(dir) {
  return dir === 'DESC' ? '↓ 降序' : '↑ 升序'
}

export function sortDirHint(dir) {
  return dir === 'DESC' ? '当前降序，点击切换为升序' : '当前升序，点击切换为降序'
}

export function hideBrokenImage(event) {
  const node = event && event.target
  if (node && node.style) node.style.visibility = 'hidden'
}

export function initialOf(name) {
  const value = text(name).trim()
  return value ? value.charAt(0).toUpperCase() : '?'
}
