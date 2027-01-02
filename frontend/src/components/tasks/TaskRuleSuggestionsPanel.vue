<script setup lang="ts">
import { ref, onMounted, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Check, X, AlertTriangle, Sparkles, RefreshCw, ExternalLink } from '@lucide/vue'
import {
  listRuleSuggestions,
  applyRuleSuggestion,
  dismissRuleSuggestion,
  labelSemanticObservation,
  previewRuleSuggestion,
  type RuleSuggestion,
  type RuleSuggestionReplay,
} from '../../lib/api/semantic'
import { useI18n } from '../../composables/useI18n'
import { getErrorMessage, type ApiError } from '../../lib/types'

const props = withDefaults(
  defineProps<{
    accountName: string
    taskName: string
    hideWhenEmpty?: boolean
    showNavigateToTasks?: boolean
  }>(),
  {
    hideWhenEmpty: false,
    showNavigateToTasks: false,
  }
)

const emit = defineEmits<{
  (e: 'applied', suggestion: RuleSuggestion): void
}>()

const { t } = useI18n()

let router: ReturnType<typeof useRouter> | null = null
try {
  router = useRouter()
} catch {
  // router not injected in some test environments
}

const handleNavigateToTasks = () => {
  if (router?.push) {
    void router.push({
      name: 'tasks',
      query: {
        account: props.accountName || undefined,
        task: props.taskName,
        tab: 'logs',
      },
    })
  }
}

const suggestions = ref<RuleSuggestion[]>([])
const loading = ref(false)
const actionLoading = ref<Record<string, boolean>>({})
const errorMsg = ref('')
const replays = ref<Record<string, RuleSuggestionReplay>>({})

const fetchSuggestions = async () => {
  if (!props.taskName) return
  replays.value = {}
  loading.value = true
  errorMsg.value = ''
  try {
    const items = await listRuleSuggestions({
      account_name: props.accountName,
      task_name: props.taskName,
      status: 'pending',
    })
    suggestions.value = items || []
  } catch (err: unknown) {
    errorMsg.value = getErrorMessage(err, t('ruleSuggestions.loadFailed'))
  } finally {
    loading.value = false
  }
}

const handleApply = async (s: RuleSuggestion) => {
  if (s.kind === 'button_label' && replays.value[s.id]?.status !== 'ready') return
  actionLoading.value[s.id] = true
  errorMsg.value = ''
  try {
    await applyRuleSuggestion(s.id, {
      account_name: props.accountName,
      task_name: props.taskName,
    })
    suggestions.value = suggestions.value.filter((item) => item.id !== s.id)
    emit('applied', s)
  } catch (err: unknown) {
    const status = err && typeof err === 'object' && 'status' in err ? (err as ApiError).status : undefined
    const msg = getErrorMessage(err, '')
    if (msg.includes('TASK_CURRENTLY_RUNNING')) {
      errorMsg.value = t('ruleSuggestions.running')
    } else if (status === 409 || msg.includes('SEMANTIC_CONFIG_CHANGED')) {
      errorMsg.value = t('ruleSuggestions.errorConflict')
    } else {
      errorMsg.value = msg.includes('SEMANTIC_REPLAY_REQUIRED')
        ? t('ruleSuggestions.replayNeedsReview')
        : msg || t('ruleSuggestions.applyFailed')
    }
  } finally {
    actionLoading.value[s.id] = false
  }
}

const loadReplay = async (s: RuleSuggestion, sampleId?: string, label?: 'correct' | 'incorrect' | 'none') => {
  const accountName = props.accountName
  const taskName = props.taskName
  actionLoading.value[s.id] = true
  errorMsg.value = ''
  try {
    if (sampleId && label) {
      await labelSemanticObservation(sampleId, { account_name: accountName, task_name: taskName, label })
    }
    const replay = await previewRuleSuggestion(s.id, accountName, taskName)
    if (props.accountName === accountName && props.taskName === taskName) {
      replays.value[s.id] = replay
    }
  } catch (err: unknown) {
    delete replays.value[s.id]
    const msg = getErrorMessage(err, t('ruleSuggestions.replayFailed'))
    errorMsg.value = msg.includes('SEMANTIC_CONFIG_CHANGED') ? t('ruleSuggestions.errorConflict') : msg
  } finally {
    actionLoading.value[s.id] = false
  }
}

const matchedLabels = (sample: RuleSuggestionReplay['samples'][number], refs: string[]) =>
  sample.buttons.filter((button) => refs.includes(button.ref)).map((button) => button.text).join(' · ') || '—'

const handleDismiss = async (s: RuleSuggestion) => {
  actionLoading.value[s.id] = true
  errorMsg.value = ''
  try {
    await dismissRuleSuggestion(s.id, {
      account_name: props.accountName,
      task_name: props.taskName,
    })
    suggestions.value = suggestions.value.filter((item) => item.id !== s.id)
  } catch (err: unknown) {
    errorMsg.value = getErrorMessage(err, t('ruleSuggestions.dismissFailed'))
  } finally {
    actionLoading.value[s.id] = false
  }
}

watch(() => [props.accountName, props.taskName], () => {
  fetchSuggestions()
})

onMounted(() => {
  fetchSuggestions()
})
</script>

<template>
  <div
    v-if="!hideWhenEmpty || suggestions.length > 0"
    class="ui-card p-3 mb-3 text-sm border-[var(--sp-warning)]/30 bg-[var(--sp-surface)] space-y-2.5"
  >
    <div class="flex items-center justify-between pb-2 border-b border-[var(--sp-border)]">
      <div class="flex items-center gap-2 font-medium text-[var(--sp-text)]">
        <Sparkles class="w-4 h-4 text-[var(--sp-warning)]" />
        <span>{{ t('ruleSuggestions.title') }}</span>
        <span
          v-if="suggestions.length > 0"
          class="px-1.5 py-0.5 text-xs rounded-full bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] border border-[var(--sp-warning)]/25 font-mono font-medium"
        >
          {{ suggestions.length }}
        </span>
      </div>
      <div class="flex items-center gap-1.5">
        <button
          v-if="showNavigateToTasks"
          type="button"
          class="text-xs text-[var(--sp-accent-text)] hover:opacity-80 hover:underline inline-flex items-center gap-1 cursor-pointer mr-1"
          :title="t('ruleSuggestions.goToTasks')"
          @click="handleNavigateToTasks"
        >
          <ExternalLink class="w-3.5 h-3.5" />
          <span>{{ t('ruleSuggestions.goToTasks') }}</span>
        </button>
        <button
          type="button"
          class="ui-icon-btn !w-6 !h-6 text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]"
          :disabled="loading"
          :title="t('ruleSuggestions.refresh')"
          :aria-label="t('ruleSuggestions.refresh')"
          @click="fetchSuggestions"
        >
          <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': loading }" />
        </button>
      </div>
    </div>

    <!-- 错误或冲突提示 -->
    <div
      v-if="errorMsg"
      class="flex items-start gap-2 p-2.5 rounded-[var(--sp-radius)] bg-[var(--sp-danger-soft)] border border-[var(--sp-danger)]/30 text-[var(--sp-danger-text)] text-xs"
    >
      <AlertTriangle class="w-4 h-4 shrink-0 mt-0.5 text-[var(--sp-danger-text)]" />
      <span class="flex-1">{{ errorMsg }}</span>
    </div>

    <!-- 空状态 -->
    <div
      v-if="!loading && suggestions.length === 0"
      class="py-2.5 text-center text-xs text-[var(--sp-text-muted)] flex items-center justify-center gap-1.5"
    >
      <Check class="w-3.5 h-3.5 text-[var(--sp-success-text)] opacity-80" />
      <span>{{ t('ruleSuggestions.empty') }}</span>
    </div>

    <!-- 建议列表 -->
    <div v-else-if="suggestions.length > 0" class="space-y-2">
      <div
        v-for="s in suggestions"
        :key="s.id"
        class="p-2.5 rounded-[var(--sp-radius)] bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] flex flex-col gap-2"
      >
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 min-w-0">
            <span class="text-xs px-1.5 py-0.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-surface-muted)] text-[var(--sp-text)] font-mono border border-[var(--sp-border)] shrink-0">
              {{ s.kind }}
            </span>
            <span class="text-xs text-[var(--sp-text-secondary)] font-mono truncate max-w-[200px]" :title="s.patch.path">
              {{ s.patch.path }}
            </span>
          </div>
          <span
            v-if="s.confidence"
            class="text-[11px] font-mono sp-tabular text-[var(--sp-text-muted)] font-medium shrink-0"
          >
            {{ t('ruleSuggestions.confidence') }} {{ (s.confidence * 100).toFixed(0) }}%
          </span>
        </div>

        <!-- 差异对比 -->
        <div class="grid grid-cols-2 gap-2 text-xs font-mono bg-[var(--sp-surface)] p-2 rounded-[var(--sp-radius-sm)] border border-[var(--sp-border)]">
          <div class="overflow-hidden">
            <div class="text-[10px] text-[var(--sp-text-muted)] mb-0.5 uppercase tracking-wider">{{ t('ruleSuggestions.currentConfig') }}</div>
            <div class="text-[var(--sp-danger-text)] truncate" :title="String(s.patch.old)">
              {{ s.patch.old !== undefined ? JSON.stringify(s.patch.old) : '-' }}
            </div>
          </div>
          <div class="overflow-hidden">
            <div class="text-[10px] text-[var(--sp-text-muted)] mb-0.5 uppercase tracking-wider">{{ t('ruleSuggestions.suggestedValue') }}</div>
            <div class="text-[var(--sp-success-text)] truncate" :title="String(s.patch.value)">
              {{ JSON.stringify(s.patch.value) }}
            </div>
          </div>
        </div>

        <div v-if="replays[s.id]" class="space-y-2 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface)] p-2.5 text-xs">
          <p
            role="status"
            class="ui-badge !w-full !justify-start !py-1.5 !px-2.5 !whitespace-normal"
            :class="replays[s.id].status === 'ready'
              ? 'ui-badge-success'
              : replays[s.id].status === 'failed'
                ? 'ui-badge-error'
                : 'ui-badge-warn'"
          >{{ t(replays[s.id].status === 'ready'
            ? 'ruleSuggestions.replayReady'
            : replays[s.id].status === 'failed'
              ? 'ruleSuggestions.replayBlocked'
              : 'ruleSuggestions.replayNeedsReview') }}</p>
          <p v-if="replays[s.id].samples.length === 0" class="text-[var(--sp-text-muted)]">
            {{ t('ruleSuggestions.replayEmpty') }}
          </p>
          <div v-for="sample in replays[s.id].samples" :key="sample.id" class="space-y-1.5 border-t border-[var(--sp-border-subtle)] pt-2">
            <p class="break-words text-[var(--sp-text-secondary)]">{{ t('ruleSuggestions.replayButtons') }} {{ sample.buttons.map((button) => button.text).join(' · ') }}</p>
            <dl class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[11px] break-words">
              <dt class="text-[var(--sp-text-muted)] font-medium">{{ t('ruleSuggestions.currentConfig') }}</dt><dd class="font-mono text-[var(--sp-text)]">{{ matchedLabels(sample, sample.old_matches) }}</dd>
              <dt class="text-[var(--sp-text-muted)] font-medium">{{ t('ruleSuggestions.suggestedValue') }}</dt><dd class="font-mono text-[var(--sp-text)]">{{ matchedLabels(sample, sample.new_matches) }}</dd>
              <dt class="text-[var(--sp-text-muted)] font-medium">{{ t('ruleSuggestions.replaySelected') }}</dt><dd class="font-mono text-[var(--sp-text)]">{{ matchedLabels(sample, [sample.selected]) }}</dd>
            </dl>
            <div class="flex flex-wrap gap-1.5" :aria-label="t('ruleSuggestions.replayReview')">
              <button
                v-for="label in (['correct', 'incorrect', 'none'] as const)"
                :key="label"
                type="button"
                class="ui-btn-secondary !px-2 !py-1 !text-xs"
                :class="sample.label === label
                  ? (label === 'correct'
                    ? '!bg-[var(--sp-success-soft)] !text-[var(--sp-success-text)] !border-[var(--sp-success)]/45 font-medium'
                    : label === 'incorrect'
                      ? '!bg-[var(--sp-danger-soft)] !text-[var(--sp-danger-text)] !border-[var(--sp-danger)]/45 font-medium'
                      : '!bg-[var(--sp-accent-soft)] !text-[var(--sp-accent-text)] !border-[var(--sp-accent)]/45 font-medium')
                  : ''"
                :aria-pressed="sample.label === label"
                :disabled="actionLoading[s.id] || (label !== 'none' && !sample.buttons.some((button) => button.ref === sample.selected && button.selectable))"
                @click="loadReplay(s, sample.id, label)"
              >{{ t(`ruleSuggestions.replayLabel.${label}`) }}</button>
            </div>
          </div>
        </div>

        <!-- 操作按钮 -->
        <div class="flex flex-wrap items-center justify-end gap-2 pt-0.5">
          <button
            v-if="s.kind === 'button_label'"
            type="button"
            class="ui-btn-secondary !py-1 !px-2.5 !text-xs"
            :disabled="actionLoading[s.id]"
            @click="loadReplay(s)"
          >{{ t('ruleSuggestions.replay') }}</button>
          <button
            type="button"
            class="ui-btn-secondary !py-1 !px-2.5 !text-xs inline-flex items-center gap-1"
            :disabled="actionLoading[s.id]"
            @click="handleDismiss(s)"
          >
            <X class="w-3 h-3" />
            <span>{{ t('ruleSuggestions.dismiss') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-primary !py-1 !px-2.5 !text-xs inline-flex items-center gap-1 font-medium shadow-none"
            :disabled="actionLoading[s.id] || (s.kind === 'button_label' && replays[s.id]?.status !== 'ready')"
            @click="handleApply(s)"
          >
            <Check class="w-3 h-3" />
            <span>{{ t('ruleSuggestions.apply') }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
