<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { useI18n } from '../../composables/useI18n'
import { useTaskDebugSession } from '../../composables/useTaskDebugSession'
import { resolveTaskTarget, type SignTaskChat } from '../../lib/api/sign-tasks'
import { getAuthToken } from '../../lib/api/core'
import type { DebugAction } from '../../lib/api/debug-sessions'
import { MAX_DEBUG_ACTIONS } from '../../lib/task-debug-actions'
import type { TaskSchedule } from '../../lib/task-schedule'
import { getLocalizedErrorMessage, type DebugButtonSource, type TaskActionItem } from '../../lib/types'
import TaskActionStepCard from './TaskActionStepCard.vue'
import TaskDebugResult from './TaskDebugResult.vue'
import TaskDebugSave from './TaskDebugSave.vue'

type Target = { id: number; name: string; username?: string }
const props = defineProps<{
  accounts: string[]
  initialAccount: string
  initialTarget?: { id: number; name: string; resolved?: SignTaskChat['resolved_target'] }
  initialActions: TaskActionItem[]
  schedule: TaskSchedule
}>()
const emit = defineEmits<{ close: []; 'task-created': []; saving: [busy: boolean] }>()
const { t, locale } = useI18n()
const {
  session, drafts, busy, cancelling, stale, gone, error, confirming, dirty, status, active,
  lockedCount, canEdit, canEditDrafts, canExecute, finished, start, syncActions, step, resolve, refresh, cancel, add, remove, move,
} = useTaskDebugSession(props.initialActions)

const account = ref(props.initialAccount)
const target = ref<Target | undefined>(props.initialTarget && {
  id: props.initialTarget.id,
  name: props.initialTarget.name,
  username: props.initialTarget.resolved?.username ?? undefined,
})
const input = ref('')
const targetError = ref('')
const lookingUp = ref(false)
const saving = ref(false)
const editor = ref<HTMLFieldSetElement>()

function setSaving(value: boolean) {
  saving.value = value
  emit('saving', value)
}

async function appendAction(buttonText?: string, source?: DebugButtonSource) {
  if (!canAppend.value) return
  if (buttonText === undefined) add()
  else if (source) add('click_text_button', buttonText, source)
  else return
  await nextTick()
  editor.value?.lastElementChild?.querySelector('input')?.focus()
}
const sessionTargetName = ref('')
watch(() => session.value?.id, () => { sessionTargetName.value = target.value?.name || '' })
let lookup: AbortController | undefined

function resetLookup() {
  lookup?.abort()
  lookup = undefined
  targetError.value = ''
  lookingUp.value = false
}

watch(input, () => {
  resetLookup()
  target.value = undefined
}, { flush: 'sync' })

function changeAccount() {
  resetLookup()
  const previous = target.value
  if (previous && !input.value) input.value = previous.username ? '@' + previous.username : String(previous.id)
  target.value = undefined
}

async function lookupTarget() {
  if (!account.value || !input.value.trim() || lookingUp.value || busy.value) return
  resetLookup()
  const controller = new AbortController()
  lookup = controller
  lookingUp.value = true
  try {
    const result = await resolveTaskTarget(getAuthToken(), account.value, input.value.trim(), controller.signal)
    if (!controller.signal.aborted) {
      target.value = { id: result.id, name: result.title || result.username || String(result.id), username: result.username ?? undefined }
    }
  } catch (cause) {
    if (!controller.signal.aborted) targetError.value = getLocalizedErrorMessage(cause, t, t('taskForm.directTargetTemporary'))
  } finally {
    if (lookup === controller) resetLookupState()
  }
}

function resetLookupState() {
  lookup = undefined
  lookingUp.value = false
}

onUnmounted(resetLookup)

function startSession() {
  if (!target.value || !account.value || lookingUp.value || saving.value) return
  void start({
    account_name: account.value,
    chat_id: target.value.id,
    ...(target.value.username ? { resolved_target: { username: target.value.username } } : {}),
  })
}

const labelKeys = {
  1: 'sendText',
  2: 'sendDice',
  3: 'clickButton',
  4: 'visionClick',
  5: 'calcSend',
  6: 'visionSend',
  7: 'calcClick',
  10: 'joinChat',
  DELAY: 'delay',
} as const

function actionLabel(action: DebugAction) {
  const key = labelKeys[action.action as keyof typeof labelKeys]
  return key ? t(`taskForm.${key}`) : t('taskDebug.action')
}

function actionValue(action: DebugAction) {
  if (action.action === 'DELAY') return t('taskDebug.seconds', { seconds: action.delay_seconds })
  return action.text || action.chat || action.dice || action.ai_prompt
}

const expiresAt = computed(() => session.value && new Intl.DateTimeFormat(locale.value, {
  hour: '2-digit', minute: '2-digit', second: '2-digit',
}).format(session.value.expires_at * 1000))
const next = computed(() => session.value?.next_step)
const observationFailed = computed(() => next.value?.retry_observation_only && session.value?.last_result?.status === 'failed')
const lastResult = computed(() => session.value?.last_result)
const canAppend = computed(() => canEditDrafts.value && !saving.value && drafts.value.length < MAX_DEBUG_ACTIONS)
const completed = computed(() => session.value?.actions.slice(0, session.value.next_index) ?? [])
const editable = computed(() => drafts.value.slice(lockedCount.value))
const retry = computed(() => lastResult.value?.status === 'failed' && lastResult.value.index === next.value?.index)
async function refreshAfterExport() {
  await refresh()
  if (!error.value) error.value = t('taskDebug.exportChanged')
}

function outcomeAction() {
  if (next.value?.retry_observation_only) return t('taskDebug.observe')
  return t(retry.value ? 'taskDebug.retry' : 'taskDebug.execute')
}
</script>

<template>
  <section class="ui-form-section min-w-0 space-y-4 text-[var(--sp-text)]" data-testid="task-debug-panel">
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div class="min-w-0 space-y-1">
        <h4 class="text-sm font-semibold">{{ t('taskDebug.title') }}</h4>
        <p class="text-xs text-[var(--sp-text-muted)]">{{ t('taskDebug.description') }}</p>
      </div>
      <button v-if="!active" type="button" class="ui-btn-secondary" :disabled="Boolean(busy) || saving" @click="emit('close')">
        {{ t('common.close') }}
      </button>
    </div>

    <div v-if="!active" class="space-y-2">
      <div class="grid gap-2 sm:grid-cols-2">
        <label class="min-w-0 space-y-1">
          <span class="ui-label">{{ t('taskDebug.account') }}</span>
          <select v-model="account" class="ui-input w-full" :disabled="Boolean(busy)" @change="changeAccount">
            <option value="" disabled>{{ t('taskDebug.chooseAccount') }}</option>
            <option v-for="name in accounts" :key="name" :value="name">{{ name }}</option>
          </select>
        </label>
        <label class="min-w-0 space-y-1">
          <span class="ui-label">{{ t('taskDebug.target') }}</span>
          <input
            v-model="input"
            class="ui-input w-full"
            :placeholder="t('taskDebug.targetPlaceholder')"
            :disabled="Boolean(busy)"
            autocomplete="off"
            @keydown.enter.prevent="lookupTarget"
          />
        </label>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <button type="button" class="ui-btn-secondary" :disabled="!account || !input.trim() || lookingUp || Boolean(busy)" @click="lookupTarget">
          {{ t(lookingUp ? 'taskDebug.resolvingTarget' : 'taskDebug.resolveTarget') }}
        </button>
        <p v-if="target" role="status" class="min-w-0 break-words text-sm">
          {{ t('taskDebug.targetSummary', { name: target.name, id: target.id }) }}
        </p>
      </div>
      <p v-if="targetError" role="alert" class="ui-alert-error break-words">{{ targetError }}</p>
    </div>

    <p v-if="error" role="alert" class="ui-alert-error break-words">{{ error }}</p>

    <template v-if="session">
      <div class="space-y-1 border-y border-[var(--sp-border)] py-2 text-xs">
        <p class="break-words font-medium">{{ session.account_name }} · {{ sessionTargetName || session.chat_id }} ({{ session.chat_id }})</p>
        <p role="status" class="text-[var(--sp-text-muted)]">
          {{ finished ? t('taskDebug.finished') : t(`taskDebug.status.${gone ? 'unavailable' : status}`) }}
          <span v-if="active && status !== 'running' && status !== 'cancelling' && busy !== 'step'"> · {{ t('taskDebug.expiresAt', { time: expiresAt }) }}</span>
        </p>
      </div>

      <TaskDebugResult
        v-if="lastResult"
        :result="lastResult"
        :can-add="active && canAppend"
        @add-button="appendAction"
      />

      <div v-if="active && status === 'unknown'" class="space-y-2 rounded-[var(--sp-radius)] bg-[var(--sp-warning-soft)] p-3 text-sm text-[var(--sp-warning-text)]">
        <p>{{ t('taskDebug.unknownHint') }}</p>
        <div class="flex flex-wrap gap-2">
          <button type="button" class="ui-btn-secondary" :disabled="Boolean(busy) || cancelling || stale" @click="resolve('applied')">
            {{ t('taskDebug.applied') }}
          </button>
          <button type="button" class="ui-btn-secondary" :disabled="Boolean(busy) || cancelling || stale" @click="resolve('not_applied')">
            {{ t('taskDebug.notApplied') }}
          </button>
        </div>
      </div>

      <div v-if="active && next && status === 'paused'" class="space-y-2 rounded-[var(--sp-radius)] border border-[var(--sp-border)] p-3 text-sm">
        <h5 class="break-words font-semibold">{{ t('taskDebug.next', { step: next.index + 1, action: actionLabel(next.action) }) }}</h5>
        <p v-if="actionValue(next.action)" class="whitespace-pre-wrap break-words">{{ actionValue(next.action) }}</p>
        <p v-if="next.retry_observation_only" class="text-xs text-[var(--sp-text-muted)]">{{ t('taskDebug.observationHint') }}</p>
        <p v-if="next.requires_confirmation" class="break-words text-[var(--sp-warning-text)]">
          {{ t('taskDebug.effects', { effects: next.side_effects.map(effect => t(`taskDebug.effect.${effect}`)).join(' · ') }) }}
        </p>
        <p v-if="dirty" class="text-xs text-[var(--sp-text-muted)]">{{ t('taskDebug.applyHint') }}</p>
        <div v-if="confirming" class="space-y-2 border-t border-[var(--sp-border)] pt-2">
          <p role="alert" class="break-words text-[var(--sp-warning-text)]">
            {{ t('taskDebug.confirmHint', { account: session.account_name, chat: session.chat_id }) }}
          </p>
          <div class="flex flex-wrap gap-2">
            <button type="button" class="ui-btn-primary" :disabled="!canExecute || saving" @click="step(true)">
              {{ t('taskDebug.confirmExecute') }}
            </button>
            <button type="button" class="ui-btn-secondary" @click="confirming = false">{{ t('common.cancel') }}</button>
          </div>
        </div>
        <div v-else class="flex flex-wrap gap-2">
          <button
            type="button"
            class="ui-btn-primary"
            :disabled="!canExecute || saving"
            @click="step()"
          >{{ outcomeAction() }}</button>
          <button
            v-if="observationFailed"
            type="button"
            class="ui-btn-secondary"
            :disabled="!canExecute || saving"
            @click="resolve('applied')"
          >{{ t('taskDebug.applied') }}</button>
        </div>
      </div>

      <details v-if="completed.length" class="space-y-2 text-sm">
        <summary class="cursor-pointer font-medium">{{ t('taskDebug.completedCount', { count: completed.length }) }}</summary>
        <ol class="list-decimal space-y-1 pl-6 text-xs">
          <li v-for="(action, index) in completed" :key="index" class="break-words">
            {{ actionLabel(action) }}<template v-if="actionValue(action)"> · {{ actionValue(action) }}</template>
          </li>
        </ol>
      </details>
    </template>

    <div v-if="!active || status === 'paused'" class="min-w-0 space-y-2">
      <fieldset ref="editor" :disabled="!canEditDrafts || saving" class="min-w-0 space-y-2" :inert="!canEditDrafts || saving">
        <TaskActionStepCard
          v-for="(action, index) in editable"
          :key="action.id"
          :action="action"
          :index="index + lockedCount"
          :total="drafts.length"
          :first-movable-index="lockedCount"
          :allow-custom-plugin="false"
          :available-plugins="[]"
          :plugin-info="null"
          :is-dragged="false"
          :is-drag-over="false"
          debug-mode
          @move="move"
          @remove="remove"
        />
      </fieldset>
      <div class="flex flex-wrap gap-2">
        <button type="button" class="ui-btn-secondary" :disabled="!canAppend" @click="appendAction()">{{ t('taskForm.addAction') }}</button>
        <button v-if="active && dirty" type="button" class="ui-btn-primary" :disabled="!canEdit || saving" @click="syncActions">
          {{ t('taskDebug.applyActions') }}
        </button>
      </div>
    </div>

    <button
      v-if="!active"
      type="button"
      class="ui-btn-primary"
      :disabled="!account || !target || lookingUp || Boolean(busy) || saving"
      @click="startSession"
    >{{ t(busy === 'start' ? 'taskDebug.starting' : 'taskDebug.start') }}</button>

    <TaskDebugSave
      v-if="session && (finished || saving)"
      :session="session"
      :target-name="sessionTargetName"
      :initial-schedule="schedule"
      @task-created="emit('task-created')"
      @busy="setSaving"
      @refresh-session="refreshAfterExport"
    />

    <div v-if="active" class="flex flex-wrap gap-2">
      <button
        v-if="stale || status === 'running' || status === 'cancelling'"
        type="button"
        class="ui-btn-secondary"
        :disabled="Boolean(busy) || cancelling || saving"
        @click="refresh"
      >{{ t('taskDebug.refresh') }}</button>
      <button
        type="button"
        class="ui-btn-secondary"
        :disabled="cancelling || status === 'cancelling' || (Boolean(busy) && busy !== 'step') || saving"
        @click="cancel"
      >{{ t(cancelling ? 'taskDebug.cancelling' : 'taskDebug.cancelSession') }}</button>
    </div>
  </section>
</template>
