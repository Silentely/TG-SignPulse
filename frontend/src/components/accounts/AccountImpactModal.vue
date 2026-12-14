<script setup lang="ts">
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import type { AccountChangePlan } from '../../lib/api/accounts'

defineProps<{ isOpen: boolean; plan: AccountChangePlan | null; loading: boolean; error?: string }>()
const emit = defineEmits<{ close: []; apply: [] }>()
const { t } = useI18n()
</script>

<template>
  <Modal
    :isOpen="isOpen"
    :title="t('accounts.impactTitle')"
    size="md"
    :busy="loading"
    :close-on-backdrop="!loading"
    @close="emit('close')"
  >
    <div v-if="plan" class="space-y-4">
      <p class="font-semibold text-[var(--sp-text)] font-mono text-sm">
        {{ plan.old_name }} → {{ plan.operation === 'delete' ? t('accounts.impactDeleteOp') : plan.new_name }}
      </p>
      <dl class="space-y-2 text-sm bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] rounded-[var(--sp-radius)] p-3">
        <div>
          <dt class="ui-label">{{ t('accounts.impactAffectedTasks', { count: plan.affected_tasks.length }) }}</dt>
          <dd class="text-[var(--sp-text)]">{{ plan.affected_tasks.map(task => task.name).join(', ') || '—' }}</dd>
        </div>
        <div>
          <dt class="ui-label">{{ t('accounts.impactAffectedJobs', { count: plan.affected_jobs.length }) }}</dt>
          <dd class="text-[var(--sp-text)]">{{ plan.affected_jobs.join(', ') || '—' }}</dd>
        </div>
        <div>
          <dt class="ui-label">{{ t('accounts.impactAffectedMonitors', { count: plan.affected_monitors.length }) }}</dt>
          <dd class="text-[var(--sp-text)]">{{ plan.affected_monitors.join(', ') || '—' }}</dd>
        </div>
        <div>
          <dt class="ui-label">{{ t('accounts.impactHistory', { count: plan.history_paths.length }) }}</dt>
          <dd class="text-[var(--sp-text)]">
            {{ plan.history_policy === 'retain' ? t('accounts.impactHistoryRetain') : t('accounts.impactHistoryDelete') }}
          </dd>
        </div>
        <div>
          <dt class="ui-label">{{ t('accounts.impactPluginStorage') }}</dt>
          <dd class="text-[var(--sp-text)]">{{ plan.plugin_namespaces.join(', ') || '—' }}</dd>
        </div>
      </dl>
      <ul
        v-if="plan.warnings && plan.warnings.length"
        class="rounded-[var(--sp-radius)] border border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] px-3 py-2 space-y-1 text-xs"
      >
        <li v-for="warning in plan.warnings" :key="warning">{{ warning }}</li>
      </ul>
      <p v-if="error" class="ui-alert-error" role="alert">{{ error }}</p>
    </div>

    <template #footer>
      <button
        class="ui-btn-secondary cursor-pointer"
        type="button"
        :disabled="loading"
        @click="emit('close')"
      >
        {{ t('common.cancel') }}
      </button>
      <button
        v-if="plan"
        :class="plan.operation === 'delete' ? 'ui-btn-danger' : 'ui-btn-primary'"
        class="cursor-pointer inline-flex items-center gap-1.5"
        type="button"
        :disabled="loading"
        @click="emit('apply')"
      >
        <span v-if="loading" class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
        {{ loading ? t('accounts.impactApplying') : t('accounts.impactConfirm') }}
      </button>
    </template>
  </Modal>
</template>
