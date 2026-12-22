<script setup>
// 列表分页条：下载任务 / 刮削队列共用。
// 台账永久保留、只会越积越多，所以两页都必须分页（一个页面不要塞太多行）。
const props = defineProps({
  page: { type: Number, default: 1 },
  pages: { type: Number, default: 1 },
  total: { type: Number, default: 0 },
  pageSize: { type: Number, default: 20 },
  disabled: { type: Boolean, default: false },
})
const emit = defineEmits(['update:page', 'update:pageSize'])

function go(target) {
  if (props.disabled) return
  const next = Math.min(Math.max(1, target), Math.max(1, props.pages))
  if (next !== props.page) emit('update:page', next)
}
function changeSize(event) {
  const size = Number(event.target.value || 20)
  if (size && size !== props.pageSize) emit('update:pageSize', size)
}
</script>

<template>
  <div class="pager">
    <span class="pager-info muted">
      共 <b>{{ total }}</b> 条 · 第 {{ page }} / {{ pages }} 页
    </span>
    <div class="pager-ctrl">
      <button class="btn clib-mini" :disabled="disabled || page <= 1" title="第一页" @click="go(1)">首页</button>
      <button class="btn clib-mini" :disabled="disabled || page <= 1" title="上一页" @click="go(page - 1)">上一页</button>
      <button class="btn clib-mini" :disabled="disabled || page >= pages" title="下一页" @click="go(page + 1)">下一页</button>
      <button class="btn clib-mini" :disabled="disabled || page >= pages" title="最后一页" @click="go(pages)">末页</button>
      <select class="pager-size" :value="pageSize" :disabled="disabled" @change="changeSize">
        <option :value="10">10 条</option>
        <option :value="20">20 条</option>
        <option :value="50">50 条</option>
        <option :value="100">100 条</option>
      </select>
    </div>
  </div>
</template>

<style scoped>
.pager {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  gap: 10px; padding: 10px 2px 2px; border-top: 1px solid var(--border); margin-top: 4px;
}
.pager-info { font-size: 12px; }
.pager-info b { color: var(--fg); font-weight: 600; }
.pager-ctrl { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; flex: none; }
.pager-ctrl .btn { flex: none; white-space: nowrap; }
/* 全局 `select { width: 100% }` 会把下拉撑成一大条并挤到第二行，这里显式收窄 */
.pager-size {
  width: auto; min-width: 84px; flex: none;
  border: 1px solid var(--border); border-radius: 8px; background: var(--surface);
  color: var(--fg); padding: 3px 6px; font-size: 12px; font-family: inherit; min-height: 0;
}
@media (max-width: 720px) {
  .pager { justify-content: center; }
  .pager-ctrl { width: 100%; justify-content: center; }
  .pager-ctrl .btn { flex: 1 1 auto; justify-content: center; }
}
</style>
