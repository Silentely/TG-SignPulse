<script setup lang="ts">
import GlobalToast from './components/GlobalToast.vue'
import ConfirmDialog from './components/ConfirmDialog.vue'
</script>

<template>
  <div class="min-h-screen bg-[var(--sp-bg)] text-[var(--sp-text)] font-sans antialiased">
    <router-view />
    <GlobalToast />
    <ConfirmDialog />
  </div>
</template>
