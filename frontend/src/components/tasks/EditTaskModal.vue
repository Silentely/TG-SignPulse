<script setup lang="ts">
import { ref, watch, useTemplateRef, computed, toRef } from 'vue'
import Modal from '../Modal.vue'
import TaskForm from './TaskForm.vue'
import { updateSignTask } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import type { SignTask, UpdateSignTaskRequest } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'
import { getLocalizedErrorMessage } from '../../lib/types'
import { resolveTaskAccountName } from '../../lib/task-list-map'

const { t } = useI18n()

const props = defineProps<{ isOpen: boolean, task: SignTask }>()
const emit = defineEmits<{ (e: 'close'): void, (e: 'success'): void }>()

const taskFormRef = useTemplateRef<InstanceType<typeof TaskForm>>('taskForm')
const notifyOnFailure = ref(true)
const notifyOnSuccess = ref(true)
const formDirty = ref(false)

const loading = ref(false)
const error = ref('')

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
  guardBeforeUnload: false,
  guardRouteLeave: false,
})

const requestClose = async () => {
  await guardClose(() => {
    formDirty.value = false
    emit('close')
  }, loading.value)
}

watch(() => props.isOpen, (val) => {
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
  const token = getAuthToken()
  if (!token || !props.task) return
  if (!taskFormRef.value?.validateForSubmit()) return

  // 命令式取最新 payload（TaskForm 已去除 update:payload 双通道，保存路径直接读取）
  const body = taskFormRef.value.buildUpdatePatch() as UpdateSignTaskRequest
  const notifications: UpdateSignTaskRequest = {}
  if (notifyOnFailure.value !== (props.task.notify_on_failure ?? true)) notifications.notify_on_failure = notifyOnFailure.value
  if (notifyOnSuccess.value !== (props.task.notify_on_success ?? true)) notifications.notify_on_success = notifyOnSuccess.value

  loading.value = true
  error.value = ''
  try {
    // Resolve account_name: use direct value, skip wildcard, fallback to account_names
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
    taskFormRef.value?.markClean?.()
    formDirty.value = false
    emit('success')
    emit('close')
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('taskModal.saveFailed'))
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <Modal :isOpen="isOpen" @close="requestClose" :title="t('taskModal.editTitle')" maxWidthClass="max-w-3xl">
    <template #header-extra>
      <div class="flex flex-wrap items-center gap-x-3 gap-y-1 ml-4">
        <label class="flex items-center gap-1.5 cursor-pointer" :title="t('taskForm.notifyChannelHint')">
          <input type="checkbox" v-model="notifyOnFailure" class="ui-checkbox">
          <span class="text-xs font-medium text-[var(--sp-text-secondary)]">{{ t('taskForm.notifyOnFailure') }}</span>
        </label>
        <label class="flex items-center gap-1.5 cursor-pointer" :title="t('taskForm.notifyChannelHint')">
          <input type="checkbox" v-model="notifyOnSuccess" class="ui-checkbox">
          <span class="text-xs font-medium text-[var(--sp-text-secondary)]">{{ t('taskForm.notifyOnSuccess') }}</span>
        </label>
      </div>
    </template>

    <div class="space-y-4 px-1">
      <div v-if="error" class="ui-alert-error">
        {{ error }}
      </div>
      
      <TaskForm
        v-if="isOpen && task"
        ref="taskForm"
        :initialTask="task"
        lock-task-name
        @dirty-change="formDirty = $event"
      />
    </div>

    <template #footer>
      <button type="button" @click="requestClose" class="ui-btn-secondary !px-4 !py-2 cursor-pointer">{{ t('common.cancel') }}</button>
      <button type="button" @click="handleSave" :disabled="loading" class="ui-btn-primary !px-4 !py-2 cursor-pointer">
        {{ loading ? t('common.saving') : t('taskModal.saveChanges') }}
      </button>
    </template>
  </Modal>
</template>
