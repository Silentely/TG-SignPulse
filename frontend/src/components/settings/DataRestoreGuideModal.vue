<script setup lang="ts">
/**
 * 灾难恢复指引弹窗：提供 Docker 与宿主机环境下的停服解压恢复命令与一键复制。
 */
import { ref, computed } from 'vue'
import { AlertTriangle, Copy, Check } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'

const props = defineProps<{
  open: boolean
  dataDir?: string
}>()

const emit = defineEmits<{
  (e: 'close'): void
}>()

const { t } = useI18n()

const restoreEnvTab = ref<'docker' | 'host'>('docker')
const copied = ref(false)

const restoreCommand = computed(() => {
  const dataDir = props.dataDir || '/app/data'
  if (restoreEnvTab.value === 'docker') {
    return `# 1. 停止运行中的容器\ndocker stop tg-signpulse\n\n# 2. 将备份包解压覆盖至宿主机挂载目录（请将 <宿主机数据挂载目录> 替换为实际宿主机路径，例如 ./data）\ntar -xzf tg-signpulse-backup-*.tar.gz -C "<宿主机数据挂载目录，如 ./data>"\n\n# 3. 重新启动容器\ndocker start tg-signpulse`
  }
  return `# 1. 停止后台服务进程\npkill -f "backend.main"\n\n# 2. 解压覆盖到数据目录\ntar -xzf tg-signpulse-backup-*.tar.gz -C "${dataDir}"\n\n# 3. 重新拉起后台服务\nnohup python3 -m backend.main > run.log 2>&1 &`
})

const copyRestoreCommand = async () => {
  try {
    await navigator.clipboard.writeText(restoreCommand.value)
    copied.value = true
    setTimeout(() => {
      copied.value = false
    }, 2000)
  } catch {
    // fallback
  }
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 backdrop-blur-sm animate-fade-in"
      @click.self="emit('close')"
    >
      <div class="bg-[var(--sp-surface)] rounded-[var(--sp-radius-card)] shadow-xl max-w-xl w-full border border-[var(--sp-border)] p-5 space-y-4">
        <div class="flex items-center justify-between pb-3 border-b border-[var(--sp-border)]">
          <div class="flex items-center gap-2">
            <AlertTriangle class="w-4 h-4 text-[var(--sp-warning)]" />
            <h3 class="text-sm font-semibold text-[var(--sp-text)] font-semibold">{{ t('settings.restoreGuideTitle') }}</h3>
          </div>
          <button
            type="button"
            class="text-[var(--sp-text-muted)] hover:text-[var(--sp-text)] text-lg leading-none"
            @click="emit('close')"
          >
            ×
          </button>
        </div>

        <p class="text-xs text-[var(--sp-text-secondary)] leading-relaxed">
          {{ t('settings.restoreGuideSubtitle') }}
        </p>

        <!-- 停服警告提示 -->
        <div class="p-2.5 rounded-[var(--sp-radius)] bg-[var(--sp-warning-soft)] border border-[var(--sp-warning)]/30 text-xs text-[var(--sp-warning-text)] flex items-start gap-2">
          <AlertTriangle class="w-4 h-4 shrink-0 mt-0.5" />
          <div class="space-y-1">
            <p class="font-medium">{{ t('settings.restoreGuideStep1') }}</p>
            <p class="text-[11px] opacity-90">{{ t('settings.restoreGuideStep2') }}</p>
          </div>
        </div>

        <!-- 恢复环境切换 -->
        <div class="flex border-b border-[var(--sp-border)] gap-4 text-xs">
          <button
            type="button"
            class="pb-1.5 font-medium transition-colors border-b-2"
            :class="restoreEnvTab === 'docker' ? 'border-[var(--sp-accent)] text-[var(--sp-accent-text)]' : 'border-transparent text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
            @click="restoreEnvTab = 'docker'"
          >
            {{ t('settings.restoreGuideTabDocker') }}
          </button>
          <button
            type="button"
            class="pb-1.5 font-medium transition-colors border-b-2"
            :class="restoreEnvTab === 'host' ? 'border-[var(--sp-accent)] text-[var(--sp-accent-text)]' : 'border-transparent text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
            @click="restoreEnvTab = 'host'"
          >
            {{ t('settings.restoreGuideTabHost') }}
          </button>
        </div>

        <!-- 命令展示区 -->
        <div class="relative bg-[var(--sp-terminal-bg)] border border-[var(--sp-terminal-border)] rounded-[var(--sp-radius-lg)] p-3 text-[var(--sp-terminal-text)] font-mono text-xs overflow-x-auto">
          <button
            type="button"
            class="absolute top-2.5 right-2.5 p-1 rounded bg-[var(--sp-terminal-surface)] border border-[var(--sp-terminal-border)] text-[var(--sp-terminal-muted)] hover:text-[var(--sp-terminal-text)] transition-colors"
            :title="t('common.copy')"
            @click="copyRestoreCommand"
          >
            <Check v-if="copied" class="w-3.5 h-3.5 text-[var(--sp-success)]" />
            <Copy v-else class="w-3.5 h-3.5" />
          </button>
          <pre class="whitespace-pre-wrap leading-relaxed">{{ restoreCommand }}</pre>
        </div>

        <div class="flex justify-end pt-2">
          <button
            type="button"
            class="ui-btn-secondary !text-xs !px-4 !py-1.5"
            @click="emit('close')"
          >
            {{ t('common.close') }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
