<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useI18n } from '../../composables/useI18n'
import { useAuthStore } from '../../stores/auth'
import { listBuiltinDataDicts, listDataDicts, type DataDictMeta } from '../../lib/api/data-dict'
import TaskDictPickerModal from './TaskDictPickerModal.vue'

const value = defineModel<string>({ required: true })
const { t } = useI18n()
const auth = useAuthStore()
const input = ref<HTMLInputElement>()
const trigger = ref<HTMLButtonElement>()
const open = ref(false)
const dictionaries = ref<DataDictMeta[]>()
const validNames = ref<Set<string>>()
const failed = ref(false)
const tags = computed(() => Array.from((value.value || '').matchAll(/\{dict:([a-zA-Z0-9_-]+)(?::(random|round_robin))?\}/g),
  ([, name, mode]) => ({ name, mode: mode || 'random', deleted: validNames.value && !validNames.value.has(name) })))

watch([() => auth.token, open, () => tags.value.length > 0], async ([token, visible, referenced], previous, cleanup) => {
  if (!visible && (!referenced || (previous[0] === token && dictionaries.value))) return
  let stale = false
  cleanup(() => { stale = true })
  failed.value = false
  dictionaries.value = undefined
  validNames.value = undefined
  if (!token) {
    failed.value = true
    return
  }
  try {
    const [items, presets] = await Promise.all([listDataDicts(token), listBuiltinDataDicts(token)])
    if (stale) return
    dictionaries.value = items
    validNames.value = new Set([...items, ...presets].map(item => item.name))
  } catch {
    if (!stale) failed.value = true
  }
}, { immediate: true })

let start = 0
let end = 0
function showPicker() {
  const field = input.value!
  start = field.selectionStart ?? field.value.length
  end = field.selectionEnd ?? start
  open.value = true
}

async function closePicker() {
  open.value = false
  await nextTick()
  trigger.value?.focus()
}

async function insert(macro: string) {
  const text = value.value || ''
  value.value = text.slice(0, start) + macro + text.slice(end)
  open.value = false
  await nextTick()
  input.value?.focus()
  input.value?.setSelectionRange(start + macro.length, start + macro.length)
}
</script>

<template>
  <div class="flex flex-wrap gap-2">
    <input ref="input" v-model="value" :aria-label="t('taskForm.inputText')"
      :placeholder="t('taskForm.textPlaceholder')" class="ui-input !h-9 !text-xs !px-2 min-w-0 flex-1 basis-32" />
    <button ref="trigger" type="button" class="ui-btn-secondary !text-xs !px-2" @click="showPicker">
      {{ t('taskForm.dictPicker') }}
    </button>
  </div>
  <div v-if="tags.length" class="mt-1 flex flex-wrap gap-1 text-xs">
    <span v-for="(tag, index) in tags" :key="index" class="rounded bg-black/5 px-2 py-1 break-all"
      :class="{ 'text-red-500': tag.deleted }">
      {{ tag.name }} · {{ t('taskForm.' + tag.mode) }}
      <template v-if="tag.deleted">· {{ t('taskForm.dictDeleted') }}</template>
    </span>
    <span v-if="failed" role="alert">{{ t('taskForm.dictError') }}</span>
  </div>
  <TaskDictPickerModal v-if="open" :items="dictionaries" :failed="failed" @close="closePicker"
    @insert="insert" @create="$router.push({ name: 'settings', query: { section: 'dict' } })" />
</template>
