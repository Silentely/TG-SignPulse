<script setup lang="ts">
import { computed, ref } from 'vue'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import type { DataDictMeta } from '../../lib/api/data-dict'

const props = defineProps<{ items?: DataDictMeta[], failed: boolean }>()
const emit = defineEmits<{ close: [], create: [], insert: [macro: string] }>()
const { t } = useI18n()
const search = ref('')
const selected = ref('')
const modes = ['random', 'round_robin'] as const
const mode = ref<typeof modes[number]>('random')
const matches = computed(() => props.items?.filter(item =>
  [item.name, item.remark].some(field => field?.toLowerCase().includes(search.value.trim().toLowerCase()))))
const choice = computed(() => matches.value?.find(item => item.name === selected.value))

function insert() {
  if (choice.value) emit('insert', '{dict:' + choice.value.name + (mode.value === 'random' ? '}' : ':round_robin}'))
}
</script>

<template>
  <Modal is-open :title="t('taskForm.dictPicker')" max-width-class="max-w-md" @close="emit('close')">
    <p v-if="failed" role="alert">{{ t('taskForm.dictError') }}</p>
    <p v-else-if="!items">{{ t('common.loading') }}</p>
    <button v-else-if="!items.length" type="button" class="ui-btn-primary" @click="emit('create')">
      {{ t('taskForm.dictCreate') }}
    </button>
    <div v-else class="space-y-3 text-sm">
      <input v-model="search" type="search" class="ui-input w-full" :placeholder="t('taskForm.dictSearch')" :aria-label="t('taskForm.dictSearch')" />
      <div class="max-h-40 overflow-y-auto">
        <label v-for="item in matches" :key="item.name" class="flex items-center gap-2 py-2 cursor-pointer">
          <input name="dictionary" v-model="selected" type="radio" :value="item.name" />
          <span class="break-all">{{ item.name }} · {{ item.remark }} {{ t('settings.dataDictCount', { count: item.count }) }}</span>
        </label>
        <p v-if="!matches?.length">{{ t('taskForm.dictNoMatch') }}</p>
      </div>
      <fieldset>
        <legend class="font-medium">{{ t('taskForm.dictMode') }}</legend>
        <label v-for="option in modes" :key="option" class="inline-flex gap-2 mr-4 py-2 items-center cursor-pointer">
          <input name="selection-mode" v-model="mode" type="radio" :value="option" />
          {{ t('taskForm.' + option) }}
        </label>
        <p>{{ t('taskForm.' + mode + 'Hint') }}</p>
      </fieldset>
    </div>
    <template #footer>
      <button type="button" class="ui-btn-secondary" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button type="button" class="ui-btn-primary" :disabled="!choice" @click="insert">{{ t('taskForm.dictInsert') }}</button>
    </template>
  </Modal>
</template>
