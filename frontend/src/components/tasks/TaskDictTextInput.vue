<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from '../../composables/useI18n'
import { useAuthStore } from '../../stores/auth'
import {
  listBuiltinDataDicts,
  listDataDicts,
  type BuiltinDataDictMeta,
  type DataDictMeta,
} from '../../lib/api/data-dict'
import TaskDictPickerModal from './TaskDictPickerModal.vue'

const value = defineModel<string>({ required: true })
const { t } = useI18n()
const auth = useAuthStore()

let settingsHref = '/settings?section=dict'
try {
  const router = useRouter()
  if (router) {
    settingsHref = router.resolve({ name: 'settings', query: { section: 'dict' } }).href
  }
} catch {
  settingsHref = '/settings?section=dict'
}

const input = ref<HTMLInputElement>()
const trigger = ref<HTMLButtonElement>()
const open = ref(false)
const loading = ref(false)
const dictionaries = ref<DataDictMeta[]>()
const availablePresets = ref<BuiltinDataDictMeta[]>([])
const validNames = ref<Set<string>>()
const failed = ref(false)

const tags = computed(() => Array.from(
  (value.value || '').matchAll(/\{dict:([a-zA-Z0-9_-]+)(?::(random|round_robin))?\}/g),
  ([, name, mode]) => ({
    name,
    mode: mode || 'random',
    deleted: Boolean(validNames.value && !validNames.value.has(name)),
  }),
))

let loadSeq = 0
async function loadDictionaries(token: string | null) {
  const seq = ++loadSeq
  failed.value = false
  loading.value = true
  dictionaries.value = undefined
  availablePresets.value = []
  validNames.value = undefined
  if (!token) {
    if (seq === loadSeq) {
      failed.value = true
      loading.value = false
    }
    return
  }
  try {
    const [items, presets] = await Promise.all([
      listDataDicts(token),
      listBuiltinDataDicts(token),
    ])
    if (seq !== loadSeq) return
    const itemList = Array.isArray(items) ? items : []
    const presetList = Array.isArray(presets) ? presets : []
    const itemNames = new Set(itemList.map(item => item.name))
    dictionaries.value = itemList
    availablePresets.value = presetList.filter(preset => !preset.exists && !itemNames.has(preset.name))
    validNames.value = new Set([...itemList, ...presetList].map(item => item.name))
  } catch {
    if (seq === loadSeq) failed.value = true
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

watch([() => auth.token, open, () => tags.value.length > 0], ([token, visible, referenced], previous, cleanup) => {
  if (!visible && (!referenced || (previous[0] === token && dictionaries.value))) return
  cleanup(() => { loadSeq++ })
  void loadDictionaries(token)
}, { immediate: true })

function reload() {
  void loadDictionaries(auth.token)
}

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
    <input
      ref="input"
      v-model="value"
      :aria-label="t('taskForm.inputText')"
      :placeholder="t('taskForm.textPlaceholder')"
      class="ui-input !h-9 !text-xs !px-2 min-w-0 flex-1 basis-32"
    />
    <button
      ref="trigger"
      type="button"
      class="ui-btn-secondary !h-9 !text-xs !px-2.5 shrink-0 whitespace-nowrap cursor-pointer"
      @click="showPicker"
    >
      {{ t('taskForm.dictPicker') }}
    </button>
  </div>
  <div v-if="tags.length" class="mt-1.5 flex flex-wrap gap-1.5 text-xs">
    <span
      v-for="(tag, index) in tags"
      :key="index"
      class="ui-badge !whitespace-normal break-words"
      :class="tag.deleted ? 'ui-badge-error' : 'ui-badge-neutral'"
      :data-deleted="tag.deleted ? 'true' : undefined"
    >
      {{ tag.name }} · {{ t('taskForm.' + tag.mode) }}<template v-if="tag.deleted"> · {{ t('taskForm.dictDeleted') }}</template>
    </span>
    <span v-if="failed" role="alert" class="text-xs text-[var(--sp-danger-text)]">{{ t('taskForm.dictError') }}</span>
  </div>
  <TaskDictPickerModal
    v-if="open"
    :items="dictionaries"
    :presets="availablePresets"
    :loading="loading"
    :failed="failed"
    :settings-href="settingsHref"
    @close="closePicker"
    @insert="insert"
    @retry="reload"
  />
</template>
