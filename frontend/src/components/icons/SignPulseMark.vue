<script setup lang="ts">
defineProps<{
  size?: 'sm' | 'md'
}>()
</script>

<template>
  <span
    class="ui-brand-mark shrink-0 select-none"
    :class="size === 'md' ? 'w-10 h-10' : 'w-7 h-7'"
    aria-hidden="true"
  >
    <svg
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      :class="size === 'md' ? 'w-5 h-5' : 'w-4 h-4'"
    >
      <path
        d="M2.5 13H6.5L9.2 6.5L13.1 17.5L15.8 11H18.5"
        stroke="currentColor"
        stroke-width="2.1"
        stroke-linecap="round"
        stroke-linejoin="round"
      />
      <circle cx="20.2" cy="11" r="1.8" fill="currentColor" />
    </svg>
  </span>
</template>
