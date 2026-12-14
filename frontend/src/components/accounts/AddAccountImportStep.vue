<script setup lang="ts">
import { ref } from 'vue'
import { Upload } from '@lucide/vue'
import { importAccountSession, importAccountSessionFile } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'
import { getErrorCode, getLocalizedErrorMessage, getRawErrorMessage } from '../../lib/types'

const props = defineProps<{
  accountName: string
  proxy: string
  tdataPassword: string
  ensureApiCredentialsValid: () => boolean
  getApiCredentialPayload: () => { api_id?: string; api_hash?: string }
  onImportSuccess: (token: string) => Promise<void>
}>()

const emit = defineEmits<{
  (e: 'update:accountName', value: string): void
  (e: 'update:tdataPassword', value: string): void
  (e: 'update:loading', value: boolean): void
  (e: 'update:error', value: string): void
  (e: 'update:activeSession', value: boolean): void
}>()

const { t } = useI18n()

const importSubtype = ref<'file' | 'string'>('file')
const selectedFile = ref<File | null>(null)
const selectedFileName = ref('')
const sessionContent = ref('')
const forceOverwrite = ref(false)
const highlightTdataPassword = ref(false)
const isDragging = ref(false)
const tdataPasswordInputRef = ref<HTMLInputElement | null>(null)

const syncActiveSession = () => {
  emit('update:activeSession', Boolean(selectedFile.value || sessionContent.value.trim()))
}

const applyFile = (file: File) => {
  selectedFile.value = file
  selectedFileName.value = file.name
  highlightTdataPassword.value = false
  if (!props.accountName) {
    const baseName = file.name.replace(/\.(session|zip)$/i, '').trim()
    if (baseName) {
      emit('update:accountName', baseName)
    }
  }
  syncActiveSession()
}

const handleFileChange = (e: Event) => {
  const input = e.target as HTMLInputElement
  if (input.files && input.files[0]) {
    applyFile(input.files[0])
  }
}

const handleDrop = (e: DragEvent) => {
  isDragging.value = false
  const file = e.dataTransfer?.files?.[0]
  if (file) {
    applyFile(file)
  }
}

const onTdataPasswordInput = (e: Event) => {
  emit('update:tdataPassword', (e.target as HTMLInputElement).value)
}

const reset = () => {
  importSubtype.value = 'file'
  selectedFile.value = null
  selectedFileName.value = ''
  sessionContent.value = ''
  forceOverwrite.value = false
  highlightTdataPassword.value = false
  isDragging.value = false
  emit('update:activeSession', false)
}

const submit = async (token: string) => {
  if (!props.accountName) {
    emit('update:error', t('addAccount.nameRequired'))
    emit('update:loading', false)
    return
  }
  if (!props.ensureApiCredentialsValid()) {
    emit('update:loading', false)
    return
  }
  highlightTdataPassword.value = false
  try {
    if (importSubtype.value === 'file') {
      if (!selectedFile.value) {
        emit('update:error', t('addAccount.fileRequired'))
        return
      }
      const credentials = props.getApiCredentialPayload()
      await importAccountSessionFile(
        token,
        props.accountName,
        selectedFile.value,
        forceOverwrite.value,
        props.proxy || undefined,
        props.tdataPassword || undefined,
        credentials.api_id,
        credentials.api_hash,
      )
    } else {
      if (!sessionContent.value.trim()) {
        emit('update:error', t('addAccount.stringRequired'))
        return
      }
      await importAccountSession(token, {
        account_name: props.accountName,
        session_type: 'string',
        session_content: sessionContent.value.trim(),
        force: forceOverwrite.value,
        proxy: props.proxy || undefined,
        tdata_password: props.tdataPassword || undefined,
        ...props.getApiCredentialPayload(),
      })
    }
    emit('update:activeSession', false)
    await props.onImportSuccess(token)
  } catch (e: unknown) {
    const code = getErrorCode(e)
    // 保留原始 message：下面按 TDATA_* 错误码子串匹配，不能用已本地化的文案
    const msg = getRawErrorMessage(e)
    if (code === 'TDATA_CONVERTER_UNAVAILABLE' || msg.includes('TDATA_CONVERTER_UNAVAILABLE')) {
      emit('update:error', t('addAccount.tdataConverterUnavailable'))
    } else if (code === 'TDATA_PASSWORD_REQUIRED' || msg.includes('TDATA_PASSWORD_REQUIRED')) {
      emit('update:error', t('addAccount.tdataPasswordRequired'))
      highlightTdataPassword.value = true
      tdataPasswordInputRef.value?.focus()
    } else if (code === 'TDATA_PASSWORD_INVALID' || msg.includes('TDATA_PASSWORD_INVALID')) {
      emit('update:error', t('addAccount.tdataPasswordInvalid'))
      highlightTdataPassword.value = true
      tdataPasswordInputRef.value?.focus()
    } else {
      emit('update:error', getLocalizedErrorMessage(e, t) || t('addAccount.importFailed'))
    }
  } finally {
    emit('update:loading', false)
  }
}

defineExpose({ submit, reset })
</script>

<template>
  <div class="space-y-3">
    <!-- Import Subtype Segmented Toggle -->
    <div class="space-y-1.5">
      <span class="ui-label">{{ t('addAccount.importType') }}</span>
      <div class="ui-segment" role="group" :aria-label="t('addAccount.importType')">
        <button
          type="button"
          class="ui-segment-btn cursor-pointer"
          :class="importSubtype === 'file' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="importSubtype === 'file'"
          @click="importSubtype = 'file'"
        >
          {{ t('addAccount.importFile') }}
        </button>
        <button
          type="button"
          class="ui-segment-btn cursor-pointer"
          :class="importSubtype === 'string' ? 'ui-segment-btn-active' : ''"
          :aria-pressed="importSubtype === 'string'"
          @click="importSubtype = 'string'"
        >
          {{ t('addAccount.importString') }}
        </button>
      </div>
    </div>

    <!-- File Dropzone -->
    <div v-if="importSubtype === 'file'" class="space-y-1.5">
      <label class="ui-label" for="add-account-file-input">
        {{ t('addAccount.sessionFile') }} <span class="text-[var(--sp-danger-text)]">*</span>
      </label>
      <label
        for="add-account-file-input"
        class="flex flex-col items-center justify-center gap-1.5 p-4 rounded-[var(--sp-radius-md)] border border-dashed text-center cursor-pointer transition-colors"
        :class="
          isDragging
            ? 'border-[var(--sp-accent)] bg-[var(--sp-accent-soft)] text-[var(--sp-accent-text)]'
            : selectedFileName
              ? 'border-[var(--sp-accent)]/50 bg-[var(--sp-surface)] text-[var(--sp-text)]'
              : 'border-[var(--sp-border-strong)] bg-[var(--sp-surface-muted)] text-[var(--sp-text-muted)] hover:border-[var(--sp-accent)]/60'
        "
        @dragenter.prevent="isDragging = true"
        @dragover.prevent="isDragging = true"
        @dragleave.prevent="isDragging = false"
        @drop.prevent="handleDrop"
      >
        <Upload class="w-5 h-5 text-[var(--sp-accent-text)]" />
        <span class="text-xs font-medium text-[var(--sp-text)] truncate max-w-full">
          {{
            isDragging
              ? t('addAccount.dropzoneActive')
              : selectedFileName || t('addAccount.dropzoneHint')
          }}
        </span>
        <span class="text-[11px] text-[var(--sp-text-muted)]">
          {{ t('addAccount.sessionFileHint') }}
        </span>
        <input
          id="add-account-file-input"
          type="file"
          accept=".session,.zip"
          class="sr-only"
          @change="handleFileChange"
        />
      </label>
    </div>

    <!-- TData Password (shown when importSubtype === 'file') -->
    <div v-if="importSubtype === 'file'" class="space-y-1.5">
      <label class="ui-label" for="add-account-tdata-password">
        {{ t('addAccount.tdataPassword') }}
      </label>
      <input
        id="add-account-tdata-password"
        ref="tdataPasswordInputRef"
        :value="tdataPassword"
        type="password"
        :placeholder="t('addAccount.tdataPasswordPlaceholder')"
        class="ui-input transition-colors duration-150"
        :class="{ '!border-[var(--sp-danger)] !ring-1 !ring-[var(--sp-danger)]': highlightTdataPassword }"
        @input="onTdataPasswordInput"
      />
    </div>

    <!-- StringSession Input -->
    <div v-else class="space-y-1.5">
      <label class="ui-label" for="add-account-session-string">
        {{ t('addAccount.sessionString') }} <span class="text-[var(--sp-danger-text)]">*</span>
      </label>
      <textarea
        id="add-account-session-string"
        v-model="sessionContent"
        rows="3"
        :placeholder="t('addAccount.sessionStringPlaceholder')"
        class="ui-input font-mono text-xs"
        @input="syncActiveSession"
      ></textarea>
    </div>

    <!-- Force Overwrite Option -->
    <div class="flex items-center gap-2 pt-1">
      <input
        id="add-account-force"
        type="checkbox"
        v-model="forceOverwrite"
        class="ui-checkbox"
      />
      <label for="add-account-force" class="text-xs text-[var(--sp-text-secondary)] cursor-pointer">
        {{ t('addAccount.forceOverwrite') }}
        <span class="text-[var(--sp-text-muted)] text-[11px] ml-1">({{ t('addAccount.forceOverwriteHint') }})</span>
      </label>
    </div>
  </div>
</template>
