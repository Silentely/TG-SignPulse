<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { BookOpen, Plus, Layers, Gauge, BarChart3 } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import { useConfirm } from '../../composables/useConfirm'
import { useToast } from '../../composables/useToast'
import { useAuthStore } from '../../stores/auth'
import { getLocalizedErrorMessage } from '../../lib/types'
import {
  listDataDicts,
  getDataDict,
  saveDataDict,
  deleteDataDict,
  sampleDataDictEntry,
  listBuiltinDataDicts,
  createDataDictFromBuiltin,
  getDataDictStats,
  type DataDictMeta,
  type BuiltinDataDictMeta,
  type DataDictStats,
} from '../../lib/api/data-dict'
import DataDictBuiltinPanel from './DataDictBuiltinPanel.vue'
import DataDictListPanel from './DataDictListPanel.vue'
import DataDictEditorModal from './DataDictEditorModal.vue'
import DataDictSampleModal from './DataDictSampleModal.vue'

const { t } = useI18n()
const { confirm } = useConfirm()
const { success, error } = useToast()
const authStore = useAuthStore()

const loading = ref(false)
const dicts = ref<DataDictMeta[]>([])
const builtins = ref<BuiltinDataDictMeta[]>([])
const builtinsLoading = ref(false)
const creatingBuiltin = ref('')

/** 使用统计（接口失败时保持 null，UI 降级为「—」） */
const stats = ref<DataDictStats | null>(null)
const statsLoading = ref(false)

/** 累计词条总数（来自已加载字典列表） */
const totalEntries = computed(() =>
  (Array.isArray(dicts.value) ? dicts.value : []).reduce(
    (sum, dict) => sum + (Number(dict.count) || 0),
    0,
  ),
)
/** 从未被抽取过的字典数量 */
const unusedDictCount = computed(() => {
  if (!stats.value) return 0
  return (Array.isArray(dicts.value) ? dicts.value : []).filter(
    (dict) => !stats.value?.dicts?.[dict.name]?.count,
  ).length
})

// Modal / Drawer state
const showModal = ref(false)
const isEditing = ref(false)
const saving = ref(false)
const formName = ref('')
const formRemark = ref('')
const formEntries = ref('')
const formError = ref('')

// Sample Preview state
const showSampleModal = ref(false)
const sampleDictName = ref('')
const sampleMode = ref<'random' | 'round_robin'>('random')
const sampleResult = ref('')
const sampling = ref(false)

const loadDicts = async () => {
  const token = authStore.token
  if (!token) return
  loading.value = true
  try {
    dicts.value = await listDataDicts(token)
  } catch (err: unknown) {
    error(getLocalizedErrorMessage(err, t, t('common.loadFailed')))
  } finally {
    loading.value = false
  }
}

const loadStats = async () => {
  const token = authStore.token
  if (!token) return
  statsLoading.value = true
  try {
    stats.value = await getDataDictStats(token)
  } catch {
    // 统计失败不阻塞字典管理，指标降级显示
    stats.value = null
  } finally {
    statsLoading.value = false
  }
}

const loadBuiltins = async () => {
  const token = authStore.token
  if (!token) return
  builtinsLoading.value = true
  try {
    const list = await listBuiltinDataDicts(token)
    builtins.value = Array.isArray(list) ? list : []
  } catch (err: unknown) {
    error(getLocalizedErrorMessage(err, t, t('common.loadFailed')))
  } finally {
    builtinsLoading.value = false
  }
}

const handleCreateFromBuiltin = async (name: string) => {
  const token = authStore.token
  if (!token) return
  creatingBuiltin.value = name
  try {
    await createDataDictFromBuiltin(token, name)
    success(t('settings.dataDictBuiltinCreateSuccess', { name }))
    await Promise.all([loadDicts(), loadBuiltins(), loadStats()])
  } catch (err: unknown) {
    error(getLocalizedErrorMessage(err, t, t('common.loadFailed')))
  } finally {
    creatingBuiltin.value = ''
  }
}

const openCreateModal = () => {
  isEditing.value = false
  formName.value = ''
  formRemark.value = ''
  formEntries.value = ''
  formError.value = ''
  showModal.value = true
}

const openEditModal = async (name: string) => {
  const token = authStore.token
  if (!token) return
  isEditing.value = true
  formName.value = name
  formRemark.value = ''
  formEntries.value = ''
  formError.value = ''
  showModal.value = true
  saving.value = true

  try {
    const detail = await getDataDict(token, name)
    formRemark.value = detail.remark || ''
    formEntries.value = (detail.entries || []).join('\n')
  } catch (err: unknown) {
    error(getLocalizedErrorMessage(err, t, t('common.loadFailed')))
    showModal.value = false
  } finally {
    saving.value = false
  }
}

const handleSave = async () => {
  const token = authStore.token
  if (!token) return

  const trimmedName = formName.value.trim()
  if (!trimmedName) {
    formError.value = t('settings.dataDictNamePlaceholder')
    return
  }
  if (!/^[a-zA-Z0-9_-]+$/.test(trimmedName)) {
    formError.value = t('settings.dataDictNamePlaceholder')
    return
  }
  if (trimmedName.startsWith('_')) {
    formError.value = t('apiErrors.RESERVED_DICT_NAME')
    return
  }

  const lines = formEntries.value
    .split('\n')
    .map((s) => s.trim())
    .filter(Boolean)

  if (lines.length === 0) {
    formError.value = t('settings.dataDictEntriesPlaceholder')
    return
  }

  saving.value = true
  formError.value = ''
  try {
    await saveDataDict(token, {
      name: trimmedName,
      remark: formRemark.value.trim(),
      entries: lines,
    })
    success(t('settings.dataDictSaveSuccess'))
    showModal.value = false
    await Promise.all([loadDicts(), loadBuiltins(), loadStats()])
  } catch (err: unknown) {
    formError.value = getLocalizedErrorMessage(err, t, t('settings.saveFailed'))
  } finally {
    saving.value = false
  }
}

const handleDelete = async (name: string) => {
  const ok = await confirm({
    title: t('common.delete'),
    message: t('settings.dataDictDeleteConfirm', { name }),
    confirmText: t('common.delete'),
    danger: true,
  })
  if (!ok) return

  const token = authStore.token
  if (!token) return

  loading.value = true
  try {
    await deleteDataDict(token, name)
    success(t('settings.dataDictDeleteSuccess'))
    await Promise.all([loadDicts(), loadBuiltins(), loadStats()])
  } catch (err: unknown) {
    error(getLocalizedErrorMessage(err, t, t('tasks.deleteFailed')))
  } finally {
    loading.value = false
  }
}

let sampleSeq = 0

const openSampleModal = (name: string) => {
  sampleSeq++
  sampleDictName.value = name
  sampleMode.value = 'random'
  sampleResult.value = ''
  showSampleModal.value = true
  runSample()
}

const runSample = async () => {
  const token = authStore.token
  if (!token || !sampleDictName.value) return

  const seq = ++sampleSeq
  sampling.value = true
  try {
    const res = await sampleDataDictEntry(token, sampleDictName.value, sampleMode.value)
    if (seq !== sampleSeq || !showSampleModal.value) return
    sampleResult.value = res.entry
  } catch (err: unknown) {
    if (seq !== sampleSeq || !showSampleModal.value) return
    error(getLocalizedErrorMessage(err, t, t('tasks.triggerFailed')))
  } finally {
    if (seq === sampleSeq) {
      sampling.value = false
    }
  }
}

onMounted(() => {
  loadDicts()
  loadBuiltins()
  loadStats()
})
</script>

<template>
  <section class="ui-card p-6">
    <div class="mb-6 border-b border-[var(--sp-border)] pb-3 flex items-center justify-between gap-3">
      <div class="flex items-start gap-3 min-w-0">
        <span class="ui-section-icon" aria-hidden="true">
          <BookOpen class="w-3.5 h-3.5" />
        </span>
        <div class="min-w-0">
          <h2 class="text-base font-medium text-[var(--sp-text)] font-semibold">
            {{ t('settings.dataDict') }}
          </h2>
          <p class="text-[10px] text-[var(--sp-text-muted)] mt-1">
            {{ t('settings.dataDictDesc') }}
          </p>
        </div>
      </div>
      <button
        type="button"
        class="ui-btn-primary !px-2.5 !py-1.5 !text-xs flex items-center gap-1.5 shrink-0"
        @click="openCreateModal"
      >
        <Plus class="w-3.5 h-3.5" />
        <span>{{ t('settings.dataDictAdd') }}</span>
      </button>
    </div>

    <div class="grid grid-cols-1 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-5 lg:gap-6 items-start">
      <!-- 左栏：使用概览 + 内置字典 -->
      <div class="min-w-0 space-y-4">
        <div class="grid grid-cols-3 gap-2">
          <div class="p-2.5 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] min-w-0">
            <div class="flex items-center gap-1 text-[10px] text-[var(--sp-text-muted)]">
              <BarChart3 class="w-3 h-3 shrink-0" aria-hidden="true" />
              <span class="truncate">{{ t('settings.dataDictStatsDicts') }}</span>
            </div>
            <div class="mt-1 text-base font-semibold text-[var(--sp-text)] tabular-nums">{{ dicts.length || 0 }}</div>
          </div>
          <div class="p-2.5 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] min-w-0">
            <div class="flex items-center gap-1 text-[10px] text-[var(--sp-text-muted)]">
              <Layers class="w-3 h-3 shrink-0" aria-hidden="true" />
              <span class="truncate">{{ t('settings.dataDictStatsEntries') }}</span>
            </div>
            <div class="mt-1 text-base font-semibold text-[var(--sp-text)] tabular-nums">{{ totalEntries }}</div>
          </div>
          <div class="p-2.5 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] min-w-0">
            <div class="flex items-center gap-1 text-[10px] text-[var(--sp-text-muted)]">
              <Gauge class="w-3 h-3 shrink-0" aria-hidden="true" />
              <span class="truncate">{{ t('settings.dataDictStatsDraws') }}</span>
            </div>
            <div class="mt-1 text-base font-semibold text-[var(--sp-text)] tabular-nums">
              <span v-if="stats">{{ stats.total }}</span>
              <span v-else-if="statsLoading" class="text-[var(--sp-text-muted)]">…</span>
              <span v-else class="text-[var(--sp-text-muted)]" :title="t('settings.dataDictStatsLoadFailed')">—</span>
            </div>
          </div>
        </div>
        <p v-if="stats && unusedDictCount > 0" class="text-[10px] text-[var(--sp-text-muted)] -mt-1">
          {{ t('settings.dataDictUsageNever') }}: {{ unusedDictCount }}
        </p>

        <DataDictBuiltinPanel
          :builtins="builtins"
          :loading="builtinsLoading"
          :creating-builtin="creatingBuiltin"
          @create="handleCreateFromBuiltin"
        />
      </div>

      <!-- 右栏：我的字典 -->
      <DataDictListPanel
        :dicts="dicts"
        :loading="loading"
        :stats="stats"
        @sample="openSampleModal"
        @edit="openEditModal"
        @delete="handleDelete"
      />
    </div>

    <DataDictEditorModal
      :open="showModal"
      :is-editing="isEditing"
      :saving="saving"
      :name="formName"
      :remark="formRemark"
      :entries="formEntries"
      :form-error="formError"
      @update:name="formName = $event"
      @update:remark="formRemark = $event"
      @update:entries="formEntries = $event"
      @close="showModal = false"
      @save="handleSave"
    />

    <DataDictSampleModal
      :open="showSampleModal"
      :dict-name="sampleDictName"
      :mode="sampleMode"
      :result="sampleResult"
      :sampling="sampling"
      @update:mode="sampleMode = $event"
      @close="showSampleModal = false"
      @sample="runSample"
    />
  </section>
</template>
