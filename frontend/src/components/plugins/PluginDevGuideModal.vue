<script setup lang="ts">
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const { isDevGuideOpen } = usePluginsCenterContext()
</script>

<template>
  <Modal
    :title="t('settings.pluginsDevGuideTitle')"
    :is-open="isDevGuideOpen"
    max-width-class="max-w-3xl"
    @close="isDevGuideOpen = false"
  >
    <div class="space-y-4 text-xs text-[var(--sp-text-secondary)] leading-relaxed">
      <!-- 1. 架构定位 -->
      <div class="p-3 bg-[var(--sp-accent-soft)] border border-[var(--sp-accent)]/30 rounded space-y-1.5">
        <h4 class="font-semibold text-[var(--sp-text)] text-[13px]">
          {{ t('settings.pluginsGuideIntroTitle') }}
        </h4>
        <p class="text-[11px] text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsGuideIntroDesc') }}
        </p>
      </div>

      <!-- 2. 执行模式 -->
      <div class="space-y-2">
        <h4 class="font-semibold text-[var(--sp-text)] text-[12px]">
          {{ t('settings.pluginsGuideModeTitle') }}
        </h4>
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
          <div class="p-2.5 border border-[var(--sp-link)]/30 rounded bg-[var(--sp-accent-soft)] space-y-1">
            <span class="font-mono font-bold text-[var(--sp-info-text)] text-[11px]">{{ t('settings.pluginsGuideModeReactiveName') }}</span>
            <p class="text-[11px] text-[var(--sp-text-secondary)]">
              {{ t('settings.pluginsGuideModeReactiveDesc') }}
            </p>
          </div>
          <div class="p-2.5 border border-[var(--sp-success)]/30 rounded bg-[var(--sp-success-soft)] space-y-1">
            <span class="font-mono font-bold text-[var(--sp-success-text)] text-[11px]">{{ t('settings.pluginsGuideModeActiveName') }}</span>
            <p class="text-[11px] text-[var(--sp-text-secondary)]">
              {{ t('settings.pluginsGuideModeActiveDesc') }}
            </p>
          </div>
        </div>
      </div>

      <!-- 3. PluginContext 核心能力 -->
      <div class="space-y-2">
        <h4 class="font-semibold text-[var(--sp-text)] text-[12px]">
          {{ t('settings.pluginsGuideContextTitle') }}
        </h4>
        <div class="border border-[var(--sp-border)] rounded overflow-hidden">
          <table class="w-full text-left text-[11px]">
            <thead class="bg-[var(--sp-surface-subtle)] text-[var(--sp-text-muted)] font-mono">
              <tr>
                <th class="p-2 border-b border-[var(--sp-border)]">{{ t('settings.pluginsGuideContextMethod') }}</th>
                <th class="p-2 border-b border-[var(--sp-border)]">{{ t('settings.pluginsGuideContextDesc') }}</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[var(--sp-border)] font-mono">
              <tr>
                <td class="p-2 text-[var(--sp-info-text)] font-semibold">ctx.message</td>
                <td class="p-2 text-[var(--sp-text-secondary)] font-sans">{{ t('settings.pluginsGuideCtxMessage') }}</td>
              </tr>
              <tr>
                <td class="p-2 text-[var(--sp-info-text)] font-semibold">await ctx.reply(text)</td>
                <td class="p-2 text-[var(--sp-text-secondary)] font-sans">{{ t('settings.pluginsGuideCtxReply') }}</td>
              </tr>
              <tr>
                <td class="p-2 text-[var(--sp-info-text)] font-semibold">await ctx.send_message(text)</td>
                <td class="p-2 text-[var(--sp-text-secondary)] font-sans">{{ t('settings.pluginsGuideCtxSend') }}</td>
              </tr>
              <tr>
                <td class="p-2 text-[var(--sp-info-text)] font-semibold">await ctx.react(emoji)</td>
                <td class="p-2 text-[var(--sp-text-secondary)] font-sans">{{ t('settings.pluginsGuideCtxReact') }}</td>
              </tr>
              <tr>
                <td class="p-2 text-[var(--sp-info-text)] font-semibold">ctx.storage</td>
                <td class="p-2 text-[var(--sp-text-secondary)] font-sans">{{ t('settings.pluginsGuideCtxStorage') }}</td>
              </tr>
              <tr>
                <td class="p-2 text-[var(--sp-info-text)] font-semibold">ctx.log(message)</td>
                <td class="p-2 text-[var(--sp-text-secondary)] font-sans">{{ t('settings.pluginsGuideCtxLog') }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- 4. 元数据规范 -->
      <div class="space-y-1.5">
        <h4 class="font-semibold text-[var(--sp-text)] text-[12px]">
          {{ t('settings.pluginsGuideMetaTitle') }}
        </h4>
        <p class="text-[11px] text-[var(--sp-text-secondary)]">
          {{ t('settings.pluginsGuideMetaDesc') }}
        </p>
        <pre class="p-3 bg-[var(--sp-terminal-bg)] border border-[var(--sp-terminal-border)] text-[var(--sp-terminal-text)] rounded font-mono text-[11px] leading-relaxed overflow-x-auto">VERSION = "1.0.0"
UPDATED_AT = "2026-09-11"
AUTHOR = "YourName"

@PluginRegistry.register(
    name="my_plugin",
    mode="reactive",
    description="插件描述",
    version=VERSION,
    updated_at=UPDATED_AT,
    author=AUTHOR,
    params_schema=[...],
)</pre>
      </div>
    </div>

    <template #footer>
      <button
        type="button"
        class="ui-btn-secondary !px-3.5 !py-1.5 !text-xs cursor-pointer"
        @click="isDevGuideOpen = false"
      >
        {{ t('common.close') }}
      </button>
    </template>
  </Modal>
</template>
