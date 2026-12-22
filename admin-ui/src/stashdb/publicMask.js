// 公共模式图片遮罩（docs/90 §26）：StashDB 页与 Emby 网页端同一套开关
// （`PUBLIC_MODE` + `PUBLIC_IMAGE_MASK`），观感也照 `webclient-jscss/src/public-mode-mask`
// ——blur(14px) + 压暗，容器裁边。这里只挂/摘 body 上的类，样式见 publicMask.css；
// 每 15 秒对一次 `/stashdb/display`（切回标签页也立刻对齐），失败保持现状。
import { api } from '../api'
import './publicMask.css'

const CLASS_NAME = 'sdb-public-mask'
const POLL_MS = 15000

let started = false
let timer = 0

async function refresh() {
  try {
    const data = await api.stashdbDisplay()
    document.body.classList.toggle(CLASS_NAME, !!(data && data.publicMask))
  } catch {
    /* 读不到就保持现状：遮罩是增强信息，不影响浏览 */
  }
}

function onVisible() {
  if (!document.hidden) refresh()
}

/** 应用启动时调一次：全局生效，StashDB 各页无需各自接入。 */
export function usePublicMask() {
  if (started) return () => {}
  started = true
  refresh()
  timer = window.setInterval(refresh, POLL_MS)
  document.addEventListener('visibilitychange', onVisible)
  return () => {
    started = false
    window.clearInterval(timer)
    timer = 0
    document.removeEventListener('visibilitychange', onVisible)
    document.body.classList.remove(CLASS_NAME)
  }
}
