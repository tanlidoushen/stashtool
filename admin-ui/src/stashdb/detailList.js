// 详情页列表状态机公共件（admin-ui）：
// StashdbPerformer / StashdbStudio 过去各写一份 totalPages/pageList，并有 6 份
// 「let xSeq = 0; mine = ++xSeq; ... if (mine !== xSeq) return ... finally reset loading」样板。
// 这里抽出：
// - totalPages(count, perPage) / pageList(page, total)：页码计算（与旧实现逐行等价）；
// - createListLoader()：按 key 隔离的请求竞态守卫（旧 seq 计数器的同义实现）。
//   `load()` 负责 onStart → await fetch → 过期丢弃 → onData → onError → onFinally；
//   loading 复位只在「仍是当前请求」时做（新请求接管后旧请求的 finally 不能关掉它）。
// 纯 JS、零依赖，可 node 直接单测。

export function totalPages(count, perPage) {
  const per = Number(perPage) || 1
  return Math.max(1, Math.ceil((Number(count) || 0) / per))
}

export function pageList(page, total) {
  const width = 7
  if (total <= width) return Array.from({ length: total }, (_, i) => i + 1)
  let start = Math.max(1, page - 3)
  let end = start + width - 1
  if (end > total) {
    end = total
    start = total - width + 1
  }
  return Array.from({ length: end - start + 1 }, (_, i) => start + i)
}

export function createListLoader() {
  const seqs = new Map()
  return {
    token(key = '') {
      return seqs.get(key) || 0
    },
    bump(key = '') {
      const next = (seqs.get(key) || 0) + 1
      seqs.set(key, next)
      return next
    },
    async load(key, fetchFn, handlers = {}) {
      const mine = this.bump(key)
      const { onStart, onData, onError, onFinally } = handlers
      if (onStart) onStart(mine)
      try {
        const res = await fetchFn()
        if (this.token(key) !== mine) return undefined
        return onData ? await onData(res, mine) : res
      } catch (err) {
        if (this.token(key) !== mine) return undefined
        if (onError) return onError(err, mine)
        throw err
      } finally {
        if (this.token(key) === mine && onFinally) onFinally(mine)
      }
    },
  }
}
