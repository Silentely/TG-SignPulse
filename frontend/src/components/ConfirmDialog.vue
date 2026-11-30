<script setup lang="ts">
import { AlertTriangle } from 'lucide-vue-next'
import { useConfirm } from '../composables/useConfirm'
import { useI18n } from '../composables/useI18n'
import Modal from './Modal.vue'

const { state, accept, cancel } = useConfirm()
const { t } = useI18n()
</script>

<template>
  <Modal
    :isOpen="state.open"
    :title="state.title"
    maxWidthClass="max-w-sm"
    zIndexClass="z-[150]"
    @close="cancel"
  >
    <div class="flex gap-3.5 items-start">
      <div
        v-if="state.danger"
        class="shrink-0 w-9 h-9 rounded-[var(--sp-radius)] flex items-center justify-center border border-[var(--sp-danger)]/30 bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)]"
        aria-hidden="true"
      >
        <AlertTriangle class="w-4 h-4" />
      </div>
      <p class="text-sm text-[var(--sp-text-secondary)] leading-relaxed whitespace-pre-wrap break-words">
        {{ state.message }}
      </p>
    </div>

    <template #footer>
      <button
        type="button"
        class="ui-btn-secondary !px-4 !py-2 cursor-pointer"
        @click="cancel"
      >
        {{ state.cancelText || t('common.cancel') }}
      </button>
      <button
        type="button"
        class="!px-4 !py-2 cursor-pointer"
        :class="state.danger ? 'ui-btn-danger' : 'ui-btn-primary'"
        @click="accept"
      >
        {{ state.confirmText || t('common.confirm') }}
      </button>
    </template>
  </Modal>
</template>
