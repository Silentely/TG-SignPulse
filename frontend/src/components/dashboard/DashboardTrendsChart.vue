<script setup lang="ts">
/**
 * 仪表盘：签到运行历史趋势与成功率统计图表（SVG 纯前端渲染，零第三方图表库依赖）。
 */
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { TrendingUp, Calendar, RefreshCw } from '@lucide/vue'
import { getHistoryTrends, type TrendsResponse } from '../../lib/api'
import { withToken } from '../../lib/api/core'
import { useLatestResponseGuard } from '../../lib/latest-response'
import { useI18n } from '../../composables/useI18n'

const { t } = useI18n()

const selectedDays = ref<number>(7)
const loading = ref<boolean>(true)
const loadError = ref<boolean>(false)
const trendsData = ref<TrendsResponse | null>(null)
const hoveredIndex = ref<number | null>(null)
// 7/30 天快速切换会并发多个请求，慢的那个先返回会覆盖新数据
const trendsGuard = useLatestResponseGuard()

const loadTrends = async () => {
  const seq = trendsGuard.next()
  loading.value = true
  loadError.value = false
  try {
    const res = await withToken((token) => getHistoryTrends(token, selectedDays.value))
    if (!trendsGuard.isCurrent(seq)) return // 过期响应：已切换到其他天数
    trendsData.value = res ?? null
  } catch {
    if (!trendsGuard.isCurrent(seq)) return
    trendsData.value = null
    loadError.value = true
  } finally {
    if (trendsGuard.isCurrent(seq)) loading.value = false
  }
}

onMounted(() => {
  loadTrends()
})

onUnmounted(() => {
  trendsGuard.invalidate()
})

watch(selectedDays, () => {
  hoveredIndex.value = null
  loadTrends()
})

const daysOptions = [7, 30]

const maxTotal = computed(() => {
  if (!trendsData.value?.trends?.length) return 10
  const max = Math.max(...trendsData.value.trends.map(d => d.total))
  return max > 0 ? max : 10
})

// SVG 画布尺寸
const svgWidth = 600
const svgHeight = 160
const padding = { top: 20, right: 20, bottom: 28, left: 30 }
const chartWidth = svgWidth - padding.left - padding.right
const chartHeight = svgHeight - padding.top - padding.bottom

const points = computed(() => {
  if (!trendsData.value?.trends?.length) return []
  const list = trendsData.value.trends
  const step = chartWidth / Math.max(list.length - 1, 1)

  return list.map((item, idx) => {
    const x = padding.left + idx * step
    const barH = (item.total / maxTotal.value) * chartHeight
    const barY = padding.top + chartHeight - barH
    const rateY = padding.top + (1 - item.success_rate) * chartHeight

    return {
      ...item,
      x,
      barH,
      barY,
      rateY,
      shortDate: item.date.slice(5),
    }
  })
})

const ratePathD = computed(() => {
  if (points.value.length === 0) return ''
  return points.value.reduce((acc, p, idx) => {
    return idx === 0 ? `M ${p.x} ${p.rateY}` : `${acc} L ${p.x} ${p.rateY}`
  }, '')
})

const hoveredPoint = computed(() => {
  if (hoveredIndex.value === null) return null
  return points.value[hoveredIndex.value] || null
})
</script>

<template>
  <div class="ui-card p-4 sm:p-5 flex flex-col gap-4">
    <!-- 头部标题与切换 -->
    <div class="flex items-center justify-between flex-wrap gap-2">
      <div class="flex items-center gap-2">
        <span class="ui-section-icon">
          <TrendingUp class="w-3.5 h-3.5" stroke-width="2" />
        </span>
        <span class="text-sm font-medium text-[var(--sp-text)]">{{ t('dashboard.trendsTitle') }}</span>
      </div>

      <!-- 7天 / 30天 切换 -->
      <div class="inline-flex items-center bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] p-0.5 rounded-[var(--sp-radius-sm)] text-xs">
        <button
          v-for="days in daysOptions"
          :key="days"
          type="button"
          class="px-2.5 py-1 rounded-[var(--sp-radius-sm)] font-medium transition-colors cursor-pointer"
          :class="selectedDays === days
            ? 'bg-[var(--sp-accent)] text-[var(--sp-accent-fg)]'
            : 'text-[var(--sp-text-muted)] hover:text-[var(--sp-text)]'"
          :aria-pressed="selectedDays === days"
          @click="selectedDays = days"
        >
          {{ t('dashboard.trendsDaysOption', { n: days }) }}
        </button>
      </div>
    </div>

    <!-- 指标汇总一览 -->
    <div class="grid grid-cols-3 divide-x divide-[var(--sp-border)] border-y border-[var(--sp-border-subtle)] py-2.5">
      <div class="pr-3 min-w-0">
        <span class="text-[11px] text-[var(--sp-text-muted)] block mb-0.5 truncate" :title="t('dashboard.trendsTotalRuns')">{{ t('dashboard.trendsTotalRuns') }}</span>
        <span class="text-lg sm:text-xl font-mono font-semibold sp-tabular text-[var(--sp-text)]">
          {{ trendsData?.total_runs ?? 0 }}
        </span>
      </div>
      <div class="px-3 min-w-0">
        <span class="text-[11px] text-[var(--sp-text-muted)] block mb-0.5 truncate" :title="t('dashboard.trendsSuccessRate')">{{ t('dashboard.trendsSuccessRate') }}</span>
        <span class="text-lg sm:text-xl font-mono font-semibold sp-tabular text-[var(--sp-success-text)]">
          {{ trendsData ? Math.round(trendsData.overall_success_rate * 100) : 100 }}%
        </span>
      </div>
      <div class="pl-3 min-w-0">
        <span class="text-[11px] text-[var(--sp-text-muted)] block mb-0.5 truncate" :title="t('dashboard.trendsFailedRuns')">{{ t('dashboard.trendsFailedRuns') }}</span>
        <span
          class="text-lg sm:text-xl font-mono font-semibold sp-tabular"
          :class="(trendsData?.total_failed ?? 0) > 0 ? 'text-[var(--sp-danger-text)]' : 'text-[var(--sp-text)]'"
        >
          {{ trendsData?.total_failed ?? 0 }}
        </span>
      </div>
    </div>

    <!-- SVG 趋势图表区 -->
    <div v-if="loading" class="h-44 flex items-center justify-center" aria-busy="true">
      <div class="ui-skeleton h-36 w-full rounded-[var(--sp-radius)]" />
    </div>

    <div v-else-if="loadError" class="ui-empty !py-8" role="status">
      <p class="ui-empty-desc !text-[var(--sp-danger-text)]">{{ t('dashboard.trendsLoadFailed') }}</p>
      <button
        type="button"
        data-testid="trends-retry-btn"
        class="ui-btn-secondary !px-3 !py-1.5 !text-xs mt-3 inline-flex items-center gap-1.5 cursor-pointer"
        @click="loadTrends"
      >
        <RefreshCw class="w-3.5 h-3.5" />
        {{ t('common.retry') }}
      </button>
    </div>

    <div v-else-if="!trendsData || trendsData.trends.length === 0" class="ui-empty !py-8">
      <Calendar class="w-8 h-8 mx-auto text-[var(--sp-text-muted)] mb-2 opacity-50" />
      <p class="ui-empty-desc">{{ t('dashboard.trendsEmpty', { days: selectedDays }) }}</p>
    </div>

    <div v-else class="relative w-full overflow-hidden">
      <!-- 悬停信息浮层 -->
      <div
        v-if="hoveredPoint"
        class="absolute top-1 left-1/2 -translate-x-1/2 bg-[var(--sp-surface-elevated)] text-[var(--sp-text)] text-[11px] px-3 py-1.5 rounded-[var(--sp-radius)] shadow-[var(--sp-shadow-md)] backdrop-blur-xs flex items-center gap-3 pointer-events-none z-10 font-mono border border-[var(--sp-border-strong)]"
      >
        <span class="text-[var(--sp-text-muted)]">{{ hoveredPoint.date }}</span>
        <span>{{ t('dashboard.trendsExecCount') }}: <b>{{ hoveredPoint.total }}</b></span>
        <span class="text-[var(--sp-success-text)]">{{ t('dashboard.trendsSuccessCount') }}: <b>{{ hoveredPoint.success }}</b></span>
        <span v-if="hoveredPoint.failed > 0" class="text-[var(--sp-danger-text)]">{{ t('dashboard.trendsFailedCount') }}: <b>{{ hoveredPoint.failed }}</b></span>
        <span class="text-[var(--sp-info-text)]">{{ t('dashboard.trendsRateLabel') }}: <b>{{ Math.round(hoveredPoint.success_rate * 100) }}%</b></span>
      </div>

      <!-- SVG 主体 -->
      <svg
        :viewBox="`0 0 ${svgWidth} ${svgHeight}`"
        class="w-full h-44 overflow-visible select-none"
        role="img"
        :aria-label="t('dashboard.trendsChartAria', { days: selectedDays })"
        @mouseleave="hoveredIndex = null"
      >
        <!-- 背景辅助水平网格线 -->
        <line
          :x1="padding.left"
          :y1="padding.top"
          :x2="svgWidth - padding.right"
          :y2="padding.top"
          class="stroke-[var(--sp-border)]"
          stroke-dasharray="3 3"
        />
        <line
          :x1="padding.left"
          :y1="padding.top + chartHeight / 2"
          :x2="svgWidth - padding.right"
          :y2="padding.top + chartHeight / 2"
          class="stroke-[var(--sp-border)]"
          stroke-dasharray="3 3"
        />
        <line
          :x1="padding.left"
          :y1="padding.top + chartHeight"
          :x2="svgWidth - padding.right"
          :y2="padding.top + chartHeight"
          class="stroke-[var(--sp-border)]"
        />

        <!-- 柱状图（执行次数） -->
        <g v-for="(p, idx) in points" :key="`bar-${p.date}`">
          <!-- 背景触发区域（扩大 hover 范围） -->
          <rect
            :x="p.x - 14"
            :y="padding.top"
            width="28"
            :height="chartHeight"
            class="fill-transparent cursor-pointer"
            @mouseenter="hoveredIndex = idx"
          />

          <!-- 成功柱条 -->
          <rect
            :x="p.x - (selectedDays === 30 ? 3 : 6)"
            :y="p.barY"
            :width="(selectedDays === 30 ? 6 : 12)"
            :height="p.barH"
            class="transition-all duration-200 cursor-pointer"
            :style="{
              fill: hoveredIndex === idx ? 'var(--sp-accent)' : 'var(--sp-link)',
              opacity: hoveredIndex === idx ? 0.95 : 0.42,
            }"
            rx="2"
            @mouseenter="hoveredIndex = idx"
          />

          <!-- X 轴日期文字 -->
          <text
            v-if="selectedDays === 7 || idx % 4 === 0 || idx === points.length - 1"
            :x="p.x"
            :y="svgHeight - 8"
            text-anchor="middle"
            class="text-[10px] font-mono"
            style="fill: var(--sp-text-muted)"
          >
            {{ p.shortDate }}
          </text>
        </g>

        <!-- 成功率平滑折线 -->
        <path
          :d="ratePathD"
          fill="none"
          class="transition-all duration-300"
          style="stroke: var(--sp-success)"
          stroke-width="2"
          stroke-linejoin="round"
          stroke-linecap="round"
        />

        <!-- 折线圆点 -->
        <circle
          v-for="(p, idx) in points"
          :key="`dot-${p.date}`"
          :cx="p.x"
          :cy="p.rateY"
          :r="hoveredIndex === idx ? 4.5 : 2.5"
          class="transition-all duration-200 pointer-events-none"
          :style="{
            fill: 'var(--sp-success)',
            stroke: hoveredIndex === idx ? 'var(--sp-surface)' : 'none',
          }"
          stroke-width="1.5"
        />
      </svg>
    </div>

    <!-- 底部图例说明 -->
    <div class="flex items-center justify-between text-[11px] text-[var(--sp-text-muted)] border-t border-[var(--sp-border)] pt-2.5">
      <div class="flex items-center gap-4">
        <div class="flex items-center gap-1.5">
          <span class="w-2.5 h-2.5 rounded-xs bg-[var(--sp-accent)]/75" />
          <span>{{ t('dashboard.trendsLegendTotal') }}</span>
        </div>
        <div class="flex items-center gap-1.5">
          <span class="w-2.5 h-1 rounded-full bg-[var(--sp-success)]" />
          <span>{{ t('dashboard.trendsLegendRate') }}</span>
        </div>
      </div>
      <div v-if="trendsData?.categories && Object.keys(trendsData.categories).length > 0" class="hidden sm:flex items-center gap-2">
        <span class="text-[var(--sp-text-muted)]">{{ t('dashboard.trendsCommonFailures') }}:</span>
        <span
          v-for="(count, cat) in trendsData.categories"
          :key="cat"
          class="px-1.5 py-0.5 rounded-[var(--sp-radius-sm)] bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] text-[10px] font-mono text-[var(--sp-text-secondary)]"
        >
          {{ cat }}: {{ count }}
        </span>
      </div>
    </div>
  </div>
</template>
