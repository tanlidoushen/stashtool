// ================ StashDB 浏览页现场缓存 + 详情页上下翻上下文（docs/90 §35） ================
// 纯模块内存状态（不落盘、不进请求）：
//   snapshot —— 点进详情/演员/工作室页时把已加载列表、滚动位置、窗口参数存下来，
//               返回浏览页时直接恢复，不再从第 1 页重抓、不回到顶部（用户 2026-12 反馈）。
//   navIds   —— 当前列表里的场景 id 顺序，给详情页「上一个 / 下一个」与 ←/→ 用。
//
// 为什么不放 sessionStorage：列表可能有上千条场景（含演员/指纹），序列化既慢又可能超配额；
// SPA 内跳转模块单例一直在。整页刷新本来就要重新取，不做恢复。

export const browseSession = {
  /** @type {null | {key:string, list:any[], result:any, resolveMap:object, page:number, windowEntries:number, feedCount:number, reqCount:number, bodyKey:string, scrollY:number}} */
  snapshot: null,
  /** 当前列表的场景 id（顺序与卡片一致） */
  navIds: [],
}

/** 清掉现场（换条件/清空条件时用；返回后想从第 1 页重来）。 */
export function clearBrowseSnapshot() {
  browseSession.snapshot = null
  browseSession.navIds = []
}
