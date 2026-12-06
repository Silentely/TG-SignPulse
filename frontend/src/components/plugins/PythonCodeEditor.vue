<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { Compartment, Extension } from '@codemirror/state'
import type { EditorView } from '@codemirror/view'
import { useTheme } from '../../composables/useTheme'

export interface PythonCodeEditorExpose {
  insertAtCursor: (text: string) => void
  jumpToLine: (lineNo: number) => void
  focus: () => void
  getTextarea: () => HTMLTextAreaElement | null
}

const props = withDefaults(
  defineProps<{
    modelValue: string
    readonly?: boolean
    placeholder?: string
    fullscreen?: boolean
  }>(),
  {
    readonly: false,
    placeholder: '',
    fullscreen: false,
  },
)

const emit = defineEmits<{
  'update:modelValue': [value: string]
  save: []
}>()

const { isDark } = useTheme()

const cmContainerRef = ref<HTMLDivElement | null>(null)
const textareaRef = ref<HTMLTextAreaElement | null>(null)
const cmReady = ref(false)

let editorView: EditorView | null = null
let themeCompartment: Compartment | null = null
let readonlyCompartment: Compartment | null = null
let placeholderCompartment: Compartment | null = null
let cmModules: {
  EditorState: typeof import('@codemirror/state').EditorState
  EditorView: typeof import('@codemirror/view').EditorView
  placeholder: typeof import('@codemirror/view').placeholder
  darkExtensions: Extension[]
  lightExtensions: Extension[]
} | null = null
let unmounted = false

const syncValueToCodeMirror = (nextVal: string) => {
  if (!editorView) return
  const currentDoc = editorView.state.doc.toString()
  if (currentDoc === nextVal) return
  editorView.dispatch({
    changes: { from: 0, to: currentDoc.length, insert: nextVal },
  })
}

const handleTextareaInput = (event: Event) => {
  const target = event.target as HTMLTextAreaElement
  const nextVal = target.value
  emit('update:modelValue', nextVal)
  syncValueToCodeMirror(nextVal)
}

const handleTextareaKeydown = (event: KeyboardEvent) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    emit('save')
  }
}

const insertAtCursor = (text: string) => {
  if (props.readonly || !text) return

  if (editorView) {
    const sel = editorView.state.selection.main
    editorView.dispatch({
      changes: { from: sel.from, to: sel.to, insert: text },
      selection: { anchor: sel.from + text.length },
    })
    const nextDoc = editorView.state.doc.toString()
    if (textareaRef.value) {
      textareaRef.value.value = nextDoc
    }
    emit('update:modelValue', nextDoc)
    editorView.focus()
    return
  }

  const el = textareaRef.value
  const current = props.modelValue ?? ''
  if (el) {
    const start = typeof el.selectionStart === 'number' ? el.selectionStart : current.length
    const end = typeof el.selectionEnd === 'number' ? el.selectionEnd : current.length
    const nextVal = current.slice(0, start) + text + current.slice(end)
    el.value = nextVal
    emit('update:modelValue', nextVal)
    const nextPos = start + text.length
    try {
      el.focus()
      el.setSelectionRange(nextPos, nextPos)
    } catch {
      // 忽略测试环境不支持选区聚焦的情况
    }
    return
  }

  emit('update:modelValue', current + text)
}

const jumpToLine = (lineNo: number) => {
  if (editorView && cmModules) {
    const totalLines = editorView.state.doc.lines
    const validLine = Math.max(1, Math.min(Math.floor(Number(lineNo) || 1), totalLines || 1))
    const line = editorView.state.doc.line(validLine)
    editorView.dispatch({
      selection: { anchor: line.from, head: line.to },
      effects: cmModules.EditorView.scrollIntoView(line.from, { y: 'center' }),
    })
    editorView.focus()
    return
  }

  const el = textareaRef.value
  if (!el) return
  const lines = (props.modelValue ?? '').split('\n')
  const validLine = Math.max(1, Math.min(Math.floor(Number(lineNo) || 1), lines.length || 1))
  let pos = 0
  for (let i = 0; i < validLine - 1; i++) {
    pos += lines[i].length + 1
  }
  el.focus()
  el.setSelectionRange(pos, pos + (lines[validLine - 1]?.length || 0))
  const computedLineHeight =
    typeof window !== 'undefined' && typeof window.getComputedStyle === 'function'
      ? parseFloat(window.getComputedStyle(el).lineHeight) || 18
      : 18
  el.scrollTop = Math.max(0, (validLine - 4) * computedLineHeight)
}

const focus = () => {
  if (editorView) {
    editorView.focus()
  } else {
    textareaRef.value?.focus()
  }
}

const getTextarea = () => textareaRef.value

defineExpose<PythonCodeEditorExpose>({
  insertAtCursor,
  jumpToLine,
  focus,
  getTextarea,
})

watch(
  () => props.modelValue,
  (nextVal) => {
    syncValueToCodeMirror(nextVal ?? '')
  },
)

watch(isDark, (dark) => {
  if (!editorView || !themeCompartment || !cmModules) return
  editorView.dispatch({
    effects: themeCompartment.reconfigure(
      dark ? cmModules.darkExtensions : cmModules.lightExtensions,
    ),
  })
})

watch(
  () => props.readonly,
  (readonly) => {
    if (!editorView || !readonlyCompartment || !cmModules) return
    editorView.dispatch({
      effects: readonlyCompartment.reconfigure([
        cmModules.EditorState.readOnly.of(readonly),
        cmModules.EditorView.editable.of(!readonly),
      ]),
    })
  },
)

watch(
  () => props.placeholder,
  (placeholderText) => {
    if (!editorView || !placeholderCompartment || !cmModules) return
    editorView.dispatch({
      effects: placeholderCompartment.reconfigure(
        placeholderText ? cmModules.placeholder(placeholderText) : [],
      ),
    })
  },
)

const initCodeMirror = async () => {
  if (!cmContainerRef.value) return
  // CodeMirror 6 测量层依赖 Range.prototype.getClientRects；在 jsdom 等无几何测量环境中直接降级到 textarea
  if (typeof Range === 'undefined' || typeof Range.prototype.getClientRects !== 'function') {
    cmReady.value = false
    return
  }
  try {
    const [viewMod, stateMod, langMod, cmdMod, pyMod, hlMod] = await Promise.all([
      import('@codemirror/view'),
      import('@codemirror/state'),
      import('@codemirror/language'),
      import('@codemirror/commands'),
      import('@codemirror/lang-python'),
      import('@lezer/highlight'),
    ])

    if (unmounted || !cmContainerRef.value) return

    const {
      EditorView: CMView,
      keymap,
      lineNumbers,
      highlightActiveLine,
      highlightActiveLineGutter,
      placeholder: cmPlaceholder,
      drawSelection,
    } = viewMod
    const { EditorState, Compartment: CMCompartment } = stateMod
    const { HighlightStyle, syntaxHighlighting, bracketMatching, indentUnit } = langMod
    const { defaultKeymap, history, historyKeymap, indentWithTab } = cmdMod
    const { python } = pyMod
    const { tags } = hlMod

    const baseEditorLayout = CMView.theme({
      '&': {
        height: '100%',
        fontSize: '12px',
        fontFamily:
          "var(--sp-font-mono, 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace)",
      },
      '.cm-scroller': {
        overflow: 'auto',
        lineHeight: '1.6',
        fontFamily: 'inherit',
      },
      '.cm-content': {
        padding: '12px 0',
      },
      '.cm-line': {
        padding: '0 12px',
      },
      '.cm-gutters': {
        minWidth: '3rem',
        userSelect: 'none',
      },
      '.cm-lineNumbers .cm-gutterElement': {
        padding: '0 10px 0 8px',
        fontSize: '11px',
      },
      '&.cm-focused': {
        outline: 'none',
      },
    })

    const onyxDarkTheme = CMView.theme(
      {
        '&': {
          backgroundColor: '#080D0F',
          color: '#EDF4F5',
        },
        '.cm-content': {
          caretColor: '#38D9C5',
        },
        '.cm-cursor, .cm-dropCursor': {
          borderLeftColor: '#38D9C5',
        },
        '&.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground, .cm-selectionBackground, .cm-content ::selection':
          {
            backgroundColor: 'rgba(45, 212, 191, 0.24)',
          },
        '.cm-gutters': {
          backgroundColor: '#0F171A',
          color: '#7F979D',
          borderRight: '1px solid #1F2F35',
        },
        '.cm-activeLine': {
          backgroundColor: 'rgba(45, 212, 191, 0.08)',
        },
        '.cm-activeLineGutter': {
          backgroundColor: '#131D21',
          color: '#EDF4F5',
        },
        '.cm-matchingBracket, .cm-nonmatchingBracket': {
          backgroundColor: 'rgba(56, 217, 197, 0.22)',
          outline: '1px solid rgba(56, 217, 197, 0.48)',
        },
      },
      { dark: true },
    )

    const onyxLightTheme = CMView.theme(
      {
        '&': {
          backgroundColor: '#FFFFFF',
          color: '#0F1C1E',
        },
        '.cm-content': {
          caretColor: '#0C766A',
        },
        '.cm-cursor, .cm-dropCursor': {
          borderLeftColor: '#0C766A',
        },
        '&.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground, .cm-selectionBackground, .cm-content ::selection':
          {
            backgroundColor: 'rgba(12, 118, 106, 0.16)',
          },
        '.cm-gutters': {
          backgroundColor: '#F7F9F9',
          color: '#5B6E72',
          borderRight: '1px solid #D6DFE0',
        },
        '.cm-activeLine': {
          backgroundColor: 'rgba(12, 118, 106, 0.06)',
        },
        '.cm-activeLineGutter': {
          backgroundColor: '#E8EDED',
          color: '#0F1C1E',
        },
        '.cm-matchingBracket, .cm-nonmatchingBracket': {
          backgroundColor: 'rgba(12, 118, 106, 0.16)',
          outline: '1px solid rgba(12, 118, 106, 0.42)',
        },
      },
      { dark: false },
    )

    const onyxDarkHighlight = HighlightStyle.define([
      { tag: [tags.keyword, tags.controlKeyword, tags.moduleKeyword], color: '#C084FC' },
      { tag: [tags.operatorKeyword, tags.definitionKeyword], color: '#7AA2F7' },
      { tag: [tags.string, tags.special(tags.string)], color: '#86EFAC' },
      { tag: [tags.number, tags.bool, tags.null, tags.atom], color: '#FDBA74' },
      { tag: [tags.comment, tags.lineComment, tags.blockComment], color: '#71717A', fontStyle: 'italic' },
      { tag: [tags.function(tags.variableName), tags.definition(tags.variableName)], color: '#60A5FA' },
      { tag: [tags.className, tags.typeName, tags.namespace], color: '#FACC15' },
      { tag: [tags.propertyName, tags.attributeName], color: '#67E8F9' },
      { tag: [tags.operator, tags.punctuation], color: '#94A3B8' },
      { tag: [tags.variableName, tags.self], color: '#E4E4E7' },
    ])

    const onyxLightHighlight = HighlightStyle.define([
      { tag: [tags.keyword, tags.controlKeyword, tags.moduleKeyword], color: '#6D28D9' },
      { tag: [tags.operatorKeyword, tags.definitionKeyword], color: '#0C766A' },
      { tag: [tags.string, tags.special(tags.string)], color: '#166534' },
      { tag: [tags.number, tags.bool, tags.null, tags.atom], color: '#92400E' },
      { tag: [tags.comment, tags.lineComment, tags.blockComment], color: '#5B6E72', fontStyle: 'italic' },
      { tag: [tags.function(tags.variableName), tags.definition(tags.variableName)], color: '#0B6B8A' },
      { tag: [tags.className, tags.typeName, tags.namespace], color: '#0E7490' },
      { tag: [tags.propertyName, tags.attributeName], color: '#0B6B60' },
      { tag: [tags.operator, tags.punctuation], color: '#3B4E52' },
      { tag: [tags.variableName, tags.self], color: '#0F1C1E' },
    ])

    const darkExtensions: Extension[] = [onyxDarkTheme, syntaxHighlighting(onyxDarkHighlight)]
    const lightExtensions: Extension[] = [onyxLightTheme, syntaxHighlighting(onyxLightHighlight)]

    themeCompartment = new CMCompartment()
    readonlyCompartment = new CMCompartment()
    placeholderCompartment = new CMCompartment()

    cmModules = {
      EditorState,
      EditorView: CMView,
      placeholder: cmPlaceholder,
      darkExtensions,
      lightExtensions,
    }

    const state = EditorState.create({
      doc: props.modelValue ?? '',
      extensions: [
        lineNumbers(),
        highlightActiveLineGutter(),
        highlightActiveLine(),
        history(),
        drawSelection(),
        bracketMatching(),
        indentUnit.of('    '),
        python(),
        baseEditorLayout,
        keymap.of([
          {
            key: 'Mod-s',
            preventDefault: true,
            run: () => {
              emit('save')
              return true
            },
          },
          indentWithTab,
          ...defaultKeymap,
          ...historyKeymap,
        ]),
        themeCompartment.of(isDark.value ? darkExtensions : lightExtensions),
        readonlyCompartment.of([
          EditorState.readOnly.of(props.readonly),
          CMView.editable.of(!props.readonly),
        ]),
        placeholderCompartment.of(props.placeholder ? cmPlaceholder(props.placeholder) : []),
        CMView.updateListener.of((update) => {
          if (!update.docChanged) return
          const nextDoc = update.state.doc.toString()
          if (textareaRef.value && textareaRef.value.value !== nextDoc) {
            textareaRef.value.value = nextDoc
          }
          if (nextDoc !== props.modelValue) {
            emit('update:modelValue', nextDoc)
          }
        }),
      ],
    })

    editorView = new CMView({
      state,
      parent: cmContainerRef.value,
    })

    cmReady.value = true
  } catch {
    // 降级到原生 textarea（例如受限环境或 jsdom 缺少测量 API）
    cmReady.value = false
  }
}

onMounted(() => {
  void initCodeMirror()
})

onBeforeUnmount(() => {
  unmounted = true
  editorView?.destroy()
  editorView = null
})
</script>

<template>
  <div
    class="relative w-full rounded-[var(--sp-radius-lg)] border border-[var(--sp-terminal-border)] overflow-hidden focus-within:ring-1 focus-within:ring-[var(--sp-accent)] transition-shadow"
    :class="fullscreen ? 'h-[62vh] min-h-[420px]' : 'h-96 min-h-[280px]'"
  >
    <div
      ref="cmContainerRef"
      class="w-full h-full"
      :class="cmReady ? 'block' : 'hidden'"
      data-testid="python-code-editor-cm"
    />
    <textarea
      ref="textareaRef"
      :value="modelValue"
      :readonly="readonly"
      :placeholder="placeholder"
      :rows="fullscreen ? 30 : 18"
      :tabindex="cmReady ? -1 : 0"
      :aria-hidden="cmReady ? 'true' : undefined"
      :class="
        cmReady
          ? 'sr-only'
          : 'w-full h-full bg-[var(--sp-terminal-bg)] text-[var(--sp-terminal-text)] font-mono text-[11px] leading-relaxed p-4 focus:outline-none resize-none'
      "
      spellcheck="false"
      @input="handleTextareaInput"
      @keydown="handleTextareaKeydown"
    />
  </div>
</template>
