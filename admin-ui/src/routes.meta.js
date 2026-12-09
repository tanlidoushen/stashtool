// 路由契约（纯数据、零依赖）—— 前端唯一真相源。
// 门禁 scripts/check_ui_coverage.py 用 node 直接 import，所以不能 import .vue。
export const NAV_GROUPS = ['总览', '系统']

export const ROUTE_META = [
  { path: '/', name: 'dashboard', title: '概览', group: '总览', icon: 'home' },
  { path: '/gateway', name: 'gateway', title: 'Emby 网关', group: '总览', feature: 'emby-gateway', icon: 'server' },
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
