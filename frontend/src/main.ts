import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { VueQueryPlugin } from '@tanstack/vue-query'
import './style.css'
import App from './App.vue'
import router from './router'
import i18n, { ensureInitialLocaleLoaded } from './i18n'
import { queryClient } from './lib/query-client'

async function bootstrap() {
  // 若用户首选英文，挂载前先等待 en-US 语言包就绪，避免首屏中文闪烁
  await ensureInitialLocaleLoaded()

  const app = createApp(App)
  app.use(createPinia())
  app.use(VueQueryPlugin, { queryClient })
  app.use(router)
  app.use(i18n)
  app.mount('#app')
}

void bootstrap()
