<script setup lang="ts">
import { ref, watch, onUnmounted } from 'vue'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { useTheme } from '../../composables/useTheme'
import { copyToClipboard } from '../../lib/clipboard'
import { sanitizeMermaidSvg } from '../../lib/svg-sanitize'
import type { PreviewFlowResponse } from '../../lib/types'
import {
  AlertCircle,
  AlertTriangle,
  Check,
  CheckCircle2,
  Code2,
  Copy,
  GitFork,
  Network,
  RefreshCw,
  RotateCcw,
  ZoomIn,
  ZoomOut,
} from 'lucide-vue-next'

const props = defineProps<{
  isOpen: boolean
  previewData?: PreviewFlowResponse | null
  loading?: boolean
  error?: string | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'refresh'): void
}>()

const { t } = useI18n()
const { isDark } = useTheme()

const viewMode = ref<'graph' | 'source'>('graph')
const renderedSvg = ref<string>('')
const rendering = ref(false)
const renderError = ref<string | null>(null)
const zoom = ref(1)
const copied = ref(false)

let renderSeq = 0
let copiedTimer: number | undefined

const MIN_ZOOM = 0.5
const MAX_ZOOM = 2.0
const ZOOM_STEP = 0.15

const zoomIn = () => {
  zoom.value = Math.min(MAX_ZOOM, Number((zoom.value + ZOOM_STEP).toFixed(2)))
}
const zoomOut = () => {
  zoom.value = Math.max(MIN_ZOOM, Number((zoom.value - ZOOM_STEP).toFixed(2)))
}
const resetZoom = () => {
  zoom.value = 1
}

const handleCopySource = async () => {
  const code = props.previewData?.mermaid
  if (!code) return
  const ok = await copyToClipboard(String(code))
  if (!ok) return
  copied.value = true
  if (copiedTimer !== undefined) window.clearTimeout(copiedTimer)
  copiedTimer = window.setTimeout(() => {
    copied.value = false
    copiedTimer = undefined
  }, 1500)
}

const renderMermaidDiagram = async (code: string, dark: boolean) => {
  const seq = ++renderSeq
  rendering.value = true
  renderError.value = null
  const diagramId = `sp-mermaid-${Date.now()}-${seq}`
  try {
    const mermaidMod = await import('mermaid')
    if (seq !== renderSeq || !props.isOpen) return
    const mermaid = mermaidMod.default
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      flowchart: { htmlLabels: false },
      theme: dark ? 'dark' : 'default',
      themeVariables: dark
        ? {
            background: '#0B0B0E',
            primaryColor: '#15151A',
            primaryTextColor: '#FFFFFF',
            primaryBorderColor: '#2F71E3',
            lineColor: '#87888F',
            secondaryColor: '#131317',
            tertiaryColor: '#111114',
          }
        : {
            background: '#FAFAFA',
            primaryColor: '#FFFFFF',
            primaryTextColor: '#0A0A0C',
            primaryBorderColor: '#2F75C3',
            lineColor: '#71717A',
            secondaryColor: '#F4F4F6',
            tertiaryColor: '#FAFAFA',
          },
    })
    const { svg } = await mermaid.render(diagramId, code)
    if (seq !== renderSeq || !props.isOpen || String(props.previewData?.mermaid ?? '') !== code) {
      return
    }
    renderedSvg.value = sanitizeMermaidSvg(svg)
  } catch (err: unknown) {
    if (typeof document !== 'undefined') {
      document.getElementById(`d${diagramId}`)?.remove()
    }
    if (seq !== renderSeq || !props.isOpen) return
    renderedSvg.value = ''
    renderError.value = err instanceof Error ? err.message : String(err || 'Render failed')
    viewMode.value = 'source'
  } finally {
    if (seq === renderSeq) {
      rendering.value = false
    }
  }
}

watch(
  () => [props.isOpen, props.previewData?.mermaid, isDark.value] as const,
  async ([open, mermaidCode, dark], prev) => {
    if (!open || !mermaidCode) {
      renderSeq++
      rendering.value = false
      renderedSvg.value = ''
      renderError.value = null
      return
    }
    const prevOpen = prev?.[0]
    const prevCode = prev?.[1]
    if (!prevOpen || prevCode !== mermaidCode) {
      zoom.value = 1
      viewMode.value = 'graph'
    }
    await renderMermaidDiagram(String(mermaidCode), dark)
  },
  { immediate: true },
)

onUnmounted(() => {
  renderSeq++
  if (copiedTimer !== undefined) {
    window.clearTimeout(copiedTimer)
  }
})
</script>

<template>
  <Modal
    :isOpen="isOpen"
    :title="t('flow.previewTitle')"
    maxWidthClass="max-w-3xl"
    @close="emit('close')"
  >
    <div class="space-y-4 py-1">
      <!-- Loading State -->
      <div v-if="loading" class="flex items-center justify-center py-8 text-[var(--sp-text-muted)] gap-2 text-sm">
        <RefreshCw class="w-4 h-4 animate-spin" />
        <span>{{ t('common.loading') }}</span>
      </div>

      <!-- Top-level Error State -->
      <div
        v-else-if="error"
        class="p-3 bg-[var(--sp-danger-soft)] border border-[var(--sp-danger)]/30 rounded-[var(--sp-radius)] text-sm text-[var(--sp-danger-text)] flex items-start gap-2"
      >
        <AlertCircle class="w-4 h-4 shrink-0 mt-0.5" />
        <div>
          <div class="font-medium">{{ t('flow.validationFailed') }}</div>
          <div class="mt-1 text-xs opacity-90">{{ error }}</div>
        </div>
      </div>

      <!-- Valid / Invalid Preview Content -->
      <div v-else-if="previewData" class="space-y-3">
        <!-- Summary Banner -->
        <div
          class="flex flex-wrap items-center justify-between gap-2 p-3 rounded-[var(--sp-radius)] border text-sm"
          :class="
            previewData.valid
              ? 'bg-[var(--sp-success-soft)] border-[var(--sp-success)]/30 text-[var(--sp-success-text)]'
              : 'bg-[var(--sp-danger-soft)] border-[var(--sp-danger)]/30 text-[var(--sp-danger-text)]'
          "
        >
          <div class="flex items-center gap-2">
            <CheckCircle2 v-if="previewData.valid" class="w-4 h-4 shrink-0" />
            <AlertCircle v-else class="w-4 h-4 shrink-0" />
            <span class="font-medium">
              {{ previewData.valid ? t('flow.graphValid') : t('flow.graphInvalid') }}
            </span>
          </div>
          <div class="flex items-center gap-3 text-xs opacity-90">
            <span class="flex items-center gap-1">
              <GitFork class="w-3.5 h-3.5" />
              {{ t('flow.nodeCount') }}: {{ previewData.node_count }}
            </span>
            <span v-if="previewData.entry_node_id" class="font-mono">
              {{ t('flow.entryNode') }}: {{ previewData.entry_node_id }}
            </span>
          </div>
        </div>

        <!-- Issue List (Errors) -->
        <div
          v-if="previewData.errors && previewData.errors.length > 0"
          class="space-y-1.5 p-3 bg-[var(--sp-danger-soft)] border border-[var(--sp-danger)]/30 rounded-[var(--sp-radius)] text-xs text-[var(--sp-danger-text)]"
        >
          <div class="font-medium flex items-center gap-1.5">
            <AlertCircle class="w-4 h-4 shrink-0" />
            {{ t('flow.errorsTitle') }}
          </div>
          <ul class="list-disc list-inside space-y-1 pl-1">
            <li v-for="(err, idx) in previewData.errors" :key="idx">
              <span v-if="err.node_id" class="font-mono font-semibold">[{{ err.node_id }}] </span>
              {{ err.message }}
            </li>
          </ul>
        </div>

        <!-- Issue List (Warnings) -->
        <div
          v-if="previewData.warnings && previewData.warnings.length > 0"
          class="space-y-1.5 p-3 bg-[var(--sp-warning-soft)] border border-[var(--sp-warning)]/30 rounded-[var(--sp-radius)] text-xs text-[var(--sp-warning-text)]"
        >
          <div class="font-medium flex items-center gap-1.5">
            <AlertTriangle class="w-4 h-4 shrink-0" />
            {{ t('flow.warningsTitle') }}
          </div>
          <ul class="list-disc list-inside space-y-1 pl-1">
            <li v-for="(warn, idx) in previewData.warnings" :key="idx">
              <span v-if="warn.node_id" class="font-mono font-semibold">[{{ warn.node_id }}] </span>
              {{ warn.message }}
            </li>
          </ul>
        </div>

        <!-- Mermaid Diagram Toolbar + Viewport -->
        <div v-if="previewData.mermaid" class="space-y-2">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="ui-section-label">{{ t('flow.diagramPreview') }}</span>
              <div
                class="inline-flex items-center rounded-[var(--sp-radius-sm)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] p-0.5 text-[11px]"
                role="tablist"
              >
                <button
                  type="button"
                  role="tab"
                  :aria-selected="viewMode === 'graph'"
                  class="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--sp-radius-sm)] transition cursor-pointer"
                  :class="
                    viewMode === 'graph'
                      ? 'bg-[var(--sp-surface)] text-[var(--sp-text)] shadow-[var(--sp-shadow-sm)] font-medium'
                      : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'
                  "
                  @click="viewMode = 'graph'"
                >
                  <Network class="w-3 h-3" />
                  {{ t('flow.viewGraph') }}
                </button>
                <button
                  type="button"
                  role="tab"
                  :aria-selected="viewMode === 'source'"
                  class="inline-flex items-center gap-1 px-2 py-0.5 rounded-[var(--sp-radius-sm)] transition cursor-pointer"
                  :class="
                    viewMode === 'source'
                      ? 'bg-[var(--sp-surface)] text-[var(--sp-text)] shadow-[var(--sp-shadow-sm)] font-medium'
                      : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'
                  "
                  @click="viewMode = 'source'"
                >
                  <Code2 class="w-3 h-3" />
                  {{ t('flow.viewSource') }}
                </button>
              </div>
            </div>

            <div class="flex items-center gap-1.5">
              <template v-if="viewMode === 'graph' && renderedSvg">
                <button
                  type="button"
                  class="ui-btn-secondary !px-2 !py-1 !text-[11px] cursor-pointer"
                  :title="t('flow.zoomOut')"
                  :disabled="zoom <= MIN_ZOOM"
                  @click="zoomOut"
                >
                  <ZoomOut class="w-3.5 h-3.5" />
                </button>
                <span class="text-[11px] font-mono text-[var(--sp-text-muted)] min-w-[3rem] text-center">
                  {{ Math.round(zoom * 100) }}%
                </span>
                <button
                  type="button"
                  class="ui-btn-secondary !px-2 !py-1 !text-[11px] cursor-pointer"
                  :title="t('flow.zoomIn')"
                  :disabled="zoom >= MAX_ZOOM"
                  @click="zoomIn"
                >
                  <ZoomIn class="w-3.5 h-3.5" />
                </button>
                <button
                  type="button"
                  class="ui-btn-secondary !px-2 !py-1 !text-[11px] cursor-pointer"
                  :title="t('flow.zoomReset')"
                  @click="resetZoom"
                >
                  <RotateCcw class="w-3.5 h-3.5" />
                </button>
              </template>
              <button
                type="button"
                class="ui-btn-secondary !px-2.5 !py-1 !text-[11px] inline-flex items-center gap-1 cursor-pointer"
                @click="handleCopySource"
              >
                <Check v-if="copied" class="w-3 h-3 text-[var(--sp-success)]" />
                <Copy v-else class="w-3 h-3" />
                <span>{{ copied ? t('flow.copiedSource') : t('flow.copySource') }}</span>
              </button>
            </div>
          </div>

          <div
            v-if="renderError"
            class="px-3 py-2 rounded-[var(--sp-radius-sm)] bg-[var(--sp-warning-soft)] border border-[var(--sp-warning)]/30 text-[11px] text-[var(--sp-warning-text)] flex items-center gap-1.5"
          >
            <AlertTriangle class="w-3.5 h-3.5 shrink-0" />
            <span>{{ t('flow.renderFallback') }}</span>
          </div>

          <!-- Graph View -->
          <div
            v-if="viewMode === 'graph'"
            class="min-h-[12rem] max-h-[26rem] overflow-auto rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] p-4"
          >
            <div v-if="rendering" class="flex items-center justify-center py-10 text-xs text-[var(--sp-text-muted)] gap-2">
              <RefreshCw class="w-4 h-4 animate-spin" />
              <span>{{ t('common.loading') }}</span>
            </div>
            <div
              v-else-if="renderedSvg"
              data-testid="mermaid-svg-viewport"
              class="origin-top-left transition-transform duration-150 inline-block min-w-full"
              :style="{ transform: `scale(${zoom})` }"
              v-html="renderedSvg"
            />
            <pre
              v-else
              class="text-xs p-3 font-mono bg-[var(--sp-terminal-bg)] text-[var(--sp-terminal-fg)] border border-[var(--sp-terminal-border)] rounded-[var(--sp-radius-sm)] overflow-x-auto whitespace-pre"
            >{{ previewData.mermaid }}</pre>
          </div>

          <!-- Source View -->
          <pre
            v-else
            data-testid="mermaid-source-view"
            class="max-h-[26rem] overflow-auto text-xs p-3.5 font-mono bg-[var(--sp-terminal-bg)] text-[var(--sp-terminal-fg)] border border-[var(--sp-terminal-border)] rounded-[var(--sp-radius)] whitespace-pre"
          >{{ previewData.mermaid }}</pre>
        </div>
      </div>

      <!-- Footer Buttons -->
      <div class="flex justify-end gap-2 pt-2 border-t border-[var(--sp-border)]">
        <button
          type="button"
          class="ui-btn-secondary !px-3 !py-1.5 !text-xs cursor-pointer"
          @click="emit('close')"
        >
          {{ t('common.close') }}
        </button>
      </div>
    </div>
  </Modal>
</template>
