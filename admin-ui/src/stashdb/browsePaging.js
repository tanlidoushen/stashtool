// 浏览页翻页 / 现场缓存 key 的纯逻辑（零依赖，可 node 直接 import 单测）。
// 从 StashDB.vue 抽出的：sessionKey / pagerCount / pageTotal / pageTotalLabel /
// pagerHasNext / pageButtons / gotoPageFromJump 的目标页计算。
import { BATCH, MAX_WINDOW } from './browseModel.js'

// 发现流（没有任何条件时的首屏）：从 250 起、最多 1000，绝不触发全爬
export const FEED_MAX = 1000

/** 现场缓存 key：条件串 + 加载方式/偏好 + 快捷标签组 key 列表（返回不丢进度的比对口径）。 */
export function buildSessionKey(input) {
  const src = input || {}
  const keys = (src.quickTagKeys || []).map((key) => key || '').join(',')
  return JSON.stringify([
    String(src.queryString || ''),
    src.pageMode,
    src.perPage,
    src.prefetchEnabled,
    src.prefetchCount,
    keys,
  ])
}

/**
 * 翻页模式要抓多大的窗口：至少盖住 [0, pageNo*perPage)，向上对齐 BATCH（250）。
 * 后端 from 恒 0 时窗口缓存 key 只随 count 变，所以同 250 段内的几页能复用同一份缓存。
 */
export function pagerCount(input) {
  const src = input || {}
  const need = Math.max(1, src.pageNo) * src.perPage
  const cap = src.feedActive ? FEED_MAX : MAX_WINDOW
  return Math.min(cap, Math.max(BATCH, Math.ceil(need / BATCH) * BATCH))
}

/** 当前窗口能算出多少页。 */
export function pageTotal(filteredTotal, perPage) {
  return Math.max(1, Math.ceil((Number(filteredTotal) || 0) / Math.max(1, perPage)))
}

/** 页数标签：窗口外还有更多（truncated）时加「+」。 */
export function pageTotalLabel(total, result) {
  return (result && Number(result.truncated)) ? `${total}+` : String(total)
}

/** 下一页还有没有：本窗口内还有剩，或者窗口还能再扩一档（扩到上限就到底）。 */
export function pagerHasNext(input) {
  const src = input || {}
  const result = src.result
  if (!result) return false
  const per = Math.max(1, src.perPage)
  if (src.page * per < (Number(src.filteredTotal) || 0)) return true
  if (!Number(result.truncated)) return false
  // 窗口没抓满 = 上游只给这么多（实测「热门」最多就给 250 条），扩窗也变不出新数据
  const fetched = Number(result.fetched || 0)
  const count = Number(result.count || 0)
  if (count && fetched + 1 < count) return false
  // 发现流窗口上限 1000、普通 5 万：已经顶到上限且窗口内也用完了，就没有下一页了
  const countForPage = typeof src.countForPage === 'function' ? src.countForPage : () => 0
  return countForPage(src.page + 1) > countForPage(src.page)
}

/** 页码按钮（照 Go 反代的 window：1 … cur-1 cur cur+1 … last；总页数 ≤7 时全列）。 */
export function pageButtons(page, totalRaw) {
  const total = Math.max(1, totalRaw)
  const cur = Math.min(Math.max(1, page), total)
  if (total <= 7) return Array.from({ length: total }, (_, i) => ({ type: 'page', n: i + 1 }))
  const out = [{ type: 'page', n: 1 }]
  if (cur > 3) out.push({ type: 'gap' })
  const start = Math.max(2, cur - 1)
  const end = Math.min(total - 1, cur + 1)
  for (let n = start; n <= end; n += 1) out.push({ type: 'page', n })
  if (cur < total - 2) out.push({ type: 'gap' })
  out.push({ type: 'page', n: total })
  return out
}

/** 「跳至 N 页」输入 → 目标页：非法输入留在当前页，合法值夹到 [1, total]。 */
export function resolveJumpPage(raw, page, total) {
  const num = Number(raw)
  if (!Number.isFinite(num) || num < 1) return page
  return Math.min(Math.floor(num), Math.max(1, total))
}
