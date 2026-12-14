<script setup lang="ts">
import { computed, ref, watch, useId } from 'vue'
import { AlertTriangle } from '@lucide/vue'
import { useConfirm } from '../composables/useConfirm'
import { useI18n } from '../composables/useI18n'
import Modal from './Modal.vue'

const { state, accept, cancel } = useConfirm()
const { t } = useI18n()

const matchInput = ref('')
const msgId = `confirm-msg-${useId()}`

watch(
  () => [state.value.open, state.value.title, state.value.requireMatchText] as const,
  ([open]) => {
    if (open) {
      matchInput.value = ''
    }
  }
)

const matchRequired = computed(() => Boolean(state.value.requireMatchText))
const canConfirm = computed(() => {
  if (state.value.loading) return false
  if (!state.value.requireMatchText) return true
  return matchInput.value.trim() === state.value.requireMatchText.trim()
})

const initialFocusSelector = computed(() => {
  if (state.value.requireMatchText) return '[data-confirm-input]'
  if (state.value.danger) return '[data-confirm-cancel]'
  return '[data-confirm-ok]'
})
</script>

<template>
  <Modal
    :isOpen="state.open"
    :title="state.title"
    role="alertdialog"
    :ariaDescribedBy="msgId"
    size="sm"
    zIndexClass="z-[150]"
    :busy="state.loading"
    :closeOnBackdrop="!state.loading"
    :initialFocusSelector="initialFocusSelector"
    @close="cancel"
  >
    <div class="space-y-3">
      <div class="flex gap-3.5 items-start">
        <div
          v-if="state.danger"
          class="shrink-0 w-9 h-9 rounded-[var(--sp-radius)] flex items-center justify-center border border-[var(--sp-danger)]/30 bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)]"
          aria-hidden="true"
        >
          <AlertTriangle class="w-4 h-4" />
        </div>
        <p :id="msgId" class="text-sm text-[var(--sp-text-secondary)] leading-relaxed whitespace-pre-wrap break-words">
          {{ state.message }}
        </p>
      </div>

      <div v-if="matchRequired" class="space-y-1.5 pt-1">
        <label class="ui-label" :for="`${msgId}-match`">
          {{ state.requireMatchLabel || t('common.typeToConfirm', { text: state.requireMatchText }) }}
        </label>
        <input
          :id="`${msgId}-match`"
          v-model="matchInput"
          data-confirm-input
          type="text"
          class="ui-input font-mono !text-xs"
          :placeholder="state.requireMatchText"
          :disabled="state.loading"
          autocomplete="off"
          @keydown.enter.prevent="canConfirm && accept()"
        />
      </div>

      <p v-if="state.error" role="alert" class="ui-alert-error">
        {{ state.error }}
      </p>
    </div>

    <template #footer>
      <button
        type="button"
        data-confirm-cancel
        class="ui-btn-secondary !px-4 !py-2 cursor-pointer"
        :disabled="state.loading"
        @click="cancel"
      >
        {{ state.cancelText || t('common.cancel') }}
      </button>
      <button
        type="button"
        data-confirm-ok
        class="!px-4 !py-2 cursor-pointer inline-flex items-center gap-1.5"
        :class="state.danger ? 'ui-btn-danger' : 'ui-btn-primary'"
        :disabled="!canConfirm"
        @click="accept"
      >
        <span v-if="state.loading" class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
        {{ state.confirmText || t('common.confirm') }}
      </button>
    </template>
  </Modal>
</template>
