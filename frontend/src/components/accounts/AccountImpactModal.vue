<script setup lang="ts">
import Modal from '../Modal.vue'
import type { AccountChangePlan } from '../../lib/api/accounts'

defineProps<{ isOpen: boolean; plan: AccountChangePlan | null; loading: boolean; error?: string }>()
defineEmits<{ close: []; apply: [] }>()
</script>

<template>
  <Modal :isOpen="isOpen" title="Account change impact / 账号变更影响" @close="$emit('close')">
    <div v-if="plan" class="space-y-4">
      <p class="font-semibold text-[var(--sp-text)] font-mono text-sm">{{ plan.old_name }} → {{ plan.operation === 'delete' ? 'Delete / 删除' : plan.new_name }}</p>
      <dl class="space-y-2 text-sm bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] rounded-[var(--sp-radius)] p-3">
        <div><dt class="ui-label">Tasks / 任务 ({{ plan.affected_tasks.length }})</dt><dd class="text-[var(--sp-text)]">{{ plan.affected_tasks.map(task => task.name).join(', ') || '—' }}</dd></div>
        <div><dt class="ui-label">Jobs / 调度 ({{ plan.affected_jobs.length }})</dt><dd class="text-[var(--sp-text)]">{{ plan.affected_jobs.join(', ') || '—' }}</dd></div>
        <div><dt class="ui-label">Monitors / 监听 ({{ plan.affected_monitors.length }})</dt><dd class="text-[var(--sp-text)]">{{ plan.affected_monitors.join(', ') || '—' }}</dd></div>
        <div><dt class="ui-label">History / 历史 ({{ plan.history_paths.length }})</dt><dd class="text-[var(--sp-text)]">{{ plan.history_policy === 'retain' ? 'Retain / 保留' : 'Delete permanently / 永久删除' }}</dd></div>
        <div><dt class="ui-label">Plugin storage / 插件存储</dt><dd class="text-[var(--sp-text)]">{{ plan.plugin_namespaces.join(', ') || '—' }}</dd></div>
      </dl>
      <ul
        v-if="plan.warnings && plan.warnings.length"
        class="rounded-[var(--sp-radius)] border border-[var(--sp-warning)]/35 bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] px-3 py-2 space-y-1 text-xs"
      >
        <li v-for="warning in plan.warnings" :key="warning">{{ warning }}</li>
      </ul>
      <p v-if="error" class="ui-alert-error" role="alert">{{ error }}</p>
      <div class="flex justify-end gap-2.5">
        <button class="ui-btn-secondary cursor-pointer" type="button" :disabled="loading" @click="$emit('close')">Cancel / 取消</button>
        <button
          :class="plan.operation === 'delete' ? 'ui-btn-danger' : 'ui-btn-primary'"
          class="cursor-pointer"
          type="button"
          :disabled="loading"
          @click="$emit('apply')"
        >
          {{ loading ? 'Applying… / 执行中…' : 'Confirm change / 确认变更' }}
        </button>
      </div>
    </div>
  </Modal>
</template>
