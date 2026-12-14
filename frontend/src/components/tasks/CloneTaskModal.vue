<script setup lang="ts">
import { ref, watch, computed, toRef } from 'vue'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'

const props = defineProps<{
  isOpen: boolean
  sourceName: string
  busy?: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'submit', newName: string): void
}>()

const { t } = useI18n()
const cloneName = ref('')
const initialCloneName = ref('')
const nameError = ref('')

const isDirty = computed(() => props.isOpen && cloneName.value !== initialCloneName.value)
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

watch(
  () => [props.isOpen, props.sourceName] as const,
  ([open, name]) => {
    if (open) {
      const next = name ? `${name}_copy` : ''
      cloneName.value = next
      initialCloneName.value = next
      nameError.value = ''
    }
  },
  { immediate: true },
)

watch(cloneName, () => {
  if (nameError.value) nameError.value = ''
})

const requestClose = async () => {
  await guardClose(() => emit('close'), Boolean(props.busy))
}

const handleSubmit = () => {
  if (props.busy) return
  const trimmed = cloneName.value.trim()
  if (!trimmed) {
    nameError.value = t('tasks.cloneNameRequired')
    return
  }
  emit('submit', trimmed)
}
</script>

<template>
  <Modal
    :isOpen="isOpen"
    :title="t('tasks.cloneTitle')"
    size="sm"
    :busy="busy"
    :close-on-backdrop="!busy && !isDirty"
    @close="requestClose"
    @shortcut-submit="handleSubmit"
  >
    <div class="space-y-3">
      <p class="text-xs text-[var(--sp-text-muted)]">
        {{ t('tasks.cloneFrom', { name: sourceName || '' }) }}
      </p>
      <div class="space-y-1.5">
        <label class="ui-label" for="clone-task-name">{{ t('tasks.cloneName') }}</label>
        <input
          id="clone-task-name"
          v-model="cloneName"
          type="text"
          class="ui-input"
          autocomplete="off"
          @keyup.enter="handleSubmit"
        >
        <p v-if="nameError" class="text-[11px] text-[var(--sp-danger-text)]">
          {{ nameError }}
        </p>
      </div>
    </div>
    <template #footer>
      <button type="button" class="ui-btn-secondary !px-4 !py-2 cursor-pointer" :disabled="busy" @click="requestClose">
        {{ t('common.cancel') }}
      </button>
      <button type="button" class="ui-btn-primary !px-4 !py-2 cursor-pointer inline-flex items-center gap-1.5" :disabled="busy" @click="handleSubmit">
        <span v-if="busy" class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
        {{ busy ? t('tasks.cloning') : t('tasks.clone') }}
      </button>
    </template>
  </Modal>
</template>
