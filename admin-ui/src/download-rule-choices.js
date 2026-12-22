// 下载流程规则的取值选项（与后端 media_rules.py 的 DOWNLOAD_BACKENDS / MOVE_ACTIONS 同源口径）。
// 只在 DownloadFlowRulesEditor 里用；改取值要同时改后端 constants（verify_rule_config 会断言两边一致）。
export const BACKEND_OPTIONS = [
  { value: 'cd2', label: '115（CloudDrive2 离线）' },
  { value: 'pikpak', label: 'PikPak（pikpaktui）' },
]
export const BACKEND_VALUES = BACKEND_OPTIONS.map(option => option.value)

export const ACTION_OPTIONS = [
  { value: 'move', label: '移动（到达后删除源）' },
  { value: 'copy', label: '复制（保留源文件）' },
]
export const ACTION_VALUES = ACTION_OPTIONS.map(option => option.value)

// 「来源网盘」勾选框的短标签（与 BACKEND_OPTIONS 同值）
export const SOURCE_LABELS = { cd2: '115/CD2', pikpak: 'PikPak' }
