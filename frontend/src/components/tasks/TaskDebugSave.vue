<script setup lang="ts">
import { onUnmounted, ref } from 'vue'
import { useI18n } from '../../composables/useI18n'
import { getAuthToken } from '../../lib/api/core'
import { exportDebugSession, getDebugSession, type DebugSession } from '../../lib/api/debug-sessions'
import { createSignTask, listSignTasks, type SignTaskChat } from '../../lib/api/sign-tasks'
import { createTaskTemplate } from '../../lib/api/task-templates'
import { buildScheduleCron, scheduleFields, type TaskSchedule } from '../../lib/task-schedule'
import { getLocalizedErrorMessage, type ApiError } from '../../lib/types'
import TaskScheduleFields from './TaskScheduleFields.vue'

const props = defineProps<{ session: DebugSession; targetName: string; initialSchedule: TaskSchedule }>()
const emit = defineEmits<{ 'task-created': []; busy: [boolean]; 'refresh-session': [] }>()
const { t } = useI18n()
const kind = ref<'task' | 'template'>()
const name = ref('')
const schedule = ref({ ...props.initialSchedule, days: [...props.initialSchedule.days] })
const scheduleForm = ref<InstanceType<typeof TaskScheduleFields>>()
const saving = ref(false)
const error = ref('')
const feedback = ref('')
let disposed = false
onUnmounted(() => { disposed = true })

function select(next: 'task' | 'template') {
  kind.value = next
  name.value = ''
  error.value = ''
  feedback.value = ''
}

async function save() {
  if (!kind.value || saving.value) return
  const task = kind.value === 'task'
  const value = name.value.trim()
  if (!value || value.length > 80 || (task && /[/\\]/.test(value))) {
    error.value = t('taskDebug.saveNameInvalid')
    return
  }
  const cron = task ? buildScheduleCron(schedule.value) : null
  if (task && (!scheduleForm.value?.validate() || !cron)) return

  saving.value = true
  emit('busy', true)
  error.value = ''
  try {
    const { id, version, account_name: account } = props.session
    const payload = await exportDebugSession(id)
    if (disposed) return
    const latest = await getDebugSession(id)
    if (disposed) return
    if (latest.version !== version || latest.status !== 'paused') {
      error.value = t('taskDebug.exportChanged')
      emit('refresh-session')
      return
    }
    const chat: SignTaskChat = {
      chat_id: payload.chat_id,
      name: props.targetName || String(payload.chat_id),
      resolved_target: payload.resolved_target,
      action_interval: 0,
      ...(payload.steps ? { steps: payload.steps } : { actions: payload.actions }),
    }
    if (task && cron) {
      const token = getAuthToken()
      const existing = await listSignTasks(token, account, true)
      if (disposed) return
      if (existing.some(item => item.name === value)) {
        error.value = t('taskDebug.nameExists')
        return
      }
      await createSignTask(token, {
        ...scheduleFields('scheduled', cron),
        name: value,
        account_name: account,
        account_names: [account],
        chats: [{ ...chat, source_account: account }],
        execution_engine: 'v4',
      })
      feedback.value = t('taskDebug.taskSaved', { name: value })
      emit('task-created')
    } else {
      await createTaskTemplate({
        name: value, description: '', fields: { chats: [chat], execution_engine: 'v4' },
      })
      feedback.value = t('taskDebug.templateSaved', { name: value })
    }
    kind.value = undefined
  } catch (cause) {
    const status = (cause as ApiError | undefined)?.status
    error.value = task && status === 409
      ? t('taskDebug.nameExists')
      : status === 410
      ? t('taskDebug.expired')
      : getLocalizedErrorMessage(cause, t, t('taskDebug.saveFailed'))
  } finally {
    saving.value = false
    emit('busy', false)
  }
}
</script>

<template>
  <section class="space-y-3 rounded-[var(--sp-radius)] border border-[var(--sp-border)] p-3">
    <div class="flex flex-wrap gap-2">
      <button type="button" class="ui-btn-secondary" :aria-pressed="kind === 'task'" :disabled="saving" @click="select('task')">
        {{ t('taskDebug.saveTask') }}
      </button>
      <button type="button" class="ui-btn-secondary" :aria-pressed="kind === 'template'" :disabled="saving" @click="select('template')">
        {{ t('taskDebug.saveTemplate') }}
      </button>
    </div>
    <p v-if="feedback" role="status" class="break-words text-sm text-[var(--sp-success-text)]">{{ feedback }}</p>
    <div v-if="kind" class="space-y-3">
      <fieldset class="min-w-0 space-y-3" :disabled="saving">
        <label class="block space-y-1">
          <span class="ui-label">{{ t(kind === 'task' ? 'taskDebug.taskName' : 'taskDebug.templateName') }}</span>
          <input v-model="name" class="ui-input w-full" maxlength="80" />
        </label>
        <template v-if="kind === 'task'">
          <p class="text-xs text-[var(--sp-warning-text)]">{{ t('taskDebug.saveScheduleHint') }}</p>
          <TaskScheduleFields ref="scheduleForm" v-model="schedule" />
        </template>
      </fieldset>
      <button type="button" class="ui-btn-primary" :disabled="saving" @click="save">
        {{ t(kind === 'task' ? 'taskDebug.createScheduledTask' : 'taskDebug.createTemplate') }}
      </button>
      <p v-if="error" role="alert" class="ui-alert-error break-words">{{ error }}</p>
    </div>
  </section>
</template>
