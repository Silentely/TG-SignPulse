<script setup lang="ts">
import { Download, ExternalLink, RefreshCw, Sparkles } from 'lucide-vue-next'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'
import { isValidHttpUrl } from '../../composables/usePluginsTypes'

const { t } = useI18n()
const {
  communityPluginsEnabled,
  isMarketReadmeOpen,
  marketReadmeTitle,
  renderedMarketReadme,
  marketReadmePlugin,
  loadingMarketReadme,
  installingPluginId,
  handleInstallMarketPlugin,
  handleUpdateMarketPlugin,
} = usePluginsCenterContext()
</script>

<template>
  <Modal
    :title="marketReadmeTitle ? `${t('settings.marketDocTitle')}: ${marketReadmeTitle}` : t('settings.marketDocTitle')"
    :is-open="isMarketReadmeOpen"
    max-width-class="max-w-3xl"
    @close="isMarketReadmeOpen = false"
  >
    <div v-if="loadingMarketReadme" class="py-12 flex flex-col items-center justify-center gap-2 text-[var(--sp-text-secondary)]">
      <RefreshCw class="w-6 h-6 animate-spin text-[var(--sp-accent)]" />
      <span class="text-xs">{{ t('settings.pluginsReloading') }}</span>
    </div>
    <div v-else class="space-y-4 text-xs text-[var(--sp-text-secondary)] leading-relaxed max-h-[70vh] overflow-y-auto pr-2 custom-scrollbar">
      <!-- 插件基础元信息卡片 -->
      <div v-if="marketReadmePlugin" class="p-3 bg-[var(--sp-accent-soft)] border border-[var(--sp-accent)]/30 rounded space-y-2">
        <div class="flex items-center justify-between">
          <h4 class="font-semibold text-[var(--sp-text)] text-sm">
            {{ marketReadmePlugin.name }} ({{ marketReadmePlugin.id }})
          </h4>
          <span class="text-xs font-mono font-bold text-[var(--sp-accent-text)]">
            v{{ marketReadmePlugin.version }}
          </span>
        </div>
        <p class="text-xs text-[var(--sp-text-secondary)]">
          {{ marketReadmePlugin.description }}
        </p>
        <div class="flex items-center gap-3 text-[11px] text-[var(--sp-text-muted)] flex-wrap">
          <span>{{ t('common.author') || '作者' }}: {{ marketReadmePlugin.author }}</span>
          <span v-if="marketReadmePlugin.min_app_version">{{ t('settings.marketMinAppVersion', { v: marketReadmePlugin.min_app_version }) }}</span>
          <span v-if="marketReadmePlugin.updated_at">{{ t('settings.marketUpdatedAt', { d: marketReadmePlugin.updated_at }) }}</span>
          <a
            v-if="isValidHttpUrl(marketReadmePlugin.homepage)"
            :href="marketReadmePlugin.homepage || undefined"
            target="_blank"
            rel="noopener noreferrer"
            class="text-[var(--sp-info-text)] inline-flex items-center gap-1 hover:underline"
          >
            <ExternalLink class="w-3 h-3" />
            {{ t('settings.marketHomepage') }}
          </a>
        </div>
      </div>

      <!-- README Markdown 内容 -->
      <div
        v-if="renderedMarketReadme"
        class="markdown-content p-4 bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] rounded-[var(--sp-radius-lg)] font-sans text-xs leading-relaxed select-text overflow-x-auto"
        v-html="renderedMarketReadme"
      ></div>
      <div
        v-else
        class="p-4 bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] rounded-[var(--sp-radius-lg)] text-xs text-[var(--sp-text-muted)] italic text-center"
      >
        {{ t('settings.noMarketReadme') || '暂无文档说明' }}
      </div>

      <!-- 参数配置规范提示 -->
      <div v-if="marketReadmePlugin?.params_schema && marketReadmePlugin.params_schema.length > 0" class="space-y-1.5">
        <h5 class="font-medium text-[var(--sp-text-secondary)] text-xs">{{ t('settings.marketParamsSchemaTitle') }}</h5>
        <div class="border border-[var(--sp-border)] rounded overflow-hidden">
          <table class="w-full text-[11px]">
            <thead class="bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)]">
              <tr>
                <th class="p-2 text-left font-medium">{{ t('settings.marketParamName') }}</th>
                <th class="p-2 text-left font-medium">{{ t('settings.marketParamType') }}</th>
                <th class="p-2 text-left font-medium">{{ t('settings.marketParamDesc') }}</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[var(--sp-border)]">
              <tr v-for="param in marketReadmePlugin.params_schema" :key="param.name">
                <td class="p-2 font-mono text-[var(--sp-info-text)]">{{ param.name }}</td>
                <td class="p-2 font-mono text-[var(--sp-text-secondary)]">{{ param.type || 'string' }}</td>
                <td class="p-2 text-[var(--sp-text-secondary)]">{{ param.description || param.label || '-' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <template #footer>
      <div class="flex items-center justify-between w-full">
        <button
          type="button"
          class="ui-btn-secondary !text-xs !py-1 !px-3"
          @click="isMarketReadmeOpen = false"
        >
          {{ t('settings.marketDocClose') }}
        </button>
        <div v-if="marketReadmePlugin" class="flex items-center gap-2">
          <button
            v-if="marketReadmePlugin.status === 'not_installed' || marketReadmePlugin.status === 'loaded'"
            type="button"
            class="ui-btn-primary !text-xs !py-1 !px-3 inline-flex items-center gap-1"
            :disabled="installingPluginId === marketReadmePlugin.id || !communityPluginsEnabled"
            :title="communityPluginsEnabled ? '' : t('settings.marketCommunityGateOffHint')"
            @click="handleInstallMarketPlugin(marketReadmePlugin); isMarketReadmeOpen = false"
          >
            <Download class="w-3.5 h-3.5" />
            {{ marketReadmePlugin.status === 'loaded'
              ? t('settings.marketInstallLocal')
              : t('settings.marketInstall') }}
          </button>
          <button
            v-else-if="marketReadmePlugin.status === 'upgradable'"
            type="button"
            class="ui-btn-primary !text-xs !py-1 !px-3 inline-flex items-center gap-1"
            :disabled="installingPluginId === marketReadmePlugin.id || !communityPluginsEnabled"
            :title="communityPluginsEnabled ? '' : t('settings.marketCommunityGateOffHint')"
            @click="handleUpdateMarketPlugin(marketReadmePlugin); isMarketReadmeOpen = false"
          >
            <Sparkles class="w-3.5 h-3.5" />
            {{ t('settings.marketUpdate') }}
          </button>
        </div>
      </div>
    </template>
  </Modal>
</template>
