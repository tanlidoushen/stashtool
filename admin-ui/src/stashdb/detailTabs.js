// 详情页（演员/工作室）标签页状态机 composable：
// activeTab 初始化、点击切换（校验 + 推地址栏 + 首次进入触发 load）、
// 浏览器前进/后退或手改地址时按 route.query.tab 同步。
// 与 detailPage.js 的 normalizeTab/detailTabPath 配套，页面只保留业务数据加载。
import { ref, watch } from 'vue'
import { detailTabPath, normalizeTab } from './detailPage'

export function useDetailTabs({
  route, router, routeName, entityId, tabs, basePath,
  aliases = {}, normalize = (tab) => tab, allowedTabs = null, ensure,
}) {
  const normalizeValue = (value) => normalize(normalizeTab(value, tabs, { aliases }))
  const activeTab = ref(normalizeTab(route.query && route.query.tab, tabs, { aliases }))

  function pushTab(tab) {
    const id = entityId()
    if (!id) return
    router.push(detailTabPath(basePath, id, tab), { force: true })
  }

  function selectTab(tab) {
    const list = allowedTabs ? allowedTabs() : tabs
    if (!list.includes(tab) || tab === activeTab.value) return
    activeTab.value = tab
    pushTab(tab)
    ensure(tab)
  }

  watch(
    () => route.query,
    (query) => {
      if (route.name && route.name !== routeName) return
      if (String((route.params && route.params.id) || '') !== entityId()) return
      const next = normalizeValue(query && query.tab)
      if (next === activeTab.value) return
      activeTab.value = next
      ensure(next)
    },
  )

  return { activeTab, selectTab, pushTab, normalizeTab: normalizeValue }
}
