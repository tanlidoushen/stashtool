// 路由契约（纯数据、零依赖）—— 前端唯一真相源。
// 门禁 scripts/check_ui_coverage.py 用 node 直接 import，所以不能 import .vue。
export const NAV_GROUPS = ['总览', '系统']

export const ROUTE_META = [
  { path: '/', name: 'dashboard', title: '概览', group: '总览', icon: 'home' },
  { path: '/gateway', name: 'gateway', title: 'Emby 网关', group: '总览', feature: 'emby-gateway', icon: 'server' },
  { path: '/stashdb', name: 'stashdb', title: 'StashDB 浏览', group: '总览', feature: 'stashdb', icon: 'search' },
  // 下载管理（docs/95）：磁力 → 115 离线 → PikPak 兜底 → 本地/115 复制
  { path: '/downloads', name: 'downloads', title: '下载管理', group: '总览', feature: 'downloads', icon: 'download' },
  // 文件刮削（docs/96）：归类完成 → 扫描入库 → 指纹匹配 → 多源合并 → 写回
  { path: '/scrape', name: 'scrape', title: '文件刮削', group: '总览', feature: 'scrape', icon: 'database' },
  // 重复文件（docs/96 §14）：双 stash_id 场景的判重与清理建议，只给建议不自动删
  { path: '/scrape/duplicates', name: 'scrape-duplicates', title: '重复文件', group: '总览', icon: 'copy' },
  // 演员详情（docs/90 §13）：深链可分享，但不进侧栏/命令面板
  { path: '/stashdb/performer/:id', name: 'stashdb-performer', title: '演员详情', group: '总览', feature: 'stashdb', hidden: true },
  // 工作室详情（docs/90 §14）：同上
  { path: '/stashdb/studio/:id', name: 'stashdb-studio', title: '工作室详情', group: '总览', feature: 'stashdb', hidden: true },
  // 场景详情（docs/90 §19）：同上
  { path: '/stashdb/scene/:id', name: 'stashdb-scene', title: '场景详情', group: '总览', feature: 'stashdb', hidden: true },
  // 语料与抓取（docs/91）：从 StashDB 浏览页的「语料」入口进，不占侧栏
  { path: '/stashdb/corpus', name: 'stashdb-corpus', title: '语料与抓取', group: '总览', feature: 'stashdb', hidden: true },
  { path: '/diagnostics', name: 'diagnostics', title: '诊断', group: '总览', feature: 'diagnostics', icon: 'activity' },
  { path: '/stream-link', name: 'stream-link', title: '直链加速', group: '总览', feature: 'stream-link', icon: 'zap' },
  { path: '/settings', name: 'settings', title: '设置', group: '系统', icon: 'settings' },
  { path: '/logs', name: 'logs', title: '日志', group: '系统', icon: 'file-text' },
]

// 网关的二级任务也保持纯数据，页面与全局搜索共用，深链仍是 #/gateway?tab=…。
export const GATEWAY_TABS = [
  { id: 'gateway', name: '概览', icon: 'server' },
  { id: 'customcss', name: '注入脚本', icon: 'code' },
  { id: 'covers', name: '库封面', icon: 'image' },
  { id: 'public', name: '公共模式', icon: 'eye' },
  { id: 'bridges', name: '数据桥', icon: 'link' },
]
