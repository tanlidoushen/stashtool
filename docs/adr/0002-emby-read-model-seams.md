# Emby 读路径拆成共享 module，端点只做薄适配

ParentId 作用域、请求参数取值、媒体/图片缓存、`MediaSource` 构建分别归入 `emby/request_params.py`、`emby/item_query.py`、`emby/media_cache.py`、`emby/media_source.py`；router、panels、主题预览、stub 端点共用它们，不再各自拼一份规则。

**Consequences**：新增端点或媒体源字段只改对应 module；字典口径（`scene_scope`）与子句口径（`scope_clause`）保持同一套 ParentId 映射，差异仅在呈现形态。
