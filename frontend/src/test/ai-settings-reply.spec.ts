import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import AiSettings from '../components/settings/AiSettings.vue'
import { createI18n } from 'vue-i18n'
import en from '../locales/en-US.json'
import zh from '../locales/zh-CN.json'
import { createDefaultReplyAiFormState, type AiFormState } from '../lib/settings-form'

describe('AiSettings', () => {
  it.each(['zh-CN', 'en-US'] as const)('opens the dedicated reply form in %s', async (locale) => {
    const i18n = createI18n({ legacy: false, locale, messages: { 'zh-CN': zh, 'en-US': en } })
    const wrapper = mount(AiSettings, {
      props: {
        aiModelValue: {
          provider: 'openai' as const,
          base_url: '',
          model: 'gpt-5-nano',
          api_key: '',
          fallback_providers: [],
          reply_ai: createDefaultReplyAiFormState(),
        },
        reveal: { aiKey: false },
        replyAiSupported: true,
        'onUpdate:aiModelValue': (value: AiFormState) => wrapper.setProps({ aiModelValue: value }),
      },
      global: { plugins: [i18n] },
    })
    try {
      expect(wrapper.find('#reply-ai-model').exists()).toBe(false)
      await wrapper.get('#reply-ai-enabled').setValue(true)
      expect(wrapper.get('label[for="reply-ai-model"]').text()).toContain('@cf/qwen/qwen3.8-27b')
      expect(wrapper.get('#reply-ai-api-key').isVisible()).toBe(true)
    } finally {
      wrapper.unmount()
    }
  })
})
