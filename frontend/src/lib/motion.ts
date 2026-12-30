/**
 * 统一动效与 Bézier 缓动节奏基座。
 *
 * - 使用 bezier-easing 将 JS/SVG/rAF 动画曲线与 tokens.css 严格 1:1 对齐
 * - 使用 motion-dom 驱动物理弹簧与元素级补间，自动响应 prefers-reduced-motion 与 jsdom 回退
 * - 提供纯函数构建 Liquid Glass squircle 边缘折射 displacement map（无 canvas 依赖）
 */
import bezier from 'bezier-easing'
import { animateElement, releaseElement, type EffectKeyframes, type EffectTransition } from 'motion-dom'
import { prefersReducedMotion, supportsWaapi } from './motion-env'

export {
  buildLiquidGlassMapDataUri,
  prefersReducedMotion,
  subscribeReducedMotion,
  supportsLiquidGlassBackdrop,
  supportsNumberFlow,
  supportsWaapi,
} from './motion-env'

export type BezierTuple = readonly [number, number, number, number]

export const EASE_CURVES = {
  snappy: [0.2, 0, 0, 1] as BezierTuple,
  out: [0.16, 1, 0.3, 1] as BezierTuple,
  layout: [0.22, 1, 0.36, 1] as BezierTuple,
  in: [0.4, 0, 1, 1] as BezierTuple,
  chart: [0.19, 1, 0.22, 1] as BezierTuple,
} as const

/** 含弹性过冲的 CSS 缓动（单独作为 CSS 常量，JS 弹簧物理统一走 motion-dom） */
export const SPRING_CSS = 'cubic-bezier(0.34, 1.45, 0.64, 1)'

export const bezierToCss = (curve: BezierTuple): string =>
  `cubic-bezier(${curve[0]}, ${curve[1]}, ${curve[2]}, ${curve[3]})`

export const EASE_CSS = {
  snappy: bezierToCss(EASE_CURVES.snappy),
  out: bezierToCss(EASE_CURVES.out),
  layout: bezierToCss(EASE_CURVES.layout),
  in: bezierToCss(EASE_CURVES.in),
  chart: bezierToCss(EASE_CURVES.chart),
  spring: SPRING_CSS,
} as const

export function createBezierCurve(
  x1: number,
  y1: number,
  x2: number,
  y2: number,
): (t: number) => number {
  return bezier(x1, y1, x2, y2)
}

export const easeSnappy = createBezierCurve(...EASE_CURVES.snappy)
export const easeOut = createBezierCurve(...EASE_CURVES.out)
export const easeLayout = createBezierCurve(...EASE_CURVES.layout)
export const easeIn = createBezierCurve(...EASE_CURVES.in)
export const easeChart = createBezierCurve(...EASE_CURVES.chart)

export const MOTION_DURATION = {
  fast: 140,
  base: 220,
  layout: 280,
  slow: 420,
  numberSpin: 460,
} as const

export const NUMBER_FLOW_TIMINGS = {
  transformTiming: {
    duration: MOTION_DURATION.slow,
    easing: EASE_CSS.layout,
  } satisfies EffectTiming,
  spinTiming: {
    duration: MOTION_DURATION.numberSpin,
    easing: EASE_CSS.out,
  } satisfies EffectTiming,
  opacityTiming: {
    duration: 200,
    easing: 'ease-out',
  } satisfies EffectTiming,
} as const

/**
 * 封装 motion-dom 元素动画：
 * - 在 prefers-reduced-motion 或 jsdom 无 WAAPI 环境下瞬时落位终态，避免测试报错或动画滞留
 * - 返回停止句柄，便于调用方在快速重入或组件卸载时中止旧动画
 */
export function animateWithMotion(
  el: HTMLElement | SVGElement | null | undefined,
  keyframes: EffectKeyframes,
  transition?: EffectTransition,
): () => void {
  if (!el) return () => {}
  if (prefersReducedMotion() || !supportsWaapi()) {
    for (const [prop, val] of Object.entries(keyframes)) {
      const target = Array.isArray(val) ? val[val.length - 1] : val
      if (target === undefined || target === null) continue
      if (el instanceof HTMLElement && prop in el.style) {
        ;(el.style as unknown as Record<string, string>)[prop] = String(target)
      }
    }
    return () => {}
  }
  const controls = animateElement(el, keyframes, transition)
  return () => {
    for (const ctrl of controls) {
      ctrl.stop()
    }
  }
}

export function releaseMotionElement(el: Element | null | undefined): void {
  if (!el) return
  releaseElement(el)
}
