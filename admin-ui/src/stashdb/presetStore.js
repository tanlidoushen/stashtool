// 筛选预设的响应式外壳（vue reactive）——存储与纯逻辑在 filterPresets.js。
import { reactive } from 'vue'
import {
  deletePresetFromList,
  findPresetInList,
  loadPresetList,
  persistPresetList,
  presetsOfList,
  savePresetInList,
} from './filterPresets'

export const presetState = reactive({ list: loadPresetList() })

export function presetsOf(kind) {
  return presetsOfList(presetState.list, kind)
}

export function findPreset(kind, rawName) {
  return findPresetInList(presetState.list, kind, rawName)
}

export function savePreset(kind, rawName, data) {
  const result = savePresetInList(presetState.list, kind, rawName, data)
  if (result.ok) {
    presetState.list = result.list
    persistPresetList(presetState.list)
  }
  return { ok: result.ok, message: result.message }
}

export function deletePreset(kind, rawName) {
  const result = deletePresetFromList(presetState.list, kind, rawName)
  if (result.removed) {
    presetState.list = result.list
    persistPresetList(presetState.list)
  }
  return result.removed
}
