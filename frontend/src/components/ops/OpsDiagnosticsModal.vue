<script setup lang="ts">
import { ref, watch } from 'vue'
import { Activity, Sparkles, CheckCircle2, AlertTriangle, XCircle, RefreshCw } from '@lucide/vue'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { useAuthStore } from '../../stores/auth'
import { notifyApiError } from '../../lib/notify'
import {
  getHealthAudit,
  runAiDiagnose,
  type HealthAuditResponse,
  type AIDiagnoseResponse,
} from '../../lib/api'

const props = defineProps<{
  isOpen: boolean
  initialAccount?: string
  initialTask?: string
  initialLogExcerpt?: string
}>()

const emit = defineEmits<{
  (e: 'close'): void
}>()

const { t } = useI18n()
const auth = useAuthStore()

const auditLoading = ref(false)
const auditResult = ref<HealthAuditResponse | null>(null)

const aiLoading = ref(false)
const aiQuestion = ref('')
const aiExcerpt = ref('')
const aiResult = ref<AIDiagnoseResponse | null>(null)

const loadAudit = async () => {
  if (!auth.token) return
  auditLoading.value = true
  try {
    auditResult.value = await getHealthAudit()
  } catch (e) {
    notifyApiError(e, 'logs.opsAuditFailed')
  } finally {
    auditLoading.value = false
  }
}

const handleAiDiagnose = async () => {
  if (!auth.token) return
  aiLoading.value = true
  aiResult.value = null
  try {
    aiResult.value = await runAiDiagnose({
      account_name: props.initialAccount || undefined,
      task_name: props.initialTask || undefined,
      log_excerpt: aiExcerpt.value.trim() || undefined,
      question: aiQuestion.value.trim() || undefined,
    })
  } catch (e) {
    notifyApiError(e, 'logs.opsAiDiagnoseFailed')
  } finally {
    aiLoading.value = false
  }
}

watch(
  () => props.isOpen,
  (open) => {
    if (open) {
      aiExcerpt.value = props.initialLogExcerpt || ''
      aiResult.value = null
      if (!auditResult.value) {
        void loadAudit()
      }
    }
  },
)
</script>

<template>
  <Modal
    :isOpen="isOpen"
    :title="t('logs.opsDiagnosticsTitle')"
    variant="drawer"
    size="xl"
    @close="emit('close')"
  >
    <div class="space-y-5 text-sm">
      <!-- Health Audit Section -->
      <section class="ui-card p-4 space-y-3">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2 font-medium text-[var(--sp-text)]">
            <Activity class="w-4 h-4 text-[var(--sp-accent)]" />
            <span>{{ t('logs.opsHealthAudit') }}</span>
            <span
              v-if="auditResult"
              class="ui-badge text-xs font-mono sp-tabular"
              :class="auditResult.score >= 80 ? 'ui-badge-success' : auditResult.score >= 60 ? 'ui-badge-warn' : 'ui-badge-error'"
            >
              {{ auditResult.score }}/100
            </span>
          </div>
          <button
            type="button"
            class="ui-btn-secondary !px-2.5 !py-1 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
            :disabled="auditLoading"
            @click="loadAudit"
          >
            <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': auditLoading }" />
            {{ t('logs.opsRunAudit') }}
          </button>
        </div>

        <div v-if="auditLoading && !auditResult" class="space-y-2 py-2" role="status" :aria-label="t('common.loading')">
          <div v-for="i in 3" :key="i" class="p-2.5 rounded-[var(--sp-radius-sm)] border border-[var(--sp-border-subtle)] bg-[var(--sp-surface-subtle)] space-y-2">
            <div class="ui-skeleton h-3.5 w-32" />
            <div class="ui-skeleton h-3 w-full" />
          </div>
        </div>
        <div v-else-if="auditResult" class="space-y-2">
          <div
            v-for="item in auditResult.checks"
            :key="item.id"
            class="flex items-start gap-2.5 p-2.5 rounded-[var(--sp-radius-sm)] border border-[var(--sp-border-subtle)] bg-[var(--sp-surface-muted)]"
          >
            <CheckCircle2 v-if="item.status === 'ok'" class="w-4 h-4 text-[var(--sp-success)] shrink-0 mt-0.5" />
            <AlertTriangle v-else-if="item.status === 'warn'" class="w-4 h-4 text-[var(--sp-warning)] shrink-0 mt-0.5" />
            <XCircle v-else class="w-4 h-4 text-[var(--sp-danger)] shrink-0 mt-0.5" />
            <div class="min-w-0 flex-1 space-y-0.5">
              <div class="font-medium text-xs text-[var(--sp-text)]">{{ item.title }}</div>
              <div class="text-xs text-[var(--sp-text-secondary)] break-words">{{ item.detail }}</div>
              <div v-if="item.action_hint" class="text-[11px] text-[var(--sp-text-muted)]">
                {{ item.action_hint }}
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- Read-only Redacted AI Diagnose Section -->
      <section class="ui-card p-4 space-y-3">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2 font-medium text-[var(--sp-text)]">
            <Sparkles class="w-4 h-4 text-[var(--sp-accent)]" />
            <span>{{ t('logs.opsAiDiagnose') }}</span>
          </div>
          <span class="text-[11px] text-[var(--sp-text-muted)]">
            {{ t('logs.opsAiReadOnlyHint') }}
          </span>
        </div>

        <div class="space-y-2">
          <input
            v-model="aiQuestion"
            type="text"
            class="ui-input w-full text-xs"
            :placeholder="t('logs.opsAiQuestionPlaceholder')"
          >
          <textarea
            v-model="aiExcerpt"
            rows="4"
            class="ui-input w-full text-xs font-mono"
            :placeholder="t('logs.opsAiExcerptPlaceholder')"
          />
          <div class="flex justify-end">
            <button
              type="button"
              class="ui-btn-primary !px-3.5 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
              :disabled="aiLoading"
              @click="handleAiDiagnose"
            >
              <Sparkles class="w-3.5 h-3.5" :class="{ 'animate-pulse': aiLoading }" />
              {{ aiLoading ? t('common.loading') : t('logs.opsRunAiDiagnose') }}
            </button>
          </div>
        </div>

        <div
          v-if="aiResult"
          class="p-3 rounded-[var(--sp-radius-sm)] border border-[var(--sp-border)] bg-[var(--sp-surface-muted)] space-y-2 text-xs"
        >
          <div class="flex items-center justify-between gap-2">
            <span class="font-medium text-[var(--sp-text)]">{{ t('logs.opsAiRootCause') }}</span>
            <span class="ui-badge ui-badge-info font-mono sp-tabular text-[10px]">
              {{ aiResult.confidence }} · {{ aiResult.sanitized_context_bytes }}B
            </span>
          </div>
          <p class="text-[var(--sp-text-secondary)] whitespace-pre-wrap">{{ aiResult.root_cause }}</p>
          <div v-if="aiResult.suggestions.length > 0" class="space-y-1 pt-1 border-t border-[var(--sp-border-subtle)]">
            <div class="font-medium text-[var(--sp-text)]">{{ t('logs.opsAiSuggestions') }}</div>
            <ul class="list-disc pl-4 space-y-1 text-[var(--sp-text-secondary)]">
              <li v-for="(item, idx) in aiResult.suggestions" :key="idx">{{ item }}</li>
            </ul>
          </div>
        </div>
      </section>
    </div>

    <template #footer>
      <button
        type="button"
        class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs cursor-pointer"
        @click="emit('close')"
      >
        {{ t('common.close') }}
      </button>
    </template>
  </Modal>
</template>
