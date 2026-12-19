<script setup lang="ts">
import { ref, watch, useTemplateRef, computed, toRef, nextTick } from 'vue'
import Modal from '../Modal.vue'
import TaskForm from './TaskForm.vue'
import { updateSignTask } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import type { SignTask, UpdateSignTaskRequest } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'
import { useSectionScrollSpy } from '../../composables/useSectionScrollSpy'
import { getLocalizedErrorMessage } from '../../lib/types'
import { resolveTaskAccountName } from '../../lib/task-list-map'

const { t } = useI18n()
const toast = useToast()

const props = defineProps<{ isOpen: boolean, task: SignTask }>()
const emit = defineEmits<{ (e: 'close'): void, (e: 'success'): void }>()

const taskFormRef = useTemplateRef<InstanceType<typeof TaskForm>>('taskForm')
const errorRef = ref<HTMLElement | null>(null)
const notifyOnFailure = ref(true)
const notifyOnSuccess = ref(true)
const formDirty = ref(false)

const loading = ref(false)
const debugSaving = ref(false)
const busy = computed(() => loading.value || debugSaving.value)
const error = ref('')

const sectionSteps = computed(() => [
  { id: 'task-section-basic', label: t('tasks.stepBasic') },
  { id: 'task-section-target', label: t('tasks.stepTarget') },
  { id: 'task-section-flow', label: t('tasks.stepFlow') },
  { id: 'task-section-notify', label: t('tasks.stepNotify') },
])

const SECTION_IDS = [
  'task-section-basic',
  'task-section-target',
  'task-section-flow',
  'task-section-notify',
] as const
const activeSection = ref<string>(SECTION_IDS[0])
const { start: startScrollSpy, stop: stopScrollSpy } = useSectionScrollSpy(activeSection, SECTION_IDS)

const selectSection = (id: string) => {
  activeSection.value = id
  scrollToSection(id)
}

const scrollToSection = (id: string) => {
  document.getElementById(id)?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
}

watch(
  () => props.isOpen,
  async (open) => {
    stopScrollSpy()
    if (!open) return
    activeSection.value = SECTION_IDS[0]
    await nextTick()
    if (!props.isOpen) return
    startScrollSpy()
  },
  { immediate: true },
)

const scrollToError = async () => {
  await nextTick()
  errorRef.value?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest' })
}

const isDirty = computed(() => {
  const notifDirty =
    notifyOnFailure.value !== (props.task?.notify_on_failure ?? true) ||
    notifyOnSuccess.value !== (props.task?.notify_on_success ?? true)
  return formDirty.value || Boolean(taskFormRef.value?.isDirty) || notifDirty
})

const { requestClose: guardClose } = useFormDirtyGuard({
  isDirty,
  active: toRef(props, 'isOpen'),
  getPrompt: () => ({
    title: t('taskModal.unsavedTitle'),
    message: t('taskModal.unsavedMessage'),
    confirmText: t('taskModal.discardChanges'),
    cancelText: t('common.cancel'),
  }),
  guardBeforeUnload: true,
  guardRouteLeave: true,
})

const requestClose = async () => {
  await guardClose(() => {
    formDirty.value = false
    emit('close')
  }, busy.value)
}

watch(() => props.isOpen, (val) => {
  if (!val) debugSaving.value = false
  if (val && props.task) {
    error.value = ''
    formDirty.value = false
    notifyOnFailure.value = props.task.notify_on_failure ?? true
    notifyOnSuccess.value = props.task.notify_on_success ?? true
  } else if (!val) {
    formDirty.value = false
  }
}, { immediate: true })

const handleSave = async () => {
  if (busy.value) return
  const token = getAuthToken()
  if (!token || !props.task) return
  if (!taskFormRef.value?.validateForSubmit()) {
    scrollToSection(taskFormRef.value?.validationSection ?? 'task-section-basic')
    return
  }

  const body = taskFormRef.value.buildUpdatePatch() as UpdateSignTaskRequest
  const notifications: UpdateSignTaskRequest = {}
  if (notifyOnFailure.value !== (props.task.notify_on_failure ?? true)) notifications.notify_on_failure = notifyOnFailure.value
  if (notifyOnSuccess.value !== (props.task.notify_on_success ?? true)) notifications.notify_on_success = notifyOnSuccess.value

  loading.value = true
  error.value = ''
  try {
    const accountName = resolveTaskAccountName(props.task)
    await updateSignTask(
      token,
      props.task.name,
      {
        ...body,
        ...notifications,
        field_mask: [...(body.field_mask || []), ...Object.keys(notifications)],
      },
      accountName || undefined,
    )
    toast.success(t('tasks.saveSuccess'))
    taskFormRef.value?.markClean?.()
    formDirty.value = false
    emit('success')
    emit('close')
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('taskModal.saveFailed'))
    await scrollToError()
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <Modal
    :isOpen="isOpen"
    :title="t('taskModal.editTitle')"
    maxWidthClass="max-w-3xl"
    :busy="busy"
    :close-on-backdrop="!busy && !isDirty"
    @close="requestClose"
    @shortcut-submit="handleSave"
  >
    <template #subheader>
      <nav class="px-5 py-2 flex items-center gap-1.5 overflow-x-auto custom-scrollbar" :aria-label="t('taskModal.editTitle')">
        <button
          v-for="step in sectionSteps"
          :key="step.id"
          type="button"
          class="px-2.5 py-1 rounded-[var(--sp-radius-sm)] text-[11px] font-medium border whitespace-nowrap transition-colors cursor-pointer"
          :class="
            activeSection === step.id
              ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)] border-[var(--sp-accent)]'
              : 'bg-[var(--sp-surface)] text-[var(--sp-text-secondary)] border-[var(--sp-border)] hover:border-[var(--sp-accent)] hover:text-[var(--sp-accent-text)]'
          "
          :aria-current="activeSection === step.id ? 'true' : undefined"
          @click="selectSection(step.id)"
        >
          {{ step.label }}
        </button>
      </nav>
    </template>

    <div class="space-y-6 px-1">
      <TaskForm
        @debug-task-created="emit('success')"
        @debug-saving="debugSaving = $event"
        v-if="isOpen && task"
        ref="taskForm"
        :initialTask="task"
        lock-task-name
        @dirty-change="formDirty = $event"
      />

      <section id="task-section-notify" class="ui-form-section space-y-2.5">
        <div class="ui-form-step">
          <span class="ui-form-step-num">04</span>
          <span class="ui-form-step-title">{{ t('tasks.stepNotify') }}</span>
        </div>
        <div class="flex flex-wrap gap-4 pt-1">
          <label class="flex items-center gap-2 text-xs text-[var(--sp-text-secondary)] cursor-pointer">
            <input v-model="notifyOnFailure" type="checkbox" class="ui-checkbox" />
            {{ t('taskForm.notifyOnFailure') }}
          </label>
          <label class="flex items-center gap-2 text-xs text-[var(--sp-text-secondary)] cursor-pointer">
            <input v-model="notifyOnSuccess" type="checkbox" class="ui-checkbox" />
            {{ t('taskForm.notifyOnSuccess') }}
          </label>
        </div>
        <p class="text-[10px] text-[var(--sp-text-muted)] leading-relaxed">{{ t('taskForm.notifyChannelHint') }}</p>
      </section>

      <div v-if="error" ref="errorRef" class="ui-alert-error whitespace-pre-wrap" role="alert">
        {{ error }}
      </div>
    </div>

    <template #footer>
      <button type="button" @click="requestClose" :disabled="busy" class="ui-btn-secondary !px-4 !py-2 cursor-pointer">{{ t('common.cancel') }}</button>
      <button
        type="button"
        @click="handleSave"
        :disabled="busy"
        class="ui-btn-primary !px-4 !py-2 cursor-pointer inline-flex items-center gap-1.5"
      >
        <span v-if="loading" class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
        {{ loading ? t('common.saving') : t('taskModal.saveChanges') }}
      </button>
    </template>
  </Modal>
</template>
