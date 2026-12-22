// 前端持有的「配置界面」知识：后端只声明值与校验，页面布局由这里决定。
export const SETTINGS_SECTIONS = [
  { id: 'emby', name: 'Emby 网关' },
  { id: 'app', name: 'stashtool' },
  // StashDB 只把「演员页全量缓存」放到设置里；连接 / 标签 / 快捷标签仍在「StashDB 浏览」页
  { id: 'stashdb', name: 'StashDB' },
  // 下载管理（docs/95）：参数在「设置 → 下载」里改，任务进度仍在「下载管理」页看
  { id: 'downloads', name: '下载' },
  // 文件刮削（docs/96）：行为参数在「设置 → 刮削」，源/路由在「文件刮削」页
  { id: 'scrape', name: '刮削' },
  // 通知（照 amane 按关注点分区）：开关 / 时机 / 模板 / 是否带动图
  { id: 'notify', name: '通知' },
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
  media: 'app',
  connection: 'page',
  stashdb: 'stashdb',
  downloads: 'downloads',
  scrape: 'scrape',
  notify: 'notify',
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
  media: 'film',
  connection: 'link',
  stashdb: 'search',
  downloads: 'download',
  scrape: 'database',
  notify: 'send',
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
  media: '下载归类、文件刮削与重复检测共用的媒体文件规则（视频扩展名等）；'
    + '领域内的规则在「下载」「刮削」分组里编辑。',
  connection: '配置 stashtool 读取媒体数据使用的 Stash 连接。',
  stashdb: '演员页「一份全量数据排所有排序」的落盘缓存（其余 StashDB 参数在「StashDB 浏览」页管理）。',
  downloads: '磁力下载全链路：115 离线 → 超时改投 PikPak → 下载完成复制到本地盘 → 再归档到 115；'
    + '这里的参数改完立即生效（调度器每轮现读）。',
  scrape: '文件刮削：归类完成自动扫描入库、指纹匹配 stash-box、多源合并写回；'
    + '源与路由在「文件刮削」页编辑，这里只放行为参数。',
  notify: '刮削结果的 Telegram 通知：开关、发送时机、成功/失败消息模板与是否附带动态预览。'
    + '模板支持单花括号占位符，整行占位符为空时该行不显示。',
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
  'CARD_PREVIEW_SOUND',
  // 「直链加速」整页管理（STREAM_MODE 也在这页切换，设置页不重复渲染）
  'STREAM_MODE',
  'ALIST_URL',
  'ALIST_TOKEN',
  'CD2_URL',
  'CD2_URL_HTTP',
  'STREAM_MIXED_CONTENT',
  'STREAM_PATH_MAP',
  'STREAM_LINK_TTL',
  // 「StashDB 浏览」整页管理（docs/90）：连接、缓存、标签搜索与快捷标签都在页面里编辑
  'STASHDB_URL',
  'STASHDB_API_KEY',
  'STASHDB_PROXY',
  'STASHDB_PREFER_PROXY',
  'STASHDB_VERIFY_TLS',
  'STASHDB_IMAGE_TTL_DAYS',
  'STASHDB_IMAGE_CACHE_GB',
  'STASHDB_WINDOW_TTL_HOURS',
  'STASHDB_WINDOW_CACHE_MB',
  'STASHDB_REFRESH_MINUTES',
  'STASHDB_LOCAL_MATCH',
  'STASHDB_PLAYER_URL',
  'STASHDB_DEFAULT_PER_PAGE',
  'STASHDB_TAG_SEARCH',
  'STASHDB_SEARCH_LINKS',
  'STASHDB_QUICK_TAGS',
  // 语料抓取的全局开关 / 默认 cron / 磁盘上限：在「StashDB 浏览 → 语料」独立页里改
  'STASHDB_QUICK_SYNC_CRON',
  'STASHDB_QUICK_SCHEDULE',
  'STASHDB_QUICK_RECONCILE_CRON',
  'STASHDB_QUICK_DISK_MB',
  // 「文件刮削」整页管理（docs/96）：源 / 路由 / 监控目录在页面里编辑
  'SCRAPE_ROUTES',
  'SCRAPE_SOURCES',
  'SCRAPE_WATCH_DIRS',
])

export const WIDE_TYPES = new Set(['json', 'order', 'textarea'])
export const COMPACT_TYPES = new Set(['select', 'int', 'bool'])

export function sectionOf(groupId) {
  return SECTION_OF[groupId] || 'app'
}