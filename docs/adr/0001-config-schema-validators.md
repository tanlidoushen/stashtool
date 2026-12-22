# 配置 schema 携带校验，领域常量单一权威

`Field` 增加 `validate` 槽，`Settings.update()` 只做「取字段校验器 → 调它」的分派；默认值与枚举由领域 module 定义一次；JSON 配置读写统一走 `stashtool/config_io.py`（原子写 + 备份 + 掩码）。

**Considered Options**：继续在 `Settings.update()` 里按 key 写 `if key ==` 分支，并让 settings / 分类 / 前端各自维护一份默认值与枚举。弃用原因：新增配置项要同时改 schema、update 分派、领域 module、前端表单；类型强转出现读/写/读取层三套语义，`bool("false")` 行为已经不一致。
