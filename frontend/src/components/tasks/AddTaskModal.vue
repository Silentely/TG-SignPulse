<script setup lang="ts">
import { ref, watch, useTemplateRef, computed, toRef, nextTick } from 'vue'
import Modal from '../Modal.vue'
import TaskForm from './TaskForm.vue'
import { createSignTask } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import type { CreateSignTaskRequest, SignTask } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'
import { useSectionScrollSpy } from '../../composables/useSectionScrollSpy'
import { getLocalizedErrorMessage } from '../../lib/types'
import { buildSignTaskFromTemplate, getTemplateById } from '../../lib/task-templates'

const { t } = useI18n()
const toast = useToast()

const props = defineProps<{
  isOpen: boolean
  /** 从内置模板打开时传入模板 id */
  templateId?: string | null
  /** 预填账号名（账号卡片深链或列表第一个） */
  preferAccount?: string | null
}>()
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
/** 打开弹窗时固定一次，避免 computed 重算改名 */
const templateSeed = ref<SignTask | undefined>(undefined)
const formKey = ref('blank')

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

const modalTitle = computed(() => {
  if (props.templateId && getTemplateById(props.templateId)) {
    return t('taskModal.addFromTemplate')
  }
  return t('taskModal.addTitle')
})

const isDirty = computed(
  () =>
    formDirty.value ||
    Boolean(taskFormRef.value?.isDirty) ||
    notifyOnFailure.value !== true ||
    notifyOnSuccess.value !== true,
)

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
  if (val) {
    error.value = ''
    formDirty.value = false
    notifyOnFailure.value = true
    notifyOnSuccess.value = true
    if (props.templateId && getTemplateById(props.templateId)) {
      try {
        templateSeed.value = buildSignTaskFromTemplate(props.templateId, {
          account_name: props.preferAccount || '',
          task_name: `${props.templateId}_${Date.now().toString(36)}`,
        })
        formKey.value = `${props.templateId}-${templateSeed.value.name}`
      } catch {
        templateSeed.value = undefined
        formKey.value = 'blank'
      }
    } else {
      templateSeed.value = undefined
      formKey.value = `blank-${props.preferAccount || 'all'}`
    }
  } else {
    formDirty.value = false
    templateSeed.value = undefined
  }
})

/** 有效 chat_id：Telegram 群/频道为负数，不能用 > 0 判断 */
const isValidChatId = (raw: unknown): boolean => {
  const id = Number(raw)
  return Number.isFinite(id) && id !== 0
}

/** 独立任务名：去路径分隔符、控制长度，后缀用 chatId 保证可区分 */
const buildSplitTaskName = (baseName: string, chatId: number, used: Set<string>): string => {
  const cleaned = baseName.replace(/[/\\]/g, '_').trim() || `task_${Date.now()}`
  const suffix = String(chatId).replace(/^-/, 'n')
  const maxBase = Math.max(8, 80 - suffix.length - 1)
  let name = `${cleaned.slice(0, maxBase)}_${suffix}`
  if (!used.has(name)) {
    used.add(name)
    return name
  }
  let i = 2
  while (used.has(`${name}_${i}`) && i < 1000) i += 1
  name = `${name}_${i}`.slice(0, 80)
  used.add(name)
  return name
}

const handleSave = async () => {
  if (busy.value) return
  const token = getAuthToken()
  if (!token) return

  // 字段级校验（任务名非法字符等）
  if (taskFormRef.value?.validateForSubmit && !taskFormRef.value.validateForSubmit()) {
    scrollToSection(taskFormRef.value?.validationSection ?? 'task-section-basic')
    return
  }
  const built = taskFormRef.value?.buildPayload?.() as CreateSignTaskRequest | undefined
  const body = built || ({} as CreateSignTaskRequest)
  const createMode = taskFormRef.value?.createMode ?? 'shared'

  const chats = body.chats || []
  const seenIds = new Set<number>()
  const validChats = chats.filter((c) => {
    if (!isValidChatId(c.chat_id)) return false
    const id = Number(c.chat_id)
    if (seenIds.has(id)) return false
    seenIds.add(id)
    return true
  })
  if (!validChats.length) {
    error.value = t('taskModal.needChat')
    await scrollToError()
    return
  }

  loading.value = true
  error.value = ''
  try {
    const base = {
      ...body,
      notify_on_failure: notifyOnFailure.value,
      notify_on_success: notifyOnSuccess.value,
    } as CreateSignTaskRequest

    if (createMode === 'split' && validChats.length > 1) {
      const baseName = (base.name || `task_${Date.now()}`).trim()
      const usedNames = new Set<string>()
      let ok = 0
      let fail = 0
      const createdNames: string[] = []
      const errorLines: string[] = []
      for (const chat of validChats) {
        const chatId = Number(chat.chat_id)
        const taskName = buildSplitTaskName(baseName, chatId, usedNames)
        const chatLabel = chat.name || String(chatId)
        try {
          await createSignTask(token, {
            ...base,
            name: taskName,
            chats: [chat],
          })
          ok += 1
          createdNames.push(taskName)
        } catch (e: unknown) {
          fail += 1
          errorLines.push(
            `${chatLabel}: ${getLocalizedErrorMessage(e, t)}`,
          )
        }
      }
      if (fail === 0) {
        toast.success(t('tasks.splitCreateSuccess', { count: ok }), {
          description: createdNames.slice(0, 5).join('\n')
            + (createdNames.length > 5 ? `\n…(+${createdNames.length - 5})` : ''),
        })
        taskFormRef.value?.markClean?.()
        formDirty.value = false
        emit('success')
        emit('close')
      } else if (ok > 0) {
        const detail = [
          t('tasks.splitCreatePartial', { ok, fail }),
          ...errorLines.slice(0, 5),
        ].join('\n')
        error.value = detail
        toast.warning(t('tasks.splitCreatePartial', { ok, fail }), {
          description: errorLines.slice(0, 5).join('\n'),
          duration: 8000,
        })
        emit('success')
        await scrollToError()
      } else {
        error.value = errorLines[0] || t('taskModal.addFailed')
        toast.error(t('taskModal.addFailed'), {
          description: errorLines.slice(0, 5).join('\n'),
          duration: 8000,
        })
        await scrollToError()
      }
    } else {
      await createSignTask(token, {
        ...base,
        chats: validChats,
      })
      toast.success(t('tasks.createSuccess'))
      taskFormRef.value?.markClean?.()
      formDirty.value = false
      emit('success')
      emit('close')
    }
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('taskModal.addFailed'))
    await scrollToError()
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <Modal
    :isOpen="isOpen"
    :title="modalTitle"
    maxWidthClass="max-w-3xl"
    :busy="busy"
    :close-on-backdrop="!busy && !isDirty"
    @close="requestClose"
    @shortcut-submit="handleSave"
  >
    <template #subheader>
      <nav class="px-5 py-2 flex items-center gap-1.5 overflow-x-auto custom-scrollbar" :aria-label="modalTitle">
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

    <div class="space-y-6">
      <div
        v-if="templateId"
        class="ui-alert-info text-[11px] leading-relaxed"
      >
        {{ t('taskModal.templatePrefillHint') }}
      </div>
      <TaskForm
        @debug-task-created="emit('success')"
        @debug-saving="debugSaving = $event"
        :key="formKey"
        ref="taskForm"
        :initial-task="templateSeed"
        :prefer-account="preferAccount"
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
      <div v-if="error" ref="errorRef" class="ui-alert-error whitespace-pre-wrap" role="alert">{{ error }}</div>
    </div>

    <template #footer>
      <button type="button" class="ui-btn-secondary !px-4 !py-2 cursor-pointer" :disabled="busy" @click="requestClose">
        {{ t('common.cancel') }}
      </button>
      <button
        type="button"
        class="ui-btn-primary !px-4 !py-2 cursor-pointer inline-flex items-center gap-1.5"
        :disabled="busy"
        @click="handleSave"
      >
        <span v-if="loading" class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
        {{ loading ? t('common.saving') : t('taskModal.confirmAdd') }}
      </button>
    </template>
  </Modal>
</template>
