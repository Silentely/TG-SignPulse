/**
 * 基于 DOMParser 的 Mermaid SVG 严格白名单净化器（纵深防御）。
 *
 * 即使 Mermaid 已启用 securityLevel='strict' 与 htmlLabels=false，
 * 仍在 v-html 挂载前对 SVG DOM 执行结构化白名单清洗：
 * - 仅允许静态矢量绘图元素与受限内联样式，剥离 script/foreignObject/animate/set/use/image 等高风险元素
 * - 剥离全部 on* 事件属性与危险 URI（javascript:/data:/vbscript:/外部 URL）
 * - href/xlink:href 仅允许纯片段引用（#id）
 */

const ALLOWED_SVG_TAGS = new Set([
  'svg',
  'g',
  'defs',
  'marker',
  'path',
  'line',
  'polyline',
  'polygon',
  'rect',
  'circle',
  'ellipse',
  'text',
  'tspan',
  'title',
  'desc',
  'style',
  'clippath',
  'lineargradient',
  'radialgradient',
  'stop',
])

const URL_ATTRS = new Set(['href', 'xlink:href', 'src', 'action', 'formaction'])
const SAFE_FRAGMENT_RE = /^#[A-Za-z0-9_.:-]+$/
const DANGEROUS_CSS_RE =
  /(?:@import|expression\s*\(|-moz-binding|behavior\s*:|javascript\s*:|vbscript\s*:|data\s*:|url\s*\(\s*['"]?\s*(?!#))/i

function isSafeCssText(css: string): boolean {
  return !DANGEROUS_CSS_RE.test(css)
}

function sanitizeSvgNode(el: Element): void {
  const children = Array.from(el.children)
  for (const child of children) {
    const tag = child.tagName.toLowerCase()
    if (!ALLOWED_SVG_TAGS.has(tag)) {
      child.remove()
      continue
    }
    if (tag === 'style') {
      const text = child.textContent || ''
      if (!isSafeCssText(text)) {
        child.remove()
        continue
      }
      // 清除 <style> 内任何嵌套标签或属性
      for (const attr of Array.from(child.attributes)) {
        child.removeAttribute(attr.name)
      }
      child.textContent = text
      continue
    }
    sanitizeSvgNode(child)
  }

  for (const attr of Array.from(el.attributes)) {
    const rawName = attr.name
    const lowerName = rawName.toLowerCase()
    const val = attr.value.trim()

    // 禁止所有内联事件属性
    if (lowerName.startsWith('on')) {
      el.removeAttribute(rawName)
      continue
    }

    // href / xlink:href 仅允许纯同文档片段引用（#id）
    if (URL_ATTRS.has(lowerName)) {
      if (!SAFE_FRAGMENT_RE.test(val)) {
        el.removeAttribute(rawName)
      }
      continue
    }

    // 样式与绘图属性中拒绝危险协议或外部 url(...)
    if (lowerName === 'style' || val.includes('url(') || /javascript:|vbscript:|data:/i.test(val)) {
      if (!isSafeCssText(val)) {
        el.removeAttribute(rawName)
      }
    }
  }
}

export function sanitizeMermaidSvg(rawSvg: string): string {
  if (!rawSvg || typeof rawSvg !== 'string') return ''
  if (typeof DOMParser === 'undefined' || typeof XMLSerializer === 'undefined') {
    return ''
  }

  // 先用 image/svg+xml 解析；若存在非严格 XML 实体/语法导致 parsererror，回退 text/html 提取 <svg>
  const parser = new DOMParser()
  let svgEl: Element | null = null

  const xmlDoc = parser.parseFromString(rawSvg, 'image/svg+xml')
  const hasXmlError = Boolean(xmlDoc.querySelector('parsererror'))
  if (!hasXmlError && xmlDoc.documentElement?.tagName.toLowerCase() === 'svg') {
    svgEl = xmlDoc.documentElement
  } else {
    const htmlDoc = parser.parseFromString(rawSvg, 'text/html')
    const found = htmlDoc.querySelector('svg')
    if (found) svgEl = found
  }

  if (!svgEl) return ''
  sanitizeSvgNode(svgEl)
  return new XMLSerializer().serializeToString(svgEl)
}
