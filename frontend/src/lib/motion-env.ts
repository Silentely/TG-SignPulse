/**
 * 零第三方依赖的动效环境检测与 Liquid Glass 折射图构建模块。
 * 供首屏公共组件（如 GlobalToast -> LiquidGlassSurface）独立引用，
 * 避免登录页静态预加载 motion-dom / @dnd-kit / @number-flow 等重依赖。
 */

export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
  } catch {
    return false
  }
}

/**
 * 订阅系统 prefers-reduced-motion 动态变化，返回取消订阅函数。
 */
export function subscribeReducedMotion(onChange: (reduced: boolean) => void): () => void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return () => {}
  }
  let mq: MediaQueryList
  try {
    mq = window.matchMedia('(prefers-reduced-motion: reduce)')
  } catch {
    return () => {}
  }
  const handler = (event: MediaQueryListEvent) => {
    onChange(event.matches)
  }
  if (typeof mq.addEventListener === 'function') {
    mq.addEventListener('change', handler)
    return () => mq.removeEventListener('change', handler)
  }
  return () => {}
}

export function supportsWaapi(): boolean {
  return (
    typeof HTMLElement !== 'undefined' &&
    typeof HTMLElement.prototype?.animate === 'function'
  )
}

export function supportsNumberFlow(): boolean {
  return (
    typeof window !== 'undefined' &&
    typeof customElements !== 'undefined' &&
    typeof CSS !== 'undefined' &&
    typeof CSS.registerProperty === 'function' &&
    supportsWaapi()
  )
}

/**
 * 特征检测 Chromium 系实时 SVG backdrop-filter 折射能力：
 * Safari / Firefox / jsdom 对 `backdrop-filter: url(#id)` 存在限制，自动走高质磨砂降级。
 */
export function supportsLiquidGlassBackdrop(): boolean {
  if (typeof window === 'undefined' || typeof navigator === 'undefined') return false
  if (prefersReducedMotion()) return false
  const ua = navigator.userAgent || ''
  const isChromium =
    /Chrome|Chromium|Edg|Arc|Brave|OPR/i.test(ua) && !/Firefox|FxiOS/i.test(ua)
  if (!isChromium) return false
  if (typeof CSS === 'undefined' || typeof CSS.supports !== 'function') return false
  return CSS.supports('backdrop-filter', 'url(#sp-lg-probe)')
}

const liquidGlassMapCache = new Map<number, string>()

/**
 * 生成 squircle 凸面边缘折射 displacement map（SVG data URI）：
 * - 黑底上以纯 R 通道编码 X 偏移、纯 G 通道编码 Y 偏移并通过 screen 叠加，消除通道串扰
 * - 渐变过渡带延伸进内层圆角区，配合轻度高斯模糊形成柔和圆角折射边缘；中心区域覆盖严格中性色 rgb(128,128,0)
 */
export function buildLiquidGlassMapDataUri(bevelRatio = 0.12): string {
  const clamped = Math.max(0.05, Math.min(0.28, Number(bevelRatio.toFixed(3))))
  const cached = liquidGlassMapCache.get(clamped)
  if (cached) return cached

  const gradEdgePct = Math.min(36, Math.round(clamped * 100) + 6)
  const rightStart = 100 - gradEdgePct
  const insetPct = Math.max(4, Math.round(clamped * 100) - 2)
  const innerSize = 100 - insetPct * 2
  const cornerRx = Math.round(Math.min(20, innerSize * 0.22))
  const svg = [
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" preserveAspectRatio="none">`,
    `<defs>`,
    `<linearGradient id="rx" x1="0%" y1="0%" x2="100%" y2="0%">`,
    `<stop offset="0%" stop-color="rgb(245,0,0)"/>`,
    `<stop offset="${gradEdgePct}%" stop-color="rgb(128,0,0)"/>`,
    `<stop offset="${rightStart}%" stop-color="rgb(128,0,0)"/>`,
    `<stop offset="100%" stop-color="rgb(11,0,0)"/>`,
    `</linearGradient>`,
    `<linearGradient id="ry" x1="0%" y1="0%" x2="0%" y2="100%">`,
    `<stop offset="0%" stop-color="rgb(0,245,0)"/>`,
    `<stop offset="${gradEdgePct}%" stop-color="rgb(0,128,0)"/>`,
    `<stop offset="${rightStart}%" stop-color="rgb(0,128,0)"/>`,
    `<stop offset="100%" stop-color="rgb(0,11,0)"/>`,
    `</linearGradient>`,
    `<filter id="soft" x="-10%" y="-10%" width="120%" height="120%">`,
    `<feGaussianBlur stdDeviation="1.4"/>`,
    `</filter>`,
    `</defs>`,
    `<rect width="100" height="100" fill="rgb(0,0,0)"/>`,
    `<rect width="100" height="100" fill="url(#rx)" opacity="1"/>`,
    `<rect width="100" height="100" fill="url(#ry)" style="mix-blend-mode:screen" opacity="1"/>`,
    `<rect x="${insetPct}" y="${insetPct}" width="${innerSize}" height="${innerSize}" rx="${cornerRx}" ry="${cornerRx}" fill="rgb(128,128,0)" filter="url(#soft)"/>`,
    `</svg>`,
  ].join('')

  const uri = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`
  liquidGlassMapCache.set(clamped, uri)
  return uri
}
