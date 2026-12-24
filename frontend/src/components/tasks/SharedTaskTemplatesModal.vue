<script setup lang="ts">
import { computed, nextTick, ref, toRef, watch } from 'vue'
import Modal from '../Modal.vue'
import PageRetry from '../PageRetry.vue'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import {
  duplicateTaskTemplate,
  exportTaskTemplate,
  importTaskTemplate,
  listTaskTemplates,
  listTemplateTaskReferences,
  updateTaskTemplate,
  type TaskTemplate,
  type TemplateTaskReference,
} from '../../lib/api/task-templates'
import { useLatestResponseGuard } from '../../lib/latest-response'
import { notifyApiError } from '../../lib/notify'

const props = defineProps<{ isOpen: boolean }>()
const emit = defineEmits<{ close: []; saved: [] }>()

const { t } = useI18n()
const toast = useToast()
const responseGuard = useLatestResponseGuard()
const templates = ref<TaskTemplate[]>([])
const selected = ref<TaskTemplate | null>(null)
const references = ref<TemplateTaskReference[]>([])
const loading = ref(false)
const loadFailed = ref(false)
const busy = ref(false)
const name = ref('')
const description = ref('')
const fieldsJson = ref('')
const validationError = ref('')
const warnings = ref<string[]>([])
const editorHeading = ref<HTMLElement | null>(null)
const showImportPanel = ref(false)
const importJsonText = ref('')
const importError = ref('')

const formatFields = (template: TaskTemplate) => JSON.stringify(template.fields ?? {}, null, 2)

const parsedFieldsState = computed<{ valid: boolean; data: Record<string, unknown> | null }>(() => {
  try {
    const parsed: unknown = JSON.parse(fieldsJson.value)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { valid: false, data: null }
    }
    return { valid: true, data: parsed as Record<string, unknown> }
  } catch {
    return { valid: false, data: null }
  }
})

const changedFieldKeys = computed<string[]>(() => {
  if (!selected.value || !parsedFieldsState.value.valid || !parsedFieldsState.value.data) return []
  const orig = (selected.value.fields ?? {}) as Record<string, unknown>
  const next = parsedFieldsState.value.data
  const keys = new Set([...Object.keys(orig), ...Object.keys(next)])
  const diff: string[] = []
  for (const key of keys) {
    if (JSON.stringify(orig[key]) !== JSON.stringify(next[key])) {
      diff.push(key)
    }
  }
  return diff
})

const formatJsonInput = () => {
  if (!parsedFieldsState.value.valid || !parsedFieldsState.value.data) return
  fieldsJson.value = JSON.stringify(parsedFieldsState.value.data, null, 2)
}
const isDirty = computed(() => Boolean(selected.value && (
  selected.value.name !== name.value ||
  selected.value.description !== description.value ||
  formatFields(selected.value) !== fieldsJson.value
)))
const { requestClose } = useFormDirtyGuard({
  isDirty,
  active: toRef(props, 'isOpen'),
  getPrompt: () => ({
    title: t('taskModal.unsavedTitle'),
    message: t('taskModal.unsavedMessage'),
    confirmText: t('taskModal.discardChanges'),
    cancelText: t('common.cancel'),
  }),
})

async function load() {
  const template = selected.value
  const sequence = responseGuard.next()
  loading.value = true
  loadFailed.value = false
  try {
    if (template) {
      const result = await listTemplateTaskReferences(template.id)
      if (responseGuard.isCurrent(sequence)) references.value = result
    } else {
      const result = await listTaskTemplates()
      if (responseGuard.isCurrent(sequence)) templates.value = result
    }
  } catch {
    if (responseGuard.isCurrent(sequence)) loadFailed.value = true
  } finally {
    if (responseGuard.isCurrent(sequence)) loading.value = false
  }
  if (template && responseGuard.isCurrent(sequence) && !loadFailed.value) {
    await nextTick()
    editorHeading.value?.focus()
  }
}

watch(() => props.isOpen, (open) => {
  if (open) {
    selected.value = null
    void load()
  } else {
    responseGuard.invalidate()
  }
}, { immediate: true })

function setDraft(template: TaskTemplate) {
  selected.value = template
  name.value = template.name
  description.value = template.description
  fieldsJson.value = formatFields(template)
  validationError.value = ''
}

function edit(template: TaskTemplate) {
  warnings.value = []
  setDraft(template)
  void load()
}

function back() {
  void requestClose(() => {
    responseGuard.invalidate()
    loading.value = false
    loadFailed.value = false
    selected.value = null
  }, busy.value)
}

async function duplicate(template: TaskTemplate) {
  if (busy.value) return
  busy.value = true
  try {
    const copy = await duplicateTaskTemplate(template.id)
    templates.value.push(copy)
    edit(copy)
  } catch (error) {
    notifyApiError(error, 'sharedTemplates.duplicateFailed')
  } finally {
    busy.value = false
  }
}

async function exportTemplate(template: TaskTemplate) {
  if (busy.value) return
  busy.value = true
  try {
    const exported = await exportTaskTemplate(template.id)
    const text = JSON.stringify(exported, null, 2)
    if (navigator?.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      toast.success(t('sharedTemplates.exportCopied'))
    } else {
      importJsonText.value = text
      showImportPanel.value = true
      toast.info(t('sharedTemplates.exportFallback'))
    }
  } catch (error) {
    notifyApiError(error, 'sharedTemplates.exportFailed')
  } finally {
    busy.value = false
  }
}

async function submitImportTemplate() {
  if (busy.value) return
  importError.value = ''
  let parsed: unknown
  try {
    parsed = JSON.parse(importJsonText.value)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new Error()
    }
  } catch {
    importError.value = t('sharedTemplates.importInvalidJson')
    return
  }

  busy.value = true
  try {
    const created = await importTaskTemplate(parsed as Record<string, unknown>)
    templates.value.push(created)
    importJsonText.value = ''
    showImportPanel.value = false
    toast.success(t('sharedTemplates.importSuccess'))
  } catch (error) {
    notifyApiError(error, 'sharedTemplates.importFailed')
  } finally {
    busy.value = false
  }
}

async function save() {
  const template = selected.value
  if (!template || busy.value || loading.value || loadFailed.value || !isDirty.value) return

  validationError.value = ''
  if (!name.value.trim()) {
    validationError.value = t('sharedTemplates.nameRequired')
    return
  }

  let fields: Record<string, unknown>
  try {
    const parsed: unknown = JSON.parse(fieldsJson.value)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error()
    fields = parsed as Record<string, unknown>
  } catch {
    validationError.value = t('sharedTemplates.invalidFields')
    return
  }

  busy.value = true
  try {
    const result = await updateTaskTemplate(template.id, {
      name: name.value,
      description: description.value,
      fields,
    })
    templates.value = templates.value.map(item => item.id === template.id ? result.template : item)
    setDraft(result.template)
    warnings.value = result.warnings ?? []
    if (!warnings.value.length) toast.success(t('sharedTemplates.saved'))
    if ((result.synced_tasks?.length ?? 0) > 0) emit('saved')
  } catch (error) {
    notifyApiError(error, 'sharedTemplates.saveFailed')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Modal
    :is-open="isOpen"
    :title="t('sharedTemplates.title')"
    size="xl"
    :busy="busy"
    :close-on-backdrop="!busy && !isDirty"
    @close="requestClose(() => emit('close'), busy)"
    @shortcut-submit="save"
  >
    <p v-if="loading" class="text-sm text-[var(--sp-text-muted)]" role="status">
      {{ t('common.loading') }}
    </p>
    <PageRetry
      v-else-if="loadFailed"
      :message="t(selected ? 'sharedTemplates.referencesFailed' : 'sharedTemplates.listFailed')"
      @retry="load"
    />
    <div v-else-if="selected" class="space-y-4">
      <section class="ui-alert-info p-3 space-y-2" aria-labelledby="shared-template-impact">
        <h4 id="shared-template-impact" ref="editorHeading" tabindex="-1" class="text-sm font-medium">
          {{ t('sharedTemplates.impact', { count: references.length }) }}
        </h4>
        <ul v-if="references.length" class="max-h-40 overflow-y-auto divide-y divide-[var(--sp-border-subtle)] text-sm">
          <li
            v-for="task in references"
            :key="JSON.stringify([task.account_name, task.name])"
            class="flex flex-wrap items-baseline justify-between gap-x-3 py-1.5"
          >
            <span class="break-all font-medium">{{ task.name }}</span>
            <span class="break-all text-xs text-[var(--sp-text-secondary)]">
              {{ task.account_name || task.account_names.join(', ') }} · {{ t(task.enabled ? 'common.enabled' : 'common.disabled') }}
            </span>
          </li>
        </ul>
      </section>
      <form id="shared-template-form" class="space-y-3" @submit.prevent="save">
        <div
          v-if="warnings.length"
          class="ui-card !border-[var(--sp-warning)]/35 !bg-[var(--sp-warning-soft)] p-3 text-sm text-[var(--sp-warning-text)]"
          role="alert"
        >
          <p class="font-medium">{{ t('sharedTemplates.syncWarnings') }}</p>
          <ul class="list-disc pl-5">
            <li v-for="(warning, index) in warnings" :key="index">{{ warning }}</li>
          </ul>
        </div>
        <div>
          <label for="shared-template-name" class="ui-label">{{ t('sharedTemplates.name') }}</label>
          <input id="shared-template-name" v-model="name" class="ui-input" :disabled="busy" />
        </div>
        <div>
          <label for="shared-template-description" class="ui-label">{{ t('sharedTemplates.description') }}</label>
          <input id="shared-template-description" v-model="description" class="ui-input" :disabled="busy" />
        </div>
        <div class="space-y-1.5">
          <div class="flex items-center justify-between gap-2 flex-wrap">
            <label for="shared-template-fields" class="ui-label">{{ t('sharedTemplates.fields') }}</label>
            <div class="flex items-center gap-2 text-[11px]">
              <span
                class="px-1.5 py-0.5 rounded-[var(--sp-radius-sm)] font-medium"
                :class="parsedFieldsState.valid
                  ? 'bg-[var(--sp-success-soft)] text-[var(--sp-success-text)]'
                  : 'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)]'"
              >
                {{ parsedFieldsState.valid ? t('sharedTemplates.jsonValid') : t('sharedTemplates.jsonInvalid') }}
              </span>
              <button
                type="button"
                class="text-[var(--sp-accent-text)] hover:underline disabled:opacity-40 cursor-pointer"
                :disabled="busy || !parsedFieldsState.valid"
                @click="formatJsonInput"
              >
                {{ t('sharedTemplates.formatJson') }}
              </button>
            </div>
          </div>
          <textarea
            id="shared-template-fields"
            v-model="fieldsJson"
            class="ui-input !h-auto py-2 font-mono text-xs"
            rows="6"
            spellcheck="false"
            :disabled="busy"
          />
          <p v-if="parsedFieldsState.valid" class="text-[11px] text-[var(--sp-text-muted)]">
            {{ changedFieldKeys.length
              ? t('sharedTemplates.diffSummary', { fields: changedFieldKeys.join(', ') })
              : t('sharedTemplates.noDiff') }}
          </p>
        </div>
        <p v-if="validationError" class="text-sm text-[var(--sp-danger-text)]" role="alert">{{ validationError }}</p>
      </form>
    </div>
    <div v-else class="space-y-3">
      <div class="flex items-center justify-end">
        <button
          type="button"
          class="ui-btn-secondary !text-xs cursor-pointer"
          :disabled="busy"
          @click="showImportPanel = !showImportPanel; importError = ''"
        >
          {{ showImportPanel ? t('common.cancel') : t('sharedTemplates.importToggle') }}
        </button>
      </div>
      <div
        v-if="showImportPanel"
        class="p-3 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-muted)] space-y-2"
      >
        <textarea
          v-model="importJsonText"
          class="ui-input !h-auto py-2 font-mono text-xs w-full"
          rows="5"
          spellcheck="false"
          :placeholder="t('sharedTemplates.importPlaceholder')"
          :disabled="busy"
        />
        <p v-if="importError" class="text-xs text-[var(--sp-danger-text)]" role="alert">
          {{ importError }}
        </p>
        <div class="flex justify-end">
          <button
            type="button"
            class="ui-btn-primary !text-xs cursor-pointer"
            :disabled="busy || !importJsonText.trim()"
            @click="submitImportTemplate"
          >
            {{ t('sharedTemplates.importSubmit') }}
          </button>
        </div>
      </div>
      <p v-if="!templates.length" class="text-sm text-[var(--sp-text-muted)]">
        {{ t('sharedTemplates.empty') }}
      </p>
      <ul v-else class="divide-y divide-[var(--sp-border-subtle)]">
        <li
          v-for="template in templates"
          :key="template.id"
          class="flex flex-wrap items-center justify-between gap-2 py-3 first:pt-0 last:pb-0"
        >
          <div class="min-w-0 flex-1">
            <p class="break-all text-sm font-medium">{{ template.name }}</p>
            <p v-if="template.description" class="break-all text-xs text-[var(--sp-text-muted)]">{{ template.description }}</p>
          </div>
          <div class="flex flex-wrap gap-2">
            <button
              type="button"
              class="ui-btn-secondary !text-xs"
              :aria-label="t('sharedTemplates.editNamed', { name: template.name })"
              :disabled="busy"
              @click="edit(template)"
            >{{ t('tasks.edit') }}</button>
            <button
              type="button"
              class="ui-btn-secondary !text-xs"
              :aria-label="t('sharedTemplates.exportNamed', { name: template.name })"
              :disabled="busy"
              @click="exportTemplate(template)"
            >{{ t('sharedTemplates.export') }}</button>
            <button
              type="button"
              class="ui-btn-secondary !text-xs"
              :aria-label="t('sharedTemplates.duplicateNamed', { name: template.name })"
              :disabled="busy"
              @click="duplicate(template)"
            >{{ t('sharedTemplates.duplicate') }}</button>
          </div>
        </li>
      </ul>
    </div>
    <template v-if="selected" #footer>
      <button type="button" class="ui-btn-secondary" :disabled="busy" @click="back">
        {{ t('sharedTemplates.back') }}
      </button>
      <button
        v-if="!loading && !loadFailed"
        type="submit"
        form="shared-template-form"
        class="ui-btn-primary inline-flex items-center gap-1.5 cursor-pointer"
        :disabled="busy || !isDirty || !parsedFieldsState.valid"
      >
        <span v-if="busy" class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
        {{ busy ? t('common.processing') : t('common.save') }}
      </button>
    </template>
  </Modal>
</template>
