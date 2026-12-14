<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RefreshCw } from '@lucide/vue'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const {
  isCloneModalOpen,
  cloneForm,
  submittingClone,
  submitClonePlugin,
} = usePluginsCenterContext()

const initialSnapshot = ref('')

watch(isCloneModalOpen, (open) => {
  if (open) {
    initialSnapshot.value = JSON.stringify(cloneForm.value)
  }
})

const isDirty = computed(
  () => isCloneModalOpen.value && initialSnapshot.value !== '' && JSON.stringify(cloneForm.value) !== initialSnapshot.value,
)

const { requestClose } = useFormDirtyGuard({
  isDirty,
  active: isCloneModalOpen,
  guardBeforeUnload: false,
  guardRouteLeave: false,
  getPrompt: () => ({
    title: t('common.discardChanges'),
    message: t('settings.pluginsCloneDiscardConfirm'),
    confirmText: t('common.discardChanges'),
    cancelText: t('common.cancel'),
    danger: true,
  }),
})

const handleClose = () => {
  void requestClose(() => {
    isCloneModalOpen.value = false
  }, submittingClone.value)
}
</script>

<template>
  <Modal
    :is-open="isCloneModalOpen"
    :title="t('settings.pluginsCloneTitle')"
    size="md"
    :busy="submittingClone"
    :close-on-backdrop="!submittingClone && !isDirty"
    @close="handleClose"
    @shortcut-submit="submitClonePlugin"
  >
    <form id="plugin-clone-form" class="space-y-4 text-xs" @submit.prevent="submitClonePlugin">
      <div class="space-y-1">
        <label for="plugin-clone-new-name" class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCloneNewName') }}
        </label>
        <input
          id="plugin-clone-new-name"
          v-model="cloneForm.new_name"
          type="text"
          class="ui-input !h-8 !text-xs !px-2.5 w-full font-mono"
          placeholder="my_custom_plugin"
          required
        />
      </div>
      <div class="space-y-1">
        <label for="plugin-clone-desc" class="font-medium text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsCloneDesc') }}
        </label>
        <input
          id="plugin-clone-desc"
          v-model="cloneForm.description"
          type="text"
          class="ui-input !h-8 !text-xs !px-2.5 w-full"
        />
      </div>
    </form>

    <template #footer>
      <button
        type="button"
        class="ui-btn-secondary !py-1.5 !px-3 !text-xs cursor-pointer"
        :disabled="submittingClone"
        @click="handleClose"
      >
        {{ t('common.cancel') }}
      </button>
      <button
        type="submit"
        form="plugin-clone-form"
        class="ui-btn-primary !py-1.5 !px-3.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
        :disabled="submittingClone"
      >
        <RefreshCw v-if="submittingClone" class="w-3 h-3 animate-spin" />
        <span>{{ t('common.confirm') }}</span>
      </button>
    </template>
  </Modal>
</template>
