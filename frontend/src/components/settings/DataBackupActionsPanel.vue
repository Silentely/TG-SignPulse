<script setup lang="ts">
/**
 * 完整数据归档下载/恢复与轻量配置 JSON 导入/导出操作区。
 */
import { ref } from 'vue'
import {
  FileJson,
  RefreshCw,
  FolderGit2,
  Download,
  Archive,
} from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'

defineProps<{
  dataLoading?: boolean
  backupLoading?: boolean
}>()

const emit = defineEmits<{
  (e: 'backup-download'): void
  (e: 'archive-import', file: File): void
  (e: 'export-json'): void
  (e: 'import-json', file: File): void
}>()

const { t } = useI18n()

/** 隐藏的归档恢复文件输入 */
const archiveFileRef = ref<HTMLInputElement | null>(null)
/** 隐藏的 JSON 导入文件输入：键盘/读屏用户通过下方按钮触发文件选择 */
const importFileRef = ref<HTMLInputElement | null>(null)

const onArchiveFileChange = (e: Event) => {
  const target = e.target as HTMLInputElement
  if (target.files && target.files[0]) {
    emit('archive-import', target.files[0])
    target.value = ''
  }
}

const onFileChange = (e: Event) => {
  const target = e.target as HTMLInputElement
  if (target.files && target.files[0]) {
    emit('import-json', target.files[0])
    target.value = ''
  }
}
</script>

<template>
  <div class="space-y-5">
    <!-- 完整数据归档直接下载 -->
    <div class="p-4 bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.015] border border-[var(--sp-border)] rounded-[var(--sp-radius-lg)] space-y-3">
      <div>
        <h3 class="text-sm font-medium text-[var(--sp-text)] font-semibold flex items-center gap-1.5">
          <Archive class="w-4 h-4 text-[var(--sp-accent)]" />
          {{ t('settings.fullArchiveDownloadTitle') }}
        </h3>
        <p class="text-xs text-[var(--sp-text-muted)] mt-1 leading-relaxed">{{ t('settings.fullArchiveDownloadDesc') }}</p>
      </div>
      <button
        type="button"
        class="ui-btn-primary w-full !px-4 !py-2.5 flex items-center justify-center gap-2"
        :disabled="backupLoading"
        @click="emit('backup-download')"
      >
        <RefreshCw v-if="backupLoading" class="w-4 h-4 animate-spin" />
        <Download v-else class="w-4 h-4" />
        {{ backupLoading ? t('common.processing') : t('settings.fullArchiveDownloadAction') }}
      </button>

      <!-- 归档恢复：上传 .spbak / .tar.gz 覆盖恢复数据目录 -->
      <div class="pt-3 border-t border-[var(--sp-border)] space-y-2">
        <p class="text-[11px] text-[var(--sp-text-muted)] leading-relaxed">{{ t('settings.backupImportHint') }}</p>
        <input
          ref="archiveFileRef"
          type="file"
          accept=".spbak,.tar.gz"
          class="hidden"
          @change="onArchiveFileChange"
        />
        <button
          type="button"
          class="ui-btn-secondary w-full !px-4 !py-2 flex items-center justify-center gap-2"
          :disabled="backupLoading"
          @click="archiveFileRef?.click()"
        >
          <RefreshCw v-if="backupLoading" class="w-4 h-4 animate-spin" />
          <Archive v-else class="w-4 h-4" />
          {{ backupLoading ? t('common.processing') : t('settings.backupImportAction') }}
        </button>
      </div>
    </div>

    <!-- 轻量配置 JSON 迁移 -->
    <div class="p-4 bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.015] border border-[var(--sp-border)] rounded-[var(--sp-radius-lg)] space-y-3">
      <div>
        <h3 class="text-sm font-medium text-[var(--sp-text)] font-semibold flex items-center gap-1.5">
          <FileJson class="w-4 h-4 text-[var(--sp-warning)]" />
          {{ t('settings.configMigrateTitle') }}
        </h3>
        <p class="text-xs text-[var(--sp-text-muted)] mt-1 leading-relaxed">{{ t('settings.configMigrateDesc') }}</p>
      </div>

      <div class="flex flex-col sm:flex-row gap-3 pt-1">
        <button
          type="button"
          class="ui-btn-secondary flex-1 !px-4 !py-2 flex items-center justify-center gap-1.5"
          :disabled="dataLoading"
          @click="emit('export-json')"
        >
          <Download class="w-4 h-4" />
          {{ dataLoading ? t('common.processing') : t('settings.exportJson') }}
        </button>
        <div class="relative flex-1">
          <input
            ref="importFileRef"
            type="file"
            accept="application/json,.json"
            class="hidden"
            :disabled="dataLoading"
            @change="onFileChange"
          />
          <button
            type="button"
            class="ui-btn-secondary w-full !px-4 !py-2 flex items-center justify-center gap-1.5"
            :disabled="dataLoading"
            @click="importFileRef?.click()"
          >
            <FolderGit2 class="w-4 h-4" />
            {{ t('settings.importJson') }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
