/// <reference types="vitest/config" />
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { VitePWA } from 'vite-plugin-pwa'

export default defineConfig({
  plugins: [
    vue(),
    VitePWA({
      // 退场旧离线缓存：只保留可安装的 manifest/图标，不再注册新的工作进程；
      // 升级后旧 SW 会被自毁脚本替换，前端也会主动注销并清理旧缓存。
      selfDestroying: true,
      injectRegister: null,
      includeAssets: ['favicon.svg'],
      manifest: {
        name: 'TG-SignPulse',
        short_name: 'TG-SignPulse',
        description: 'Telegram Automation Panel',
        // 与 index.html 首帧脚本的深色主题一致：深色启动屏避免安装后闪白；
        // 运行时标签栏颜色由 useTheme 动态同步 theme-color meta
        theme_color: '#0F171A',
        background_color: '#0F171A',
        lang: 'zh-CN',
        display: 'standalone',
        start_url: '/',
        icons: [
          {
            src: '/pwa-192x192.png',
            sizes: '192x192',
            type: 'image/png'
          },
          {
            src: '/pwa-512x512.png',
            sizes: '512x512',
            type: 'image/png'
          }
        ]
      }
    })
  ],
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('/node_modules/@codemirror/') || id.includes('/node_modules/@lezer/')) {
            return 'vendor-codemirror'
          }
          if (id.includes('/node_modules/mermaid/')) {
            return 'vendor-mermaid'
          }
          if (
            id.includes('/node_modules/vue/') ||
            id.includes('/node_modules/@vue/') ||
            id.includes('/node_modules/vue-router/') ||
            id.includes('/node_modules/pinia/') ||
            id.includes('/node_modules/vue-i18n/') ||
            id.includes('/node_modules/@intlify/') ||
            id.includes('/node_modules/@tanstack/')
          ) {
            return 'vendor-vue'
          }
          if (
            id.includes('/node_modules/motion-dom/') ||
            id.includes('/node_modules/motion-utils/') ||
            id.includes('/node_modules/bezier-easing/')
          ) {
            return 'vendor-motion'
          }
        },
      },
    },
  },
  server: {
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8080',
        changeOrigin: true,
        ws: true,
      }
    }
  },
  test: {
    environment: 'jsdom',
    globals: true,
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
    setupFiles: ['src/test/setup.ts'],
    coverage: {
      provider: 'v8',
      include: [
        'src/lib/**/*.ts',
        'src/stores/**/*.ts',
        'src/composables/**/*.ts',
        'src/components/**/*.vue',
        'src/views/**/*.vue',
      ],
      exclude: ['src/test/**', 'src/**/*.d.ts'],
    },
  },
})
