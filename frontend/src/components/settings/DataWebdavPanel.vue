<script setup lang="ts">
/**
 * WebDAV 远端备份配置面板：状态条、快捷预设、连接表单、远端文件列表与立即上传归档。
 */
import {
  Cloud,
  HardDrive,
  RefreshCw,
  Download,
  Archive,
  Sparkles,
} from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import type { SettingsFormState } from '../../lib/settings-form'
import type { BackupStatus, RemoteBackupFile } from '../../lib/api'

const props = defineProps<{
  modelValue: SettingsFormState
  webdavPasswordSet?: boolean
  backupStatus: BackupStatus | null
  remoteFiles: RemoteBackupFile[]
  remoteMessage: string
  remoteDownloadName: string
  backupLoading?: boolean
  webdavTestLoading?: boolean
  webdavListLoading?: boolean
  advancedLoading?: boolean
  archiveFormat: 'auto' | 'tar.gz' | 'spbak'
  archivePassword: string
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: SettingsFormState): void
  (e: 'update:archiveFormat', value: 'auto' | 'tar.gz' | 'spbak'): void
  (e: 'update:archivePassword', value: string): void
  (e: 'webdav-test'): void
  (e: 'webdav-list'): void
  (e: 'webdav-download', name: string): void
  (e: 'backup-export'): void
}>()

const { t } = useI18n()

const update = <K extends keyof SettingsFormState>(key: K, value: SettingsFormState[K]) => {
  emit('update:modelValue', { ...props.modelValue, [key]: value } as SettingsFormState)
}

const onStringInput = (key: keyof SettingsFormState, e: Event) => {
  update(key, (e.target as HTMLInputElement).value as never)
}

const onArchiveFormatChange = (e: Event) => {
  const value = (e.target as HTMLSelectElement).value as 'auto' | 'tar.gz' | 'spbak'
  emit('update:archiveFormat', value)
}

const onArchivePasswordInput = (e: Event) => {
  emit('update:archivePassword', (e.target as HTMLInputElement).value)
}

const formatBytes = (n?: number | null) => {
  if (n == null || !Number.isFinite(n)) return ''
  const units = ['B', 'KB', 'MB', 'GB']
  let v = Number(n)
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i += 1
  }
  return i === 0 ? `${Math.round(v)} ${units[i]}` : `${v.toFixed(1)} ${units[i]}`
}

interface WebdavPreset {
  id: string
  labelKey: string
  url: string
}

const webdavPresets: WebdavPreset[] = [
  {
    id: 'jianguoyun',
    labelKey: 'settings.presetJianguoyun',
    url: 'https://dav.jianguoyun.com/dav/',
  },
  {
    id: 'nextcloud',
    labelKey: 'settings.presetNextcloud',
    url: 'https://your-domain/remote.php/dav/files/USERNAME/',
  },
  {
    id: 'infinicloud',
    labelKey: 'settings.presetInfinicloud',
    url: 'https://teracloud.jp/dav/',
  },
  {
    id: 'alist',
    labelKey: 'settings.presetAlist',
    url: 'https://your-alist-domain/dav',
  },
]

const applyWebdavPreset = (preset: WebdavPreset) => {
  emit('update:modelValue', {
    ...props.modelValue,
    webdavUrl: preset.url,
    webdavRemoteDir: props.modelValue.webdavRemoteDir || 'tg-signpulse-backups',
  })
}
</script>

<template>
  <div class="space-y-5">
    <!-- 状态指示条 -->
    <div v-if="backupStatus" class="p-3 bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.02] border border-[var(--sp-border)] rounded-[var(--sp-radius-lg)] text-xs space-y-1.5">
      <div class="flex flex-wrap items-center justify-between gap-2 text-[var(--sp-text-secondary)]">
        <span class="font-mono flex items-center gap-1.5 truncate">
          <HardDrive class="w-3.5 h-3.5 text-[var(--sp-text-muted)] shrink-0" />
          {{ backupStatus.data_dir }}
          <span class="text-[var(--sp-text-muted)]">· {{ backupStatus.size_human }}</span>
          <span :class="backupStatus.writable ? 'text-[var(--sp-success-text)]' : 'text-[var(--sp-warning-text)]'">
            ({{ backupStatus.writable ? t('settings.backupWritable') : t('settings.backupReadonly') }})
          </span>
        </span>
        <div class="flex items-center gap-2 text-[11px]">
          <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[var(--sp-surface-muted)]">
            WebDAV:
            <span :class="backupStatus.webdav_configured ? 'text-[var(--sp-success-text)] font-medium' : 'text-[var(--sp-text-muted)]'">
              {{ backupStatus.webdav_configured ? t('settings.webdavConfiguredYes') : t('settings.webdavConfiguredNo') }}
            </span>
          </span>
        </div>
      </div>
    </div>

    <!-- WebDAV 配置区块 -->
    <div class="space-y-4">
      <div>
        <h3 class="text-sm font-medium text-[var(--sp-text)] font-semibold">{{ t('settings.fullBackup') }}</h3>
        <p class="text-xs text-[var(--sp-text-muted)] mt-0.5 leading-relaxed">{{ t('settings.fullBackupDesc') }}</p>
      </div>

      <!-- WebDAV 快捷预设 (Quick Presets) -->
      <div class="p-2.5 rounded-[var(--sp-radius-lg)] bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] space-y-1.5">
        <div class="flex items-center gap-1.5 text-xs text-[var(--sp-text-secondary)] font-medium">
          <Sparkles class="w-3.5 h-3.5 text-[var(--sp-warning)]" />
          <span>{{ t('settings.quickPresets') }}</span>
          <span class="text-[10px] text-[var(--sp-text-muted)] font-normal">({{ t('settings.quickPresetsHint') }})</span>
        </div>
        <div class="flex flex-wrap gap-1.5">
          <button
            v-for="preset in webdavPresets"
            :key="preset.id"
            type="button"
            class="px-2.5 py-1 text-[11px] rounded-[var(--sp-radius)] font-medium transition-colors bg-[var(--sp-surface)] text-[var(--sp-text-secondary)] hover:text-[var(--sp-accent-text)] hover:border-[var(--sp-accent)] hover:bg-[var(--sp-accent-soft)] border border-[var(--sp-border)]"
            @click="applyWebdavPreset(preset)"
          >
            {{ t(preset.labelKey) }}
          </button>
        </div>
      </div>

      <div class="space-y-1.5">
        <label class="ui-label" for="webdav-url">{{ t('settings.webdavUrl') }}</label>
        <input
          id="webdav-url"
          :value="modelValue.webdavUrl"
          @input="onStringInput('webdavUrl', $event)"
          type="url"
          :placeholder="t('settings.webdavUrlPlaceholder')"
          class="ui-input"
          autocomplete="off"
          autocapitalize="off"
          spellcheck="false"
          data-lpignore="true"
          data-form-type="other"
        >
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
        <div class="space-y-1.5">
          <label class="ui-label" for="webdav-username">{{ t('settings.webdavUsername') }}</label>
          <input
            id="webdav-username"
            name="webdav-account-user"
            :value="modelValue.webdavUsername"
            @input="onStringInput('webdavUsername', $event)"
            type="text"
            class="ui-input"
            autocomplete="off"
            autocapitalize="off"
            spellcheck="false"
            data-lpignore="true"
            data-form-type="other"
          >
        </div>
        <div class="space-y-1.5">
          <label class="ui-label" for="webdav-password">{{ t('settings.webdavPassword') }}</label>
          <input
            id="webdav-password"
            name="webdav-account-pass"
            :value="modelValue.webdavPassword"
            @input="onStringInput('webdavPassword', $event)"
            type="password"
            class="ui-input"
            autocomplete="new-password"
            data-lpignore="true"
            data-form-type="other"
            :placeholder="webdavPasswordSet ? t('settings.webdavPasswordSavedHint') : t('settings.webdavPasswordHint')"
          >
        </div>
      </div>

      <div class="space-y-1.5">
        <label class="ui-label" for="webdav-remote-dir">{{ t('settings.webdavRemoteDir') }}</label>
        <input
          id="webdav-remote-dir"
          :value="modelValue.webdavRemoteDir"
          @input="onStringInput('webdavRemoteDir', $event)"
          type="text"
          placeholder="tg-signpulse-backups"
          class="ui-input"
          autocomplete="off"
          autocapitalize="off"
          spellcheck="false"
          data-lpignore="true"
          data-form-type="other"
        >
      </div>

      <div class="flex items-center justify-between p-3 rounded-[var(--sp-radius-lg)] bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.02] border border-[var(--sp-border)]">
        <div class="space-y-0.5">
          <label class="text-xs font-medium text-[var(--sp-text-secondary)] block">
            {{ t('settings.webdavSkipSslVerify') }}
          </label>
          <p class="text-[11px] text-[var(--sp-text-muted)] leading-relaxed">
            {{ t('settings.webdavSkipSslVerifyDesc') }}
          </p>
        </div>
        <button
          id="webdav-skip-ssl-verify"
          type="button"
          class="ui-switch"
          role="switch"
          :aria-label="t('settings.webdavSkipSslVerify')"
          :aria-checked="modelValue.webdavSkipSslVerify"
          :class="modelValue.webdavSkipSslVerify ? 'ui-switch-on' : ''"
          @click="update('webdavSkipSslVerify', !modelValue.webdavSkipSslVerify)"
        >
          <span class="ui-switch-knob" />
        </button>
      </div>

      <div class="flex items-center justify-between p-3 rounded-[var(--sp-radius-lg)] bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.02] border border-[var(--sp-border)]">
        <div class="space-y-0.5">
          <label class="text-xs font-medium text-[var(--sp-text-secondary)] block">
            {{ t('settings.webdavAllowPrivate') }}
          </label>
          <p class="text-[11px] text-[var(--sp-text-muted)] leading-relaxed">
            {{ t('settings.webdavAllowPrivateDesc') }}
          </p>
        </div>
        <button
          id="webdav-allow-private"
          type="button"
          class="ui-switch"
          role="switch"
          :aria-label="t('settings.webdavAllowPrivate')"
          :aria-checked="!!modelValue.webdavAllowPrivate"
          :class="modelValue.webdavAllowPrivate ? 'ui-switch-on' : ''"
          @click="update('webdavAllowPrivate', !modelValue.webdavAllowPrivate)"
        >
          <span class="ui-switch-knob" />
        </button>
      </div>

      <div class="flex flex-col sm:flex-row gap-2 pt-1">
        <button
          type="button"
          class="ui-btn-secondary flex-1 !px-4 !py-2"
          :disabled="webdavTestLoading || advancedLoading"
          @click="emit('webdav-test')"
        >
          {{ webdavTestLoading ? t('settings.testing') : t('settings.webdavTest') }}
        </button>
        <button
          type="button"
          class="ui-btn-secondary flex-1 !px-4 !py-2 flex items-center justify-center gap-1.5"
          :disabled="webdavListLoading || advancedLoading"
          @click="emit('webdav-list')"
        >
          <RefreshCw v-if="webdavListLoading" class="w-3.5 h-3.5 animate-spin" />
          {{ webdavListLoading ? t('common.processing') : t('settings.webdavListRemote') }}
        </button>
      </div>

      <!-- WebDAV 远端文件列表 -->
      <div v-if="remoteFiles.length || remoteMessage" class="text-xs space-y-2 pt-2 border-t border-[var(--sp-border)]">
        <div class="flex items-center justify-between text-[var(--sp-text-muted)]">
          <span v-if="remoteFiles.length" class="text-[11px] font-medium text-[var(--sp-text-secondary)]">
            {{ t('settings.remoteFilesCount', { count: remoteFiles.length }) }}
          </span>
          <span v-else-if="remoteMessage" class="text-[11px]">{{ remoteMessage }}</span>
          <span class="text-[10px] text-[var(--sp-text-muted)]">{{ t('settings.webdavDownloadHint') }}</span>
        </div>

        <ul v-if="remoteFiles.length" class="space-y-1.5 max-h-44 overflow-y-auto">
          <li
            v-for="f in remoteFiles"
            :key="f.name + (f.mtime || '')"
            class="flex items-center justify-between gap-2 p-2 rounded-[var(--sp-radius-lg)] bg-[var(--sp-surface-subtle)] bg-[var(--sp-surface)]/[0.02] border border-[var(--sp-border)] hover:bg-[var(--sp-surface-muted)] transition-colors"
          >
            <div class="flex items-center gap-2 min-w-0">
              <Archive class="w-3.5 h-3.5 text-[var(--sp-accent)] shrink-0" />
              <span class="font-mono text-xs text-[var(--sp-text-secondary)] truncate">{{ f.name }}</span>
              <span v-if="f.size_bytes != null" class="text-[10px] px-1.5 py-0.2 rounded bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] shrink-0">
                {{ formatBytes(f.size_bytes) }}
              </span>
              <span v-if="f.mtime" class="text-[10px] text-[var(--sp-text-muted)] hidden sm:inline shrink-0">· {{ f.mtime }}</span>
            </div>
            <button
              type="button"
              class="ui-btn-secondary shrink-0 !px-2.5 !py-1 !text-xs flex items-center gap-1"
              :disabled="remoteDownloadName === f.name"
              @click="emit('webdav-download', f.name)"
            >
              <RefreshCw v-if="remoteDownloadName === f.name" class="w-3 h-3 animate-spin" />
              <Download v-else class="w-3 h-3" />
              {{ remoteDownloadName === f.name ? t('common.processing') : t('settings.webdavDownload') }}
            </button>
          </li>
        </ul>
      </div>
    </div>

    <!-- 立即创建备份主按钮 -->
    <div class="pt-4 border-t border-[var(--sp-border)] space-y-3">
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <label class="block">
          <span class="text-xs font-medium text-[var(--sp-text-secondary)]">{{ t('settings.archiveFormatLabel') }}</span>
          <select
            :value="archiveFormat"
            class="ui-input mt-1 w-full"
            @change="onArchiveFormatChange"
          >
            <option value="auto">{{ t('settings.archiveFormatAuto') }}</option>
            <option value="tar.gz">{{ t('settings.archiveFormatTarGz') }}</option>
            <option value="spbak">{{ t('settings.archiveFormatSpbak') }}</option>
          </select>
        </label>
        <label class="block">
          <span class="text-xs font-medium text-[var(--sp-text-secondary)]">{{ t('settings.archivePasswordLabel') }}</span>
          <input
            :value="archivePassword"
            type="password"
            :placeholder="t('settings.archivePasswordPlaceholder')"
            class="ui-input mt-1 w-full"
            @input="onArchivePasswordInput"
          />
        </label>
      </div>
      <button
        type="button"
        class="ui-btn-primary w-full !px-4 !py-2.5 flex items-center justify-center gap-2"
        :disabled="backupLoading"
        @click="emit('backup-export')"
      >
        <RefreshCw v-if="backupLoading" class="w-4 h-4 animate-spin" />
        <Cloud v-else class="w-4 h-4" />
        {{ backupLoading ? t('common.processing') : t('settings.exportBackupAction') }}
      </button>
    </div>
  </div>
</template>
