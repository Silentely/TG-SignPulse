<script setup lang="ts">
import { ref, watch, useTemplateRef, computed, toRef } from 'vue'
import Modal from '../Modal.vue'
import TaskForm from './TaskForm.vue'
import { createSignTask } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import type { CreateSignTaskRequest, SignTask } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import { useFormDirtyGuard } from '../../composables/useFormDirtyGuard'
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
const notifyOnFailure = ref(true)
const notifyOnSuccess = ref(true)
const formDirty = ref(false)
const loading = ref(false)
const error = ref('')
/** 打开弹窗时固定一次，避免 computed 重算改名 */
const templateSeed = ref<SignTask | undefined>(undefined)
const formKey = ref('blank')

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
  // 预留后缀空间，避免 slice 后撞名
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
  const token = getAuthToken()
  if (!token) return

  // 字段级校验（任务名非法字符等）
  if (taskFormRef.value?.validateForSubmit && !taskFormRef.value.validateForSubmit()) {
    return
  }
  // 命令式取最新 payload（TaskForm 已去除 update:payload 双通道，保存路径直接读取）
  const built = taskFormRef.value?.buildPayload?.() as CreateSignTaskRequest | undefined
  const body = built || ({} as CreateSignTaskRequest)
  // defineExpose 的 ref 经模板 ref 访问已被自动解包为原始值
  const createMode = taskFormRef.value?.createMode ?? 'shared'

  const chats = body.chats || []
  // 去重 + 过滤无效 id（群组 chat_id 为负）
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
      // 按会话拆成多个独立任务：同名后缀 _chatId，共享动作配置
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
        // 部分成功时保持弹窗，便于用户看到错误摘要
      } else {
        error.value = errorLines[0] || t('taskModal.addFailed')
        toast.error(t('taskModal.addFailed'), {
          description: errorLines.slice(0, 5).join('\n'),
          duration: 8000,
        })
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
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <Modal :isOpen="isOpen" @close="requestClose" :title="modalTitle" maxWidthClass="max-w-3xl">
    <div class="space-y-4">
      <div
        v-if="templateId"
        class="ui-alert-info text-[11px] leading-relaxed"
      >
        {{ t('taskModal.templatePrefillHint') }}
      </div>
      <TaskForm
        :key="formKey"
        ref="taskForm"
        :initial-task="templateSeed"
        :prefer-account="preferAccount"
        @dirty-change="formDirty = $event"
      />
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
      <div v-if="error" class="ui-alert-error">{{ error }}</div>
    </div>
    <template #footer>
      <button type="button" class="ui-btn-secondary !px-4 !py-2 cursor-pointer" @click="requestClose">
        {{ t('common.cancel') }}
      </button>
      <button type="button" class="ui-btn-primary !px-4 !py-2 cursor-pointer" :disabled="loading" @click="handleSave">
        {{ loading ? t('common.saving') : t('taskModal.confirmAdd') }}
      </button>
    </template>
  </Modal>
</template>
