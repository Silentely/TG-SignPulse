<script setup lang="ts">
import {
  AlertCircle,
  AlertTriangle,
  Check,
  ChevronDown,
  Code,
  Copy,
  Edit2,
  Eye,
  GitCompare,
  Maximize2,
  Minimize2,
  Package,
  Play,
  RefreshCw,
  Save,
  ShieldCheck,
  Sparkles,
} from '@lucide/vue'
import Modal from '../Modal.vue'
import PluginWorkspaceTabs from './PluginWorkspaceTabs.vue'
import PythonCodeEditor, { type PythonCodeEditorExpose } from './PythonCodeEditor.vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'
import { SDK_SNIPPETS } from '../../composables/usePluginsTypes'

const { t } = useI18n()
const {
  isSourceModalOpen,
  currentSourcePlugin,
  sourceCode,
  sourceLoading,
  sourceCopied,
  isEditingSource,
  editedSourceCode,
  savingSource,
  isEditorFullscreen,
  showSnippetDropdown,
  pluginDeps,
  loadingDeps,
  syntaxChecking,
  syntaxResult,
  auditingSource,
  auditWarnings,
  auditCapabilities,
  auditScore,
  auditRiskLevel,
  auditUndeclared,
  sourceEditorTextarea,
  sourceEditorHandle,
  formattingSource,
  showDiffView,
  sourceDiffLines,
  copyDepInstall,
  handleCopyMissingDeps,
  toggleEditSource,
  openTestFromSource,
  jumpToSourceLine,
  insertSnippet,
  handleAuditSource,
  handleFormatSource,
  handleCheckSyntax,
  toggleDiffView,
  handleCancelEditSource,
  handleCloseSourceModal,
  saveSourceCode,
  copySourceCode,
} = usePluginsCenterContext()

const setSourceEditorRef = (el: unknown) => {
  if (el && typeof el === 'object' && 'insertAtCursor' in el && 'jumpToLine' in el) {
    const editor = el as PythonCodeEditorExpose
    sourceEditorHandle.value = editor
    sourceEditorTextarea.value = editor.getTextarea?.() ?? null
  } else {
    sourceEditorHandle.value = null
    sourceEditorTextarea.value = null
  }
}
</script>

<template>
  <Modal
    :title="`${t('settings.pluginsSourceTitle')}: ${currentSourcePlugin?.name ?? ''}`"
    :is-open="isSourceModalOpen"
    :size="isEditorFullscreen ? 'full' : '2xl'"
    :busy="savingSource"
    :close-on-backdrop="!savingSource && !isEditingSource"
    @close="handleCloseSourceModal"
  >
    <template #subheader>
      <PluginWorkspaceTabs
        v-if="currentSourcePlugin?.name"
        active="editor"
        :plugin-name="currentSourcePlugin.name"
      />
    </template>
    <template #header-extra>
      <div class="flex items-center gap-1.5 ml-2">
        <button
          type="button"
          class="ui-btn-secondary !py-1 !px-2 !text-xs inline-flex items-center gap-1"
          :title="isEditorFullscreen ? t('settings.pluginsEditorExitFullscreen') : t('settings.pluginsEditorFullscreen')"
          :aria-label="isEditorFullscreen ? t('settings.pluginsEditorExitFullscreen') : t('settings.pluginsEditorFullscreen')"
          @click="isEditorFullscreen = !isEditorFullscreen"
        >
          <Minimize2 v-if="isEditorFullscreen" class="w-3.5 h-3.5" />
          <Maximize2 v-else class="w-3.5 h-3.5" />
        </button>
        <button
          v-if="!currentSourcePlugin?.builtin"
          type="button"
          class="ui-btn-secondary !py-1 !px-2.5 !text-xs inline-flex items-center gap-1.5"
          :class="isEditingSource ? 'text-[var(--sp-warning-text)] border-[var(--sp-warning)]/50' : ''"
          @click="toggleEditSource"
        >
          <Eye v-if="isEditingSource" class="w-3.5 h-3.5" />
          <Edit2 v-else class="w-3.5 h-3.5" />
          <span>{{ isEditingSource ? t('settings.pluginsViewSource') : t('settings.pluginsEditSource') }}</span>
        </button>
        <button
          type="button"
          class="ui-btn-secondary !py-1 !px-2.5 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-info-text)]"
          @click="openTestFromSource"
        >
          <Play class="w-3.5 h-3.5" />
          <span>{{ t('settings.pluginsSourceOpenTest') }}</span>
        </button>
        <button
          type="button"
          class="ui-btn-secondary !py-1 !px-2.5 !text-xs inline-flex items-center gap-1.5"
          :disabled="!sourceCode || sourceLoading"
          @click="copySourceCode"
        >
          <Check v-if="sourceCopied" class="w-3.5 h-3.5 text-[var(--sp-success)]" />
          <Copy v-else class="w-3.5 h-3.5" />
          <span>{{ sourceCopied ? t('settings.pluginsSourceCopied') : t('settings.pluginsSourceCopy') }}</span>
        </button>
      </div>
    </template>

    <div class="space-y-3 text-xs">
      <!-- 依赖体检栏 -->
      <div class="p-2 rounded bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] text-[11px] flex flex-col gap-1.5">
        <div class="flex items-center justify-between text-[var(--sp-text-muted)] font-medium">
          <span class="inline-flex items-center gap-1">
            <Package class="w-3.5 h-3.5 text-[var(--sp-accent)]" />
            {{ t('settings.pluginsDependenciesTitle') }}
          </span>
          <span v-if="loadingDeps" class="inline-flex items-center gap-1 text-[10px] text-[var(--sp-text-muted)]">
            <RefreshCw class="w-3 h-3 animate-spin" />
            {{ t('common.loading') }}
          </span>
        </div>
        <div v-if="!loadingDeps && !pluginDeps.length" class="text-[10px] text-[var(--sp-text-muted)]">
          {{ t('settings.pluginsDependenciesNone') }}
        </div>
        <div v-else-if="pluginDeps.length" class="flex items-center gap-1.5 flex-wrap">
          <button
            v-if="pluginDeps.some((d) => !d.installed)"
            type="button"
            class="ui-btn-secondary !py-0.5 !px-1.5 !text-[10px] inline-flex items-center gap-1 text-[var(--sp-danger-text)] font-mono mr-1"
            :title="t('settings.pluginsCopyPipCommand')"
            @click="handleCopyMissingDeps"
          >
            <Copy class="w-2.5 h-2.5" />
            <span>{{ t('settings.pluginsCopyPipCommand') }}</span>
          </button>
          <span
            v-for="dep in pluginDeps"
            :key="dep.module"
            class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono cursor-pointer border transition-colors"
            :class="dep.installed
              ? 'bg-[var(--sp-success-soft)] text-[var(--sp-success-text)] border-[var(--sp-success)]/30'
              : 'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)] border-[var(--sp-danger)]/35 hover:border-[var(--sp-danger)]'"
            :title="dep.installed ? t('settings.pluginsDependencyInstalled') : t('settings.pluginsDependencyCopyInstall')"
            @click="dep.install_command && copyDepInstall(dep.install_command)"
          >
            <span>{{ dep.module }}{{ dep.version ? `@${dep.version}` : '' }}</span>
            <span class="text-[9px] px-1 rounded bg-[var(--sp-surface)]/50">
              {{ dep.installed ? t('settings.pluginsDependencyInstalled') : t('settings.pluginsDependencyMissing') }}
            </span>
          </span>
        </div>
      </div>

      <div class="flex items-center gap-3 text-[var(--sp-text-muted)] text-[11px] font-mono flex-wrap">
        <span v-if="currentSourcePlugin?.version">v{{ currentSourcePlugin.version }}</span>
        <span v-if="currentSourcePlugin?.author">By {{ currentSourcePlugin.author }}</span>
        <span v-if="currentSourcePlugin?.updated_at">{{ currentSourcePlugin.updated_at }}</span>
        <span v-if="currentSourcePlugin?.source_path" class="text-[var(--sp-text-muted)] truncate max-w-md">
          {{ currentSourcePlugin.source_path }}
        </span>
      </div>

      <div v-if="sourceLoading" class="p-8 text-center text-[var(--sp-text-muted)]">
        <RefreshCw class="w-5 h-5 mx-auto animate-spin mb-2" />
        <p>{{ t('settings.pluginsSourceLoading') }}</p>
      </div>
      <div v-else-if="isEditingSource" class="space-y-3">
        <!-- 改动差异对比视图 -->
        <div
          v-if="showDiffView"
          class="w-full h-96 overflow-auto font-mono text-[11px] bg-[var(--sp-terminal-bg)] text-[var(--sp-terminal-text)] rounded-[var(--sp-radius-lg)] border border-[var(--sp-terminal-border)] p-2 space-y-0.5 select-text"
        >
          <div v-if="!sourceDiffLines.some((l) => l.type !== 'same')" class="p-8 text-center text-[var(--sp-terminal-muted)]">
            {{ t('settings.pluginsDiffNoChanges') }}
          </div>
          <div
            v-for="(diffLine, dIdx) in sourceDiffLines"
            :key="dIdx"
            class="flex items-start px-2 py-0.5 rounded leading-relaxed font-mono"
            :class="{
              'bg-[var(--sp-terminal-success-soft)] text-[var(--sp-terminal-success)]': diffLine.type === 'add',
              'bg-[var(--sp-terminal-danger-soft)] text-[var(--sp-terminal-danger)]': diffLine.type === 'del',
              'text-[var(--sp-terminal-muted)]': diffLine.type === 'same'
            }"
          >
            <span class="w-10 shrink-0 select-none text-[10px] text-[var(--sp-terminal-muted)] text-right pr-2">
              <template v-if="diffLine.type === 'del'">-{{ diffLine.oldLine }}</template>
              <template v-else-if="diffLine.type === 'add'">+{{ diffLine.newLine }}</template>
              <template v-else>{{ diffLine.newLine }}</template>
            </span>
            <span
              class="w-4 shrink-0 select-none font-bold text-center"
              :class="{
                'text-[var(--sp-terminal-success)]': diffLine.type === 'add',
                'text-[var(--sp-terminal-danger)]': diffLine.type === 'del',
                'text-transparent': diffLine.type === 'same'
              }"
            >
              {{ diffLine.type === 'add' ? '+' : (diffLine.type === 'del' ? '-' : ' ') }}
            </span>
            <span class="whitespace-pre-wrap break-all flex-1">{{ diffLine.text || ' ' }}</span>
          </div>
        </div>
        <PythonCodeEditor
          v-else
          :ref="setSourceEditorRef"
          v-model="editedSourceCode"
          :readonly="savingSource"
          :fullscreen="isEditorFullscreen"
          @save="() => saveSourceCode(false)"
        />

        <!-- 安全审计与全方位体检面板 -->
        <div
          v-if="auditWarnings.length > 0 || auditScore !== null"
          class="p-3 rounded-[var(--sp-radius-lg)] border text-[11px] font-mono space-y-2 transition-all"
          :class="{
            'bg-[var(--sp-success-soft)] border-[var(--sp-success)]/35': auditRiskLevel === 'safe' && auditWarnings.length === 0,
            'bg-[var(--sp-accent-soft)] border-[var(--sp-accent)]/35': auditRiskLevel === 'notice',
            'bg-[var(--sp-warning-soft)] border-[var(--sp-warning)]/35': auditRiskLevel === 'warning',
            'bg-[var(--sp-danger-soft)] border-[var(--sp-danger)]/35': auditRiskLevel === 'critical'
          }"
        >
          <!-- 头部：评分与风险等级徽章 -->
          <div class="flex items-center justify-between flex-wrap gap-2">
            <div
              class="flex items-center gap-1.5 font-semibold"
              :class="{
                'text-[var(--sp-success-text)]': auditRiskLevel === 'safe' && auditWarnings.length === 0,
                'text-[var(--sp-info-text)]': auditRiskLevel === 'notice',
                'text-[var(--sp-warning-text)]': auditRiskLevel === 'warning',
                'text-[var(--sp-danger-text)]': auditRiskLevel === 'critical'
              }"
            >
              <ShieldCheck v-if="auditRiskLevel === 'safe' && auditWarnings.length === 0" class="w-4 h-4 text-[var(--sp-success)]" />
              <AlertTriangle v-else class="w-4 h-4" />
              <span>{{ t('settings.pluginsAuditTitle') }}</span>
              <span
                v-if="auditScore !== null"
                class="px-1.5 py-0.5 rounded text-[10px] font-bold border"
                :class="{
                  'bg-[var(--sp-success-soft)] text-[var(--sp-success-text)] border-[var(--sp-success)]/30': auditScore >= 90,
                  'bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] border-[var(--sp-warning)]/30': auditScore < 90 && auditScore >= 60,
                  'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)] border-[var(--sp-danger)]/30': auditScore < 60
                }"
              >
                {{ auditScore }} {{ t('settings.pluginsAuditScoreUnit') }}
              </span>
              <span
                class="px-1.5 py-0.5 rounded text-[10px] uppercase font-bold border"
                :class="{
                  'bg-[var(--sp-success-soft)] text-[var(--sp-success-text)] border-[var(--sp-success)]/30': auditRiskLevel === 'safe',
                  'bg-[var(--sp-accent-soft)] text-[var(--sp-info-text)] border-[var(--sp-link)]/30': auditRiskLevel === 'notice',
                  'bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)] border-[var(--sp-warning)]/30': auditRiskLevel === 'warning',
                  'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)] border-[var(--sp-danger)]/30': auditRiskLevel === 'critical'
                }"
              >
                {{ t(`settings.pluginsAuditRisk_${auditRiskLevel}`) }}
              </span>
            </div>
            <span v-if="auditWarnings.length > 0" class="text-xs text-[var(--sp-text-muted)]">
              {{ t('settings.pluginsAuditWarnings', { n: auditWarnings.length }) }}
            </span>
            <span v-else class="text-xs text-[var(--sp-success-text)]">
              {{ t('settings.pluginsAuditSafe') }}
            </span>
          </div>

          <!-- 权限越界提示 -->
          <div
            v-if="auditUndeclared.length > 0"
            class="p-2 rounded bg-[var(--sp-warning-soft)] border border-[var(--sp-warning)]/35 text-[var(--sp-warning-text)] text-xs flex items-start gap-1.5"
          >
            <AlertCircle class="w-3.5 h-3.5 shrink-0 mt-0.5" />
            <div>
              <span class="font-semibold">{{ t('settings.pluginsAuditUndeclaredAlert') }}: </span>
              <span>{{ auditUndeclared.join(', ') }}（{{ t('settings.pluginsAuditUndeclaredHint') }}）</span>
            </div>
          </div>

          <!-- 告警条目清单（点击跳转行） -->
          <div v-if="auditWarnings.length > 0" class="space-y-1 max-h-36 overflow-y-auto pr-1">
            <div
              v-for="(warn, wIdx) in auditWarnings"
              :key="wIdx"
              class="flex items-start justify-between gap-2 p-1.5 rounded bg-[var(--sp-surface)] hover:bg-[var(--sp-surface-muted)] cursor-pointer group transition-colors"
              :title="t('settings.pluginsAuditClickJump')"
              @click="jumpToSourceLine(warn.line)"
            >
              <div class="flex items-start gap-1.5 min-w-0 flex-1">
                <span
                  class="px-1 py-0.5 rounded text-[9.5px] font-bold uppercase shrink-0"
                  :class="warn.severity === 'high' || warn.severity === 'critical' ? 'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)]' : 'bg-[var(--sp-warning-soft)] text-[var(--sp-warning-text)]'"
                >
                  {{ warn.severity }}
                </span>
                <span class="font-bold text-[var(--sp-text-secondary)] shrink-0">L{{ warn.line }}:</span>
                <span class="text-[var(--sp-text)] break-words">{{ warn.message }}</span>
              </div>
              <span class="text-[10px] text-[var(--sp-info-text)] opacity-0 group-hover:opacity-100 shrink-0 underline">
                {{ t('settings.pluginsAuditJumpLine') }}
              </span>
            </div>
          </div>
        </div>

        <!-- 静态识别能力标签 -->
        <div v-if="auditCapabilities.length > 0" class="flex items-center gap-1.5 flex-wrap text-[11px] px-1">
          <span class="text-[var(--sp-text-muted)] font-medium">{{ t('settings.pluginsCapabilitiesDetected') }}:</span>
          <span
            v-for="cap in auditCapabilities"
            :key="cap"
            class="px-2 py-0.5 rounded bg-[var(--sp-accent-soft)] text-[var(--sp-info-text)] border border-[var(--sp-link)]/30 text-[10.5px] font-mono font-medium"
          >
            {{ cap }}
          </span>
        </div>

        <div class="flex items-center justify-end gap-2 flex-wrap">
          <div
            v-if="syntaxResult"
            class="mr-auto text-[11px] font-mono flex items-center gap-1 px-2 py-1 rounded border"
            :class="syntaxResult.valid ? 'bg-[var(--sp-success-soft)] text-[var(--sp-success-text)] border-[var(--sp-success)]/30' : 'bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)] border-[var(--sp-danger)]/30'"
          >
            <span>{{ syntaxResult.message }}</span>
          </div>
          <!-- 快捷代码片段下拉 -->
          <div class="relative plugin-snippet-dropdown-container mr-auto">
            <button
              type="button"
              class="ui-btn-secondary !py-1.5 !px-2.5 !text-xs inline-flex items-center gap-1 text-[var(--sp-success-text)]"
              @click.stop="showSnippetDropdown = !showSnippetDropdown"
            >
              <Code class="w-3.5 h-3.5" />
              <span>{{ t('settings.pluginsSnippetsTitle') }}</span>
              <ChevronDown class="w-3 h-3 text-[var(--sp-text-muted)]" />
            </button>

            <div
              v-if="showSnippetDropdown"
              class="absolute left-0 bottom-full mb-1 w-60 bg-[var(--sp-surface-elevated)] border border-[var(--sp-border-strong)] rounded-[var(--sp-radius-lg)] shadow-xl py-1 z-30 text-xs flex flex-col"
            >
              <button
                v-for="s in SDK_SNIPPETS"
                :key="s.labelKey"
                type="button"
                class="w-full text-left px-3 py-1.5 hover:bg-[var(--sp-surface-muted)] font-mono text-[11px] truncate"
                @click="insertSnippet(s.code)"
              >
                {{ t(s.labelKey) }}
              </button>
            </div>
          </div>

          <button
            type="button"
            class="ui-btn-secondary !py-1.5 !px-3 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-info-text)]"
            :disabled="syntaxChecking || savingSource"
            @click="handleCheckSyntax"
          >
            <RefreshCw v-if="syntaxChecking" class="w-3.5 h-3.5 animate-spin" />
            <Check v-else class="w-3.5 h-3.5" />
            <span>{{ syntaxChecking ? t('common.loading') : t('settings.pluginsSyntaxCheck') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-secondary !py-1.5 !px-3 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-warning-text)]"
            :disabled="auditingSource || savingSource"
            @click="handleAuditSource"
          >
            <RefreshCw v-if="auditingSource" class="w-3.5 h-3.5 animate-spin" />
            <ShieldCheck v-else class="w-3.5 h-3.5" />
            <span>{{ auditingSource ? t('common.loading') : t('settings.pluginsAudit') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-secondary !py-1.5 !px-3 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-text-secondary)] hover:text-[var(--sp-text)]"
            :disabled="formattingSource || savingSource"
            @click="handleFormatSource"
          >
            <RefreshCw v-if="formattingSource" class="w-3.5 h-3.5 animate-spin" />
            <Sparkles v-else class="w-3.5 h-3.5 text-[var(--sp-accent)]" />
            <span>{{ formattingSource ? t('common.loading') : t('settings.pluginsFormatSource') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-secondary !py-1.5 !px-3 !text-xs inline-flex items-center gap-1.5 text-[var(--sp-accent-text)]"
            :disabled="savingSource"
            @click="toggleDiffView"
          >
            <GitCompare class="w-3.5 h-3.5" />
            <span>{{ showDiffView ? t('settings.pluginsDiffExit') : t('settings.pluginsDiffToggle') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-secondary !py-1.5 !px-3 !text-xs"
            :disabled="savingSource"
            @click="handleCancelEditSource"
          >
            {{ t('common.cancel') }}
          </button>
          <button
            type="button"
            class="ui-btn-primary !py-1.5 !px-4 !text-xs inline-flex items-center gap-1.5"
            :disabled="savingSource"
            @click="() => saveSourceCode(false)"
          >
            <RefreshCw v-if="savingSource" class="w-3.5 h-3.5 animate-spin" />
            <Save v-else class="w-3.5 h-3.5" />
            <span>{{ t('settings.pluginsSaveSource') }}</span>
          </button>
        </div>
      </div>
      <div v-else class="relative bg-[var(--sp-terminal-bg)] text-[var(--sp-terminal-text)] rounded-[var(--sp-radius-lg)] p-4 font-mono text-[11px] leading-relaxed max-h-[60vh] overflow-y-auto border border-[var(--sp-terminal-border)] select-all custom-scrollbar">
        <pre class="whitespace-pre overflow-x-auto">{{ sourceCode }}</pre>
      </div>
    </div>
  </Modal>
</template>
