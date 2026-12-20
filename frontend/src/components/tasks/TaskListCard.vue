<script setup lang="ts">
import { computed } from 'vue'
import { Play, FileText, Edit2, Trash2, Power, Square, Copy, CheckCircle2, XCircle, AlertTriangle, Clock, Radio } from '@lucide/vue'
import type { TaskUiItem } from '../../lib/types'
import type { ActiveRunSummary } from '../../lib/api'
import { useI18n } from '../../composables/useI18n'
import { isRunInProgress } from '../../lib/run-status'
import { resolveTaskAccountNames } from '../../lib/task-list-map'
import ToneBadge from '../ToneBadge.vue'

const props = defineProps<{
  task: TaskUiItem
  selected: boolean
  cloneBusy?: boolean
  cancelBusyKey?: string
  /** 单任务启停请求在途的键（匹配 task.name 时禁用按钮防连点竞态） */
  toggleBusyKey?: string
  /** 触发运行请求在途的键（格式 `${task.name}:${account}`，匹配则禁用并转圈） */
  runBusyKey?: string
  /** 删除请求在途的键（匹配 task.name 时禁用删除按钮防连点） */
  deleteBusyKey?: string
  runMenuOpen?: boolean
  runMenuAccounts?: string[]
  taskActiveRun: ActiveRunSummary | null
  taskActiveRuns: ActiveRunSummary[]
  activeRunBadgeText: string
  activeRunTooltip: string
  hasInvalidAccount: boolean
}>()

const emit = defineEmits<{
  (e: 'toggle-select', id: string): void
  (e: 'toggle-enabled', task: TaskUiItem): void
  (e: 'cancel-run', task: TaskUiItem): void
  (e: 'run', task: TaskUiItem): void
  (e: 'run-account', task: TaskUiItem, account: string): void
  (e: 'open-logs', task: TaskUiItem, tab?: 'history' | 'hits' | null, accountName?: string): void
  (e: 'clone', task: TaskUiItem): void
  (e: 'edit', task: TaskUiItem): void
  (e: 'delete', task: TaskUiItem): void
}>()

const { t } = useI18n()

const accountLabel = computed(() => {
  const { raw } = props.task
  if (raw.account_name === '*' || raw.account_names?.includes('*')) {
    return t('tasks.allAccounts')
  }
  const names = resolveTaskAccountNames(props.task).join(' · ')
  return names ? t('tasks.accountNames', { names }) : ''
})

const hasMultipleRunAccounts = computed(() => {
  const { raw } = props.task
  if (raw.account_name === '*' || raw.account_names?.includes('*')) return true
  return resolveTaskAccountNames(props.task).length > 1
})

const cancelKey = () => {
  const ar = props.taskActiveRun
  return `${props.task.name}:${ar?.account_name || ''}`
}

/** 该任务任一账号的运行请求在途（runBusyKey 形如 `${task.name}:${account}`） */
const runTaskBusy = computed(() => Boolean(props.runBusyKey?.startsWith(`${props.task.name}:`)))
</script>

<template>
  <div
    class="ui-card relative flex flex-col gap-3 p-4 hover:border-[var(--sp-border-strong)]"
    :class="{
      // content-visibility 的 paint containment 会裁剪溢出卡片底边的账号菜单，菜单打开期间须解除
      'ui-contain-task': !runMenuOpen,
      'opacity-60': !task.enabled,
      'ring-1 ring-[var(--sp-accent)]/40 !border-[var(--sp-accent)] bg-[var(--sp-accent-soft)]/25': selected,
      '!border-l-2 !border-l-[var(--sp-danger)]': !selected && (hasInvalidAccount || task.lastRunSuccess === false),
      '!border-l-2 !border-l-[var(--sp-accent)]': !selected && !(hasInvalidAccount || task.lastRunSuccess === false) && taskActiveRun && isRunInProgress(taskActiveRun),
    }"
  >
    <div class="flex items-start gap-3 min-w-0">
      <label class="pt-1 shrink-0 cursor-pointer" @click.stop>
        <input
          type="checkbox"
          :checked="selected"
          :aria-label="t('tasks.selectTask', { name: task.name })"
          class="ui-checkbox"
          @change="emit('toggle-select', task.id)"
        />
      </label>
      <div class="w-10 h-10 shrink-0 bg-[var(--sp-surface-muted)] rounded-[var(--sp-radius)] flex items-center justify-center text-[var(--sp-text-muted)] border border-[var(--sp-border)] overflow-hidden">
        <img v-if="task.chatAvatarUrl" :src="task.chatAvatarUrl" class="w-full h-full object-cover" alt="" loading="lazy" decoding="async" />
        <component v-else :is="task.modeIcon" class="w-5 h-5 opacity-75" />
      </div>
      <div class="flex-1 min-w-0 space-y-1.5">
        <div class="text-sm font-medium text-[var(--sp-text)] truncate" :title="task.name">
          {{ task.name }}
        </div>
        <div v-if="accountLabel" class="break-words text-xs text-[var(--sp-text-secondary)]" :title="accountLabel">
          {{ accountLabel }}
        </div>
        <div class="flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--sp-text-muted)]">
          <span
            class="ui-badge !text-[10px] font-mono ui-chip-sky max-w-[min(12rem,100%)] truncate"
            :title="task.scheduleMode"
          >
            {{ task.scheduleMode }}
          </span>
          <span
            class="ui-badge ui-badge-neutral !text-[10px] font-mono max-w-[min(16rem,100%)] truncate"
            :title="task.targetStr"
          >
            {{ task.targetStr }}
          </span>
          <span
            v-if="task.targetCount > 1"
            class="ui-badge !text-[11px] ui-badge-neutral"
            :title="task.targetStr"
          >
            {{ t('tasks.extraTargets', { n: task.targetCount - 1 }) }}
          </span>
          <span
            v-for="tag in (task.tags || task.raw?.tags || [])"
            :key="tag"
            class="ui-badge !text-[10px] font-mono bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] border border-[var(--sp-border)] max-w-[8rem] truncate"
          >
            #{{ tag }}
          </span>
          <button
            v-if="task.isListenMode && (task.hitCount || 0) > 0"
            type="button"
            class="ui-badge !text-[11px] ui-chip-emerald cursor-pointer hover:opacity-90"
            :title="t('tasks.hitsBadgeHint')"
            @click.stop="emit('open-logs', task, 'hits')"
          >
            <CheckCircle2 class="w-3 h-3 shrink-0" />
            <span>{{ t('tasks.hitsBadge', { n: task.hitCount }) }}</span>
          </button>
          <button
            v-if="task.lastRunSuccess === false"
            type="button"
            class="ui-badge ui-badge-error !text-[11px] max-w-full truncate cursor-pointer hover:opacity-90"
            :title="t('tasks.viewLogs')"
            @click.stop="emit('open-logs', task)"
          >
            <XCircle class="w-3 h-3 shrink-0" />
            <span class="truncate">{{ task.lastRunStr }}</span>
          </button>
          <span
            v-else
            class="ui-badge !text-[11px] max-w-full truncate"
            :title="task.lastRunStr"
            :class="task.isListenMode && task.lastRunSuccess === null
              ? 'ui-badge-warn'
              : task.lastRunSuccess === null
                ? 'ui-badge-neutral'
                : 'ui-badge-success'"
          >
            <Radio v-if="task.isListenMode && task.lastRunSuccess === null" class="w-3 h-3 shrink-0" />
            <Clock v-else-if="task.lastRunSuccess === null" class="w-3 h-3 shrink-0" />
            <CheckCircle2 v-else class="w-3 h-3 shrink-0" />
            <span class="truncate">{{ task.lastRunStr }}</span>
          </span>
          <ToneBadge
            v-if="taskActiveRun && isRunInProgress(taskActiveRun)"
            :status="taskActiveRun"
            extra-class="!text-[11px] max-w-[16rem] truncate cursor-pointer hover:opacity-90"
            pulse
            :title="activeRunTooltip ? `${activeRunTooltip}\n${t('tasks.clickToViewLiveLogs')}` : `${activeRunBadgeText} · ${t('tasks.clickToViewLiveLogs')}`"
            @click.stop="emit('open-logs', task, null, taskActiveRun.account_name)"
          >
            {{ activeRunBadgeText }}
            <template v-if="taskActiveRuns.length > 1">
              ·{{ taskActiveRuns.length }}
            </template>
          </ToneBadge>
          <span
            v-if="hasInvalidAccount"
            class="ui-badge ui-badge-error !text-[11px]"
            :title="t('tasks.accountInvalidHint')"
          >
            <AlertTriangle class="w-3 h-3 shrink-0" />
            <span>{{ t('tasks.accountInvalid') }}</span>
          </span>
        </div>
      </div>
    </div>

    <div class="flex flex-wrap items-center gap-1 border-t border-[var(--sp-border)] pt-2.5">
      <button
        type="button"
        class="ui-row-action cursor-pointer"
        :class="task.enabled ? 'ui-row-action--positive' : ''"
        :title="task.enabled ? t('tasks.pause') : t('tasks.resume')"
        :aria-pressed="task.enabled"
        :disabled="toggleBusyKey === task.name"
        @click="emit('toggle-enabled', task)"
      >
        <Power class="w-3.5 h-3.5" />
        <span>{{ task.enabled ? t('tasks.pause') : t('tasks.resume') }}</span>
      </button>
      <button
        v-if="taskActiveRun && isRunInProgress(taskActiveRun)"
        type="button"
        class="ui-row-action ui-row-action--danger-strong cursor-pointer"
        :title="t('tasks.cancelRun')"
        :disabled="cancelBusyKey === cancelKey()"
        @click="emit('cancel-run', task)"
      >
        <span
          v-if="cancelBusyKey === cancelKey()"
          class="ui-spinner !w-3.5 !h-3.5 !border-2"
          aria-hidden="true"
        />
        <Square v-else class="w-3.5 h-3.5" />
        <span>{{ t('tasks.cancelRun') }}</span>
      </button>
      <div class="relative" @click.stop>
        <button
          type="button"
          class="ui-row-action cursor-pointer"
          :title="hasInvalidAccount
            ? t('tasks.accountInvalidHint')
            : (!task.enabled ? t('tasks.pausedHint')
              : (task.raw.execution_mode === 'listen' ? t('tasks.executeListenHint') : t('tasks.executeNow')))"
          :disabled="!task.enabled || task.raw.execution_mode === 'listen' || hasInvalidAccount || runTaskBusy"
          :aria-haspopup="hasMultipleRunAccounts ? 'menu' : undefined"
          :aria-expanded="hasMultipleRunAccounts ? Boolean(runMenuOpen) : undefined"
          @click="task.enabled && task.raw.execution_mode !== 'listen' && !hasInvalidAccount && !runTaskBusy && emit('run', task)"
        >
          <span
            v-if="runTaskBusy"
            class="ui-spinner !w-3.5 !h-3.5 !border-2"
            aria-hidden="true"
          />
          <Play v-else class="w-3.5 h-3.5" />
          <span>{{ t('tasks.execute') }}</span>
        </button>
        <div
          v-if="runMenuOpen"
          role="menu"
          :aria-label="t('tasks.selectAccount')"
          class="absolute top-full left-0 mt-1 z-50 min-w-[140px] max-w-[240px] max-h-60 overflow-y-auto custom-scrollbar ui-dropdown shadow-[var(--sp-shadow-md)] py-1"
        >
          <div class="sticky top-0 bg-[var(--sp-surface-elevated)] px-3 py-1.5 text-[10px] text-[var(--sp-text-muted)] font-medium uppercase tracking-wide border-b border-[var(--sp-border)]">
            {{ t('tasks.selectAccount') }}
          </div>
          <button
            v-for="acc in (runMenuAccounts || [])"
            :key="acc"
            type="button"
            role="menuitem"
            class="w-full text-left px-3 py-1.5 text-xs text-[var(--sp-text)] hover:bg-[var(--sp-surface-muted)] transition-colors truncate disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
            :disabled="runBusyKey === `${task.name}:${acc}`"
            @click="runBusyKey !== `${task.name}:${acc}` && emit('run-account', task, acc)"
          >
            <span v-if="runBusyKey === `${task.name}:${acc}`" class="ui-spinner !w-3 !h-3 !border-2 mr-1 align-middle" aria-hidden="true" />
            {{ acc }}
          </button>
        </div>
      </div>
      <button
        type="button"
        class="ui-row-action cursor-pointer"
        :title="taskActiveRun && isRunInProgress(taskActiveRun) ? t('tasks.viewLiveLogs') : t('tasks.viewLogs')"
        @click="emit('open-logs', task, null, taskActiveRun && isRunInProgress(taskActiveRun) ? taskActiveRun.account_name : undefined)"
      >
        <FileText class="w-3.5 h-3.5" />
        <span>{{ t('tasks.logs') }}</span>
      </button>
      <button
        type="button"
        class="ui-row-action cursor-pointer"
        :title="t('tasks.clone')"
        :disabled="cloneBusy"
        @click="emit('clone', task)"
      >
        <span v-if="cloneBusy" class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
        <Copy v-else class="w-3.5 h-3.5" />
        <span>{{ t('tasks.clone') }}</span>
      </button>
      <button
        type="button"
        class="ui-row-action cursor-pointer"
        :title="t('tasks.edit')"
        @click="emit('edit', task)"
      >
        <Edit2 class="w-3.5 h-3.5" />
        <span>{{ t('tasks.edit') }}</span>
      </button>
      <button
        type="button"
        class="ui-row-action ui-row-action--danger cursor-pointer"
        :title="t('tasks.delete')"
        :disabled="deleteBusyKey === task.name"
        @click="deleteBusyKey !== task.name && emit('delete', task)"
      >
        <span
          v-if="deleteBusyKey === task.name"
          class="ui-spinner !w-3.5 !h-3.5 !border-2"
          aria-hidden="true"
        />
        <Trash2 v-else class="w-3.5 h-3.5" />
        <span>{{ t('tasks.delete') }}</span>
      </button>
    </div>
  </div>
</template>
