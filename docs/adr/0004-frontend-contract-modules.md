# 前端契约与列表状态机抽成零依赖纯模块

详情页列表状态机、筛选预设存储、筛选契约归一、查询串 / 深链 / 鉴权图片地址 / 错误映射分别抽为 `stashdb/detailList.js`、`filterPresets.js` + `presetStore.js`、`filterContract.js`、`uiUtils.js`；Vue 页面只保留响应式外壳，纯逻辑可用 `node` 直接验证。

**Consequences**：页面不再各自维护 `totalPages/pageList`、`seq` 竞态守卫、`mapError`、`withKey/imageSrc`；新增筛选字段先改 `filterContract` 的归一与裁剪规则。浏览页同一口径：纯模型/草稿/请求体/条件 chip/翻页在 `browseModel.js` / `browseDraft.js` / `browseRequest.js` / `browseChips.js` / `browsePaging.js`，`useStashdbView.js` 只做 reactive 外壳与 localStorage 副作用。
