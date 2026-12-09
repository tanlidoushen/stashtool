// 前端持有的「配置界面」知识：后端只声明值与校验，页面布局由这里决定。
export const SETTINGS_SECTIONS = [
  { id: 'emby', name: 'Emby 网关' },
  { id: 'app', name: 'stashtool' },
]

export const SECTION_OF = {
  server: 'emby',
  libraries: 'emby',
  clients: 'emby',
  images: 'emby',
  playback: 'emby',
  stream: 'page',
  search: 'emby',
  appearance: 'emby',
  security: 'app',
  system: 'app',
  connection: 'page',
}

export const GROUP_ICONS = {
  server: 'server',
  libraries: 'library',
  clients: 'users',
  images: 'image',
  playback: 'play',
  stream: 'zap',
  search: 'search',
  appearance: 'eye',
  security: 'shield',
  system: 'settings',
  connection: 'link',
}

export const GROUP_DESCRIPTIONS = {
  server: '定义客户端看到的服务身份，以及管理界面和协议面的监听端口。',
  libraries: '调整媒体库顺序与自定义媒体库（标签组库已并入自定义库）。',
  clients: '配置不同客户端的设备档案、条目类型、竖版海报与兼容策略。',
  images: '设置拖动缩略图、图片缓存与预览生成方式。',
  playback: '设置播放源、媒体信息、预览时间轴与拖动缩略图。',
  stream: '视频流的取流方式：Stash 302 透传 / Alist 直链 / CloudDrive2 直链 / 服务器转发。',
  search: '调整搜索、标签、年份、收藏与默认排序。',
  appearance: '设置网页端品牌、主题与首页展示内容。',
  security: '管理客户端账号、管理 Token 与访问保护。',
  system: '设置日志级别、缓存和系统维护选项。',
  connection: '配置 stashtool 读取媒体数据使用的 Stash 连接。',
}

export const ADVANCED_KEYS = new Set([
  'STASH_GRAPHQL_PATH',
  'EMBY_METADATA_LANGUAGE',
  'BIF_WIDTH',
  'BIF_MAX_FRAMES',
])

// 由各自的功能页管理、不在设置表单里重复渲染的字段（面向用户的界面不出现内部库 id）。
export const PAGE_MANAGED_KEYS = new Set([
  'PUBLIC_HIDE_LIBRARIES',
  'PUBLIC_BAN_TAGS',
  'COVER_SUBTITLES',
  'CARD_PREVIEW_MODE',
  'CARD_PREVIEW_PUBLIC_WEBP',
  // 「直链加速」整页管理（STREAM_MODE 也在这页切换，设置页不重复渲染）
  'STREAM_MODE',
  'ALIST_URL',
  'ALIST_TOKEN',
  'CD2_URL',
  'STREAM_PATH_MAP',
  'STREAM_LINK_TTL',
])

export const WIDE_TYPES = new Set(['json', 'order'])
export const COMPACT_TYPES = new Set(['select', 'int', 'bool'])

export function sectionOf(groupId) {
  return SECTION_OF[groupId] || 'app'
}
