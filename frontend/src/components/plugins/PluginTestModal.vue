<script setup lang="ts">
import {
  AlertCircle,
  AlertTriangle,
  Bookmark,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Copy,
  Play,
  RefreshCw,
  RotateCcw,
  Save,
  Sparkles,
} from 'lucide-vue-next'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { usePluginsCenterContext } from '../../composables/usePluginsCenter'

const { t } = useI18n()
const {
  isTestModalOpen,
  currentTestPlugin,
  testInputText,
  testParams,
  testRunning,
  testResult,
  resetStorage,
  showAdvancedMock,
  mockChatId,
  mockSenderName,
  mockTimeout,
  testSnapshots,
  canFormatReplyJson,
  applyTestSnapshot,
  resetTestParamsToDefault,
  savePlaygroundPreset,
  loadPlaygroundPreset,
  formatReplyJson,
  copyTraceback,
  handleResetPlaygroundInputs,
  handleCopyTestResult,
  runPluginTest,
} = usePluginsCenterContext()
</script>

<template>
  <Modal
    :title="`${t('settings.pluginsPlaygroundTitle')}: ${currentTestPlugin?.name ?? ''}`"
    :is-open="isTestModalOpen"
    max-width-class="max-w-xl"
    @close="isTestModalOpen = false"
  >
    <div v-if="currentTestPlugin" class="space-y-4 text-xs">
      <p class="text-[var(--sp-text-muted)] text-[11px]">
        {{ currentTestPlugin.description }}
      </p>

      <!-- 模式提示与特性说明 -->
      <div
        class="p-2.5 rounded border text-[11px] leading-relaxed"
        :class="currentTestPlugin.mode === 'active' ? 'border-[var(--sp-success)]/35 bg-[var(--sp-success-soft)] text-[var(--sp-success-text)]' : 'border-[var(--ag-link)]/35 bg-[var(--sp-accent-soft)] text-[var(--sp-info-text)]'"
      >
        {{ currentTestPlugin.mode === 'active' ? t('settings.pluginsPlaygroundModeActiveTip') : t('settings.pluginsPlaygroundModeReactiveTip') }}
      </div>

      <!-- 模拟消息输入 (仅 reactive 模式为主要必填，active 模式作为可选扩展) -->
      <div class="space-y-1">
        <div class="flex flex-wrap items-center justify-between gap-2 text-[var(--sp-text-secondary)]">
          <label class="font-medium">
            {{ t('settings.pluginsTestInputLabel') }}
            <span v-if="currentTestPlugin.mode === 'active'" class="text-[var(--sp-text-muted)] font-normal text-[10px]">({{ t('common.optional') }})</span>
          </label>
          <div class="flex items-center gap-2 flex-wrap">
            <!-- 最近调试用例快照 -->
            <div v-if="currentTestPlugin && testSnapshots[currentTestPlugin.name]?.length" class="flex items-center gap-1.5">
              <span class="text-[10px] text-[var(--sp-accent-text)] font-medium">⚡ {{ t('settings.pluginsPlaygroundRecentSnapshots') }}:</span>
              <button
                v-for="(snap, sIdx) in testSnapshots[currentTestPlugin.name]"
                :key="sIdx"
                type="button"
                class="px-1.5 py-0.5 rounded text-[10px] bg-[var(--sp-accent-soft)] hover:opacity-80 text-[var(--sp-accent-text)] font-mono transition-opacity truncate max-w-[8rem]"
                @click="applyTestSnapshot(snap)"
              >
                {{ snap.text ? (snap.text.length > 10 ? snap.text.slice(0, 10) + '...' : snap.text) : '{params}' }}
              </button>
            </div>
            <div class="flex items-center gap-1.5">
              <span class="text-[10px] text-[var(--sp-text-muted)]">{{ t('settings.pluginsQuickPresets') }}:</span>
              <button
                type="button"
                class="text-[10px] px-1.5 py-0.5 rounded bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] hover:opacity-80 transition-colors"
                @click="testInputText = '12 + 34 = ?'"
              >
                {{ t('settings.pluginsPresetMath') }}
              </button>
              <button
                type="button"
                class="text-[10px] px-1.5 py-0.5 rounded bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] hover:opacity-80 transition-colors"
                @click="testInputText = '【Telegram】您的验证码是 982143，请勿泄露'"
              >
                {{ t('settings.pluginsPresetCode') }}
              </button>
              <button
                type="button"
                class="text-[10px] px-1.5 py-0.5 rounded bg-[var(--sp-surface-muted)] text-[var(--sp-text-secondary)] hover:opacity-80 transition-colors"
                @click="testInputText = '/hello'"
              >
                {{ t('settings.pluginsPresetGreeting') }}
              </button>
            </div>
          </div>
        </div>
        <textarea
          v-model="testInputText"
          rows="2"
          class="ui-input !h-auto !py-1.5 !px-2.5 !text-xs w-full font-mono"
          :placeholder="t('settings.pluginsTestInputPlaceholder')"
        />
      </div>

      <!-- 参数配置表单 (若存在 schema) -->
      <div v-if="currentTestPlugin.params_schema && currentTestPlugin.params_schema.length" class="p-3 bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] rounded space-y-2">
        <div class="flex items-center justify-between font-medium text-[11px] text-[var(--sp-text-secondary)]">
          <span>{{ t('settings.pluginsTestParamsLabel') }}</span>
          <button
            type="button"
            class="text-[10px] text-[var(--sp-info-text)] hover:underline inline-flex items-center gap-1 font-normal"
            @click="resetTestParamsToDefault"
          >
            <RotateCcw class="w-2.5 h-2.5" />
            {{ t('settings.pluginsConfigReset') }}
          </button>
        </div>
        <div
          v-for="field in currentTestPlugin.params_schema"
          :key="field.name"
          class="flex flex-col gap-1"
        >
          <div class="flex items-baseline gap-1.5 flex-wrap text-[10px] text-[var(--sp-text-muted)]">
            <span class="font-medium text-[var(--sp-text-secondary)]" :title="field.name">{{ field.label || field.name }}</span>
            <span v-if="field.required" class="text-[var(--sp-danger-text)] text-xs font-bold leading-none" title="必填">*</span>
            <span v-if="field.description" class="text-[10px] text-[var(--sp-text-muted)] truncate" :title="field.description">
              - {{ field.description }}
            </span>
          </div>
          <label v-if="field.type === 'bool' || field.type === 'boolean'" class="inline-flex items-center gap-2 cursor-pointer">
            <input
              type="checkbox"
              :checked="Boolean(testParams[field.name])"
              class="ui-checkbox"
              @change="testParams[field.name] = ($event.target as HTMLInputElement).checked"
            />
            <span class="text-[11px] text-[var(--sp-text-secondary)]">
              {{ testParams[field.name] ? t('common.enabled') : t('common.disabled') }}
            </span>
          </label>
          <select
            v-else-if="(field.type === 'select' || (field.options && field.options.length > 0)) && field.options"
            :value="testParams[field.name]"
            class="ui-input !h-8 !text-xs !px-2 w-full bg-[var(--sp-surface)]"
            @change="testParams[field.name] = ($event.target as HTMLSelectElement).value"
          >
            <option
              v-for="opt in field.options"
              :key="String(opt.value)"
              :value="opt.value"
            >
              {{ opt.label }}
            </option>
          </select>
          <input
            v-else-if="field.type === 'int' || field.type === 'number'"
            type="number"
            :value="testParams[field.name]"
            :placeholder="field.placeholder || String(field.default ?? '')"
            class="ui-input !h-8 !text-xs !px-2 w-full"
            @input="testParams[field.name] = ($event.target as HTMLInputElement).value === '' ? undefined : Number(($event.target as HTMLInputElement).value)"
          />
          <input
            v-else
            type="text"
            :value="String(testParams[field.name] ?? '')"
            :placeholder="field.placeholder || String(field.default ?? '')"
            class="ui-input !h-8 !text-xs !px-2 w-full"
            @input="testParams[field.name] = ($event.target as HTMLInputElement).value"
          />
        </div>
      </div>

      <!-- 高级会话模拟 -->
      <div class="border border-[var(--sp-border)] rounded p-2.5 bg-[var(--sp-surface-subtle)]">
        <button
          type="button"
          class="w-full flex items-center justify-between text-xs font-medium text-[var(--sp-text-secondary)]"
          @click="showAdvancedMock = !showAdvancedMock"
        >
          <span class="inline-flex items-center gap-1.5">
            <span>⚙️ {{ t('settings.pluginsAdvancedMock') }}</span>
          </span>
          <ChevronDown v-if="!showAdvancedMock" class="w-3.5 h-3.5 text-[var(--sp-text-muted)]" />
          <ChevronUp v-else class="w-3.5 h-3.5 text-[var(--sp-text-muted)]" />
        </button>
        <div v-if="showAdvancedMock" class="mt-2.5 grid grid-cols-1 sm:grid-cols-3 gap-2 text-xs">
          <div>
            <label class="block text-[11px] text-[var(--sp-text-muted)] mb-1">{{ t('settings.pluginsMockChatId') }}</label>
            <input
              v-model="mockChatId"
              type="text"
              placeholder="-1001234567890"
              class="ui-input !h-8 !text-xs !px-2 w-full font-mono"
            />
          </div>
          <div>
            <label class="block text-[11px] text-[var(--sp-text-muted)] mb-1">{{ t('settings.pluginsMockSender') }}</label>
            <input
              v-model="mockSenderName"
              type="text"
              placeholder="Tester"
              class="ui-input !h-8 !text-xs !px-2 w-full"
            />
          </div>
          <div>
            <label class="block text-[11px] text-[var(--sp-text-muted)] mb-1">{{ t('settings.pluginsPlaygroundTimeout') }}</label>
            <input
              v-model="mockTimeout"
              type="number"
              min="0.1"
              step="0.5"
              :placeholder="t('settings.pluginsPlaygroundTimeoutPlaceholder')"
              class="ui-input !h-8 !text-xs !px-2 w-full font-mono"
            />
          </div>
        </div>
      </div>

      <!-- 执行与存储重置控制 -->
      <div class="flex items-center justify-between gap-2 pt-1">
        <label class="inline-flex items-center gap-1.5 cursor-pointer text-[11px] text-[var(--sp-text-secondary)]" :title="t('settings.pluginsPlaygroundResetStorageTip')">
          <input
            v-model="resetStorage"
            type="checkbox"
            class="ui-checkbox"
          />
          <span>{{ t('settings.pluginsPlaygroundResetStorage') }}</span>
        </label>

        <div class="flex items-center gap-1.5">
          <button
            type="button"
            class="ui-btn-secondary !px-2 !py-1.5 !text-xs inline-flex items-center gap-1 text-[var(--sp-text-secondary)]"
            :title="t('settings.pluginsPlaygroundLoadPreset')"
            @click="loadPlaygroundPreset"
          >
            <Bookmark class="w-3 h-3 text-[var(--sp-accent)]" />
            <span>{{ t('settings.pluginsPlaygroundLoadPreset') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-secondary !px-2 !py-1.5 !text-xs inline-flex items-center gap-1 text-[var(--sp-text-secondary)]"
            :title="t('settings.pluginsPlaygroundSavePreset')"
            @click="savePlaygroundPreset"
          >
            <Save class="w-3 h-3 text-[var(--sp-warning)]" />
            <span>{{ t('settings.pluginsPlaygroundSavePreset') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-secondary !px-2 !py-1.5 !text-xs inline-flex items-center gap-1 text-[var(--sp-text-muted)] hover:text-[var(--sp-text-secondary)]"
            :disabled="testRunning"
            @click="handleResetPlaygroundInputs"
          >
            <RotateCcw class="w-3 h-3" />
            <span>{{ t('settings.pluginsPlaygroundResetInput') }}</span>
          </button>
          <button
            type="button"
            class="ui-btn-primary !px-4 !py-1.5 !text-xs inline-flex items-center gap-1.5"
            :disabled="testRunning"
            @click="runPluginTest"
          >
            <RefreshCw v-if="testRunning" class="w-3.5 h-3.5 animate-spin" />
            <Play v-else class="w-3.5 h-3.5 fill-current" />
            {{ testRunning ? t('settings.pluginsTestRunning') : t('settings.pluginsRunTest') }}
          </button>
        </div>
      </div>

      <!-- 测试结果回显 -->
      <div
        v-if="testResult"
        class="p-3 border rounded space-y-2.5 transition-all"
        :class="testResult.success && testResult.handled ? 'border-[var(--sp-success)]/40 bg-[var(--sp-success-soft)]' : (testResult.error ? 'border-[var(--sp-danger)]/40 bg-[var(--sp-danger-soft)]' : 'border-[var(--sp-warning)]/40 bg-[var(--sp-warning-soft)]')"
      >
        <div class="flex items-center justify-between gap-2 flex-wrap">
          <div class="flex items-center gap-1.5 font-medium">
            <CheckCircle2 v-if="testResult.success && testResult.handled" class="w-4 h-4 text-[var(--sp-success)]" />
            <AlertCircle v-else class="w-4 h-4 text-[var(--sp-warning)]" />
            <span>
              {{ testResult.handled ? t('settings.pluginsHandledTrue') : (testResult.error ? t('settings.pluginsHandledError') : t('settings.pluginsHandledFalse')) }}
            </span>
            <span
              v-if="testResult.killed"
              class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-[var(--sp-danger-soft)] text-[var(--sp-danger-text)] border border-[var(--sp-danger)]/35"
            >
              ⛔ {{ t('settings.pluginsHardKilled') }}
            </span>
          </div>
          <div class="flex items-center gap-1.5 text-[11px] text-[var(--sp-text-muted)] font-mono">
            <span
              v-if="testResult.isolation"
              class="px-1 py-0.5 rounded text-[10px] font-mono bg-[var(--sp-surface-muted)] text-[var(--sp-text-muted)]"
            >
              {{ t('settings.pluginsIsolation') }}: {{ testResult.isolation }}
            </span>
            <Clock class="w-3 h-3" />
            <span>{{ testResult.duration_ms }} ms</span>
            <button
              type="button"
              class="ui-btn-secondary !py-0.5 !px-1.5 !text-[10px] inline-flex items-center gap-1 text-[var(--sp-text-secondary)] ml-1"
              :title="t('settings.pluginsCopyTestResult')"
              @click="handleCopyTestResult"
            >
              <Copy class="w-2.5 h-2.5" />
              <span>{{ t('settings.pluginsCopyTestResult') }}</span>
            </button>
          </div>
        </div>

        <!-- 参数 Schema 校验警告 -->
        <div v-if="testResult.param_warnings && testResult.param_warnings.length" class="p-2 bg-[var(--sp-warning-soft)] border border-[var(--sp-warning)]/30 rounded text-[var(--sp-warning-text)] text-xs space-y-1">
          <div class="flex items-center gap-1.5 font-medium">
            <AlertTriangle class="w-3.5 h-3.5 shrink-0" />
            <span>{{ t('settings.pluginsPlaygroundParamWarnings') }}</span>
          </div>
          <ul class="list-disc list-inside space-y-0.5 text-[11px] font-mono">
            <li v-for="(pw, idx) in testResult.param_warnings" :key="idx">{{ pw }}</li>
          </ul>
        </div>

        <!-- 错误信息与精确 Traceback -->
        <div v-if="testResult.error || testResult.traceback" class="p-2.5 bg-[var(--sp-danger-soft)] border border-[var(--sp-danger)]/35 rounded space-y-2 text-xs text-[var(--sp-danger-text)]">
          <div class="flex items-center justify-between gap-2 flex-wrap">
            <div class="flex items-center gap-1.5 font-semibold">
              <AlertCircle class="w-3.5 h-3.5 shrink-0" />
              <span>{{ testResult.error || '执行异常' }}</span>
            </div>
            <div class="flex items-center gap-2 text-[10px]">
              <span v-if="testResult.error_line" class="px-1.5 py-0.5 rounded bg-[var(--sp-danger)]/15 font-mono font-bold">
                {{ t('settings.pluginsPlaygroundErrorLine', { line: testResult.error_line }) }}
              </span>
              <button
                v-if="testResult.traceback"
                type="button"
                class="hover:underline text-[var(--sp-danger-text)] font-medium inline-flex items-center gap-1"
                @click="copyTraceback(testResult.traceback)"
              >
                <Copy class="w-2.5 h-2.5" />
                <span>{{ t('settings.pluginsPlaygroundCopyTraceback') }}</span>
              </button>
            </div>
          </div>
          <div v-if="testResult.traceback" class="p-2 bg-[var(--sp-terminal-bg)] border border-[var(--sp-terminal-border)] text-[var(--sp-terminal-danger)] rounded font-mono text-[10.5px] max-h-44 overflow-y-auto whitespace-pre-wrap select-all leading-relaxed">
            {{ testResult.traceback }}
          </div>
        </div>

        <!-- 回复文本 -->
        <div v-if="testResult.reply_text !== undefined && testResult.reply_text !== null" class="p-2 bg-[var(--sp-surface)] rounded border border-[var(--sp-border)]">
          <div class="flex items-center justify-between mb-0.5">
            <span class="text-[10px] text-[var(--sp-text-muted)]">{{ t('settings.pluginsReplyOutput') }}</span>
            <button
              v-if="canFormatReplyJson"
              type="button"
              class="text-[10px] text-[var(--sp-info-text)] hover:underline inline-flex items-center gap-1"
              @click="formatReplyJson"
            >
              <Sparkles class="w-2.5 h-2.5" />
              <span>{{ t('settings.pluginsFormatJson') }}</span>
            </button>
          </div>
          <div class="font-mono text-xs text-[var(--sp-info-text)] font-semibold select-all whitespace-pre-wrap">
            {{ testResult.reply_text }}
          </div>
        </div>

        <!-- 表情表态 (Reactions) -->
        <div v-if="testResult.reacted_emojis && testResult.reacted_emojis.length" class="p-2 bg-[var(--sp-surface)] rounded border border-[var(--sp-border)]">
          <span class="text-[10px] text-[var(--sp-text-muted)] block mb-1">{{ t('settings.pluginsReactionOutput') }}</span>
          <div class="flex items-center gap-1.5 flex-wrap">
            <span
              v-for="(emoji, idx) in testResult.reacted_emojis"
              :key="idx"
              class="px-2 py-0.5 rounded-full text-base bg-[var(--sp-accent-soft)] border border-[var(--sp-accent)]/30"
            >
              {{ emoji }}
            </span>
          </div>
        </div>

        <!-- 日志输出 -->
        <div v-if="testResult.logs && testResult.logs.length" class="space-y-1">
          <span class="text-[10px] text-[var(--sp-text-muted)] block">{{ t('settings.pluginsLogsLabel') }}</span>
          <div class="p-2 bg-[var(--sp-terminal-bg)] border border-[var(--sp-terminal-border)] text-[var(--sp-terminal-text)] rounded font-mono text-[11px] max-h-36 overflow-y-auto space-y-0.5 select-all">
            <div v-for="(log, idx) in testResult.logs" :key="idx" class="leading-relaxed">
              {{ log }}
            </div>
          </div>
        </div>
      </div>
    </div>
  </Modal>
</template>
