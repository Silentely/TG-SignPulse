<script setup lang="ts">
/**
 * PulseAmbientBackdrop：源自 React Bits 动态背景理念的低速遥测环境底图。
 * - 低饱和信号青双光晕 + 点阵微格 + 极缓慢扫描脉动线（18s–24s 节奏，清晰不抢戏）
 * - 完整适配 Light Alabaster 与 Dark Abyssal 双主题，prefers-reduced-motion 冻结静态
 */
withDefaults(
  defineProps<{
    intensity?: 'subtle' | 'login'
  }>(),
  {
    intensity: 'login',
  },
)
</script>

<template>
  <div
    class="sp-ambient-layer pointer-events-none absolute inset-0 overflow-hidden"
    :class="intensity === 'login' ? 'sp-ambient-layer--login' : 'sp-ambient-layer--subtle'"
    aria-hidden="true"
  >
    <div class="sp-ambient-grid" />
    <div class="sp-ambient-orb sp-ambient-orb--a" />
    <div class="sp-ambient-orb sp-ambient-orb--b" />
    <div v-if="intensity === 'login'" class="sp-ambient-scan" />
  </div>
</template>

<style>
.sp-ambient-layer {
  z-index: 0;
}
.sp-ambient-grid {
  position: absolute;
  inset: 0;
  background-image: radial-gradient(circle, var(--sp-dot-color) 1px, transparent 1px);
  background-size: 24px 24px;
  mask-image: radial-gradient(ellipse 75% 65% at 50% 25%, #000 15%, transparent 80%);
  -webkit-mask-image: radial-gradient(ellipse 75% 65% at 50% 25%, #000 15%, transparent 80%);
  opacity: 0.65;
}
.sp-ambient-layer--subtle .sp-ambient-grid {
  opacity: 0.3;
}
.sp-ambient-orb {
  position: absolute;
  border-radius: 999px;
  filter: blur(72px);
  will-change: transform;
}
.sp-ambient-orb--a {
  top: -12%;
  left: 18%;
  width: 34rem;
  height: 22rem;
  background: color-mix(in srgb, var(--sp-accent) 18%, transparent);
  animation: sp-orb-drift-a 22s ease-in-out infinite alternate;
}
.sp-ambient-orb--b {
  bottom: -14%;
  right: 12%;
  width: 28rem;
  height: 20rem;
  background: color-mix(in srgb, var(--sp-info) 14%, transparent);
  animation: sp-orb-drift-b 26s ease-in-out infinite alternate;
}
.sp-ambient-layer--subtle .sp-ambient-orb--a {
  opacity: 0.45;
}
.sp-ambient-layer--subtle .sp-ambient-orb--b {
  opacity: 0.35;
}
.dark .sp-ambient-orb--a {
  background: rgba(45, 212, 191, 0.14);
}
.dark .sp-ambient-orb--b {
  background: rgba(56, 189, 248, 0.09);
}
.sp-ambient-scan {
  position: absolute;
  inset-inline: 0;
  top: 0;
  height: 1px;
  background: linear-gradient(
    90deg,
    transparent 0%,
    color-mix(in srgb, var(--sp-accent) 32%, transparent) 50%,
    transparent 100%
  );
  opacity: 0.45;
  animation: sp-scan-sweep 16s linear infinite;
}
@keyframes sp-orb-drift-a {
  0% {
    transform: translate3d(-4%, -2%, 0) scale(1);
  }
  100% {
    transform: translate3d(8%, 6%, 0) scale(1.08);
  }
}
@keyframes sp-orb-drift-b {
  0% {
    transform: translate3d(4%, 2%, 0) scale(1);
  }
  100% {
    transform: translate3d(-7%, -5%, 0) scale(1.06);
  }
}
@keyframes sp-scan-sweep {
  0% {
    transform: translate3d(0, 0vh, 0);
    opacity: 0;
  }
  15% {
    opacity: 0.45;
  }
  85% {
    opacity: 0.35;
  }
  100% {
    transform: translate3d(0, 100vh, 0);
    opacity: 0;
  }
}
@media (prefers-reduced-motion: reduce) {
  .sp-ambient-orb,
  .sp-ambient-scan {
    animation: none;
    will-change: auto;
  }
  .sp-ambient-scan {
    display: none;
  }
}
</style>
